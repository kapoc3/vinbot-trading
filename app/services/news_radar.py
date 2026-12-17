import asyncio
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.core.config import get_settings
from app.core.database import db

logger = logging.getLogger(__name__)
settings = get_settings()

COL_TZ = timezone(timedelta(hours=-5))

# Macro calendar cache (6 hours) to avoid rate-limiting ForexFactory public JSON feed
_MACRO_CACHE: Dict[str, Any] = {"events": [], "fetched_at": 0.0}
MACRO_KEYWORDS = (
    "cpi", "fomc", "federal funds", "fed chair", "powell", "non-farm", "nonfarm",
    "payroll", "pce", "gdp", "ppi", "unemployment", "interest rate", "retail sales",
)


def _get_classic_db_path() -> str:
    for candidate in ("data/vinbot_classic.db", "/app/data/vinbot_classic.db"):
        if os.path.exists(candidate):
            return candidate
    return "data/vinbot_classic.db"


async def _fetch_fear_greed(client: httpx.AsyncClient) -> Tuple[Optional[int], Optional[str]]:
    try:
        resp = await client.get("https://api.alternative.me/fng/?limit=1", timeout=8.0)
        if resp.status_code == 200:
            data = resp.json().get("data", [])
            if data:
                return int(data[0].get("value", 50)), str(data[0].get("value_classification", "Neutral"))
    except Exception as e:
        logger.debug(f"MICRO-RADAR | Fear & Greed fetch failed: {e}")
    return None, None


async def _fetch_btc_microstructure(client: httpx.AsyncClient) -> Dict[str, Optional[float]]:
    """
    Fetch real-time BTC microstructure from Binance Spot & Futures public APIs:
    - Mark price & Perpetual Funding Rate
    - Open Interest & 15m OI change %
    - 15m and 1h BTC price returns (flash dump detector)
    - 5m Futures Taker Buy/Sell Volume Ratio (aggressive market selling)
    - Top-20 Spot Order Book Imbalance (BTCUSDC)
    """
    out: Dict[str, Optional[float]] = {
        "btc_price": None,
        "funding_rate_pct": None,
        "open_interest_btc": None,
        "oi_change_15m_pct": None,
        "btc_ret_15m_pct": None,
        "btc_ret_1h_pct": None,
        "taker_buy_sell_ratio": None,
        "spot_obi": None,
    }

    async def _prem():
        try:
            r = await client.get("https://fapi.binance.com/fapi/v1/premiumIndex?symbol=BTCUSDT", timeout=8.0)
            if r.status_code == 200:
                d = r.json()
                if d.get("markPrice"):
                    out["btc_price"] = round(float(d["markPrice"]), 2)
                if d.get("lastFundingRate") is not None:
                    out["funding_rate_pct"] = round(float(d["lastFundingRate"]) * 100.0, 5)
        except Exception as e:
            logger.debug(f"MICRO-RADAR | premiumIndex failed: {e}")

    async def _oi_hist():
        try:
            r = await client.get(
                "https://fapi.binance.com/futures/data/openInterestHist?symbol=BTCUSDT&period=15m&limit=4",
                timeout=8.0,
            )
            if r.status_code == 200:
                arr = r.json()
                if isinstance(arr, list) and len(arr) >= 2:
                    oi_now = float(arr[-1].get("sumOpenInterest", 0.0) or 0.0)
                    oi_prev = float(arr[-2].get("sumOpenInterest", 0.0) or 0.0)
                    if oi_now > 0:
                        out["open_interest_btc"] = round(oi_now, 2)
                    if oi_prev > 0 and oi_now > 0:
                        out["oi_change_15m_pct"] = round(((oi_now - oi_prev) / oi_prev) * 100.0, 3)
        except Exception as e:
            logger.debug(f"MICRO-RADAR | openInterestHist failed: {e}")

        if out["open_interest_btc"] is None:
            try:
                r = await client.get("https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT", timeout=8.0)
                if r.status_code == 200 and r.json().get("openInterest"):
                    out["open_interest_btc"] = round(float(r.json()["openInterest"]), 2)
            except Exception:
                pass

    async def _klines():
        try:
            r = await client.get(
                "https://api.binance.com/api/v3/klines?symbol=BTCUSDC&interval=15m&limit=5",
                timeout=8.0,
            )
            if r.status_code == 200:
                ks = r.json()
                if isinstance(ks, list) and len(ks) >= 5:
                    cur_close = float(ks[-1][4])
                    prev_15m = float(ks[-2][4])
                    prev_1h = float(ks[-5][4])
                    if not out["btc_price"] and cur_close > 0:
                        out["btc_price"] = round(cur_close, 2)
                    if prev_15m > 0:
                        out["btc_ret_15m_pct"] = round(((cur_close - prev_15m) / prev_15m) * 100.0, 3)
                    if prev_1h > 0:
                        out["btc_ret_1h_pct"] = round(((cur_close - prev_1h) / prev_1h) * 100.0, 3)
        except Exception as e:
            logger.debug(f"MICRO-RADAR | BTC klines failed: {e}")

    async def _taker_ratio():
        try:
            r = await client.get(
                "https://fapi.binance.com/futures/data/takerlongshortRatio?symbol=BTCUSDT&period=5m&limit=2",
                timeout=8.0,
            )
            if r.status_code == 200:
                arr = r.json()
                if isinstance(arr, list) and arr:
                    val = float(arr[-1].get("buySellRatio", 1.0) or 1.0)
                    out["taker_buy_sell_ratio"] = round(val, 3)
        except Exception as e:
            logger.debug(f"MICRO-RADAR | takerlongshortRatio failed: {e}")

    async def _spot_obi():
        try:
            r = await client.get(
                "https://api.binance.com/api/v3/depth?symbol=BTCUSDC&limit=20",
                timeout=8.0,
            )
            if r.status_code == 200:
                d = r.json()
                bid_vol = sum(float(b[1]) for b in d.get("bids", []))
                ask_vol = sum(float(a[1]) for a in d.get("asks", []))
                tot = bid_vol + ask_vol
                if tot > 0:
                    out["spot_obi"] = round((bid_vol - ask_vol) / tot, 3)
        except Exception as e:
            logger.debug(f"MICRO-RADAR | spot depth failed: {e}")

    await asyncio.gather(_prem(), _oi_hist(), _klines(), _taker_ratio(), _spot_obi())
    return out


async def _fetch_macro_calendar_events(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    """
    Fetch high-impact USD macroeconomic events (CPI, FOMC, NFP, PCE, GDP, PPI)
    from ForexFactory's free weekly JSON feed, cached for 6 hours.
    """
    now = time.time()
    if _MACRO_CACHE["events"] and (now - _MACRO_CACHE["fetched_at"]) < 21600:
        return _MACRO_CACHE["events"]

    try:
        resp = await client.get(
            "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
            headers={"User-Agent": "VinBotMicroRadar/2.0"},
            timeout=10.0,
        )
        if resp.status_code == 200:
            raw = resp.json()
            filtered: List[Dict[str, Any]] = []
            if isinstance(raw, list):
                for ev in raw:
                    if str(ev.get("country", "")).upper() != "USD":
                        continue
                    impact = str(ev.get("impact", "")).lower()
                    title = str(ev.get("title", "")).strip()
                    t_low = title.lower()
                    if impact == "high" or any(k in t_low for k in MACRO_KEYWORDS):
                        date_str = str(ev.get("date", "")).strip()
                        try:
                            dt = datetime.fromisoformat(date_str)
                            dt_utc = dt.astimezone(timezone.utc)
                            filtered.append({
                                "title": title,
                                "impact": "HIGH" if impact == "high" else "MEDIUM",
                                "utc_ts": dt_utc.timestamp(),
                                "time_col": dt_utc.astimezone(COL_TZ).strftime("%Y-%m-%d %H:%M COL"),
                                "forecast": str(ev.get("forecast", "") or ""),
                                "previous": str(ev.get("previous", "") or ""),
                            })
                        except Exception:
                            continue
            filtered.sort(key=lambda x: x["utc_ts"])
            _MACRO_CACHE["events"] = filtered
            _MACRO_CACHE["fetched_at"] = now
            return filtered
    except Exception as e:
        logger.debug(f"MICRO-RADAR | Macro calendar fetch failed: {e}")

    return _MACRO_CACHE.get("events", [])


def _evaluate_microstructure_and_calendar(
    micro: Dict[str, Optional[float]],
    macro_events: List[Dict[str, Any]],
    fg_val: Optional[int],
    fg_label: Optional[str],
) -> Dict[str, Any]:
    """
    Pure quantitative crash-risk scoring (0-100) from real-time microstructure
    and USD macro event windows — zero lagging RSS headlines.
    """
    score = 0
    signals: List[Dict[str, Any]] = []
    now_ts = datetime.now(timezone.utc).timestamp()

    ret_15m = micro.get("btc_ret_15m_pct")
    ret_1h = micro.get("btc_ret_1h_pct")
    taker_r = micro.get("taker_buy_sell_ratio")
    oi_chg = micro.get("oi_change_15m_pct")
    funding = micro.get("funding_rate_pct")
    obi = micro.get("spot_obi")

    # 1. BTC Rapid Price Shock (15m & 1h)
    if ret_15m is not None:
        if ret_15m <= -1.5:
            score += 45
            signals.append({"source": "BTC 15m", "title": f"Caída rápida BTC 15m: {ret_15m:+.2f}% (Flash Dump)", "impact": "BEARISH", "link": ""})
        elif ret_15m <= -0.8:
            score += 25
            signals.append({"source": "BTC 15m", "title": f"Presión bajista BTC 15m: {ret_15m:+.2f}%", "impact": "BEARISH", "link": ""})
        elif ret_15m >= 0.8:
            signals.append({"source": "BTC 15m", "title": f"Impulso alcista BTC 15m: {ret_15m:+.2f}%", "impact": "BULLISH", "link": ""})
        else:
            signals.append({"source": "BTC 15m", "title": f"Variación BTC 15m estable: {ret_15m:+.2f}%", "impact": "NEUTRAL", "link": ""})

    if ret_1h is not None:
        if ret_1h <= -2.5:
            score += 35
            signals.append({"source": "BTC 1h", "title": f"Desplome horario BTC: {ret_1h:+.2f}% en 1h", "impact": "BEARISH", "link": ""})
        elif ret_1h <= -1.3:
            score += 20
            signals.append({"source": "BTC 1h", "title": f"Debilidad horaria BTC: {ret_1h:+.2f}% en 1h", "impact": "BEARISH", "link": ""})

    # 2. Futures Taker Sell Aggression (5m Buy/Sell Ratio)
    if taker_r is not None:
        if taker_r <= 0.55:
            score += 35
            signals.append({"source": "Futures Taker", "title": f"Venta agresiva extrema en Futuros (Buy/Sell={taker_r:.2f})", "impact": "BEARISH", "link": ""})
        elif taker_r <= 0.72:
            score += 20
            signals.append({"source": "Futures Taker", "title": f"Presión vendedora en Futuros (Buy/Sell={taker_r:.2f})", "impact": "BEARISH", "link": ""})
        elif taker_r >= 1.35:
            signals.append({"source": "Futures Taker", "title": f"Compra agresiva en Futuros (Buy/Sell={taker_r:.2f})", "impact": "BULLISH", "link": ""})
        else:
            signals.append({"source": "Futures Taker", "title": f"Flujo Futuros equilibrado (Buy/Sell={taker_r:.2f})", "impact": "NEUTRAL", "link": ""})

    # 3. Open Interest Liquidations / Overleverage (15m delta)
    if oi_chg is not None:
        if oi_chg <= -1.5 and (ret_15m is not None and ret_15m < -0.3):
            score += 22
            signals.append({"source": "Open Interest", "title": f"Cascada de liquidaciones: OI {oi_chg:+.2f}% con BTC bajando", "impact": "BEARISH", "link": ""})
        elif oi_chg >= 2.0 and (funding is not None and funding >= 0.03):
            score += 18
            signals.append({"source": "Open Interest", "title": f"Sobreapalancamiento long: OI {oi_chg:+.2f}% + Funding {funding:+.4f}%", "impact": "BEARISH", "link": ""})

    # 4. Funding Rate Extremes
    if funding is not None:
        if funding >= 0.045:
            score += 15
            signals.append({"source": "Funding", "title": f"Funding BTC muy alto ({funding:+.4f}%) — riesgo de barrida long", "impact": "BEARISH", "link": ""})
        elif funding <= -0.025:
            score += 15
            signals.append({"source": "Funding", "title": f"Funding BTC muy negativo ({funding:+.4f}%) — pánico en derivados", "impact": "BEARISH", "link": ""})

    # 5. Spot Order Book Imbalance (Top-20 BTCUSDC)
    if obi is not None:
        if obi <= -0.55:
            score += 22
            signals.append({"source": "Spot OBI", "title": f"Muro vendedor masivo en Spot BTCUSDC (OBI={obi:+.2f})", "impact": "BEARISH", "link": ""})
        elif obi <= -0.35:
            score += 12
            signals.append({"source": "Spot OBI", "title": f"Presión Ask en libro Spot BTCUSDC (OBI={obi:+.2f})", "impact": "BEARISH", "link": ""})
        elif obi >= 0.35:
            signals.append({"source": "Spot OBI", "title": f"Soporte Bid fuerte en Spot BTCUSDC (OBI={obi:+.2f})", "impact": "BULLISH", "link": ""})

    # 6. USD High-Impact Macro Calendar Window (CPI / FOMC / NFP / PCE / GDP)
    upcoming_macro: Optional[Dict[str, Any]] = None
    in_danger_window = False
    for ev in macro_events:
        diff_min = (ev["utc_ts"] - now_ts) / 60.0
        if -25 <= diff_min <= 35:
            # Active macro release window!
            score += 45
            in_danger_window = True
            when_txt = f"en {int(round(diff_min))} min" if diff_min > 0 else f"hace {abs(int(round(diff_min)))} min"
            signals.insert(0, {
                "source": "Calendario USD",
                "title": f"⚠️ VENTANA MACRO ACTIVA: {ev['title']} ({when_txt} | {ev['time_col']})",
                "impact": "BEARISH",
                "link": "",
            })
            upcoming_macro = ev
            break
        elif 35 < diff_min <= 90 and upcoming_macro is None:
            score += 20
            signals.insert(0, {
                "source": "Calendario USD",
                "title": f"⏳ Próximo evento macro en {int(round(diff_min))} min: {ev['title']} ({ev['time_col']})",
                "impact": "BEARISH",
                "link": "",
            })
            upcoming_macro = ev
        elif diff_min > 90 and upcoming_macro is None:
            upcoming_macro = ev

    if upcoming_macro and not in_danger_window and ((upcoming_macro["utc_ts"] - now_ts) / 60.0) > 90:
        hrs = (upcoming_macro["utc_ts"] - now_ts) / 3600.0
        signals.append({
            "source": "Calendario USD",
            "title": f"Próximo evento macro USD (en {hrs:.1f}h): {upcoming_macro['title']} ({upcoming_macro['time_col']})",
            "impact": "NEUTRAL",
            "link": "",
        })

    score = max(0, min(100, int(round(score))))
    if score >= 70:
        risk_level = "CRITICAL"
    elif score >= 50:
        risk_level = "HIGH"
    elif score >= 25:
        risk_level = "MEDIUM"
    else:
        risk_level = "LOW"

    r15_s = f"{ret_15m:+.2f}%" if ret_15m is not None else "N/D"
    r1h_s = f"{ret_1h:+.2f}%" if ret_1h is not None else "N/D"
    tk_s = f"{taker_r:.2f}" if taker_r is not None else "N/D"
    obi_s = f"{obi:+.2f}" if obi is not None else "N/D"
    macro_s = f" | Macro: {upcoming_macro['title']} ({upcoming_macro['time_col']})" if upcoming_macro else " | Sin eventos macro USD cercanos"

    summary_es = (
        f"Microestructura en vivo: BTC 15m {r15_s}, 1h {r1h_s}, Taker Buy/Sell {tk_s}, Spot OBI {obi_s}"
        f"{macro_s}."
    )
    if risk_level in ("HIGH", "CRITICAL"):
        summary_es += " Alerta real de volatilidad/liquidaciones detectada (modo observación)."
    elif risk_level == "MEDIUM":
        summary_es += " Precaución moderada en flujo de órdenes o proximidad macro."
    else:
        summary_es += " Flujo de mercado y calendario macro en calma."

    # Keep bearish alerts first
    order = {"BEARISH": 0, "NEUTRAL": 1, "BULLISH": 2}
    signals.sort(key=lambda x: order.get(x["impact"], 1))

    return {
        "risk_level": risk_level,
        "crash_risk_score": score,
        "summary_es": summary_es,
        "top_headlines": signals[:6],
        "ai_engine": "microstructure_calendar_v2",
    }


async def _persist_radar_event_async(record: Dict[str, Any]) -> None:
    """Persist using the app's managed aiosqlite connection (avoids WAL lock/disk I/O conflicts)."""
    if db.connection is not None:
        await db.connection.execute(
            """
            INSERT INTO news_risk_events
                (risk_level, crash_risk_score, would_veto, btc_price,
                 fear_greed_value, fear_greed_label, funding_rate, open_interest,
                 ai_engine, summary_es, headlines_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["risk_level"],
                int(record["crash_risk_score"]),
                int(record["would_veto"]),
                float(record.get("btc_price") or 0.0),
                record.get("fear_greed_value"),
                record.get("fear_greed_label"),
                record.get("funding_rate"),
                record.get("open_interest"),
                record.get("ai_engine", "microstructure_calendar_v2"),
                record["summary_es"],
                json.dumps(record.get("headlines", []), ensure_ascii=False),
            ),
        )
        await db.connection.commit()
        return

    def _sync_write():
        conn = sqlite3.connect(_get_classic_db_path(), timeout=15.0)
        try:
            conn.execute("PRAGMA busy_timeout=10000;")
            conn.execute(
                """
                INSERT INTO news_risk_events
                    (risk_level, crash_risk_score, would_veto, btc_price,
                     fear_greed_value, fear_greed_label, funding_rate, open_interest,
                     ai_engine, summary_es, headlines_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["risk_level"],
                    int(record["crash_risk_score"]),
                    int(record["would_veto"]),
                    float(record.get("btc_price") or 0.0),
                    record.get("fear_greed_value"),
                    record.get("fear_greed_label"),
                    record.get("funding_rate"),
                    record.get("open_interest"),
                    record.get("ai_engine", "microstructure_calendar_v2"),
                    record["summary_es"],
                    json.dumps(record.get("headlines", []), ensure_ascii=False),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    await asyncio.to_thread(_sync_write)


async def run_news_radar_scan(ollama_timeout: float = 15.0) -> Dict[str, Any]:
    """
    Fast (<2s) Microstructure + USD Macro Calendar crash-risk radar (v2).
    Runs in shadow / informative mode and persists every scan to SQLite + bot.log
    for forward-return accuracy evaluation.
    """
    async with httpx.AsyncClient() as client:
        micro, macro_events, (fg_val, fg_label) = await asyncio.gather(
            _fetch_btc_microstructure(client),
            _fetch_macro_calendar_events(client),
            _fetch_fear_greed(client),
        )

    evaluation = _evaluate_microstructure_and_calendar(
        micro=micro,
        macro_events=macro_events,
        fg_val=fg_val,
        fg_label=fg_label,
    )

    risk_level = evaluation["risk_level"]
    score = int(evaluation["crash_risk_score"])
    would_veto = 1 if (score >= 50 or risk_level in ("HIGH", "CRITICAL")) else 0

    record = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "timestamp_col": datetime.now(COL_TZ).strftime("%Y-%m-%d %H:%M COL"),
        "risk_level": risk_level,
        "crash_risk_score": score,
        "would_veto": would_veto,
        "btc_price": micro.get("btc_price") or 0.0,
        "fear_greed_value": fg_val,
        "fear_greed_label": fg_label,
        "funding_rate": micro.get("funding_rate_pct"),
        "open_interest": micro.get("open_interest_btc"),
        "ai_engine": evaluation["ai_engine"],
        "summary_es": evaluation["summary_es"],
        "headlines": evaluation["top_headlines"],
        "mode": "SHADOW_INFORMATIVE",
    }

    await _persist_radar_event_async(record)

    # Atomically write shared microstructure snapshot for both Classic and Scalper Profit Runner
    upside_score_btc = 0
    try:
        from app.services.ml.upside_radar import upside_radar
        upside_score_btc, _ = upside_radar.get_upside_surge_score("BTCUSDC", obi=float(micro.get("spot_obi") or 0.0))
    except Exception:
        pass

    try:
        snap_payload = {
            "timestamp": record["timestamp"],
            "risk_level": risk_level,
            "crash_risk_score": score,
            "upside_surge_score": upside_score_btc,
            "would_veto": would_veto,
            "btc_price": record["btc_price"],
            "btc_ret_15m_pct": micro.get("btc_ret_15m_pct"),
            "btc_ret_1h_pct": micro.get("btc_ret_1h_pct"),
            "taker_buy_sell_ratio": micro.get("taker_buy_sell_ratio"),
            "spot_obi": micro.get("spot_obi"),
            "oi_change_15m_pct": micro.get("oi_change_15m_pct"),
            "funding_rate": micro.get("funding_rate_pct"),
        }
        tmp_snap = "data/radar_micro_snapshot.json.tmp"
        with open(tmp_snap, "w", encoding="utf-8") as sf:
            json.dump(snap_payload, sf)
        os.replace(tmp_snap, "data/radar_micro_snapshot.json")
    except Exception as se:
        logger.debug(f"MICRO-RADAR | Could not write shared snapshot: {se}")

    # Persist structured ML microstructure sample and auto-label +30m forward return on older samples
    if db.connection is not None and (record["btc_price"] or 0.0) > 0:
        try:
            macro_danger = 1 if any("VENTANA MACRO ACTIVA" in str(h.get("title", "")) for h in evaluation.get("top_headlines", [])) else 0
            await db.connection.execute(
                """
                INSERT INTO radar_ml_samples
                    (btc_price, btc_ret_15m_pct, btc_ret_1h_pct, taker_buy_sell_ratio,
                     spot_obi, oi_change_15m_pct, funding_rate, crash_risk_score,
                     upside_surge_score, macro_danger)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    float(record["btc_price"]),
                    micro.get("btc_ret_15m_pct"),
                    micro.get("btc_ret_1h_pct"),
                    micro.get("taker_buy_sell_ratio"),
                    micro.get("spot_obi"),
                    micro.get("oi_change_15m_pct"),
                    micro.get("funding_rate_pct"),
                    int(score),
                    int(upside_score_btc),
                    int(macro_danger),
                ),
            )
            # Auto-label samples from ~30 minutes ago (27-40 min window) with real forward BTC return
            await db.connection.execute(
                """
                UPDATE radar_ml_samples
                SET fwd_ret_30m_pct = ROUND(((? - btc_price) / btc_price) * 100.0, 4)
                WHERE fwd_ret_30m_pct IS NULL
                  AND btc_price > 0
                  AND timestamp <= datetime('now', '-27 minutes')
                  AND timestamp >= datetime('now', '-45 minutes')
                """,
                (float(record["btc_price"]),),
            )
            await db.connection.commit()
        except Exception as ml_err:
            logger.debug(f"MICRO-RADAR | Could not persist radar_ml_samples: {ml_err}")

    emoji = {"LOW": "🟢", "MEDIUM": "🟡", "HIGH": "🟠", "CRITICAL": "🔴"}.get(risk_level, "⚪")
    veto_str = "YES (bloquearía compras)" if would_veto else "NO"
    logger.info(
        f"[MICRO-RADAR v2] {emoji} {risk_level} (score={score}/100) | MODE=SHADOW | would_veto={veto_str} | "
        f"BTC=${record['btc_price']:,.2f} (15m={micro.get('btc_ret_15m_pct')}% 1h={micro.get('btc_ret_1h_pct')}%) | "
        f"Taker={micro.get('taker_buy_sell_ratio')} | OBI={micro.get('spot_obi')} | "
        f"Funding={record['funding_rate']}% | OI_15m={micro.get('oi_change_15m_pct')}%"
    )
    return record


async def get_news_radar_overview(limit: int = 20) -> Dict[str, Any]:
    """Return latest radar scan, recent history, and v2 shadow-veto evaluation metrics via shared aiosqlite."""
    if db.connection is None:
        return {"mode": "SHADOW_INFORMATIVE", "latest": None, "history": [], "stats": {}}

    cur = await db.connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='news_risk_events'"
    )
    tbl = await cur.fetchone()
    if not tbl:
        return {"mode": "SHADOW_INFORMATIVE", "latest": None, "history": [], "stats": {}}

    cur = await db.connection.execute(
        """
        SELECT id, timestamp, risk_level, crash_risk_score, would_veto, btc_price,
               fear_greed_value, fear_greed_label, funding_rate, open_interest,
               ai_engine, summary_es, headlines_json
        FROM news_risk_events
        ORDER BY id DESC
        LIMIT ?
        """,
        (limit,),
    )
    rows = await cur.fetchall()

    # Track v2 stats separately so old RSS heuristic noise doesn't pollute v2 evaluation
    cur = await db.connection.execute(
        """
        SELECT COUNT(*) AS total_scans,
               SUM(CASE WHEN would_veto = 1 THEN 1 ELSE 0 END) AS shadow_vetos,
               AVG(crash_risk_score) AS avg_score
        FROM news_risk_events
        WHERE ai_engine = 'microstructure_calendar_v2'
        """
    )
    agg = await cur.fetchone()

    shadow_eval = {"evaluated": 0, "btc_dropped_after": 0}
    if rows and rows[0][5] and float(rows[0][5]) > 0:
        latest_btc = float(rows[0][5])
        cur = await db.connection.execute(
            """
            SELECT btc_price FROM news_risk_events
            WHERE ai_engine = 'microstructure_calendar_v2'
              AND would_veto = 1 AND btc_price > 0
              AND timestamp <= datetime('now', '-45 minutes')
            ORDER BY id DESC LIMIT 30
            """
        )
        veto_rows = await cur.fetchall()
        for vr in veto_rows:
            shadow_eval["evaluated"] += 1
            if latest_btc < float(vr[0]):
                shadow_eval["btc_dropped_after"] += 1

    history: List[Dict[str, Any]] = []
    latest: Optional[Dict[str, Any]] = None
    for idx, r in enumerate(rows):
        ts_str = str(r[1] or "")
        ts_col = ts_str
        try:
            dt_utc = datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            ts_col = dt_utc.astimezone(COL_TZ).strftime("%Y-%m-%d %H:%M COL")
        except Exception:
            pass

        item = {
            "id": r[0],
            "timestamp": ts_str,
            "timestamp_col": ts_col,
            "risk_level": r[2],
            "crash_risk_score": int(r[3] or 0),
            "would_veto": bool(r[4]),
            "btc_price": float(r[5] or 0.0),
            "fear_greed_value": r[6],
            "fear_greed_label": r[7],
            "funding_rate": r[8],
            "open_interest": r[9],
            "ai_engine": r[10],
            "summary_es": r[11],
        }
        if idx == 0:
            try:
                item["headlines"] = json.loads(r[12] or "[]")
            except Exception:
                item["headlines"] = []
            latest = item
        history.append(item)

    return {
        "mode": "SHADOW_INFORMATIVE",
        "latest": latest,
        "history": history,
        "stats": {
            "total_scans": int(agg[0] or 0) if agg else 0,
            "shadow_vetos": int(agg[1] or 0) if agg else 0,
            "avg_score": round(float(agg[2] or 0.0), 1) if agg else 0.0,
            "shadow_evaluated": shadow_eval["evaluated"],
            "shadow_hits": shadow_eval["btc_dropped_after"],
        },
    }
