import logging
from typing import Dict, Any, Optional, List
from app.services.rsi_strategy import RSIStrategy
from app.services.divergence_strategy import RsiDivergenceStrategy
from app.services.bollinger_strategy import BollingerBandsStrategy
from app.services.macd_strategy import MacdMaCrossStrategy
from app.services.breakout_strategy import BreakoutStrategy
from app.services.regime_service import regime_service, MarketRegime
from app.services.indicators import get_symbol_data
from app.services.persistence import persistence
from app.core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

class StrategyManager:
    """Orchestrator to choose and switch strategies at runtime."""
    def __init__(self):
        self.strategy_type = settings.TRADING_STRATEGY
        self.rsi_only = RSIStrategy()
        self.rsi_divergence = RsiDivergenceStrategy()
        self.bollinger = BollingerBandsStrategy()
        self.macd_cross = MacdMaCrossStrategy()
        self.breakout = BreakoutStrategy()
        
        # Local cache for active strategies per symbol (for 'Auto' mode)
        self.symbol_strategies: Dict[str, Any] = {}
        # Strategy locks for when a position is open
        self.strategy_locks: Dict[str, bool] = {}

    def get_strategy(self, symbol: str) -> Any:
        """Returns the appropriate strategy instance for a given symbol."""
        if self.strategy_type != "Auto":
            if self.strategy_type == "RsiWithDivergence":
                return self.rsi_divergence
            if self.strategy_type == "BollingerBands":
                return self.bollinger
            if self.strategy_type == "MacdMaCross":
                return self.macd_cross
            if self.strategy_type == "Breakout":
                return self.breakout
            return self.rsi_only

        # Auto Mode Logic
        if symbol not in self.symbol_strategies:
            self.symbol_strategies[symbol] = self.rsi_only # Default starting point

        return self.symbol_strategies[symbol]

    def re_evaluate_regime(self, symbol: str):
        """Re-evaluate the market regime and update the active strategy for symbol."""
        # Always classify and record regime for accurate telemetry even on fixed strategies
        regime = regime_service.classify_regime(symbol)
        if self.strategy_type != "Auto":
            return

        # Check for Lock: Strategy MUST NOT switch while in position
        current_in_pos = self.get_strategy(symbol).positions.get(symbol, False)
        if current_in_pos:
            if not self.strategy_locks.get(symbol, False):
                logger.info(f"STRATEGY | Locking {symbol} strategy because POSITION IS OPEN.")
                self.strategy_locks[symbol] = True
            return

        # Unlock if no position is open
        if self.strategy_locks.get(symbol, False):
            logger.info(f"STRATEGY | Unlocking {symbol} strategy (position closed).")
            self.strategy_locks[symbol] = False
        
        new_strat = self.rsi_only # Default for ranging
        if regime == MarketRegime.TRENDING:
            # 10-day live audit (Dec 12-22): MacdMaCrossStrategy lost 1W/3L (-$0.54) on exhausted ADX>40 tops.
            # Use RsiDivergenceStrategy across all trending regimes so entries require pullback/divergence confirmation.
            new_strat = self.rsi_divergence
        elif regime == MarketRegime.RANGING:
            new_strat = self.bollinger
        elif regime == MarketRegime.HIGH_VOLATILITY:
            # Could add a 'Pause' strategy or just stay in safety
            new_strat = self.rsi_divergence # Trend confirmers are safer in high volatility

        old_strat = self.symbol_strategies.get(symbol)
        if new_strat != old_strat:
            logger.info(f"STRATEGY | Switching {symbol} to: {new_strat.__class__.__name__} based on regime {regime.value}")
            # Ensure position status is maintained between strategy swap
            new_strat.positions[symbol] = False # Known from unlock check above
            self.symbol_strategies[symbol] = new_strat
            
            # Send strategy switch alert only if explicitly enabled (avoids 1m regime noise)
            if settings.NOTIFY_STRATEGY_CHANGES:
                import asyncio
                from app.services.notifications import notification_service
                old_name = notification_service.escape_markdown(old_strat.__class__.__name__ if old_strat else "Ninguna")
                new_name = notification_service.escape_markdown(new_strat.__class__.__name__)
                sym_esc = notification_service.escape_markdown(symbol)
                reg_esc = notification_service.escape_markdown(regime.value)
                msg = f"🔄 *VinBot Cambio de Estrategia \\({sym_esc}\\)*\nRegimen: `{reg_esc}`\nAnterior: `{old_name}`\nNueva: `{new_name}`"
                asyncio.create_task(notification_service.send_message(msg))

    async def load_initial_states(self, symbols: List[str]):
        """Load states for both strategies."""
        await self.rsi_only.load_initial_state(symbols)
        await self.rsi_divergence.load_initial_state(symbols)
        await self.bollinger.load_initial_state(symbols)
        await self.macd_cross.load_initial_state(symbols)
        await self.breakout.load_initial_state(symbols)

strategy_manager = StrategyManager()
# To maintain backward compatibility with main.py which expected 'current_strategy' as singleton:
# We now provide an instance that redirects 'analyze' and 'update_position' per symbol.
class DynamicStrategyProxy:
    def __init__(self):
        self.highest_prices: Dict[str, float] = {}
        self.position_multipliers: Dict[str, float] = {}

    def get_position_multiplier(self, symbol: str) -> float:
        """Return the latest conviction multiplier (ML Ensemble + Multi-TF Confluence) for symbol."""
        return self.position_multipliers.get(symbol, 1.0)

    def analyze(self, symbol: str) -> Optional[str]:
        self.position_multipliers[symbol] = 1.0
        confluence_mult = 1.0
        ensemble_mult = 1.0

        from app.services.risk_manager import risk_manager

        # 1. Trailing Stop Evaluation (Profit-Activated & Fee-Protected)
        if settings.ENABLE_TRAILING_STOP:
            strategy = strategy_manager.get_strategy(symbol)
            in_position = strategy.positions.get(symbol, False)
            
            if in_position:
                symbol_data = get_symbol_data(symbol)
                if not symbol_data.closes:
                    return None
                    
                current_price = symbol_data.closes[-1]
                atr = symbol_data.get_atr()
                entry_p = float(risk_manager.entry_prices.get(symbol, 0.0))
                
                # Retrieve or initialize high watermark
                highest = self.highest_prices.get(symbol, current_price)
                if current_price > highest:
                    highest = current_price
                    self.highest_prices[symbol] = highest
                
                if atr is not None:
                    # Only activate trailing stop after reaching TRAILING_TP_ACTIVATION_PCT profit
                    # (prevents 1m ATR noise from choking trades in loss right after entry)
                    activation_pct = float(getattr(settings, "TRAILING_TP_ACTIVATION_PCT", 0.85))
                    be_factor = float(getattr(settings, "ROUND_TRIP_FEE_FACTOR", 1.0015))
                    is_activated = True
                    if entry_p > 0:
                        peak_pnl_pct = ((highest - entry_p) / entry_p) * 100.0
                        is_activated = peak_pnl_pct >= activation_pct

                    if is_activated:
                        atr_dist = max(atr * settings.ATR_TRAILING_MULTIPLIER, highest * 0.0035)
                        stop_level = highest - atr_dist
                        if entry_p > 0:
                            # Never trail below Break-Even + Round-Trip Fees + 0.25% net profit floor
                            min_profit_floor = entry_p * be_factor * 1.0025
                            stop_level = max(stop_level, min_profit_floor)
                        if current_price < stop_level and (entry_p <= 0 or current_price >= entry_p * be_factor * 1.0015):
                            logger.info(
                                f"RISK | TRAILING STOP TRIGGERED for {symbol} at {current_price:.2f} "
                                f"(Stop: {stop_level:.2f}, Peak: {highest:.2f}, ATR: {atr:.2f})"
                            )
                            return "SELL"

        # 2. Normal Strategy Analysis
        signal = strategy_manager.get_strategy(symbol).analyze(symbol)
        ai_triggered = False

        # 2.0 Pending Bounce Memory (3-candle turn confirmation):
        # If Bounce Confirmation deferred an oversold BUY on a falling red candle,
        # restore the BUY signal on the first green turn candle within the next 3 bars.
        if not hasattr(self, "pending_bounce_setups"):
            self.pending_bounce_setups = {}
        if signal is None and symbol in self.pending_bounce_setups:
            pb = self.pending_bounce_setups[symbol]
            pb["bars_left"] = int(pb.get("bars_left", 0)) - 1
            s_data_pb = get_symbol_data(symbol)
            if s_data_pb and len(s_data_pb.closes) >= 2:
                c_now_pb = float(s_data_pb.closes[-1])
                c_prev_pb = float(s_data_pb.closes[-2])
                rsi_pb = s_data_pb.get_rsi()
                max_rsi_pb = float(getattr(settings, "MAX_ENTRY_RSI", 40.0))
                if c_now_pb > c_prev_pb and (rsi_pb is None or rsi_pb <= max_rsi_pb):
                    self.pending_bounce_setups.pop(symbol, None)
                    signal = "BUY"
                    logger.info(
                        f"BOUNCE MEMORY | {symbol} green turn confirmed ({c_prev_pb:.4f} -> {c_now_pb:.4f}, "
                        f"RSI {rsi_pb:.2f}) after oversold dip! Restoring BUY signal."
                    )
                elif pb["bars_left"] <= 0:
                    self.pending_bounce_setups.pop(symbol, None)
            elif pb["bars_left"] <= 0:
                self.pending_bounce_setups.pop(symbol, None)

        # 2.1 Let Winners Run & Fee Floor Guard for Technical Strategy SELL Signals
        if signal == "SELL":
            symbol_data = get_symbol_data(symbol)
            cur_price = symbol_data.closes[-1] if (symbol_data and symbol_data.closes) else 0.0
            entry_p = float(risk_manager.entry_prices.get(symbol, 0.0))
            be_factor = float(getattr(settings, "ROUND_TRIP_FEE_FACTOR", 1.0015))
            min_net_pct = float(getattr(settings, "STRATEGY_SELL_MIN_NET_PCT", 1.10))
            if entry_p > 0 and cur_price > 0:
                min_net_exit = entry_p * be_factor * (1.0 + (min_net_pct / 100.0))
                if cur_price < min_net_exit:
                    logger.info(
                        f"LET WINNERS RUN | {symbol} 1m Strategy SELL suppressed at {cur_price:.4f} "
                        f"(Entry: {entry_p:.4f}, Min Net Target +{min_net_pct:.2f}%: {min_net_exit:.4f}). "
                        f"Auto-BE & Trailing TP managing exit."
                    )
                    signal = None
                elif len(symbol_data.closes) >= 2 and cur_price > float(symbol_data.closes[-2]):
                    # Price is still making higher closes on a green breakout candle — let Trailing TP ride the peak
                    logger.info(
                        f"LET WINNERS RUN | {symbol} Strategy SELL deferred at {cur_price:.4f}: "
                        f"active bullish momentum (close > prev_close). Letting Trailing TP ride the rally."
                    )
                    signal = None

        # 2.5 Proactive Local AI Trigger (High-Conviction Autonomous BUY / Profit-Protection SELL)
        if signal is None and getattr(settings, "ML_ENABLED", False):
            try:
                from app.services.ml.predictor import ml_predictor, get_prediction_with_confidence
                from app.services.ml.feature_engineering import extract_features
                from app.services.multi_timeframe import multi_tf_manager

                symbol_data = get_symbol_data(symbol)
                ml_data = multi_tf_manager.get_ml_symbol_data(symbol)
                if symbol_data and symbol_data.closes and ml_data and ml_data.closes and len(ml_data.closes) >= 50:
                    features = extract_features(ml_data)
                    if features:
                        ml_res = get_prediction_with_confidence(symbol, features)
                        if ml_res and isinstance(features, dict) and "_ml_buy_prob" in features:
                            ml_sig, ml_conf = ml_res
                            buy_prob = float(features.get("_ml_buy_prob", 0.0))
                            sell_prob = float(features.get("_ml_sell_prob", 0.0))
                            snap = ml_predictor.live_stats.get(symbol, {}).get("snapshot") or {}
                            obi = float(snap.get("obi", 0.0))
                            live_eval = int(snap.get("live_evaluated", 0))
                            live_acc = float(snap.get("live_accuracy", 0.0))
                            cur_rsi = symbol_data.get_rsi() or 50.0
                            cur_price = symbol_data.closes[-1]
                            in_pos = (
                                strategy_manager.get_strategy(symbol).positions.get(symbol, False)
                                or risk_manager.is_position_open(symbol)
                            )

                            if not in_pos:
                                # Autonomous AI BUY: must respect RiskManager circuit breaker and tighter RSI/OBI filters
                                accuracy_ok = (live_eval < 5) or (live_acc >= 55.0)
                                if (
                                    risk_manager.is_trading_allowed()
                                    and ml_sig == "BUY"
                                    and buy_prob >= 0.53
                                    and buy_prob >= sell_prob * 1.9
                                    and accuracy_ok
                                    and obi >= -0.08
                                    and cur_rsi <= 48.0
                                ):
                                    logger.info(
                                        f"AI TRIGGER | {symbol} Autonomous AI BUY initiated "
                                        f"(P(TP)={buy_prob*100:.1f}%, P(SL)={sell_prob*100:.1f}%, OBI={obi:+.2f}, RSI={cur_rsi:.1f}, LiveAcc={live_acc:.1f}%)"
                                    )
                                    signal = "BUY"
                                    ai_triggered = True
                            else:
                                # Autonomous AI Profit-Protection SELL when position has meaningful net profit (+0.55% net) and AI detects reversal
                                entry_p = risk_manager.entry_prices.get(symbol, 0.0)
                                be_factor = float(getattr(settings, "ROUND_TRIP_FEE_FACTOR", 1.0015))
                                if (
                                    ml_sig == "SELL"
                                    and sell_prob >= 0.52
                                    and sell_prob >= buy_prob * 1.7
                                    and entry_p > 0
                                    and cur_price >= entry_p * be_factor * 1.0055
                                    and cur_rsi >= 58.0
                                ):
                                    logger.info(
                                        f"AI TRIGGER | {symbol} Autonomous AI Profit-Lock SELL initiated at {cur_price:.4f} "
                                        f"(Entry={entry_p:.4f}, P(SL)={sell_prob*100:.1f}%, RSI={cur_rsi:.1f})"
                                    )
                                    signal = "SELL"
                                    ai_triggered = True
            except Exception as e:
                logger.warning(f"AI TRIGGER | Error evaluating proactive AI signal for {symbol}: {e}")

        # 2.55 Radar v2 Microstructure Context: Active Extreme Shield, Taker Flow Filter,
        # Short-Squeeze/Absorption, Bull-Flag Impulse Entry & Whale-Exhaustion Peak Monetizer
        radar_ctx = {
            "fresh": False,
            "extreme_crash_veto": False,
            "is_short_squeeze": False,
            "is_liquidation_absorption": False,
            "is_bull_flag_impulse": False,
            "is_whale_exhaustion": False,
            "seller_dump_veto": False,
            "caution_sellers": False,
            "taker": 1.0,
            "obi": 0.0,
            "crash_risk_score": 0,
            "setup_label": "",
            "exhaustion_label": "",
        }
        radar_reversal_active = False
        bull_flag_impulse_active = False
        try:
            from app.services.ml.feature_engineering import get_live_radar_snapshot, evaluate_radar_micro_context
            radar_ctx = evaluate_radar_micro_context(get_live_radar_snapshot())
            radar_reversal_active = bool(
                radar_ctx.get("is_short_squeeze") or radar_ctx.get("is_liquidation_absorption")
            )
            bull_flag_impulse_active = bool(radar_ctx.get("is_bull_flag_impulse"))

            sym_d_r = get_symbol_data(symbol)
            in_pos_r = (
                strategy_manager.get_strategy(symbol).positions.get(symbol, False)
                or risk_manager.is_position_open(symbol)
            )

            # A) Whale-Exhaustion Peak Monetizer: when holding a profitable position during a surge
            # and Radar detects heavy Spot ask wall + OI long unwind / danger, cash out to USDC near the peak!
            if (
                in_pos_r
                and signal != "SELL"
                and radar_ctx.get("is_whale_exhaustion")
                and sym_d_r
                and len(sym_d_r.closes) >= 2
            ):
                entry_p_ex = float(risk_manager.entry_prices.get(symbol, 0.0) or 0.0)
                c_now_ex = float(sym_d_r.closes[-1])
                c_prev_ex = float(sym_d_r.closes[-2])
                rsi_ex = sym_d_r.get_rsi() or 50.0
                be_fac_ex = float(getattr(settings, "ROUND_TRIP_FEE_FACTOR", 1.0015))
                pos_meta_ex = risk_manager.position_data.get(symbol, {})
                tp1_done_ex = int(pos_meta_ex.get("partial_tp_index", 0) or 0) > 0
                min_net_ex = 0.0050 if tp1_done_ex else 0.0085  # +0.50% net after TP1, or +0.85% net full position
                if (
                    entry_p_ex > 0
                    and c_now_ex >= entry_p_ex * be_fac_ex * (1.0 + min_net_ex)
                    and (c_now_ex <= c_prev_ex or rsi_ex >= 68.0)
                ):
                    net_pct_ex = ((c_now_ex / (entry_p_ex * be_fac_ex)) - 1.0) * 100.0
                    logger.info(
                        f"IMPULSE MONETIZER | 💰 {symbol} SELL triggered at peak exhaustion "
                        f"({radar_ctx.get('exhaustion_label')}, Net=+{net_pct_ex:.2f}%, RSI={rsi_ex:.1f})"
                    )
                    signal = "SELL"
                    ai_triggered = True

            # B) Autonomous Bull-Flag Impulse BUY Trigger in Auto mode (PF 3.55 backtested: 1h UP + 15m flag dip + Taker buyers)
            if (
                signal is None
                and not in_pos_r
                and bull_flag_impulse_active
                and settings.TRADING_STRATEGY == "Auto"
                and risk_manager.is_trading_allowed()
                and sym_d_r
                and len(sym_d_r.closes) >= 2
                and len(sym_d_r.highs) >= 1
                and len(sym_d_r.lows) >= 1
            ):
                import time as _time
                if not hasattr(self, "last_bull_flag_ts"):
                    self.last_bull_flag_ts = {}
                now_bf = _time.time()
                if (now_bf - float(self.last_bull_flag_ts.get(symbol, 0.0))) >= 900.0:  # 15m cooldown allows multi-leg rallies
                    bf_rsi = sym_d_r.get_rsi()
                    c_now_bf = float(sym_d_r.closes[-1])
                    c_prev_bf = float(sym_d_r.closes[-2])
                    h_now_bf = float(sym_d_r.highs[-1])
                    l_now_bf = float(sym_d_r.lows[-1])
                    rng_bf = h_now_bf - l_now_bf
                    strong_close_bf = (rng_bf <= 0) or (((c_now_bf - l_now_bf) / rng_bf) >= 0.50)
                    if bf_rsi is not None and 36.0 <= bf_rsi <= 56.0 and c_now_bf > c_prev_bf and strong_close_bf:
                        self.last_bull_flag_ts[symbol] = now_bf
                        signal = "BUY"
                        logger.info(
                            f"IMPULSE HARVESTER | 🚀 {symbol} BUY initiated on {radar_ctx['setup_label']} "
                            f"(RSI={bf_rsi:.1f}, green turn {c_prev_bf:.4f} -> {c_now_bf:.4f})"
                        )

            # C) Autonomous Short-Squeeze / Liquidation-Absorption BUY trigger in Auto mode (90m per-symbol cooldown)
            if (
                signal is None
                and not in_pos_r
                and radar_reversal_active
                and settings.TRADING_STRATEGY == "Auto"
                and risk_manager.is_trading_allowed()
                and sym_d_r
                and len(sym_d_r.closes) >= 2
                and len(sym_d_r.highs) >= 1
                and len(sym_d_r.lows) >= 1
            ):
                import time as _time
                if not hasattr(self, "last_radar_squeeze_ts"):
                    self.last_radar_squeeze_ts = {}
                now_epoch = _time.time()
                if (now_epoch - float(self.last_radar_squeeze_ts.get(symbol, 0.0))) >= 5400.0:
                    r_rsi = sym_d_r.get_rsi()
                    c_now_r = float(sym_d_r.closes[-1])
                    c_prev_r = float(sym_d_r.closes[-2])
                    h_now_r = float(sym_d_r.highs[-1])
                    l_now_r = float(sym_d_r.lows[-1])
                    rng_r = h_now_r - l_now_r
                    wick_ok = (rng_r <= 0) or (((c_now_r - l_now_r) / rng_r) >= 0.45)
                    if r_rsi is not None and r_rsi <= 38.0 and c_now_r > c_prev_r and wick_ok:
                        self.last_radar_squeeze_ts[symbol] = now_epoch
                        signal = "BUY"
                        logger.info(
                            f"RADAR STRATEGY | {symbol} BUY initiated on {radar_ctx['setup_label']} "
                            f"(RSI={r_rsi:.1f}, close={c_now_r:.4f} > {c_prev_r:.4f})"
                        )
        except Exception as e:
            logger.debug(f"RADAR CONTEXT | Could not evaluate radar microstructure for {symbol}: {e}")

        # 2.58 Active Radar Protections for BUY Signals (Extreme Crash Shield >=60 & Futures Seller Flow Guard)
        if signal == "BUY" and radar_ctx.get("fresh"):
            sym_d_rv = get_symbol_data(symbol)
            px_rv = float(sym_d_rv.closes[-1]) if (sym_d_rv and sym_d_rv.closes) else 0.0
            rsi_rv = sym_d_rv.get_rsi() if sym_d_rv else None
            strat_rv = strategy_manager.get_strategy(symbol).__class__.__name__

            if radar_ctx.get("extreme_crash_veto"):
                score_rv = radar_ctx.get("crash_risk_score", 0)
                macro_rv = radar_ctx.get("macro_danger", False)
                detail_rv = f"score={score_rv}/100 macro={macro_rv}"
                logger.info(f"VETO | {symbol} BUY vetoed by Active Radar Shield ({detail_rv})")
                self._emit_veto_event(symbol, "RADAR_EXTREME_RISK", px_rv, rsi_rv, strat_rv, detail_rv)
                return None

            if radar_ctx.get("seller_dump_veto"):
                tk_rv = float(radar_ctx.get("taker", 1.0))
                b15_rv = float(radar_ctx.get("btc_15m", 0.0))
                obi_rv = float(radar_ctx.get("obi", 0.0))
                detail_tk = f"Taker={tk_rv:.2f} BTC15m={b15_rv:+.2f}% OBI={obi_rv:+.2f}"
                logger.info(f"VETO | {symbol} BUY vetoed by Futures Seller Dump ({detail_tk})")
                self._emit_veto_event(symbol, "FUTURES_SELLER_FLOW", px_rv, rsi_rv, strat_rv, detail_tk)
                return None

            if radar_ctx.get("caution_sellers"):
                ensemble_mult *= 0.75
                logger.info(
                    f"RADAR FLOW | {symbol} BUY caution sizing 0.75x (Futures sellers active: Taker={radar_ctx.get('taker', 1.0):.2f} < 0.80)"
                )
            elif float(radar_ctx.get("taker", 1.0)) >= 1.12 and float(radar_ctx.get("obi", 0.0)) >= 0.0:
                ensemble_mult = min(1.25, ensemble_mult * 1.08)
                logger.info(
                    f"RADAR FLOW | {symbol} BUY confirmed by Futures+Spot demand (Taker={radar_ctx.get('taker', 1.0):.2f}, OBI={radar_ctx.get('obi', 0.0):+.2f}, mult={ensemble_mult:.2f}x)"
                )

        # 2.6 Entry Quality Filters: Max Entry RSI Ceiling & Oversold Bounce Confirmation
        if signal == "BUY":
            symbol_data = get_symbol_data(symbol)
            cur_rsi = symbol_data.get_rsi()
            cur_price_v = float(symbol_data.closes[-1]) if symbol_data.closes else 0.0
            active_strat_name_entry = strategy_manager.get_strategy(symbol).__class__.__name__
            base_max_rsi = float(getattr(settings, "MAX_ENTRY_RSI", 40.0))
            # Allow RSI up to 56.0 during confirmed Bull-Flag Impulse or aligned 15m+1h UP trend with strong Radar demand
            uptrend_impulse_ok = bull_flag_impulse_active
            if not uptrend_impulse_ok and radar_ctx.get("fresh") and float(radar_ctx.get("taker", 1.0)) >= 1.12 and int(radar_ctx.get("crash_risk_score", 0)) < 40:
                try:
                    from app.services.multi_timeframe import multi_tf_manager, TrendDirection
                    if (
                        multi_tf_manager.get_trend_direction(symbol, "15m") == TrendDirection.UP
                        and multi_tf_manager.get_trend_direction(symbol, "1h") == TrendDirection.UP
                    ):
                        uptrend_impulse_ok = True
                except Exception:
                    pass
            if uptrend_impulse_ok:
                max_entry_rsi = max(base_max_rsi, 56.0)
            elif active_strat_name_entry == "MacdMaCrossStrategy":
                max_entry_rsi = max(base_max_rsi, 54.0)
            else:
                max_entry_rsi = base_max_rsi
            if cur_rsi is not None and max_entry_rsi > 0 and cur_rsi > max_entry_rsi:
                logger.info(
                    f"VETO | {symbol} BUY vetoed: Entry RSI {cur_rsi:.2f} > MAX_ENTRY_RSI ({max_entry_rsi:.1f}) "
                    f"(avoiding overextended mid-range entry)"
                )
                self._emit_veto_event(symbol, "MAX_ENTRY_RSI", cur_price_v, cur_rsi, active_strat_name_entry, f"RSI {cur_rsi:.2f} > {max_entry_rsi:.1f}")
                return None

            if (
                getattr(settings, "ENABLE_BOUNCE_CONFIRMATION", True)
                and cur_rsi is not None
                and cur_rsi < 35.0
                and len(symbol_data.closes) >= 2
                and len(symbol_data.highs) >= 1
                and len(symbol_data.lows) >= 1
            ):
                c_now = float(symbol_data.closes[-1])
                c_prev = float(symbol_data.closes[-2])
                h_now = float(symbol_data.highs[-1])
                l_now = float(symbol_data.lows[-1])
                c_range = h_now - l_now
                if c_now < c_prev and c_range > 0:
                    close_pos = (c_now - l_now) / c_range
                    if close_pos < 0.35:
                        if not hasattr(self, "pending_bounce_setups"):
                            self.pending_bounce_setups = {}
                        self.pending_bounce_setups[symbol] = {
                            "bars_left": 3,
                            "low_price": l_now,
                            "rsi": cur_rsi,
                        }
                        logger.info(
                            f"VETO | {symbol} BUY vetoed: Bounce Confirmation blocked free-falling candle "
                            f"(closed in bottom {close_pos * 100:.0f}% of range at RSI {cur_rsi:.2f}). "
                            f"Armed 3-bar Bounce Memory waiting for green turn."
                        )
                        self._emit_veto_event(symbol, "BOUNCE_CONFIRMATION", c_now, cur_rsi, active_strat_name_entry, f"bottom {close_pos*100:.0f}% range")
                        return None

        # 3. Volume Confirmation Veto (Only for BUY signals, strategy-aware)
        if signal == "BUY" and settings.ENABLE_VOLUME_CONFIRMATION:
            symbol_data = get_symbol_data(symbol)
            vwap = symbol_data.get_vwap(settings.VWAP_PERIOD)
            obv = symbol_data.get_obv()
            obv_sma = symbol_data.get_obv_sma(20)
            current_price = symbol_data.closes[-1] if symbol_data.closes else 0.0
            active_strat_name = strategy_manager.get_strategy(symbol).__class__.__name__

            if active_strat_name in ("MacdMaCrossStrategy", "BreakoutStrategy") and not ai_triggered:
                # Trend/Breakout strategies require price above VWAP or strong accumulation
                if vwap is not None and current_price < vwap * 0.999:
                    logger.info(f"VETO | {symbol} {active_strat_name} BUY vetoed: Price {current_price:.2f} below VWAP {vwap:.2f}")
                    return None
                if obv is not None and obv_sma is not None and obv < obv_sma:
                    logger.info(f"VETO | {symbol} {active_strat_name} BUY vetoed: OBV {obv:.2f} below average {obv_sma:.2f}")
                    return None
            else:
                # Mean-reversion strategies (BollingerBands, RSI, Divergence) buy BELOW VWAP by design.
                # Only veto if volume is completely dead (<25% of 20-bar avg) with no lower-wick rejection and weak RSI.
                vols = list(symbol_data.volumes)
                if len(vols) >= 20:
                    avg_vol = sum(vols[-20:]) / 20.0
                    cur_vol = vols[-1]
                    cur_rsi = symbol_data.get_rsi() or 50.0
                    if avg_vol > 0 and cur_vol < avg_vol * 0.25 and cur_rsi > 26.0 and (obv is not None and obv_sma is not None and obv < obv_sma):
                        logger.info(
                            f"VETO | {symbol} {active_strat_name} BUY vetoed: Dead volume ({cur_vol:.2f} < 25% of avg {avg_vol:.2f}) and weak OBV"
                        )
                        return None

        # 4. BTC Directional Filter Veto (Macro Regime) with Extreme Oversold Rebound Exception
        if signal == "BUY" and settings.ENABLE_BTC_DIRECTIONAL_FILTER:
            quote = "USDC" if "USDC" in symbol else "USDT"
            benchmark = f"BTC{quote}"
            btc_data = get_symbol_data(benchmark)
            btc_ema = btc_data.get_ema(settings.BTC_DIRECTION_EMA)
            current_btc_price = btc_data.closes[-1] if btc_data.closes else 0.0
            
            if btc_ema is not None and current_btc_price < btc_ema:
                rebound_allowed = False

                # 4.1 Post-SL Recovery Mode: after a Stop Loss, wait for 3 consecutive rising candles
                # (higher closes + higher lows) before entering with ultra-tight SL (-0.30% -> Entry BE -> BE+Fees)
                if getattr(settings, "ENABLE_POST_SL_RECOVERY", True) and risk_manager.can_attempt_post_sl_recovery(symbol):
                    sym_data = get_symbol_data(symbol)
                    if sym_data and len(sym_data.closes) >= 3 and len(sym_data.lows) >= 2:
                        c1, c2, c3 = float(sym_data.closes[-1]), float(sym_data.closes[-2]), float(sym_data.closes[-3])
                        l1, l2 = float(sym_data.lows[-1]), float(sym_data.lows[-2])
                        if c1 > c2 > c3 and l1 > l2:
                            rebound_allowed = True
                            risk_manager.mark_pending_recovery_entry(symbol)
                            logger.info(
                                f"POST-SL RECOVERY | {symbol} BUY allowed below {benchmark} EMA{settings.BTC_DIRECTION_EMA}: "
                                f"3 consecutive rising candles confirmed ({c3:.4f} -> {c2:.4f} -> {c1:.4f}, higher low {l2:.4f} -> {l1:.4f})"
                            )

                if not rebound_allowed and getattr(settings, "ENABLE_OVERSOLD_REBOUND_EXCEPTION", False):
                    sym_data = get_symbol_data(symbol)
                    sym_rsi = sym_data.get_rsi()
                    bb = sym_data.get_bollinger_bands()
                    btc_dist_pct = ((btc_ema - current_btc_price) / btc_ema) * 100.0
                    max_dist = float(getattr(settings, "OVERSOLD_REBOUND_MAX_EMA_DIST_PCT", 2.5))
                    max_rsi = float(getattr(settings, "OVERSOLD_REBOUND_RSI", 26.0))

                    if (
                        sym_rsi is not None
                        and sym_rsi <= max_rsi
                        and btc_dist_pct <= max_dist
                        and bb is not None
                        and len(sym_data.closes) >= 2
                        and len(sym_data.highs) >= 1
                        and len(sym_data.lows) >= 1
                    ):
                        c_now = float(sym_data.closes[-1])
                        c_prev = float(sym_data.closes[-2])
                        h_now = float(sym_data.highs[-1])
                        l_now = float(sym_data.lows[-1])
                        c_range = h_now - l_now
                        lower_bb = float(bb.get("lower", 0.0)) if isinstance(bb, dict) else float(bb[2])
                        near_lower_bb = lower_bb > 0 and c_now <= lower_bb * 1.0015
                        bounce_ok = (c_now >= c_prev) or (c_range > 0 and ((c_now - l_now) / c_range) >= 0.45)

                        if near_lower_bb and bounce_ok:
                            rebound_allowed = True
                            ensemble_mult *= 0.70
                            logger.info(
                                f"REBOUND EXCEPTION | {symbol} BUY allowed below {benchmark} EMA{settings.BTC_DIRECTION_EMA} "
                                f"(-{btc_dist_pct:.2f}%): Extreme oversold RSI {sym_rsi:.2f} <= {max_rsi:.1f} + lower BB + "
                                f"bounce confirmed (reduced sizing 0.70x)"
                            )

                # 4.3 Radar Short-Squeeze / Liquidation-Absorption Floor Unlock:
                # Allow discounted floor rebounds below BTC EMA200 ONLY when Radar confirms exhausted sellers & aggressive absorption
                if not rebound_allowed and radar_reversal_active:
                    sym_d_abs = get_symbol_data(symbol)
                    rsi_abs = sym_d_abs.get_rsi() if sym_d_abs else None
                    if (
                        sym_d_abs
                        and len(sym_d_abs.closes) >= 2
                        and rsi_abs is not None
                        and rsi_abs <= 38.5
                        and float(sym_d_abs.closes[-1]) >= float(sym_d_abs.closes[-2])
                    ):
                        rebound_allowed = True
                        ensemble_mult *= 0.85
                        logger.info(
                            f"RADAR ABSORPTION UNLOCK | {symbol} BUY allowed below {benchmark} EMA{settings.BTC_DIRECTION_EMA}: "
                            f"{radar_ctx.get('setup_label')} + RSI {rsi_abs:.1f} green turn (0.85x sizing)"
                        )

                if not rebound_allowed:
                    logger.info(f"VETO | {symbol} BUY vetoed: {benchmark} Macro Trend is Bearish (Price {current_btc_price:.2f} < EMA {btc_ema:.2f})")
                    sym_d_v = get_symbol_data(symbol)
                    sym_p_v = float(sym_d_v.closes[-1]) if (sym_d_v and sym_d_v.closes) else 0.0
                    sym_r_v = sym_d_v.get_rsi() if sym_d_v else None
                    strat_v = strategy_manager.get_strategy(symbol).__class__.__name__
                    self._emit_veto_event(symbol, "BTC_MACRO_BEARISH", sym_p_v, sym_r_v, strat_v, f"{benchmark} {current_btc_price:.2f} < EMA {btc_ema:.2f}")
                    return None

        # 5. Relative Strength Filter Veto (vs BTC)
        quote = "USDC" if "USDC" in symbol else "USDT"
        benchmark = f"BTC{quote}"
        if signal == "BUY" and symbol != benchmark and settings.ENABLE_RELATIVE_STRENGTH_FILTER:
            symbol_data = get_symbol_data(symbol)
            btc_data = get_symbol_data(benchmark)
            
            alt_roc = symbol_data.get_roc(settings.RS_LOOKBACK_PERIOD)
            btc_roc = btc_data.get_roc(settings.RS_LOOKBACK_PERIOD)
            
            if alt_roc is not None and btc_roc is not None:
                if alt_roc < btc_roc:
                    logger.info(f"VETO | {symbol} BUY vetoed: Relative Strength Underperformance (Alt ROC {alt_roc:.2f}% < {benchmark} ROC {btc_roc:.2f}%)")
                    sym_p_rs = float(symbol_data.closes[-1]) if symbol_data.closes else 0.0
                    self._emit_veto_event(symbol, "RELATIVE_STRENGTH", sym_p_rs, symbol_data.get_rsi(), strategy_manager.get_strategy(symbol).__class__.__name__, f"Alt ROC {alt_roc:.2f}% < BTC {btc_roc:.2f}%")
                    return None
            elif alt_roc is None or btc_roc is None:
                # If we don't have enough data history yet, veto for safety
                logger.warning(f"VETO | {symbol} BUY vetoed: Insufficient history for RS calculation (Benchmark: {benchmark})")
                return None

        # 6. Multi-Timeframe Confluence Filter
        if signal is not None and settings.MULTI_TF_ENABLED:
            try:
                from app.services.multi_timeframe import multi_tf_manager, ConfluenceLevel
                confirmation = multi_tf_manager.confirm_signal(symbol, signal)

                if not confirmation.confirmed:
                    sym_d_cf = get_symbol_data(symbol)
                    rsi_cf = sym_d_cf.get_rsi() if sym_d_cf else None
                    if signal == "BUY" and radar_reversal_active and (rsi_cf is None or rsi_cf <= 38.5):
                        confluence_mult = 0.80
                        logger.info(
                            f"CONFLOUENCE | {symbol} BUY unlocked in bearish TF by Radar {radar_ctx.get('setup_label')} "
                            f"(RSI={rsi_cf if rsi_cf is not None else 0.0:.1f}, mult=0.80x)"
                        )
                    else:
                        logger.info(f"CONFLOUENCE | {symbol} {signal} blocked: {confirmation.reason}")
                        return None
                elif confirmation.confluence_level == ConfluenceLevel.MEDIA:
                    confluence_mult = max(0.7, confirmation.position_multiplier)
                    logger.info(f"CONFLOUENCE | {symbol} {signal} confirmed with MEDIA ({confirmation.reason}, mult={confluence_mult:.2f}x)")
                elif confirmation.confluence_level == ConfluenceLevel.ALTA:
                    confluence_mult = 1.0
                    logger.info(f"CONFLOUENCE | {symbol} {signal} confirmed with ALTA ({confirmation.reason})")
                else:
                    confluence_mult = max(0.65, confirmation.position_multiplier)
                    logger.info(f"CONFLOUENCE | {symbol} {signal} confirmed ({confirmation.reason}, mult={confluence_mult:.2f}x)")
            except Exception as e:
                logger.warning(f"CONFLOUENCE | Error in confluence check: {e}")

        # 7. ML Ensemble Filter
        if signal is not None and settings.ML_ENABLED:
            try:
                from app.services.ml.ensemble import ensemble_predict
                from app.services.ml.predictor import get_prediction_with_confidence
                from app.services.ml.feature_engineering import extract_features
                from app.services.multi_timeframe import multi_tf_manager

                # Get features using ML_TIMEFRAME OHLCV SymbolData (5m when available, 1m fallback)
                ml_data = multi_tf_manager.get_ml_symbol_data(symbol)
                if ml_data and ml_data.closes and len(ml_data.closes) >= 50:
                    features = extract_features(ml_data)
                    if features:
                        ml_result = get_prediction_with_confidence(symbol, features)
                        if ml_result:
                            ml_signal, ml_confidence = ml_result

                            # Experience Memory Adaptive Penalty: demand higher conviction & smaller size after recent real losses
                            if signal == "BUY":
                                from app.services.ml.experience_memory import experience_memory
                                extra_conf, adapt_size_mult = experience_memory.get_adaptive_penalty(symbol)
                                if extra_conf > 0:
                                    req_conf = float(getattr(settings, "ML_CONFIDENCE_THRESHOLD", 0.5)) + extra_conf
                                    if ml_signal != "BUY" or ml_confidence < req_conf:
                                        logger.info(
                                            f"EXPERIENCE VETO | {symbol} BUY blocked by adaptive loss-streak penalty: "
                                            f"ML={ml_signal} ({ml_confidence:.2f}) < required BUY ({req_conf:.2f})"
                                        )
                                        return None
                                    ensemble_mult *= adapt_size_mult
                                    logger.info(
                                        f"EXPERIENCE ADAPT | {symbol} BUY passed strict threshold ({ml_confidence:.2f} >= {req_conf:.2f}), "
                                        f"size scaled by {adapt_size_mult:.2f}x"
                                    )

                            # Combine with strategy signal
                            prev_sig = signal
                            final_signal, multiplier = ensemble_predict(
                                symbol, signal, features, ml_signal, ml_confidence
                            )
                            ensemble_mult *= multiplier

                            if final_signal != signal:
                                logger.info(f"ENSEMBLE | {symbol} signal adjusted: {signal} -> {final_signal} (mult: {multiplier})")
                                if prev_sig == "BUY" and final_signal is None:
                                    cur_px_ml = float(symbol_data.closes[-1]) if symbol_data.closes else 0.0
                                    veto_note = str(features.get("_vetoed_by") or f"ML={ml_signal} ({ml_confidence:.2f})")
                                    self._emit_veto_event(
                                        symbol,
                                        "ML_ENSEMBLE_VETO",
                                        cur_px_ml,
                                        symbol_data.get_rsi(),
                                        strategy_manager.get_strategy(symbol).__class__.__name__,
                                        veto_note,
                                    )

                            signal = final_signal

            except Exception as e:
                logger.warning(f"ENSEMBLE | Error in ML ensemble: {e}")

        # 8. 4th Brain (Kronos Foundation Model) Confluence & Protection Veto
        if signal is not None and getattr(settings, "ML_ENABLED", False):
            try:
                from app.services.ml.kronos_client import kronos_client
                kronos_pred = kronos_client.cached_predictions.get(symbol)
                if kronos_pred and isinstance(kronos_pred, dict):
                    k_dir = kronos_pred.get("direction", "NEUTRAL")
                    k_conf = float(kronos_pred.get("confidence", 0.5))
                    k_move = float(kronos_pred.get("expected_pct", 0.0))

                    if signal == "BUY":
                        # If Kronos predicts a severe breakdown (>0.40% drop with >=70% confidence), veto the buy
                        if k_dir == "BEARISH" and k_conf >= 0.70 and k_move <= -0.40:
                            logger.info(
                                f"KRONOS VETO | {symbol} BUY blocked: Kronos foundation model forecasts breakdown ({k_move:+.2f}%, conf={k_conf*100:.0f}%)"
                            )
                            return None
                        # If Kronos aligns with the buy, boost conviction multiplier
                        elif k_dir == "BULLISH" and k_conf >= 0.65:
                            ensemble_mult = min(1.35, ensemble_mult * 1.15)
                            logger.info(
                                f"KRONOS BOOST | {symbol} BUY confirmed by Kronos ({k_move:+.2f}%, conf={k_conf*100:.0f}%), mult -> {ensemble_mult:.2f}x"
                            )
            except Exception as e:
                logger.debug(f"Kronos evaluation error in strategy factory for {symbol}: {e}")

        if signal is not None:
            in_pos_now = (
                strategy_manager.get_strategy(symbol).positions.get(symbol, False)
                or risk_manager.is_position_open(symbol)
            )
            if signal == "BUY" and in_pos_now:
                logger.info(f"POSITION GUARD | {symbol} BUY blocked: position already open.")
                return None
            if signal == "SELL" and not in_pos_now:
                logger.info(f"POSITION GUARD | {symbol} SELL blocked: no open position.")
                return None

            combined_mult = round(max(0.3, min(1.5, confluence_mult * ensemble_mult)), 4)
            self.position_multipliers[symbol] = combined_mult
            try:
                from app.core.metrics import trading_position_multiplier
                trading_position_multiplier.labels(symbol=symbol).set(combined_mult)
            except Exception:
                pass

        return signal
    
    async def update_position(self, symbol: str, in_position: bool):
        # Update underlying strategies
        await strategy_manager.rsi_only.update_position(symbol, in_position)
        await strategy_manager.rsi_divergence.update_position(symbol, in_position)
        await strategy_manager.bollinger.update_position(symbol, in_position)
        await strategy_manager.macd_cross.update_position(symbol, in_position)
        await strategy_manager.breakout.update_position(symbol, in_position)
        
        # Update high watermark state
        if in_position:
            # Entering trade: set initial highest price
            symbol_data = get_symbol_data(symbol)
            current_price = symbol_data.closes[-1] if symbol_data.closes else 0.0
            self.highest_prices[symbol] = current_price
            await persistence.set_state(f"{symbol.lower()}_highest_price", current_price)
        else:
            # Exiting trade: clear state
            self.highest_prices[symbol] = 0.0
            await persistence.set_state(f"{symbol.lower()}_highest_price", 0.0)

    def _emit_veto_event(
        self,
        symbol: str,
        veto_reason: str,
        price: float,
        rsi: Optional[float],
        strategy_name: str,
        details: str = "",
    ) -> None:
        """Fire-and-forget SQLite veto logging (throttled inside experience_memory)."""
        try:
            import asyncio
            from app.services.ml.experience_memory import experience_memory
            from app.services.regime_service import regime_service
            regime = str(regime_service.current_regimes.get(symbol, "Unknown"))
            loop = asyncio.get_running_loop()
            loop.create_task(
                experience_memory.record_veto(
                    symbol=symbol,
                    veto_reason=veto_reason,
                    price=price,
                    rsi=rsi,
                    regime=regime,
                    strategy_name=strategy_name,
                    details=details,
                )
            )
        except Exception:
            pass

    async def load_initial_state(self, symbols: List[str]):
        await strategy_manager.load_initial_states(symbols)
        # Recover high watermarks
        for symbol in symbols:
            key = f"{symbol.lower()}_highest_price"
            price = await persistence.get_state(key, 0.0)
            if price > 0:
                self.highest_prices[symbol] = price
                logger.info(f"RECOVERY | {symbol} recovered Trailing High Watermark: {price:.2f}")

current_strategy = DynamicStrategyProxy()
