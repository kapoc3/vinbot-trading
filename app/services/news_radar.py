import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.core.config import get_settings
from app.core.database import db
from app.services.ai_chat_service import ai_chat_service

logger = logging.getLogger(__name__)
settings = get_settings()

COL_TZ = timezone(timedelta(hours=-5))

RSS_FEEDS: List[Tuple[str, str]] = [
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("Decrypt", "https://decrypt.co/feed"),
]

# High-severity bearish/crash keywords for deterministic fallback & enrichment
CRITICAL_KEYWORDS = [
    "hack", "hacked", "exploit", "exploited", "drained", "insolvent", "insolvency",
    "bankrupt", "bankruptcy", "halts withdrawals", "pauses withdrawals", "depeg", "de-peg",
    "sec sues", "doj charges", "indicted", "arrested", "collapse", "flash crash",
    "liquidation cascade", "black swan", "emergency rate", "war escalates",
]
BEARISH_KEYWORDS = [
    "crash", "plunge", "plunges", "dump", "dumps", "sell-off", "selloff", "tumbles",
    "drops", "slumps", "slides", "liquidated", "liquidations", "outflows", "etf outflow",
    "hawkish", "inflation hotter", "cpi hotter", "tariff", "tariffs", "lawsuit",
    "investigation", "crackdown", "ban", "banned", "bearish", "fud", "panic", "fear",
    "warning", "recession", "downturn",
]
BULLISH_KEYWORDS = [
    "rally", "rallies", "surges", "soars", "breakout", "all-time high", "ath",
    "etf inflow", "inflows", "approved", "approval", "adoption", "rate cut",
    "dovish", "bullish", "institutional buying", "treasury buys", "rebound",
]


def _get_classic_db_path() -> str:
    for candidate in ("data/vinbot_classic.db", "/app/data/vinbot_classic.db"):
        if os.path.exists(candidate):
            return candidate
    return "data/vinbot_classic.db"


def _strip_tags(text: str) -> str:
    clean = re.sub(r"<[^>]+>", " ", text or "")
    clean = html.unescape(clean)
    return re.sub(r"\s+", " ", clean).strip()


def _parse_rss_xml(xml_text: str, source_name: str, max_items: int = 5) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return items

    # RSS 2.0 <item>
    for item in root.findall(".//item")[:max_items]:
        title = _strip_tags(item.findtext("title") or "")
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        if title:
            items.append({
                "source": source_name,
                "title": title[:220],
                "link": link,
                "published": pub[:40],
            })

    if items:
        return items

    # Atom <entry>
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    for entry in root.findall(".//atom:entry", ns)[:max_items]:
        title = _strip_tags(entry.findtext("atom:title", default="", namespaces=ns))
        link_el = entry.find("atom:link", ns)
        link = link_el.attrib.get("href", "").strip() if link_el is not None else ""
        pub = (entry.findtext("atom:updated", default="", namespaces=ns) or "").strip()
        if title:
            items.append({
                "source": source_name,
                "title": title[:220],
                "link": link,
                "published": pub[:40],
            })
    return items


async def _fetch_rss_headlines(client: httpx.AsyncClient) -> List[Dict[str, str]]:
    headers = {"User-Agent": "VinBotNewsRadar/1.0 (+https://github.com/kapoc3/vinbot-trading)"}

    async def _one(name: str, url: str) -> List[Dict[str, str]]:
        try:
            resp = await client.get(url, headers=headers, timeout=12.0, follow_redirects=True)
            if resp.status_code == 200 and resp.text:
                return _parse_rss_xml(resp.text, name, max_items=5)
        except Exception as e:
            logger.debug(f"NEWS-RADAR | RSS fetch failed for {name}: {e}")
        return []

    results = await asyncio.gather(*[_one(n, u) for n, u in RSS_FEEDS])
    seen = set()
    merged: List[Dict[str, str]] = []
    for batch in results:
        for h in batch:
            key = h["title"].lower()[:70]
            if key not in seen:
                seen.add(key)
                merged.append(h)
    return merged[:15]


async def _fetch_fear_greed(client: httpx.AsyncClient) -> Tuple[Optional[int], Optional[str]]:
    try:
        resp = await client.get("https://api.alternative.me/fng/?limit=1", timeout=10.0)
        if resp.status_code == 200:
            data = resp.json().get("data", [])
            if data:
                val = int(data[0].get("value", 50))
                lbl = str(data[0].get("value_classification", "Neutral"))
                return val, lbl
    except Exception as e:
        logger.debug(f"NEWS-RADAR | Fear & Greed fetch failed: {e}")
    return None, None


async def _fetch_binance_derivatives(client: httpx.AsyncClient) -> Dict[str, Optional[float]]:
    out: Dict[str, Optional[float]] = {
        "btc_price": None,
        "funding_rate_pct": None,
        "open_interest_btc": None,
    }
    try:
        prem_resp = await client.get(
            "https://fapi.binance.com/fapi/v1/premiumIndex?symbol=BTCUSDT",
            timeout=10.0,
        )
        if prem_resp.status_code == 200:
            d = prem_resp.json()
            if d.get("markPrice"):
                out["btc_price"] = round(float(d["markPrice"]), 2)
            if d.get("lastFundingRate") is not None:
                # Convert decimal (e.g. 0.0001) to percentage (0.01%)
                out["funding_rate_pct"] = round(float(d["lastFundingRate"]) * 100.0, 5)
    except Exception as e:
        logger.debug(f"NEWS-RADAR | Binance premiumIndex fetch failed: {e}")

    try:
        oi_resp = await client.get(
            "https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT",
            timeout=10.0,
        )
        if oi_resp.status_code == 200:
            d = oi_resp.json()
            if d.get("openInterest"):
                out["open_interest_btc"] = round(float(d["openInterest"]), 2)
    except Exception as e:
        logger.debug(f"NEWS-RADAR | Binance openInterest fetch failed: {e}")

    # Fallback BTC spot price if fapi was unreachable
    if not out["btc_price"]:
        try:
            spot_resp = await client.get(
                "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDC",
                timeout=8.0,
            )
            if spot_resp.status_code == 200:
                out["btc_price"] = round(float(spot_resp.json().get("price", 0.0)), 2)
        except Exception:
            pass

    return out


def _heuristic_evaluate(
    headlines: List[Dict[str, str]],
    fg_val: Optional[int],
    fg_label: Optional[str],
    funding_pct: Optional[float],
    btc_price: Optional[float],
) -> Dict[str, Any]:
    score = 22  # Calm baseline
    analyzed_headlines: List[Dict[str, Any]] = []
    crit_hits = 0
    bear_hits = 0
    bull_hits = 0

    for h in headlines:
        t_low = h["title"].lower()
        impact = "NEUTRAL"
        if any(k in t_low for k in CRITICAL_KEYWORDS):
            impact = "BEARISH"
            crit_hits += 1
            score += 22
        elif any(k in t_low for k in BEARISH_KEYWORDS):
            impact = "BEARISH"
            bear_hits += 1
            score += 7
        elif any(k in t_low for k in BULLISH_KEYWORDS):
            impact = "BULLISH"
            bull_hits += 1
            score -= 4

        analyzed_headlines.append({
            "source": h["source"],
            "title": h["title"],
            "link": h.get("link", ""),
            "impact": impact,
        })

    # Fear & Greed adjustment
    if fg_val is not None:
        if fg_val <= 15:
            score += 18
        elif fg_val <= 25:
            score += 10
        elif fg_val >= 82:
            score += 8  # Euphoria/leverage flush risk

    # Funding rate extreme adjustment
    if funding_pct is not None:
        if funding_pct >= 0.05:
            score += 14  # Overleveraged longs -> flush risk
        elif funding_pct <= -0.03:
            score += 10  # Heavy shorting / panic

    score = max(0, min(100, int(round(score))))
    if score >= 80:
        risk_level = "CRITICAL"
    elif score >= 65:
        risk_level = "HIGH"
    elif score >= 40:
        risk_level = "MEDIUM"
    else:
        risk_level = "LOW"

    fg_txt = f"Fear & Greed en {fg_val} ({fg_label})" if fg_val is not None else "Fear & Greed no disponible"
    fund_txt = f"Funding BTC {funding_pct:+.4f}%" if funding_pct is not None else "Funding no disponible"
    summary_es = (
        f"Evaluación heurística sobre {len(headlines)} titulares ({crit_hits} críticos, "
        f"{bear_hits} bajistas, {bull_hits} alcistas). {fg_txt} y {fund_txt}."
    )
    if risk_level in ("HIGH", "CRITICAL"):
        summary_es += " Se detectan catalizadores elevados de volatilidad bajista (modo observación)."
    elif risk_level == "MEDIUM":
        summary_es += " Entorno cauteloso con señales mixtas; sin pánico sistémico confirmado."
    else:
        summary_es += " Sin eventos críticos de mercado detectados en las últimas noticias."

    # Sort bearish first for visibility
    order = {"BEARISH": 0, "NEUTRAL": 1, "BULLISH": 2}
    analyzed_headlines.sort(key=lambda x: order.get(x["impact"], 1))

    return {
        "risk_level": risk_level,
        "crash_risk_score": score,
        "summary_es": summary_es,
        "top_headlines": analyzed_headlines[:6],
        "ai_engine": "heuristic_fallback",
    }


async def _evaluate_with_ollama(
    headlines: List[Dict[str, str]],
    fg_val: Optional[int],
    fg_label: Optional[str],
    funding_pct: Optional[float],
    oi_btc: Optional[float],
    btc_price: Optional[float],
    timeout_seconds: float = 35.0,
) -> Optional[Dict[str, Any]]:
    try:
        base_url = await ai_chat_service._resolve_base_url()
        if not base_url:
            return None

        headlines_block = "\n".join(
            f"- [{h['source']}] {h['title']}" for h in headlines[:10]
        ) or "- Sin titulares disponibles"

        prompt = (
            "Eres un analista institucional de riesgo cripto para un bot de trading en Binance Spot.\n"
            "Evalúa si existe riesgo INMINENTE de caída fuerte (crash / liquidaciones / cisne negro) "
            "en BTC y altcoins durante las próximas 1-6 horas.\n\n"
            f"DATOS EN VIVO:\n"
            f"- Precio BTC: ${btc_price if btc_price else 'N/A'}\n"
            f"- Crypto Fear & Greed Index: {fg_val} ({fg_label})\n"
            f"- Binance BTC Perpetual Funding Rate: {funding_pct if funding_pct is not None else 'N/A'}%\n"
            f"- Binance BTC Open Interest: {oi_btc if oi_btc is not None else 'N/A'} BTC\n\n"
            f"TITULARES RECIENTES:\n{headlines_block}\n\n"
            "Responde ÚNICAMENTE con un objeto JSON válido con exactamente estas claves:\n"
            "{\n"
            '  "risk_level": "LOW" | "MEDIUM" | "HIGH" | "CRITICAL",\n'
            '  "crash_risk_score": entero entre 0 y 100,\n'
            '  "summary_es": "Resumen profesional en español de 2 frases explicando el riesgo actual.",\n'
            '  "top_headlines": [\n'
            '    {"source": "nombre", "title": "resumen corto en español", "impact": "BEARISH" | "NEUTRAL" | "BULLISH"}\n'
            "  ]\n"
            "}\n"
            "Reglas: usa HIGH (>=65) o CRITICAL (>=80) solo ante noticias graves reales. Máximo 4 top_headlines.\n"
        )

        payload = {
            "model": settings.OLLAMA_MODEL,
            "messages": [
                {"role": "system", "content": "Responde solo con JSON válido, sin texto adicional."},
                {"role": "user", "content": prompt},
            ],
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.1, "num_predict": 260},
        }

        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            resp = await client.post(f"{base_url}/api/chat", json=payload)
            if resp.status_code != 200:
                return None
            raw_content = resp.json().get("message", {}).get("content", "").strip()
            if not raw_content:
                return None

        # Strip optional markdown code fences
        if raw_content.startswith("```"):
            raw_content = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_content, flags=re.DOTALL).strip()

        parsed = json.loads(raw_content)
        risk_level = str(parsed.get("risk_level", "LOW")).upper().strip()
        if risk_level not in ("LOW", "MEDIUM", "HIGH", "CRITICAL"):
            risk_level = "LOW"

        score = int(round(float(parsed.get("crash_risk_score", 25))))
        score = max(0, min(100, score))
        summary_es = str(parsed.get("summary_es", "")).strip()
        if not summary_es:
            return None

        # Map original links back by source when possible
        source_links: Dict[str, List[str]] = {}
        for h in headlines:
            source_links.setdefault(h["source"].lower(), []).append(h.get("link", ""))

        top_out: List[Dict[str, Any]] = []
        raw_top = parsed.get("top_headlines", [])
        if isinstance(raw_top, list):
            for idx, item in enumerate(raw_top[:6]):
                if not isinstance(item, dict):
                    continue
                src = str(item.get("source", "Crypto")).strip()
                ttl = str(item.get("title", "")).strip()
                imp = str(item.get("impact", "NEUTRAL")).upper().strip()
                if imp not in ("BEARISH", "NEUTRAL", "BULLISH"):
                    imp = "NEUTRAL"
                if ttl:
                    links = source_links.get(src.lower(), [])
                    link = links[0] if links else (headlines[idx].get("link", "") if idx < len(headlines) else "")
                    top_out.append({
                        "source": src,
                        "title": ttl[:220],
                        "link": link,
                        "impact": imp,
                    })

        return {
            "risk_level": risk_level,
            "crash_risk_score": score,
            "summary_es": summary_es[:600],
            "top_headlines": top_out or [
                {"source": h["source"], "title": h["title"], "link": h.get("link", ""), "impact": "NEUTRAL"}
                for h in headlines[:5]
            ],
            "ai_engine": f"ollama:{settings.OLLAMA_MODEL}",
        }
    except Exception as e:
        logger.warning(f"NEWS-RADAR | Ollama evaluation skipped, using heuristic fallback: {type(e).__name__}: {e}")
        return None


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
                record.get("ai_engine", "heuristic"),
                record["summary_es"],
                json.dumps(record.get("headlines", []), ensure_ascii=False),
            ),
        )
        await db.connection.commit()
        return

    # Fallback if called outside FastAPI lifespan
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
                    record.get("ai_engine", "heuristic"),
                    record["summary_es"],
                    json.dumps(record.get("headlines", []), ensure_ascii=False),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    await asyncio.to_thread(_sync_write)


async def run_news_radar_scan(ollama_timeout: float = 35.0) -> Dict[str, Any]:
    """
    Fetch live crypto news + Fear & Greed + Binance Futures derivatives,
    score crash risk with Ollama (or deterministic fallback), log in shadow mode,
    and persist to SQLite for later shield accuracy evaluation.
    """
    async with httpx.AsyncClient() as client:
        headlines, (fg_val, fg_label), derivs = await asyncio.gather(
            _fetch_rss_headlines(client),
            _fetch_fear_greed(client),
            _fetch_binance_derivatives(client),
        )

    btc_price = derivs.get("btc_price")
    funding_pct = derivs.get("funding_rate_pct")
    oi_btc = derivs.get("open_interest_btc")

    evaluation = await _evaluate_with_ollama(
        headlines=headlines,
        fg_val=fg_val,
        fg_label=fg_label,
        funding_pct=funding_pct,
        oi_btc=oi_btc,
        btc_price=btc_price,
        timeout_seconds=ollama_timeout,
    )
    if evaluation is None:
        evaluation = _heuristic_evaluate(
            headlines=headlines,
            fg_val=fg_val,
            fg_label=fg_label,
            funding_pct=funding_pct,
            btc_price=btc_price,
        )

    risk_level = evaluation["risk_level"]
    score = int(evaluation["crash_risk_score"])
    would_veto = 1 if (score >= 65 or risk_level in ("HIGH", "CRITICAL")) else 0

    record = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "timestamp_col": datetime.now(COL_TZ).strftime("%Y-%m-%d %H:%M COL"),
        "risk_level": risk_level,
        "crash_risk_score": score,
        "would_veto": would_veto,
        "btc_price": btc_price or 0.0,
        "fear_greed_value": fg_val,
        "fear_greed_label": fg_label,
        "funding_rate": funding_pct,
        "open_interest": oi_btc,
        "ai_engine": evaluation["ai_engine"],
        "summary_es": evaluation["summary_es"],
        "headlines": evaluation["top_headlines"],
        "headlines_scanned": len(headlines),
        "mode": "SHADOW_INFORMATIVE",
    }

    await _persist_radar_event_async(record)

    emoji = {"LOW": "🟢", "MEDIUM": "🟡", "HIGH": "🟠", "CRITICAL": "🔴"}.get(risk_level, "⚪")
    veto_str = "YES (bloquearía compras)" if would_veto else "NO"
    logger.info(
        f"[NEWS-RADAR] {emoji} {risk_level} (score={score}/100) | MODE=SHADOW | would_veto={veto_str} | "
        f"BTC=${record['btc_price']:,.2f} | F&G={fg_val} ({fg_label}) | "
        f"Funding={funding_pct if funding_pct is not None else 'N/A'}% | "
        f"OI={oi_btc if oi_btc is not None else 'N/A'} BTC | Engine={record['ai_engine']} | "
        f"Summary={record['summary_es'][:140]}"
    )
    return record


def get_news_radar_overview(limit: int = 20) -> Dict[str, Any]:
    """Return latest radar scan, recent history, and shadow-veto evaluation metrics."""
    db_path = _get_classic_db_path()
    if not os.path.exists(db_path):
        return {"mode": "SHADOW_INFORMATIVE", "latest": None, "history": [], "stats": {}}

    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.row_factory = sqlite3.Row
    try:
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='news_risk_events'"
        ).fetchone()
        if not tbl:
            return {"mode": "SHADOW_INFORMATIVE", "latest": None, "history": [], "stats": {}}

        rows = conn.execute(
            """
            SELECT id, timestamp, risk_level, crash_risk_score, would_veto, btc_price,
                   fear_greed_value, fear_greed_label, funding_rate, open_interest,
                   ai_engine, summary_es, headlines_json
            FROM news_risk_events
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        agg = conn.execute(
            """
            SELECT COUNT(*) AS total_scans,
                   SUM(CASE WHEN would_veto = 1 THEN 1 ELSE 0 END) AS shadow_vetos,
                   AVG(crash_risk_score) AS avg_score
            FROM news_risk_events
            """
        ).fetchone()

        # Simple shadow evaluation: compare BTC price at past would_veto=1 events vs current BTC price
        shadow_eval = {"evaluated": 0, "btc_dropped_after": 0}
        if rows and rows[0]["btc_price"] and float(rows[0]["btc_price"]) > 0:
            latest_btc = float(rows[0]["btc_price"])
            veto_rows = conn.execute(
                """
                SELECT btc_price FROM news_risk_events
                WHERE would_veto = 1 AND btc_price > 0
                  AND timestamp <= datetime('now', '-45 minutes')
                ORDER BY id DESC LIMIT 30
                """
            ).fetchall()
            for vr in veto_rows:
                shadow_eval["evaluated"] += 1
                if latest_btc < float(vr["btc_price"]):
                    shadow_eval["btc_dropped_after"] += 1

        history: List[Dict[str, Any]] = []
        latest: Optional[Dict[str, Any]] = None
        for idx, r in enumerate(rows):
            ts_str = str(r["timestamp"] or "")
            ts_col = ts_str
            try:
                dt_utc = datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                ts_col = dt_utc.astimezone(COL_TZ).strftime("%Y-%m-%d %H:%M COL")
            except Exception:
                pass

            item = {
                "id": r["id"],
                "timestamp": ts_str,
                "timestamp_col": ts_col,
                "risk_level": r["risk_level"],
                "crash_risk_score": int(r["crash_risk_score"] or 0),
                "would_veto": bool(r["would_veto"]),
                "btc_price": float(r["btc_price"] or 0.0),
                "fear_greed_value": r["fear_greed_value"],
                "fear_greed_label": r["fear_greed_label"],
                "funding_rate": r["funding_rate"],
                "open_interest": r["open_interest"],
                "ai_engine": r["ai_engine"],
                "summary_es": r["summary_es"],
            }
            if idx == 0:
                try:
                    item["headlines"] = json.loads(r["headlines_json"] or "[]")
                except Exception:
                    item["headlines"] = []
                latest = item
            history.append(item)

        return {
            "mode": "SHADOW_INFORMATIVE",
            "latest": latest,
            "history": history,
            "stats": {
                "total_scans": int(agg["total_scans"] or 0) if agg else 0,
                "shadow_vetos": int(agg["shadow_vetos"] or 0) if agg else 0,
                "avg_score": round(float(agg["avg_score"] or 0.0), 1) if agg else 0.0,
                "shadow_evaluated": shadow_eval["evaluated"],
                "shadow_hits": shadow_eval["btc_dropped_after"],
            },
        }
    finally:
        conn.close()
