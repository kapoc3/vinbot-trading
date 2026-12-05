"""
Daily Automated Market & Bot Briefing Service (Muro de Noticias)
Generates a daily end-of-day (23:55 America/Bogota UTC-5) or on-demand Spanish analysis
combining Classic + Scalper SQLite trades, open positions, and log veto diagnostics.
"""
import json
import logging
import os
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional

from app.core.database import db
from app.core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

COL_TZ = timezone(timedelta(hours=-5))


def _analyze_bot_day(db_path: str, start_utc: str, end_utc: str, fee_rate: float) -> Dict[str, Any]:
    res = {
        "cycles": 0,
        "wins": 0,
        "losses": 0,
        "win_rate": 0.0,
        "gross_pnl": 0.0,
        "fees": 0.0,
        "net_pnl": 0.0,
        "orders_count": 0,
        "open_positions": [],
        "by_symbol": {},
    }
    if not os.path.exists(db_path):
        return res

    try:
        conn = sqlite3.connect(db_path, timeout=5.0)
        cur = conn.cursor()
        # Load recent 7 days of orders so FIFO matching works cleanly for overnight buys closed today
        lookback_dt = (datetime.strptime(start_utc, "%Y-%m-%d %H:%M:%S") - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        cur.execute(
            "SELECT order_id, symbol, side, price, quantity, timestamp FROM orders "
            "WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp ASC",
            (lookback_dt, end_utc),
        )
        rows = cur.fetchall()

        buys: Dict[str, List[List[Any]]] = defaultdict(list)
        cycles: List[Dict[str, Any]] = []
        day_orders = 0

        for oid, sym, side, px, qty, ts in rows:
            if not px or not qty:
                continue
            if ts >= start_utc:
                day_orders += 1
            if side == "BUY":
                buys[sym].append([float(px), float(qty), ts])
            elif side == "SELL":
                rem = float(qty)
                cost = 0.0
                matched = 0.0
                while rem > 1e-12 and buys[sym]:
                    bpx, bqty, _ = buys[sym][0]
                    take = min(rem, bqty)
                    cost += take * bpx
                    matched += take
                    buys[sym][0][1] -= take
                    if buys[sym][0][1] <= 1e-12:
                        buys[sym].pop(0)
                    rem -= take
                if matched > 0 and cost > 0 and ts >= start_utc:
                    rev = matched * float(px)
                    gross = rev - cost
                    fees = (cost + rev) * fee_rate
                    net = gross - fees
                    cycles.append({
                        "symbol": sym,
                        "gross": gross,
                        "fees": fees,
                        "net": net,
                        "pct": (net / cost) * 100.0,
                    })

        # Open positions snapshot
        st = dict(cur.execute("SELECT key, value FROM bot_state WHERE key LIKE '%_in_position' OR key LIKE '%_entry_price'").fetchall())
        open_syms = []
        for k, v in st.items():
            if k.endswith("_in_position") and str(v).lower() == "true":
                sym_u = k[:-len("_in_position")].upper()
                ep = st.get(f"{sym_u.lower()}_entry_price", "0")
                open_syms.append(f"{sym_u} (@${float(ep):.4f})" if float(ep or 0) > 0 else sym_u)
        conn.close()

        wins = sum(1 for c in cycles if c["net"] > 0)
        losses = len(cycles) - wins
        by_sym: Dict[str, Dict[str, Any]] = {}
        for c in cycles:
            s = c["symbol"]
            entry = by_sym.setdefault(s, {"cycles": 0, "wins": 0, "net": 0.0})
            entry["cycles"] += 1
            if c["net"] > 0:
                entry["wins"] += 1
            entry["net"] = round(entry["net"] + c["net"], 4)

        res.update({
            "cycles": len(cycles),
            "wins": wins,
            "losses": losses,
            "win_rate": round((wins / len(cycles)) * 100.0, 1) if cycles else 0.0,
            "gross_pnl": round(sum(c["gross"] for c in cycles), 4),
            "fees": round(sum(c["fees"] for c in cycles), 4),
            "net_pnl": round(sum(c["net"] for c in cycles), 4),
            "orders_count": day_orders,
            "open_positions": open_syms,
            "by_symbol": by_sym,
        })
    except Exception as e:
        logger.warning(f"BRIEFING | Error analyzing {db_path}: {e}")
    return res


def _analyze_logs_day(log_paths: List[str], start_utc: str, end_utc: str) -> Dict[str, Any]:
    stats = {
        "btc_bearish_vetos": 0,
        "bounce_vetos": 0,
        "max_rsi_vetos": 0,
        "auto_be_locks": 0,
        "macro_sl_tightens": 0,
        "hybrid_limit_fills": 0,
        "last_btc_price": 0.0,
        "last_btc_ema": 0.0,
    }
    btc_re = re.compile(r"Macro Trend is Bearish \(Price ([0-9.]+) < EMA ([0-9.]+)\)")

    for path in log_paths:
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", errors="ignore") as f:
                for line in f:
                    if len(line) < 19:
                        continue
                    ts = line[:19]
                    if ts < start_utc or ts >= end_utc:
                        continue
                    if "Macro Trend is Bearish" in line:
                        stats["btc_bearish_vetos"] += 1
                        m = btc_re.search(line)
                        if m:
                            stats["last_btc_price"] = float(m.group(1))
                            stats["last_btc_ema"] = float(m.group(2))
                    elif "Bounce Confirmation blocked" in line:
                        stats["bounce_vetos"] += 1
                    elif "MAX_ENTRY_RSI" in line:
                        stats["max_rsi_vetos"] += 1
                    elif "EARLY AUTO-BE LOCKED" in line:
                        stats["auto_be_locks"] += 1
                    elif "MACRO BREAKDOWN SL TIGHTENED" in line:
                        stats["macro_sl_tightens"] += 1
                    elif "HYBRID LIMIT |" in line and "FILLED" in line:
                        stats["hybrid_limit_fills"] += 1
        except Exception as e:
            logger.debug(f"BRIEFING | Error scanning log {path}: {e}")
    return stats


async def generate_daily_briefing(target_date_col: Optional[str] = None) -> Dict[str, Any]:
    """Generate and persist a structured daily news briefing for the given Colombia date (YYYY-MM-DD)."""
    now_col = datetime.now(COL_TZ)
    report_date = target_date_col or now_col.strftime("%Y-%m-%d")

    start_col = datetime.strptime(report_date, "%Y-%m-%d").replace(tzinfo=COL_TZ)
    end_col = start_col + timedelta(days=1)
    start_utc = start_col.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    end_utc = end_col.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    classic = _analyze_bot_day("data/vinbot_classic.db", start_utc, end_utc, fee_rate=0.00075)
    scalper = _analyze_bot_day("data/vinbot_scalper.db", start_utc, end_utc, fee_rate=0.0010)

    classic_log = "logs/bot.log" if os.path.exists("logs/bot.log") else "logs_classic/bot.log"
    scalper_log = "logs_scalper/bot.log"
    logs_stats = _analyze_logs_day([classic_log, scalper_log], start_utc, end_utc)

    total_cycles = classic["cycles"] + scalper["cycles"]
    total_wins = classic["wins"] + scalper["wins"]
    total_losses = classic["losses"] + scalper["losses"]
    total_net = round(classic["net_pnl"] + scalper["net_pnl"], 4)
    total_fees = round(classic["fees"] + scalper["fees"], 4)

    # Determine market mood & headline
    if logs_stats["btc_bearish_vetos"] >= 25 and total_cycles == 0:
        mood = "BEARISH"
        title = f"🛡️ Defensa Activa en Día Bajista — {logs_stats['btc_bearish_vetos']} compras bloqueadas"
    elif logs_stats["btc_bearish_vetos"] >= 25 and total_net < 0:
        mood = "BEARISH"
        title = f"📉 Jornada Bajista con Control de Riesgo ({total_net:+.4f} USD neto)"
    elif total_net > 0:
        mood = "BULLISH"
        title = f"📈 Cierre Positivo: +{total_net:.4f} USD ({total_wins}G / {total_losses}P)"
    elif total_cycles == 0:
        mood = "NEUTRAL"
        title = "⏸️ Jornada en Pausa Selectiva — Capital 100% Protegido"
    else:
        mood = "NEUTRAL"
        title = f"⚖️ Cierre de Jornada: {total_net:+.4f} USD ({total_wins}G / {total_losses}P)"

    highlights: List[str] = []
    if logs_stats["btc_bearish_vetos"] > 0:
        btc_note = (
            f" (BTC en ${logs_stats['last_btc_price']:,.0f} < EMA200 ${logs_stats['last_btc_ema']:,.0f})"
            if logs_stats["last_btc_price"] > 0
            else ""
        )
        highlights.append(
            f"🛡️ Filtro macro BTC bloqueó {logs_stats['btc_bearish_vetos']} señales en tendencia bajista{btc_note}."
        )
    if logs_stats["bounce_vetos"] > 0:
        highlights.append(f"🕯️ Bounce Confirmation frenó {logs_stats['bounce_vetos']} entradas en velas cayendo en picada.")
    if logs_stats["auto_be_locks"] > 0:
        highlights.append(f"🔒 Auto Break-Even aseguró {logs_stats['auto_be_locks']} posiciones sin riesgo de pérdida.")
    if logs_stats["hybrid_limit_fills"] > 0:
        highlights.append(f"⚡ Ejecución Híbrida LIMIT completó {logs_stats['hybrid_limit_fills']} órdenes ahorrando spread.")
    if classic["open_positions"]:
        highlights.append(f"📌 Posiciones abiertas en Clásico/Manual: {', '.join(classic['open_positions'])}.")
    if scalper["open_positions"]:
        highlights.append(f"📌 Posiciones abiertas en Scalper: {', '.join(scalper['open_positions'])}.")
    if not highlights:
        highlights.append("✅ Ambos bots operaron en modo centinela sin anomalías ni errores de ejecución.")

    if total_cycles == 0 and logs_stats["btc_bearish_vetos"] >= 15:
        summary_text = (
            f"Durante el día {report_date}, el mercado permaneció en régimen bajista por debajo de la EMA 200 de Bitcoin. "
            f"Los escudos de protección vetaron {logs_stats['btc_bearish_vetos']} intentos de compra en caída libre, "
            f"manteniendo el capital líquido intacto en USDC a la espera de recuperación de tendencia."
        )
    elif total_cycles == 0:
        summary_text = (
            f"En la jornada del {report_date} no se cerraron ciclos completos. Ambos bots monitorearon el mercado en tiempo real "
            f"sin encontrar entradas que superaran simultáneamente los filtros de sobreventa, tendencia y riesgo."
        )
    else:
        summary_text = (
            f"En la jornada del {report_date} se cerraron {total_cycles} ciclos combinados ({total_wins} ganados / {total_losses} perdidos) "
            f"con un resultado neto de {total_net:+.4f} USD tras descontar ${total_fees:.4f} en comisiones. "
            f"Clásico cerró {classic['cycles']} ciclos ({classic['net_pnl']:+.4f} USD) y Scalper cerró {scalper['cycles']} ciclos ({scalper['net_pnl']:+.4f} USD)."
        )

    details = {
        "report_date": report_date,
        "generated_at_col": now_col.strftime("%Y-%m-%d %H:%M:%S"),
        "classic": classic,
        "scalper": scalper,
        "totals": {
            "cycles": total_cycles,
            "wins": total_wins,
            "losses": total_losses,
            "net_pnl": total_net,
            "fees": total_fees,
        },
        "protections": logs_stats,
        "highlights": highlights,
    }

    await db.execute(
        """
        INSERT OR REPLACE INTO daily_briefings (report_date, title, market_mood, summary_text, details_json, created_at)
        VALUES (:report_date, :title, :market_mood, :summary_text, :details_json, :created_at)
        """,
        {
            "report_date": report_date,
            "title": title,
            "market_mood": mood,
            "summary_text": summary_text,
            "details_json": json.dumps(details, ensure_ascii=False),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        },
    )
    logger.info(f"BRIEFING | Daily news briefing saved for {report_date}: {title}")

    return {
        "report_date": report_date,
        "title": title,
        "market_mood": mood,
        "summary_text": summary_text,
        "details": details,
        "created_at": now_col.strftime("%Y-%m-%d %H:%M:%S"),
    }


async def list_briefings(limit: int = 30) -> List[Dict[str, Any]]:
    """Return saved daily news briefings ordered newest-first."""
    cursor = await db.execute(
        """
        SELECT report_date, title, market_mood, summary_text, details_json, created_at
        FROM daily_briefings
        ORDER BY report_date DESC
        LIMIT :limit
        """,
        {"limit": limit},
    )
    rows = await cursor.fetchall()
    items: List[Dict[str, Any]] = []
    for r in rows:
        try:
            details = json.loads(r[4]) if r[4] else {}
        except Exception:
            details = {}
        items.append({
            "report_date": r[0],
            "title": r[1],
            "market_mood": r[2],
            "summary_text": r[3],
            "details": details,
            "created_at": r[5],
        })
    return items
