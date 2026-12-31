import logging
from typing import Dict, Any, Optional, List
from datetime import datetime, timezone, timedelta
from app.core.config import get_settings
from app.services.persistence import persistence
from app.services.notifications import notification_service
from app.core.metrics import trading_pnl_daily

settings = get_settings()
logger = logging.getLogger(__name__)

class RiskManager:
    """Centralize risk control logic (SL/TP/Daily Loss) with Partial Take Profit support."""
    
    def __init__(self):
        # entry_prices stores the average entry price for each symbol
        self.entry_prices: Dict[str, float] = {}
        # position_data stores quantity and TP level state
        # {symbol: {"initial_qty": float, "current_qty": float, "tp_hits": int, "sl_price": float, "entry_time": datetime}}
        self.position_data: Dict[str, Dict[str, Any]] = {}
        # daily_loss_reached is a circuit breaker flag
        self.daily_loss_reached: bool = False
        # daily_pnl stores cumulative profit/loss for the current day
        self.daily_pnl: float = 0.0
        self.last_reset_date: str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        # Trailing TP state: {symbol: {"highest_price": float, "trailing_level": float, "is_active": bool, "activation_price": float}}
        self.trailing_tp_state: Dict[str, Dict[str, Any]] = {}
        # Time exit cooldown: {symbol: datetime}
        self.time_exit_cooldowns: Dict[str, datetime] = {}
        # Post-SL Recovery state per symbol: {symbol: {active, attempts, next_allowed_at, reference_high, pending_entry}}
        self.post_sl_recovery: Dict[str, Dict[str, Any]] = {}

    async def load_initial_state(self, symbols: List[str]):
        """Load entry prices and daily loss status from persistence (including manual non-configured symbols)."""
        all_symbols = list(dict.fromkeys([s.strip().upper() for s in symbols if s.strip()]))
        try:
            from app.core.database import db
            if db.connection is not None:
                async with db.connection.execute(
                    "SELECT key, value FROM bot_state WHERE key LIKE '%_entry_price'"
                ) as cursor:
                    rows = await cursor.fetchall()
                    for row in rows:
                        k_str = str(row[0] or "")
                        try:
                            val_num = float(row[1] or 0.0)
                        except (ValueError, TypeError):
                            val_num = 0.0
                        if val_num > 0 and k_str.endswith("_entry_price"):
                            sym_u = k_str[:-len("_entry_price")].upper()
                            if sym_u and sym_u not in all_symbols:
                                all_symbols.append(sym_u)
        except Exception as e:
            logger.debug(f"RISK | Could not scan extra manual symbols in bot_state: {e}")

        for symbol in all_symbols:
            key_p = f"{symbol.lower()}_entry_price"
            price = await persistence.get_state(key_p, 0.0)
            if price > 0:
                self.entry_prices[symbol] = float(price)
                
                # Recover position metadata
                key_meta = f"{symbol.lower()}_pos_meta"
                meta = await persistence.get_state(key_meta, {})
                if meta:
                    if isinstance(meta.get("entry_time"), str):
                        try:
                            meta["entry_time"] = datetime.fromisoformat(meta["entry_time"])
                        except Exception:
                            meta["entry_time"] = datetime.now(timezone.utc)
                    self.position_data[symbol] = meta
                else:
                    # Fallback for old states
                    self.position_data[symbol] = {
                        "initial_qty": 0.0,
                        "current_qty": 0.0,
                        "tp_hits": 0,
                        "sl_price": price * (1 - settings.STOP_LOSS_PCT / 100.0)
                    }
                logger.info(f"RISK | {symbol} recovered position: Price {price}, Meta {self.position_data[symbol]}")
        
        # Check if daily loss limit was reached previously today
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if await persistence.get_state("last_reset_date") == today:
            self.daily_loss_reached = await persistence.get_state("daily_loss_reached", False)
            self.daily_pnl = await persistence.get_state("daily_pnl", 0.0)
        else:
            await self.reset_daily_stats()

    async def reset_daily_stats(self):
        """Reset daily PnL and circuit breaker at 00:00 UTC."""
        prev_pnl = self.daily_pnl
        self.daily_pnl = 0.0
        trading_pnl_daily.set(0) # Reset Prometheus Gauge
        self.daily_loss_reached = False
        self.last_reset_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        await persistence.set_state("daily_pnl", 0.0)
        await persistence.set_state("daily_loss_reached", False)
        await persistence.set_state("last_reset_date", self.last_reset_date)
        logger.info("RISK | Daily stats reset for new day.")
        if abs(prev_pnl) > 0.0001:
            quote = "USDC" if any("USDC" in s for s in settings.TRADING_SYMBOLS.split(",")) else "USDT"
            sign = "+" if prev_pnl >= 0 else ""
            await notification_service.notify_status(
                f"Cierre diario completado | PnL Día Anterior: {sign}{prev_pnl:.2f} {quote}",
                silent=True,
                dedup_key=f"daily_reset:{self.last_reset_date}",
            )

    async def set_entry_price(
        self,
        symbol: str,
        price: float,
        quantity: float = 0.0,
        is_recovery: bool = False,
        reference_high: float = 0.0,
    ):
        """Update and persist the entry price, SL (ultra-tight if post-SL recovery), and reference high."""
        self.entry_prices[symbol] = float(price)
        sl_pct = (
            float(getattr(settings, "POST_SL_RECOVERY_SL_PCT", 0.30))
            if is_recovery
            else float(settings.STOP_LOSS_PCT)
        )
        self.position_data[symbol] = {
            "initial_qty": float(quantity),
            "current_qty": float(quantity),
            "tp_hits": 0,
            "sl_price": float(price * (1.0 - sl_pct / 100.0)),
            "is_recovery": bool(is_recovery),
            "entry_be_locked": False,
            "early_be_locked": False,
            "reference_high": float(reference_high or 0.0),
            "mfe_pct": 0.0,
            "mae_pct": 0.0,
            "entry_time": datetime.now(timezone.utc)
        }
        if is_recovery:
            logger.info(
                f"RISK | 🎯 POST-SL RECOVERY ENTRY for {symbol} at {price:.4f}: "
                f"ultra-tight SL={self.position_data[symbol]['sl_price']:.4f} (-{sl_pct:.2f}%), "
                f"ref_high={reference_high:.4f}"
            )
        # Initialize trailing TP state for this symbol
        self.trailing_tp_state[symbol] = {
            "highest_price": 0.0,
            "trailing_level": 0.0,
            "is_active": False,
            "activation_price": 0.0
        }
        await persistence.set_state(f"{symbol.lower()}_entry_price", price)
        await persistence.set_state(f"{symbol.lower()}_pos_meta", self.position_data[symbol])
        await persistence.set_state(f"{symbol.lower()}_trailing_tp", self.trailing_tp_state[symbol])

    async def clear_entry_price(self, symbol: str):
        """Remove entry price and metadata after closing a position."""
        self.entry_prices.pop(symbol, None)
        self.position_data.pop(symbol, None)
        self.trailing_tp_state.pop(symbol, None)
        self.time_exit_cooldowns.pop(symbol, None)
        await persistence.set_state(f"{symbol.lower()}_entry_price", 0.0)
        await persistence.set_state(f"{symbol.lower()}_pos_meta", {})
        await persistence.set_state(f"{symbol.lower()}_trailing_tp", {})

    def is_position_open(self, symbol: str) -> bool:
        """Return True if an active position is currently held for symbol."""
        entry_price = self.entry_prices.get(symbol, 0.0)
        pos_data = self.position_data.get(symbol, {})
        current_qty = float(pos_data.get("current_qty", 0.0))
        return (entry_price > 0.0) or (current_qty > 0.0)

    def get_open_position_symbols(self) -> List[str]:
        """Return list of symbols with active positions that must not be rotated out."""
        return [s for s in list(self.entry_prices.keys()) if self.is_position_open(s)]

    def calculate_net_trade_pnl(
        self, entry_price: float, exit_price: float, quantity: float
    ) -> tuple[float, float, float]:
        """
        Calculate gross PnL, total round-trip commissions, and net PnL in quote asset.
        Returns: (gross_pnl_usd, total_fee_usd, net_pnl_usd)
        """
        if entry_price <= 0 or quantity <= 0:
            return 0.0, 0.0, 0.0
        fee_rate = settings.EFFECTIVE_FEE_PCT / 100.0
        entry_cost = entry_price * quantity
        exit_proceeds = exit_price * quantity
        entry_fee = entry_cost * fee_rate
        exit_fee = exit_proceeds * fee_rate
        total_fees = entry_fee + exit_fee
        gross_pnl = exit_proceeds - entry_cost
        net_pnl = gross_pnl - total_fees
        return round(gross_pnl, 4), round(total_fees, 4), round(net_pnl, 4)

    async def update_partial_execution(self, symbol: str, executed_qty: float):
        """Update state after a partial sell."""
        if symbol in self.position_data:
            data = self.position_data[symbol]
            data["current_qty"] = float(data["current_qty"]) - float(executed_qty)
            data["tp_hits"] = int(data["tp_hits"]) + 1
            
            # Requirement: Move SL to Break-Even on first TP (accounting for round-trip fees)
            if data["tp_hits"] == 1 and settings.MOVE_SL_TO_BE_ON_TP1:
                be_factor = settings.ROUND_TRIP_FEE_FACTOR
                data["sl_price"] = float(self.entry_prices[symbol]) * be_factor
                logger.info(
                    f"RISK | TP1 hit for {symbol}. Moving SL to BE+Fees ({be_factor:.4f}x): {data['sl_price']:.4f}"
                )
            
            await persistence.set_state(f"{symbol.lower()}_pos_meta", data)

    def _get_tp_targets(self) -> List[tuple[float, float]]:
        """Parse PARTIAL_TP_LEVELS string into list of (pnl_pct, sell_pct_of_original)."""
        raw = str(getattr(settings, "PARTIAL_TP_LEVELS", "") or "").strip()
        if not raw:
            return []
        try:
            levels = []
            for part in raw.split(","):
                part = part.strip()
                if not part or ":" not in part:
                    continue
                pnl, sell = part.split(":")
                levels.append((float(pnl), float(sell) / 100.0))
            return sorted(levels) # Ensure ascending order
        except Exception as e:
            logger.error(f"RISK | Error parsing PARTIAL_TP_LEVELS: {e}")
            return []

    def check_sl_tp(self, symbol: str, current_price: float, atr: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Check if Stop Loss, Partial Take Profit, or Final Take Profit is hit (accounting for net fees)."""
        entry_price = self.entry_prices.get(symbol)
        pos_meta = self.position_data.get(symbol)

        if entry_price is None or pos_meta is None or entry_price <= 0:
            return None

        gross_pnl_pct = float(((current_price - entry_price) / entry_price) * 100.0)
        fee_rate = settings.EFFECTIVE_FEE_PCT / 100.0
        cost = entry_price * (1.0 + fee_rate)
        revenue = current_price * (1.0 - fee_rate)
        net_pnl_pct = float(((revenue - cost) / cost) * 100.0)

        # Evaluate TP based on net profit if ACCOUNT_FOR_FEES_IN_TP is enabled
        pnl_pct = net_pnl_pct if settings.ACCOUNT_FOR_FEES_IN_TP else gross_pnl_pct

        # 0. Update current price and track MFE/MAE excursions for 30-day telemetry
        if symbol in self.position_data:
            meta_ref = self.position_data[symbol]
            meta_ref["current_price"] = current_price
            meta_ref["mfe_pct"] = max(float(meta_ref.get("mfe_pct", 0.0)), float(gross_pnl_pct))
            meta_ref["mae_pct"] = min(float(meta_ref.get("mae_pct", 0.0)), float(gross_pnl_pct))

        # 1. Check Hard Stop Loss / Locked Break-Even Stop (dynamic price) - Unconditional exit
        sl_price = float(pos_meta.get("sl_price", 0.0))
        if current_price <= sl_price:
            is_be_exit = bool(pos_meta.get("early_be_locked", False)) or (sl_price >= entry_price)
            sig_name = "BREAKEVEN_EXIT" if is_be_exit else "STOP_LOSS"
            logger.warning(f"RISK | {sig_name} triggered for {symbol} at {current_price} (Price <= {sl_price:.4f})")
            return {"signal": sig_name, "pnl": pnl_pct, "quantity": float(pos_meta.get("current_qty", 0.0))}

        # Minimum Hold Time guard: prevent premature noise exits (OBI flip, micro-trailing) for MIN_HOLD_SECONDS
        entry_time = pos_meta.get("entry_time")
        if entry_time:
            if isinstance(entry_time, str):
                try:
                    entry_time = datetime.fromisoformat(entry_time)
                except Exception:
                    entry_time = None
            if entry_time and isinstance(entry_time, datetime):
                seconds_held = (datetime.now(timezone.utc) - entry_time).total_seconds()
                min_hold = getattr(settings, "MIN_HOLD_SECONDS", 60)
                if seconds_held < min_hold:
                    # Allow exit only if target TP is hit early (windfall profit), else let trade breathe
                    if pnl_pct < float(settings.TAKE_PROFIT_PCT):
                        return None

        # 1.5 Check Trailing Take Profit (if enabled)
        trailing_result = self.check_trailing_tp(symbol, current_price)
        if trailing_result:
            return trailing_result

        # 1.7 Check Time-Based Exit (if enabled)
        time_exit_result = self.check_time_exit(symbol)
        if time_exit_result:
            return time_exit_result

        # 1.8 Check RSI Divergence Exit (if enabled)
        divergence_exit_result = self.check_divergence_exit(symbol)
        if divergence_exit_result:
            return divergence_exit_result

        # 2. Check Partial Take Profits
        tp_levels = self._get_tp_targets()
        hit_count = int(pos_meta.get("tp_hits", 0))
        
        if hit_count < len(tp_levels):
            target_pnl, sell_fraction = tp_levels[hit_count]
            if pnl_pct >= target_pnl:
                sell_qty = float(pos_meta.get("initial_qty", 0.0)) * sell_fraction
                # Ensure we don't try to sell more than we have (safety)
                current_qty = float(pos_meta.get("current_qty", 0.0))
                sell_qty = min(sell_qty, current_qty)
                remaining_qty = max(0.0, current_qty - sell_qty)
                remaining_notional = remaining_qty * current_price

                # If selling ~100% or remainder would fall below Binance MIN_NOTIONAL ($5.50), promote to final TAKE_PROFIT
                if sell_fraction >= 0.999 or remaining_qty <= 1e-8 or remaining_notional < 5.50:
                    logger.info(
                        f"RISK | FINAL TAKE PROFIT (via TP level {hit_count+1}) triggered for {symbol} at {current_price} "
                        f"(Net: +{net_pnl_pct:.2f}%, Gross: +{gross_pnl_pct:.2f}%)"
                    )
                    return {
                        "signal": "TAKE_PROFIT",
                        "pnl": pnl_pct,
                        "quantity": current_qty,
                        "is_final": True,
                    }

                logger.info(
                    f"RISK | PARTIAL TP {hit_count+1} triggered for {symbol} at {current_price} "
                    f"(Net: +{net_pnl_pct:.2f}%, Gross: +{gross_pnl_pct:.2f}%)"
                )
                return {
                    "signal": "PARTIAL_TP", 
                    "pnl": pnl_pct, 
                    "quantity": sell_qty,
                    "is_final": False
                }
            
        # 3. Check Final Take Profit (Legacy/Global fallback if defined higher than levels)
        if pnl_pct >= float(settings.TAKE_PROFIT_PCT):
            logger.info(
                f"RISK | FINAL TAKE PROFIT reached for {symbol} at {current_price} "
                f"(Net: +{net_pnl_pct:.2f}%, Gross: +{gross_pnl_pct:.2f}%)"
            )
            return {"signal": "TAKE_PROFIT", "pnl": pnl_pct, "quantity": float(pos_meta.get("current_qty", 0.0)), "is_final": True}
            
        return None

    async def update_daily_pnl(self, realized_pnl: float):
        """Track daily performance and trigger circuit breaker if needed."""
        self.daily_pnl += realized_pnl
        trading_pnl_daily.set(self.daily_pnl) # Update Prometheus Gauge
        await persistence.set_state("daily_pnl", self.daily_pnl)
        
        max_loss_limit = settings.ALLOCATED_CAPITAL * (settings.MAX_DAILY_LOSS_PCT / 100.0)
        if self.daily_pnl <= -max_loss_limit:
            self.daily_loss_reached = True
            await persistence.set_state("daily_loss_reached", True)
            logger.error(f"RISK | CIRCUIT BREAKER! Daily loss limit reached: {self.daily_pnl:.2f}")
            await notification_service.notify_status(f"CIRCUIT BREAKER reached! Daily Loss: {self.daily_pnl:.2f}")

    def is_trading_allowed(self) -> bool:
        """Check if new trades are allowed based on daily risk and allocated capital."""
        alloc_cap = getattr(settings, "ALLOCATED_CAPITAL", 1.0)
        if isinstance(alloc_cap, (int, float)) and alloc_cap <= 0:
            return False
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.last_reset_date != today:
            # New UTC day detected; allow trading while background_metrics_task persists the full reset
            return True
        return not self.daily_loss_reached

    def calculate_position_size(
        self,
        symbol: str,
        entry_price: float,
        sl_price: float,
        position_multiplier: float = 1.0
    ) -> float:
        """
        Calculate the quantity to purchase based on risk-per-trade and conviction multiplier.
        Formula: ((Allocated Capital * Risk %) / (Entry Price - Stop Loss Price)) * Position Multiplier
        """
        try:
            risk_pct = settings.RISK_PER_TRADE_PCT / 100.0
            capital_at_risk = settings.ALLOCATED_CAPITAL * risk_pct * float(position_multiplier)
            
            price_risk_per_unit = abs(entry_price - sl_price)
            
            if price_risk_per_unit <= 0:
                logger.error(f"RISK | Sizing failed for {symbol}: SL price {sl_price} is >= Entry {entry_price}")
                return 0.0
            
            raw_qty = capital_at_risk / price_risk_per_unit
            return float(raw_qty)
        except Exception as e:
            logger.error(f"RISK | Error calculating position size for {symbol}: {e}")
            return 0.0

    # ==================== TRAILING TAKE PROFIT ====================

    def should_check_trailing_tp(self, symbol: str) -> bool:
        """Check if trailing TP is enabled."""
        return settings.ENABLE_TRAILING_TP and symbol in self.entry_prices

    def record_stop_loss(self, symbol: str, reference_high: float = 0.0):
        """Activate Post-SL Recovery mode for symbol with cooldown and max attempts cap."""
        if not getattr(settings, "ENABLE_POST_SL_RECOVERY", True):
            return
        prev = self.post_sl_recovery.get(symbol, {})
        attempts = int(prev.get("attempts", 0))
        cooldown_min = int(getattr(settings, "POST_SL_RECOVERY_COOLDOWN_MINUTES", 15))
        next_allowed = datetime.now(timezone.utc) + timedelta(minutes=cooldown_min)
        self.post_sl_recovery[symbol] = {
            "active": True,
            "attempts": attempts,
            "next_allowed_at": next_allowed,
            "reference_high": max(float(reference_high or 0.0), float(prev.get("reference_high", 0.0))),
            "pending_entry": False,
        }
        logger.info(
            f"RISK | 🔄 POST-SL RECOVERY ARMED for {symbol} (attempts={attempts}/"
            f"{getattr(settings, 'POST_SL_RECOVERY_MAX_ATTEMPTS', 2)}, cooldown={cooldown_min}m, "
            f"ref_high={self.post_sl_recovery[symbol]['reference_high']:.4f})"
        )

    def can_attempt_post_sl_recovery(self, symbol: str) -> bool:
        """Return True if symbol is armed for Post-SL Recovery, cooldown passed, and attempts remain."""
        if not getattr(settings, "ENABLE_POST_SL_RECOVERY", True):
            return False
        st = self.post_sl_recovery.get(symbol)
        if not st or not st.get("active", False):
            return False
        max_att = int(getattr(settings, "POST_SL_RECOVERY_MAX_ATTEMPTS", 2))
        if int(st.get("attempts", 0)) >= max_att:
            return False
        next_at = st.get("next_allowed_at")
        if next_at and datetime.now(timezone.utc) < next_at:
            return False
        return True

    def mark_pending_recovery_entry(self, symbol: str):
        if symbol in self.post_sl_recovery:
            self.post_sl_recovery[symbol]["pending_entry"] = True

    def consume_pending_recovery_entry(self, symbol: str) -> tuple[bool, float]:
        """Consume pending recovery flag on BUY execution; returns (is_recovery, reference_high)."""
        st = self.post_sl_recovery.get(symbol)
        if st and st.get("pending_entry", False):
            st["pending_entry"] = False
            st["attempts"] = int(st.get("attempts", 0)) + 1
            cooldown_min = int(getattr(settings, "POST_SL_RECOVERY_COOLDOWN_MINUTES", 15))
            st["next_allowed_at"] = datetime.now(timezone.utc) + timedelta(minutes=cooldown_min)
            return True, float(st.get("reference_high", 0.0))
        return False, 0.0

    def clear_post_sl_recovery(self, symbol: str):
        """Reset Post-SL Recovery state after a profitable exit or trend restoration."""
        if symbol in self.post_sl_recovery:
            self.post_sl_recovery.pop(symbol, None)
            logger.info(f"RISK | ✅ POST-SL RECOVERY cleared for {symbol}.")

    async def check_early_breakeven(self, symbol: str, current_price: float) -> bool:
        """
        Progressive Auto Break-Even & High-Watermark Fee-Free Shield:
        1) For Post-SL Recovery trades: at +0.25% gross, immediately move SL to exact entry price (only fees at risk).
        2) For ALL trades: once price gains +0.55% gross OR reaches/exceeds the recorded period high (reference_high)
           above BE+Fees, immediately lock SL at Entry + Round-Trip Commissions (zero loss!).
        """
        if not getattr(settings, "ENABLE_EARLY_AUTO_BE", True):
            return False

        entry_price = self.entry_prices.get(symbol)
        pos_meta = self.position_data.get(symbol)
        if not entry_price or not pos_meta or entry_price <= 0 or current_price <= 0:
            return False

        if pos_meta.get("early_be_locked", False):
            return False

        gross_pnl_pct = ((current_price - entry_price) / entry_price) * 100.0
        current_sl = float(pos_meta.get("sl_price", 0.0))
        buffer_pct = float(getattr(settings, "EARLY_BE_BUFFER_PCT", 0.05))
        be_factor = settings.ROUND_TRIP_FEE_FACTOR * (1.0 + (buffer_pct / 100.0))
        be_price = entry_price * be_factor

        # Stage 1 (Post-SL Recovery): at +0.25%, move SL to exact entry price so worst case is commission only
        if pos_meta.get("is_recovery", False) and not pos_meta.get("entry_be_locked", False):
            rec_be_pct = float(getattr(settings, "POST_SL_RECOVERY_ENTRY_BE_PCT", 0.25))
            if gross_pnl_pct >= rec_be_pct and entry_price > current_sl and current_price > entry_price:
                pos_meta["sl_price"] = entry_price
                pos_meta["entry_be_locked"] = True
                await persistence.set_state(f"{symbol.lower()}_pos_meta", pos_meta)
                logger.info(
                    f"RISK | 🛡️ RECOVERY ENTRY-BE LOCKED for {symbol}: price {current_price:.4f} (+{gross_pnl_pct:.2f}%). "
                    f"SL raised {current_sl:.4f} -> {entry_price:.4f} (Entry price locked; max risk = fees only)"
                )
                current_sl = entry_price

        # Stage 2 (All trades): Lock Entry + Round-Trip Fees on +0.55% gain OR reaching recorded high-watermark
        activation_pct = float(getattr(settings, "EARLY_BE_ACTIVATION_PCT", 0.55))
        ref_high = float(pos_meta.get("reference_high", 0.0) or 0.0)
        hit_recorded_high = ref_high > 0 and current_price >= ref_high and current_price > be_price

        if gross_pnl_pct < activation_pct and not hit_recorded_high:
            return False

        if be_price > current_sl and current_price > be_price:
            pos_meta["sl_price"] = be_price
            pos_meta["early_be_locked"] = True
            await persistence.set_state(f"{symbol.lower()}_pos_meta", pos_meta)
            trigger_reason = (
                f"reached recorded high {ref_high:.4f}"
                if hit_recorded_high and gross_pnl_pct < activation_pct
                else f"+{gross_pnl_pct:.2f}% >= +{activation_pct:.2f}%"
            )
            logger.info(
                f"RISK | 🔒 EARLY AUTO-BE LOCKED for {symbol} ({trigger_reason}): price {current_price:.4f}. "
                f"SL raised {current_sl:.4f} -> {be_price:.4f} (Entry + Fees locked — Risk-Free Trade!)"
            )
            return True
        return False

    async def check_macro_sl_tightening(self, symbol: str, current_price: float) -> bool:
        """
        Macro Breakdown Tightening:
        If a position is currently in floating loss (not yet at Break-Even) AND BTC closes
        at least MACRO_BREAKDOWN_PCT (0.35%) below its EMA200 for 2 consecutive candles,
        tighten Stop Loss from -1.5% to MACRO_TIGHTENED_SL_PCT (-0.90%) to cut crash damage in half.
        Never touches winning or Break-Even-locked trades.
        """
        if not getattr(settings, "ENABLE_MACRO_SL_TIGHTENING", True):
            return False

        entry_price = self.entry_prices.get(symbol)
        pos_meta = self.position_data.get(symbol)
        if not entry_price or not pos_meta or entry_price <= 0 or current_price <= 0:
            return False

        # Never interfere with winning trades or already-protected Break-Even positions
        if current_price >= entry_price or pos_meta.get("early_be_locked", False) or pos_meta.get("macro_sl_tightened", False):
            return False

        from app.services.indicators import get_symbol_data
        quote = "USDC" if "USDC" in symbol else "USDT"
        benchmark = f"BTC{quote}"
        btc_data = get_symbol_data(benchmark)
        if not btc_data or len(btc_data.closes) < 2:
            return False

        btc_ema = btc_data.get_ema(settings.BTC_DIRECTION_EMA)
        if btc_ema is None or btc_ema <= 0:
            return False

        breakdown_pct = float(getattr(settings, "MACRO_BREAKDOWN_PCT", 0.35))
        threshold = btc_ema * (1.0 - (breakdown_pct / 100.0))
        if btc_data.closes[-1] < threshold and btc_data.closes[-2] < threshold:
            tight_sl_pct = float(getattr(settings, "MACRO_TIGHTENED_SL_PCT", 0.90))
            tight_sl = entry_price * (1.0 - (tight_sl_pct / 100.0))
            current_sl = float(pos_meta.get("sl_price", 0.0))

            if tight_sl > current_sl:
                pos_meta["sl_price"] = tight_sl
                pos_meta["macro_sl_tightened"] = True
                await persistence.set_state(f"{symbol.lower()}_pos_meta", pos_meta)
                logger.warning(
                    f"RISK | 🛡️ MACRO BREAKDOWN SL TIGHTENED for {symbol}: {benchmark} below EMA{settings.BTC_DIRECTION_EMA} "
                    f"by >{breakdown_pct:.2f}% for 2 candles ({btc_data.closes[-1]:.2f} < {threshold:.2f}). "
                    f"SL raised {current_sl:.4f} -> {tight_sl:.4f} (-{tight_sl_pct:.2f}%)"
                )
                return True
        return False

    def has_unprotected_losing_position(self, exclude_symbol: Optional[str] = None) -> Optional[str]:
        """Return symbol name if another open position is currently in floating loss without BE lock."""
        for sym, pos_meta in self.position_data.items():
            if exclude_symbol and sym == exclude_symbol:
                continue
            entry_p = self.entry_prices.get(sym, 0.0)
            curr_q = float(pos_meta.get("current_qty", 0.0))
            if entry_p <= 0 or curr_q <= 0:
                continue
            if pos_meta.get("early_be_locked", False):
                continue
            cur_p = float(pos_meta.get("current_price", entry_p) or entry_p)
            if cur_p < entry_p:
                return sym
        return None

    def _get_fee_protected_floor(self, entry_price: float, buffer_pct: float = 0.15) -> float:
        """Minimum exit price that covers round-trip Binance fees plus a small net profit buffer."""
        fee_rate = settings.EFFECTIVE_FEE_PCT / 100.0
        be_factor = (1.0 + fee_rate) / max(1e-9, (1.0 - fee_rate))
        return entry_price * be_factor * (1.0 + (buffer_pct / 100.0))

    def activate_trailing_tp(self, symbol: str, current_price: float, atr: Optional[float] = None):
        """Activate trailing TP when net profit threshold is reached, floored above Break-Even + Fees."""
        if not settings.ENABLE_TRAILING_TP:
            return

        entry_price = self.entry_prices.get(symbol)
        if not entry_price:
            return

        gross_pnl_pct = ((current_price - entry_price) / entry_price) * 100.0
        fee_rate = settings.EFFECTIVE_FEE_PCT / 100.0
        cost = entry_price * (1.0 + fee_rate)
        revenue = current_price * (1.0 - fee_rate)
        net_pnl_pct = ((revenue - cost) / cost) * 100.0
        pnl_pct = net_pnl_pct if settings.ACCOUNT_FOR_FEES_IN_TP else gross_pnl_pct

        if pnl_pct >= settings.TRAILING_TP_ACTIVATION_PCT:
            # Enforce minimum 0.45% trailing distance so 1m micro-ATR noise doesn't cut rallies prematurely
            atr_distance = max((atr or (current_price * 0.006)) * settings.TRAILING_TP_ATR_MULTIPLIER, current_price * 0.0045)
            be_floor = self._get_fee_protected_floor(entry_price)
            trailing_level = max(current_price - atr_distance, be_floor)

            self.trailing_tp_state[symbol] = {
                "highest_price": current_price,
                "trailing_level": trailing_level,
                "is_active": True,
                "activation_price": current_price
            }
            logger.info(
                f"RISK | Trailing TP activated for {symbol} at {current_price:.4f} "
                f"(net_pnl: {net_pnl_pct:.2f}%, trailing_level: {trailing_level:.4f}, be_floor: {be_floor:.4f})"
            )

    def engage_profit_runner(
        self,
        symbol: str,
        current_price: float,
        surge_score: int,
        atr: Optional[float] = None,
    ) -> Optional[float]:
        """
        Upgrade a winning trade hitting a ceiling (TP / Strategy Sell / Divergence)
        into a floor-locked Profit Runner when Upside Surge Radar detects strong rally momentum.
        Locks a guaranteed net profit floor (-0.25% below ceiling, always > BE + fees + 0.15%).
        Returns the locked floor price if engaged, or None if trade is not yet in solid profit.
        """
        entry_price = self.entry_prices.get(symbol)
        if not entry_price or entry_price <= 0 or current_price <= 0:
            return None

        fee_rate = settings.EFFECTIVE_FEE_PCT / 100.0
        cost = entry_price * (1.0 + fee_rate)
        revenue = current_price * (1.0 - fee_rate)
        net_pnl_pct = ((revenue - cost) / cost) * 100.0

        # Require at least +0.35% net profit before overriding a ceiling exit
        if net_pnl_pct < 0.35:
            return None

        be_floor = self._get_fee_protected_floor(entry_price, buffer_pct=0.15)
        tight_dist = max((atr or (current_price * 0.0025)) * 1.0, current_price * 0.0025)
        # Cap trail distance at 0.45% so we protect almost the entire ceiling profit
        tight_dist = min(tight_dist, current_price * 0.0045)
        runner_floor = max(current_price - tight_dist, be_floor)

        prev_state = self.trailing_tp_state.get(symbol, {})
        existing_trail = float(prev_state.get("trailing_level", 0.0) or 0.0)
        final_floor = max(runner_floor, existing_trail)

        self.trailing_tp_state[symbol] = {
            "highest_price": max(current_price, float(prev_state.get("highest_price", 0.0) or 0.0)),
            "trailing_level": final_floor,
            "is_active": True,
            "is_profit_runner": True,
            "surge_score": int(surge_score),
            "activation_price": float(prev_state.get("activation_price") or current_price),
        }

        if symbol in self.position_data:
            cur_sl = float(self.position_data[symbol].get("sl_price", 0.0) or 0.0)
            self.position_data[symbol]["sl_price"] = max(cur_sl, final_floor)
            self.position_data[symbol]["early_be_locked"] = True

        return final_floor

    def update_trailing_tp(self, symbol: str, current_price: float, atr: Optional[float] = None):
        """Update trailing TP level monotonically when price makes new high (never below BE+Fees)."""
        if symbol not in self.trailing_tp_state:
            return

        state = self.trailing_tp_state[symbol]
        if not state.get("is_active"):
            return

        if current_price > state["highest_price"]:
            entry_price = self.entry_prices.get(symbol, 0.0)
            if state.get("is_profit_runner"):
                # Tight rally trail (0.28% - 0.45%) to ride explosive upswings without giving back gains
                atr_distance = max((atr or (current_price * 0.0028)) * 1.0, current_price * 0.0028)
                atr_distance = min(atr_distance, current_price * 0.0045)
            else:
                atr_distance = max((atr or (current_price * 0.006)) * settings.TRAILING_TP_ATR_MULTIPLIER, current_price * 0.0045)
            be_floor = self._get_fee_protected_floor(entry_price) if entry_price > 0 else 0.0
            # Progressive MFE Profit Ratchet: as a rally expands (+1.5% / +2.5%+), lock 70%-78% of peak gain
            # so big upswings monetize near the top instead of retracing back to entry.
            ratchet_floor = 0.0
            if entry_price > 0:
                gross_mfe_pct = ((current_price - entry_price) / entry_price) * 100.0
                if gross_mfe_pct >= 2.50:
                    ratchet_floor = entry_price + 0.78 * (current_price - entry_price)
                elif gross_mfe_pct >= 1.50:
                    ratchet_floor = entry_price + 0.70 * (current_price - entry_price)
                elif gross_mfe_pct >= 1.15 and state.get("is_profit_runner"):
                    ratchet_floor = entry_price + 0.62 * (current_price - entry_price)

            new_trailing_level = max(state["trailing_level"], current_price - atr_distance, ratchet_floor, be_floor)

            self.trailing_tp_state[symbol]["highest_price"] = current_price
            self.trailing_tp_state[symbol]["trailing_level"] = new_trailing_level
            if state.get("is_profit_runner") and symbol in self.position_data:
                self.position_data[symbol]["sl_price"] = max(
                    float(self.position_data[symbol].get("sl_price", 0.0) or 0.0),
                    new_trailing_level,
                )
            logger.info(f"RISK | Trailing TP updated for {symbol}: new_high={current_price:.4f}, trailing_level={new_trailing_level:.4f}")

    def check_trailing_tp(self, symbol: str, current_price: float) -> Optional[Dict[str, Any]]:
        """Check if trailing TP is triggered (never exits at a net fee loss)."""
        if symbol not in self.trailing_tp_state:
            return None

        state = self.trailing_tp_state[symbol]
        if not state.get("is_active"):
            return None

        trailing_level = state.get("trailing_level", 0)

        if current_price <= trailing_level:
            entry_price = self.entry_prices.get(symbol, 0.0)
            pos_meta = self.position_data.get(symbol, {})
            qty = float(pos_meta.get("current_qty", 0.0))
            orig_qty = float(pos_meta.get("original_qty", qty) or qty)
            tp1_already_banked = int(pos_meta.get("partial_tp_index", 0) or 0) > 0
            gross_pnl, total_fees, net_pnl = self.calculate_net_trade_pnl(entry_price, current_price, qty)
            net_pnl_pct = (net_pnl / (entry_price * qty)) * 100.0 if (entry_price * qty) > 0 else 0.0
            base_min_profit = max(0.0, float(getattr(settings, "MIN_PROFIT_USD", 0.0)))
            # Once Partial TP1 has already banked real profit, monetize any net-positive runner (> $0.00)
            # instead of letting FEE GUARD hold a half-position all the way down to Break-Even.
            if tp1_already_banked:
                min_profit = 0.0
            else:
                qty_ratio = min(1.0, (qty / orig_qty)) if orig_qty > 0 else 1.0
                min_profit = base_min_profit * qty_ratio

            if settings.ACCOUNT_FOR_FEES_IN_TP and net_pnl <= min_profit:
                logger.info(
                    f"FEE GUARD | {symbol} TRAILING_TP skipped: Net PnL ${net_pnl:.4f} "
                    f"(Fees ${total_fees:.4f}) <= floor ${min_profit:.4f}"
                )
                return None

            logger.warning(
                f"RISK | TRAILING TP triggered for {symbol} at {current_price:.4f} "
                f"(level: {trailing_level:.4f}, net_pnl: +{net_pnl_pct:.2f}% / +${net_pnl:.4f})"
            )

            # Deactivate trailing TP after trigger
            self.trailing_tp_state[symbol]["is_active"] = False

            return {"signal": "TRAILING_TP", "pnl": net_pnl_pct, "quantity": qty, "is_final": True}

        return None

    def clear_trailing_tp(self, symbol: str):
        """Clear trailing TP state when position is closed."""
        if symbol in self.trailing_tp_state:
            self.trailing_tp_state.pop(symbol, None)

    # ==================== TIME-BASED EXIT ====================

    def should_check_time_exit(self, symbol: str) -> bool:
        """Check if time-based exit is enabled and position exists."""
        return settings.ENABLE_TIME_EXIT and symbol in self.position_data

    def check_time_exit(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Check if position has exceeded max hold time."""
        if not settings.ENABLE_TIME_EXIT:
            return None

        pos_data = self.position_data.get(symbol)
        if not pos_data:
            return None

        entry_time = pos_data.get("entry_time")
        if not entry_time:
            return None
        if isinstance(entry_time, str):
            try:
                entry_time = datetime.fromisoformat(entry_time)
            except Exception:
                return None

        # Check cooldown
        cooldown = self.time_exit_cooldowns.get(symbol)
        if cooldown and datetime.now(timezone.utc) < cooldown:
            return None

        now = datetime.now(timezone.utc)
        hours_held = (now - entry_time).total_seconds() / 3600

        if hours_held > settings.MAX_HOLD_HOURS:
            entry_price = self.entry_prices.get(symbol, 0)
            current_price = pos_data.get("current_price", entry_price)
            pnl_pct = ((current_price - entry_price) / entry_price) * 100 if entry_price > 0 else 0
            if pnl_pct < 0.25:
                # Do not force a losing time-based exit; let Hard Stop Loss or recovery handle it
                return None
            qty = pos_data.get("current_qty", 0)

            logger.warning(f"RISK | TIME EXIT triggered for {symbol} after {hours_held:.2f} hours at +{pnl_pct:.2f}% (max: {settings.MAX_HOLD_HOURS})")

            # Set cooldown
            self.time_exit_cooldowns[symbol] = datetime.now(timezone.utc) + timedelta(minutes=settings.TIME_EXIT_COOLDOWN_MINUTES)

            return {"signal": "TIME_EXIT", "pnl": pnl_pct, "quantity": qty, "is_final": True}

        return None

    def is_in_cooldown(self, symbol: str) -> bool:
        """Check if symbol is in time exit cooldown."""
        cooldown = self.time_exit_cooldowns.get(symbol)
        if cooldown and datetime.now(timezone.utc) < cooldown:
            return True
        return False

    # ==================== SIGNAL STRENGTH EXIT ====================

    def classify_signal_strength(self, indicator_value: float, threshold: float, direction: str = "buy") -> str:
        """
        Classify signal strength based on distance from threshold.
        direction: 'buy' (oversold threshold) or 'sell' (overbought threshold)
        """
        if direction == "buy":
            distance = threshold - indicator_value  # How far below oversold
            if distance >= 10:  # RSI <= oversold - 10
                return "STRONG"
            elif distance >= 5:  # RSI <= oversold - 5
                return "MODERATE"
            else:  # RSI <= oversold but close
                return "WEAK"
        else:  # sell - distance above overbought
            distance = indicator_value - threshold
            if distance >= 10:
                return "STRONG"
            elif distance >= 5:
                return "MODERATE"
            else:
                return "WEAK"

    def get_adjusted_exit_threshold(self, symbol: str, base_threshold: float, direction: str = "sell") -> float:
        """Get exit threshold adjusted by signal strength."""
        pos_data = self.position_data.get(symbol, {})
        signal_strength = pos_data.get("signal_strength", "MODERATE")

        if direction == "sell":
            if signal_strength == "STRONG":
                return base_threshold  # Let it ride
            elif signal_strength == "MODERATE":
                return base_threshold - 5  # Exit earlier
            else:  # WEAK
                return base_threshold - 10  # Exit much earlier

        return base_threshold

    async def update_signal_strength(self, symbol: str, indicator_value: float, threshold: float, direction: str = "buy"):
        """Update signal strength classification for a position."""
        strength = self.classify_signal_strength(indicator_value, threshold, direction)
        if symbol in self.position_data:
            self.position_data[symbol]["signal_strength"] = strength
            await persistence.set_state(f"{symbol.lower()}_pos_meta", self.position_data[symbol])
            logger.info(f"RISK | Signal strength for {symbol}: {strength} (value: {indicator_value:.2f}, threshold: {threshold})")

    # ==================== RSI DIVERGENCE EXIT ====================

    def check_divergence_exit(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Check if bearish divergence signals exit."""
        if not settings.ENABLE_SIGNAL_STRENGTH_EXIT:
            return None

        if symbol not in self.position_data or symbol not in self.entry_prices:
            return None

        from app.services.indicators import get_symbol_data
        symbol_data = get_symbol_data(symbol)

        divergence = symbol_data.get_divergence(pivot_length=5)
        if divergence != "bearish_divergence":
            return None

        entry_price = self.entry_prices.get(symbol, 0)
        current_price = symbol_data.closes[-1] if symbol_data.closes else 0
        pnl_pct = ((current_price - entry_price) / entry_price) * 100 if entry_price > 0 else 0
        if pnl_pct < 0.45:
            # Never exit on divergence at a loss or before clearing round-trip commissions + net profit floor
            return None

        cur_rsi = symbol_data.get_rsi() if hasattr(symbol_data, "get_rsi") else None
        if isinstance(cur_rsi, (int, float)) and cur_rsi < 55.0:
            # Bearish divergence exit is only valid in elevated RSI territory
            return None

        qty = self.position_data.get(symbol, {}).get("current_qty", 0)

        logger.warning(f"RISK | DIVERGENCE EXIT triggered for {symbol} at +{pnl_pct:.2f}% (bearish divergence detected)")

        return {"signal": "DIVERGENCE_EXIT", "pnl": pnl_pct, "quantity": qty, "is_final": True}

    # ==================== DYNAMIC PARTIAL TP ====================

    def get_dynamic_tp_levels(self, symbol: str, entry_price: float, atr_pct: float) -> List[tuple[float, float]]:
        """Calculate dynamic TP levels based on volatility."""
        if not settings.ENABLE_DYNAMIC_PARTIAL_TP:
            return self._get_tp_targets()

        base_levels = self._get_tp_targets()
        if not base_levels:
            return []

        volatility_multiplier = 1.0

        if atr_pct > 2.0:
            volatility_multiplier = 1 + (atr_pct - 2) * 0.3
        elif atr_pct <= 1.0:
            volatility_multiplier = 0.8

        adjusted_levels = []
        for pnl_pct, sell_fraction in base_levels:
            adjusted_pnl = pnl_pct * volatility_multiplier
            adjusted_levels.append((adjusted_pnl, sell_fraction))

        logger.info(f"RISK | Dynamic TP Levels for {symbol}: Base {base_levels} -> Adjusted {adjusted_levels} (ATR%: {atr_pct:.2f}%)")

        return adjusted_levels

# Global instance
risk_manager = RiskManager()
