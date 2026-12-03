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

    async def record_entry(
        self,
        symbol: str,
        order_id: Any,
        entry_price: float,
        entry_rsi: Optional[float] = None,
        regime: str = "Unknown",
        features: Optional[Dict[str, float]] = None,
    ) -> None:
        """Persist the exact feature snapshot of a live BUY entry."""
        try:
            feat_json = json.dumps(features) if features else "{}"
            await db.execute(
                """
                INSERT INTO trade_experiences
                    (symbol, entry_order_id, entry_price, entry_rsi, regime, features_json, outcome)
                VALUES
                    (:symbol, :order_id, :entry_price, :entry_rsi, :regime, :features_json, 'OPEN')
                """,
                {
                    "symbol": symbol.upper(),
                    "order_id": int(order_id) if str(order_id or "").isdigit() else None,
                    "entry_price": float(entry_price or 0.0),
                    "entry_rsi": float(entry_rsi) if entry_rsi is not None else None,
                    "regime": str(regime or "Unknown"),
                    "features_json": feat_json,
                },
            )
            logger.debug(f"EXPERIENCE | Recorded entry snapshot for {symbol} (#{order_id})")
        except Exception as e:
            logger.warning(f"EXPERIENCE | Failed to record entry for {symbol}: {e}")

    async def record_exit(
        self,
        symbol: str,
        exit_price: float,
        pnl_usd: float,
        pnl_pct: float,
        exit_reason: str = "EXIT",
    ) -> None:
        """Close the latest OPEN experience for symbol with its realized outcome and refresh adaptive stats."""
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
                        exit_time = :exit_time
                    WHERE id = :id
                    """,
                    {
                        "exit_price": float(exit_price or 0.0),
                        "outcome": outcome,
                        "pnl_usd": round(float(pnl_usd or 0.0), 4),
                        "pnl_pct": round(float(pnl_pct or 0.0), 2),
                        "exit_reason": str(exit_reason or "EXIT"),
                        "exit_time": now_iso,
                        "id": exp_id,
                    },
                )
            else:
                # Fallback if entry occurred before this feature was deployed
                await db.execute(
                    """
                    INSERT INTO trade_experiences
                        (symbol, exit_price, outcome, pnl_usd, pnl_pct, exit_reason, exit_time)
                    VALUES
                        (:symbol, :exit_price, :outcome, :pnl_usd, :pnl_pct, :exit_reason, :exit_time)
                    """,
                    {
                        "symbol": sym,
                        "exit_price": float(exit_price or 0.0),
                        "outcome": outcome,
                        "pnl_usd": round(float(pnl_usd or 0.0), 4),
                        "pnl_pct": round(float(pnl_pct or 0.0), 2),
                        "exit_reason": str(exit_reason or "EXIT"),
                        "exit_time": now_iso,
                    },
                )

            await self.refresh_symbol_stats(sym)
            logger.info(
                f"EXPERIENCE | Closed {sym} experience: {outcome} ({pnl_usd:+.4f} USD / {pnl_pct:+.2f}%, reason={exit_reason})"
            )
        except Exception as e:
            logger.warning(f"EXPERIENCE | Failed to record exit for {symbol}: {e}")

    async def refresh_symbol_stats(self, symbol: Optional[str] = None, lookback_hours: int = 48) -> None:
        """Refresh cached 48h loss streak & net PnL stats from SQLite for fast sync lookup."""
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).strftime("%Y-%m-%d %H:%M:%S")
            if symbol:
                cursor = await db.execute(
                    """
                    SELECT symbol, outcome, pnl_usd FROM trade_experiences
                    WHERE symbol = :symbol AND outcome IN ('WIN', 'LOSS', 'BREAKEVEN')
                      AND COALESCE(exit_time, entry_time) >= :cutoff
                    ORDER BY id DESC LIMIT 10
                    """,
                    {"symbol": symbol.upper(), "cutoff": cutoff},
                )
            else:
                cursor = await db.execute(
                    """
                    SELECT symbol, outcome, pnl_usd FROM trade_experiences
                    WHERE outcome IN ('WIN', 'LOSS', 'BREAKEVEN')
                      AND COALESCE(exit_time, entry_time) >= :cutoff
                    ORDER BY id DESC LIMIT 100
                    """,
                    {"cutoff": cutoff},
                )
            rows = await cursor.fetchall()

            grouped: Dict[str, List[Tuple[str, float]]] = {}
            for r in rows:
                grouped.setdefault(str(r[0]).upper(), []).append((str(r[1]), float(r[2] or 0.0)))

            if symbol and symbol.upper() not in grouped:
                self._symbol_stats[symbol.upper()] = {"loss_streak": 0, "recent_losses": 0, "recent_net_pnl": 0.0}

            for sym, items in grouped.items():
                loss_streak = 0
                for out, _ in items:
                    if out == "LOSS":
                        loss_streak += 1
                    elif out == "WIN":
                        break
                recent_losses = sum(1 for out, _ in items if out == "LOSS")
                recent_net = sum(p for _, p in items)
                self._symbol_stats[sym] = {
                    "loss_streak": loss_streak,
                    "recent_losses": recent_losses,
                    "recent_net_pnl": round(recent_net, 4),
                }
        except Exception as e:
            logger.debug(f"EXPERIENCE | Could not refresh symbol stats: {e}")

    def get_adaptive_penalty(self, symbol: str) -> Tuple[float, float]:
        """
        Return (extra_ml_confidence_required, position_size_multiplier) based on recent real losses.
        Resets automatically to (0.0, 1.0) once the symbol closes a winning trade.
        """
        st = self._symbol_stats.get(symbol.upper())
        if not st:
            return 0.0, 1.0
        streak = int(st.get("loss_streak", 0))
        net_pnl = float(st.get("recent_net_pnl", 0.0))
        if streak >= 2 and net_pnl < 0:
            return 0.12, 0.70
        if streak == 1 and net_pnl < 0:
            return 0.06, 0.85
        return 0.0, 1.0

    async def get_training_feedback_samples(
        self,
        symbol: str,
        limit: int = 120,
        loss_weight: int = 5,
        win_weight: int = 3,
    ) -> Tuple[List[Dict[str, float]], List[str]]:
        """
        Build weighted ML feedback samples from real closed trades for this symbol.
        Real losses are labeled 'SELL' (avoid buying similar setups) with 5x weight;
        real wins are labeled 'BUY' with 3x weight.
        """
        X_fb: List[Dict[str, float]] = []
        y_fb: List[str] = []
        try:
            cursor = await db.execute(
                """
                SELECT features_json, outcome FROM trade_experiences
                WHERE symbol = :symbol AND outcome IN ('WIN', 'LOSS')
                  AND features_json IS NOT NULL AND features_json != '{}'
                ORDER BY id DESC LIMIT :limit
                """,
                {"symbol": symbol.upper(), "limit": limit},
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
        except Exception as e:
            logger.debug(f"EXPERIENCE | Error loading training feedback for {symbol}: {e}")
        return X_fb, y_fb


experience_memory = TradeExperienceMemory()
