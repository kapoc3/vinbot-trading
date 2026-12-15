"""
Trade Experience Memory (SQLite WAL Feedback Loop)
Records real trade entry feature snapshots and realized outcomes (WIN / LOSS / BREAKEVEN)
so the bot learns from its own executions via:
  1. Weighted real-trade feedback samples injected into the 12h ML Ensemble retraining.
  2. Real-time adaptive confidence penalty & position size scaling per symbol after recent losses.
"""
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional, Tuple

from app.core.database import db

logger = logging.getLogger(__name__)


class TradeExperienceMemory:
    def __init__(self):
        # Cached per-symbol recent performance: {symbol: {"recent_losses": int, "recent_net_pnl": float}}
        self._symbol_stats: Dict[str, Dict[str, Any]] = {}
        # Throttle veto SQLite inserts: {(symbol, veto_reason): last_logged_utc_ts}
        self._veto_last_logged: Dict[Tuple[str, str], float] = {}

    async def record_entry(
        self,
        symbol: str,
        order_id: Any,
        entry_price: float,
        entry_rsi: Optional[float] = None,
        regime: str = "Unknown",
        features: Optional[Dict[str, float]] = None,
        strategy_name: str = "",
        ml_prob_tp: Optional[float] = None,
        ml_prob_sl: Optional[float] = None,
        entry_adx: Optional[float] = None,
        execution_type: str = "",
        slippage_pct: float = 0.0,
    ) -> None:
        """Persist the exact feature + strategy + ML + execution snapshot of a live BUY entry."""
        try:
            feat_json = json.dumps(features) if features else "{}"
            await db.execute(
                """
                INSERT INTO trade_experiences
                    (symbol, entry_order_id, entry_price, entry_rsi, regime, features_json, outcome,
                     strategy_name, ml_prob_tp, ml_prob_sl, entry_adx, execution_type, slippage_pct)
                VALUES
                    (:symbol, :order_id, :entry_price, :entry_rsi, :regime, :features_json, 'OPEN',
                     :strategy_name, :ml_prob_tp, :ml_prob_sl, :entry_adx, :execution_type, :slippage_pct)
                """,
                {
                    "symbol": symbol.upper(),
                    "order_id": int(order_id) if str(order_id or "").isdigit() else None,
                    "entry_price": float(entry_price or 0.0),
                    "entry_rsi": float(entry_rsi) if entry_rsi is not None else None,
                    "regime": str(regime or "Unknown"),
                    "features_json": feat_json,
                    "strategy_name": str(strategy_name or ""),
                    "ml_prob_tp": round(float(ml_prob_tp), 4) if ml_prob_tp is not None else None,
                    "ml_prob_sl": round(float(ml_prob_sl), 4) if ml_prob_sl is not None else None,
                    "entry_adx": round(float(entry_adx), 2) if entry_adx is not None else None,
                    "execution_type": str(execution_type or ""),
                    "slippage_pct": round(float(slippage_pct or 0.0), 4),
                },
            )
            logger.debug(
                f"EXPERIENCE | Recorded entry snapshot for {symbol} (#{order_id}, strat={strategy_name}, exec={execution_type})"
            )
        except Exception as e:
            logger.warning(f"EXPERIENCE | Failed to record entry for {symbol}: {e}")

    async def record_exit(
        self,
        symbol: str,
        exit_price: float,
        pnl_usd: float,
        pnl_pct: float,
        exit_reason: str = "EXIT",
        mfe_pct: float = 0.0,
        mae_pct: float = 0.0,
    ) -> None:
        """Close the latest OPEN experience for symbol with its realized outcome, MFE/MAE, and refresh stats."""
        try:
            sym = symbol.upper()
            if pnl_usd > 0.01:
                outcome = "WIN"
            elif pnl_usd < -0.01:
                outcome = "LOSS"
            else:
                outcome = "BREAKEVEN"

            cursor = await db.execute(
                """
                SELECT id FROM trade_experiences
                WHERE symbol = :symbol AND outcome = 'OPEN'
                ORDER BY id DESC LIMIT 1
                """,
                {"symbol": sym},
            )
            row = await cursor.fetchone()
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

            if row:
                exp_id = row[0]
                await db.execute(
                    """
                    UPDATE trade_experiences
                    SET exit_price = :exit_price,
                        outcome = :outcome,
                        pnl_usd = :pnl_usd,
                        pnl_pct = :pnl_pct,
                        exit_reason = :exit_reason,
                        mfe_pct = :mfe_pct,
                        mae_pct = :mae_pct,
                        exit_time = :exit_time
                    WHERE id = :id
                    """,
                    {
                        "exit_price": float(exit_price or 0.0),
                        "outcome": outcome,
                        "pnl_usd": round(float(pnl_usd or 0.0), 4),
                        "pnl_pct": round(float(pnl_pct or 0.0), 2),
                        "exit_reason": str(exit_reason or "EXIT"),
                        "mfe_pct": round(float(mfe_pct or 0.0), 3),
                        "mae_pct": round(float(mae_pct or 0.0), 3),
                        "exit_time": now_iso,
                        "id": exp_id,
                    },
                )
            else:
                # Fallback if entry occurred before this feature was deployed
                await db.execute(
                    """
                    INSERT INTO trade_experiences
                        (symbol, exit_price, outcome, pnl_usd, pnl_pct, exit_reason, mfe_pct, mae_pct, exit_time)
                    VALUES
                        (:symbol, :exit_price, :outcome, :pnl_usd, :pnl_pct, :exit_reason, :mfe_pct, :mae_pct, :exit_time)
                    """,
                    {
                        "symbol": sym,
                        "exit_price": float(exit_price or 0.0),
                        "outcome": outcome,
                        "pnl_usd": round(float(pnl_usd or 0.0), 4),
                        "pnl_pct": round(float(pnl_pct or 0.0), 2),
                        "exit_reason": str(exit_reason or "EXIT"),
                        "mfe_pct": round(float(mfe_pct or 0.0), 3),
                        "mae_pct": round(float(mae_pct or 0.0), 3),
                        "exit_time": now_iso,
                    },
                )

            await self.refresh_symbol_stats(sym)
            logger.info(
                f"EXPERIENCE | Closed {sym} experience: {outcome} ({pnl_usd:+.4f} USD / {pnl_pct:+.2f}%, "
                f"MFE={mfe_pct:+.2f}%, MAE={mae_pct:+.2f}%, reason={exit_reason})"
            )
        except Exception as e:
            logger.warning(f"EXPERIENCE | Failed to record exit for {symbol}: {e}")

    async def record_veto(
        self,
        symbol: str,
        veto_reason: str,
        price: float = 0.0,
        rsi: Optional[float] = None,
        regime: str = "Unknown",
        strategy_name: str = "",
        details: str = "",
        throttle_seconds: int = 300,
    ) -> None:
        """Persist BUY veto events in SQLite (throttled per symbol+reason) for 30-day shield evaluation."""
        try:
            from app.core.config import get_settings
            now_ts = datetime.now(timezone.utc).timestamp()
            key = (symbol.upper(), str(veto_reason).upper())
            last_ts = self._veto_last_logged.get(key, 0.0)
            if (now_ts - last_ts) < throttle_seconds:
                return
            self._veto_last_logged[key] = now_ts

            st = get_settings()
            bot_name = "scalper" if getattr(st, "ENABLE_MARKET_SCANNER", False) else "classic"
            await db.execute(
                """
                INSERT INTO veto_events
                    (bot_name, symbol, veto_reason, price, rsi, regime, strategy_name, details)
                VALUES
                    (:bot_name, :symbol, :veto_reason, :price, :rsi, :regime, :strategy_name, :details)
                """,
                {
                    "bot_name": bot_name,
                    "symbol": symbol.upper(),
                    "veto_reason": str(veto_reason)[:80],
                    "price": float(price or 0.0),
                    "rsi": round(float(rsi), 2) if rsi is not None else None,
                    "regime": str(regime or "Unknown")[:40],
                    "strategy_name": str(strategy_name or "")[:60],
                    "details": str(details or "")[:240],
                },
            )
        except Exception as e:
            logger.debug(f"EXPERIENCE | Failed to record veto for {symbol}: {e}")

    async def record_daily_equity_snapshot(
        self,
        snapshot_date: str,
        bot_name: str,
        total_wallet_usd: float,
        usdc_free_usd: float,
        positions_value_usd: float,
        open_positions_count: int,
        realized_pnl_today: float,
        btc_price: float = 0.0,
    ) -> None:
        """Upsert daily equity snapshot for 30-day equity curve, Max Drawdown, and Sharpe evaluation."""
        try:
            await db.execute(
                """
                INSERT INTO daily_equity_snapshots
                    (snapshot_date, bot_name, total_wallet_usd, usdc_free_usd, positions_value_usd,
                     open_positions_count, realized_pnl_today, btc_price)
                VALUES
                    (:snapshot_date, :bot_name, :total_wallet_usd, :usdc_free_usd, :positions_value_usd,
                     :open_positions_count, :realized_pnl_today, :btc_price)
                ON CONFLICT(snapshot_date) DO UPDATE SET
                    total_wallet_usd = excluded.total_wallet_usd,
                    usdc_free_usd = excluded.usdc_free_usd,
                    positions_value_usd = excluded.positions_value_usd,
                    open_positions_count = excluded.open_positions_count,
                    realized_pnl_today = excluded.realized_pnl_today,
                    btc_price = excluded.btc_price,
                    created_at = CURRENT_TIMESTAMP
                """,
                {
                    "snapshot_date": snapshot_date,
                    "bot_name": bot_name,
                    "total_wallet_usd": round(float(total_wallet_usd or 0.0), 2),
                    "usdc_free_usd": round(float(usdc_free_usd or 0.0), 2),
                    "positions_value_usd": round(float(positions_value_usd or 0.0), 2),
                    "open_positions_count": int(open_positions_count or 0),
                    "realized_pnl_today": round(float(realized_pnl_today or 0.0), 4),
                    "btc_price": round(float(btc_price or 0.0), 2),
                },
            )
            logger.info(
                f"EQUITY SNAPSHOT | {snapshot_date} ({bot_name}): Total=${total_wallet_usd:.2f} "
                f"(Free=${usdc_free_usd:.2f}, Pos=${positions_value_usd:.2f}, Open={open_positions_count}, "
                f"DailyPnL=${realized_pnl_today:+.4f}, BTC=${btc_price:.2f})"
            )
        except Exception as e:
            logger.warning(f"EQUITY SNAPSHOT | Failed to save snapshot for {snapshot_date}: {e}")

    async def refresh_symbol_stats(self, symbol: Optional[str] = None, lookback_hours: int = 48) -> None:
        """
        Refresh cached short-term (48h loss streak) AND medium-term (14-day chronic loser)
        stats from SQLite for fast sync lookup in strategy_factory.
        """
        try:
            cutoff_48h = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).strftime("%Y-%m-%d %H:%M:%S")
            cutoff_14d = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S")

            if symbol:
                cursor = await db.execute(
                    """
                    SELECT symbol, outcome, pnl_usd, COALESCE(exit_time, entry_time) AS ts
                    FROM trade_experiences
                    WHERE symbol = :symbol AND outcome IN ('WIN', 'LOSS', 'BREAKEVEN')
                      AND COALESCE(exit_time, entry_time) >= :cutoff_14d
                    ORDER BY id DESC LIMIT 40
                    """,
                    {"symbol": symbol.upper(), "cutoff_14d": cutoff_14d},
                )
            else:
                cursor = await db.execute(
                    """
                    SELECT symbol, outcome, pnl_usd, COALESCE(exit_time, entry_time) AS ts
                    FROM trade_experiences
                    WHERE outcome IN ('WIN', 'LOSS', 'BREAKEVEN')
                      AND COALESCE(exit_time, entry_time) >= :cutoff_14d
                    ORDER BY id DESC LIMIT 300
                    """,
                    {"cutoff_14d": cutoff_14d},
                )
            rows = await cursor.fetchall()

            grouped_14d: Dict[str, List[Tuple[str, float, str]]] = {}
            for r in rows:
                grouped_14d.setdefault(str(r[0]).upper(), []).append((str(r[1]), float(r[2] or 0.0), str(r[3] or "")))

            if symbol and symbol.upper() not in grouped_14d:
                self._symbol_stats[symbol.upper()] = {
                    "loss_streak": 0, "recent_losses": 0, "recent_net_pnl": 0.0,
                    "d14_trades": 0, "d14_wins": 0, "d14_losses": 0, "d14_net_pnl": 0.0,
                }

            for sym, items_14d in grouped_14d.items():
                items_48h = [(out, pnl) for out, pnl, ts in items_14d if ts >= cutoff_48h]
                loss_streak = 0
                for out, _ in items_48h:
                    if out == "LOSS":
                        loss_streak += 1
                    elif out == "WIN":
                        break
                recent_losses = sum(1 for out, _ in items_48h if out == "LOSS")
                recent_net = sum(p for _, p in items_48h)

                d14_wins = sum(1 for out, _, _ in items_14d if out == "WIN")
                d14_losses = sum(1 for out, _, _ in items_14d if out == "LOSS")
                d14_net = sum(p for _, p, _ in items_14d)

                self._symbol_stats[sym] = {
                    "loss_streak": loss_streak,
                    "recent_losses": recent_losses,
                    "recent_net_pnl": round(recent_net, 4),
                    "d14_trades": len(items_14d),
                    "d14_wins": d14_wins,
                    "d14_losses": d14_losses,
                    "d14_net_pnl": round(d14_net, 4),
                }
        except Exception as e:
            logger.debug(f"EXPERIENCE | Could not refresh symbol stats: {e}")

    def get_adaptive_penalty(self, symbol: str) -> Tuple[float, float]:
        """
        Return (extra_ml_confidence_required, position_size_multiplier) based on:
          1. Short-term 48h loss streak
          2. Medium-term 14-day chronic underperformer memory (e.g. >=3 trades, <=25% WR, net < -$0.25)
        """
        st = self._symbol_stats.get(symbol.upper())
        if not st:
            return 0.0, 1.0

        extra_conf = 0.0
        size_mult = 1.0

        # 1. Short-term 48h streak penalty
        streak = int(st.get("loss_streak", 0))
        net_pnl = float(st.get("recent_net_pnl", 0.0))
        if streak >= 2 and net_pnl < 0:
            extra_conf = max(extra_conf, 0.12)
            size_mult = min(size_mult, 0.70)
        elif streak == 1 and net_pnl < 0:
            extra_conf = max(extra_conf, 0.06)
            size_mult = min(size_mult, 0.85)

        # 2. Medium-term 14-day chronic loser memory (prevents forgetting after 48h)
        d14_trades = int(st.get("d14_trades", 0))
        d14_wins = int(st.get("d14_wins", 0))
        d14_losses = int(st.get("d14_losses", 0))
        d14_net = float(st.get("d14_net_pnl", 0.0))
        decided = d14_wins + d14_losses
        if d14_trades >= 3 and decided >= 3:
            win_rate = d14_wins / decided
            if win_rate <= 0.25 and d14_net < -0.25:
                extra_conf = max(extra_conf, 0.12)
                size_mult = min(size_mult, 0.70)
            elif win_rate <= 0.35 and d14_net < -0.35:
                extra_conf = max(extra_conf, 0.07)
                size_mult = min(size_mult, 0.80)

        return extra_conf, size_mult

    async def get_training_feedback_samples(
        self,
        symbol: str,
        limit: int = 120,
        loss_weight: int = 4,
        win_weight: int = 2,
        cross_symbol_limit: int = 80,
    ) -> Tuple[List[Dict[str, float]], List[str]]:
        """
        Build weighted ML feedback samples from real closed trades:
          - Same-symbol trades: high weight (LOSS=4x, WIN=2x)
          - Cross-symbol portfolio trades: transfer weight (LOSS=2x, WIN=1x)
            because all 22+ features are normalized/scale-invariant, multiplying
            learning velocity 4x-10x on rotated altcoins.
        """
        X_fb: List[Dict[str, float]] = []
        y_fb: List[str] = []
        sym = symbol.upper()
        try:
            # 1. Same-symbol real trades
            cursor = await db.execute(
                """
                SELECT features_json, outcome FROM trade_experiences
                WHERE symbol = :symbol AND outcome IN ('WIN', 'LOSS')
                  AND features_json IS NOT NULL AND features_json != '{}'
                ORDER BY id DESC LIMIT :limit
                """,
                {"symbol": sym, "limit": limit},
            )
            rows = await cursor.fetchall()
            for feat_raw, outcome in rows:
                try:
                    feats = json.loads(feat_raw)
                except Exception:
                    continue
                if not isinstance(feats, dict) or not feats:
                    continue
                if outcome == "LOSS":
                    for _ in range(loss_weight):
                        X_fb.append(feats)
                        y_fb.append("SELL")
                elif outcome == "WIN":
                    for _ in range(win_weight):
                        X_fb.append(feats)
                        y_fb.append("BUY")

            # 2. Cross-symbol transfer feedback (shared error/win patterns across bot's other pairs)
            if cross_symbol_limit > 0:
                c_cur = await db.execute(
                    """
                    SELECT features_json, outcome FROM trade_experiences
                    WHERE symbol != :symbol AND outcome IN ('WIN', 'LOSS')
                      AND features_json IS NOT NULL AND features_json != '{}'
                    ORDER BY id DESC LIMIT :clim
                    """,
                    {"symbol": sym, "clim": cross_symbol_limit},
                )
                c_rows = await c_cur.fetchall()
                for feat_raw, outcome in c_rows:
                    try:
                        feats = json.loads(feat_raw)
                    except Exception:
                        continue
                    if not isinstance(feats, dict) or not feats:
                        continue
                    if outcome == "LOSS":
                        for _ in range(2):
                            X_fb.append(feats)
                            y_fb.append("SELL")
                    elif outcome == "WIN":
                        X_fb.append(feats)
                        y_fb.append("BUY")
        except Exception as e:
            logger.debug(f"EXPERIENCE | Error loading training feedback for {symbol}: {e}")
        return X_fb, y_fb


experience_memory = TradeExperienceMemory()
