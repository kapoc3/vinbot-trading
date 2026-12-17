"""
Trained Upside Surge Radar (Profit Runner IA)
Combines a self-trained HistGradientBoostingClassifier (retrained every 12h on 5m klines)
with live Binance Futures/Spot microstructure from Radar v2 to score rally continuation
probability (0-100) when an open winning trade reaches a ceiling (TP / Strategy Sell / Divergence).
"""
import asyncio
import json
import logging
import os
import pickle
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.model_selection import TimeSeriesSplit

from app.core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

MODEL_PATH = os.path.join(settings.ML_MODEL_PATH, "upside_radar_model.pkl")
MICRO_SNAPSHOT_PATH = "data/radar_micro_snapshot.json"

FEATURE_NAMES = [
    "ret_1bar",
    "ret_3bar",
    "ret_6bar",
    "ret_12bar",
    "vol_ratio",
    "vol_zscore",
    "rsi_14",
    "macd_hist_slope",
    "close_pos_in_bar",
    "ema9_dist_ema21",
]


def _ema_series(arr: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (span + 1.0)
    out = np.empty_like(arr, dtype=float)
    out[0] = arr[0]
    for i in range(1, len(arr)):
        out[i] = alpha * arr[i] + (1.0 - alpha) * out[i - 1]
    return out


def _rsi_series(closes: np.ndarray, period: int = 14) -> np.ndarray:
    deltas = np.diff(closes, prepend=closes[0])
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_g = _ema_series(gains, period)
    avg_l = _ema_series(losses, period)
    rs = np.divide(avg_g, np.where(avg_l == 0, 1e-9, avg_l))
    return 100.0 - (100.0 / (1.0 + rs))


def extract_upside_features_matrix(
    closes: List[float],
    highs: List[float],
    lows: List[float],
    volumes: List[float],
) -> Optional[np.ndarray]:
    """Build (N, 10) scale-invariant momentum & volume feature matrix from 5m klines."""
    n = len(closes)
    if n < 35:
        return None

    c = np.asarray(closes, dtype=float)
    h = np.asarray(highs, dtype=float)
    l = np.asarray(lows, dtype=float)
    v = np.asarray(volumes, dtype=float)

    ema9 = _ema_series(c, 9)
    ema12 = _ema_series(c, 12)
    ema21 = _ema_series(c, 21)
    ema26 = _ema_series(c, 26)
    macd_line = ema12 - ema26
    macd_sig = _ema_series(macd_line, 9)
    macd_hist = macd_line - macd_sig
    rsi14 = _rsi_series(c, 14)

    feats = np.zeros((n, len(FEATURE_NAMES)), dtype=float)
    for i in range(20, n):
        p = c[i] if c[i] > 0 else 1e-9
        ret1 = ((c[i] - c[i - 1]) / max(c[i - 1], 1e-9)) * 100.0
        ret3 = ((c[i] - c[i - 3]) / max(c[i - 3], 1e-9)) * 100.0
        ret6 = ((c[i] - c[i - 6]) / max(c[i - 6], 1e-9)) * 100.0
        ret12 = ((c[i] - c[i - 12]) / max(c[i - 12], 1e-9)) * 100.0

        v_win = v[i - 19 : i + 1]
        v_mean = float(np.mean(v_win))
        v_std = float(np.std(v_win))
        v_ratio = v[i] / max(v_mean, 1e-9)
        v_z = (v[i] - v_mean) / max(v_std, 1e-9)

        mh_slope = ((macd_hist[i] - macd_hist[i - 1]) / p) * 1000.0
        bar_rng = max(h[i] - l[i], 1e-9)
        close_pos = (c[i] - l[i]) / bar_rng
        ema_dist = ((ema9[i] - ema21[i]) / max(ema21[i], 1e-9)) * 100.0

        feats[i] = [ret1, ret3, ret6, ret12, v_ratio, v_z, rsi14[i], mh_slope, close_pos, ema_dist]

    return feats


class UpsideSurgeRadar:
    """
    Hybrid ML + Microstructure Upside Continuation Scorer (0-100).
    Decides whether a trade hitting a ceiling (TP / Strategy Sell / Divergence)
    should exit immediately OR upgrade into a floor-locked Profit Runner.
    """

    def __init__(self):
        self.model: Optional[HistGradientBoostingClassifier] = None
        self.cv_accuracy: float = 0.0
        self.trained_at: str = ""
        self._micro_cache: Dict[str, Any] = {}
        self._micro_loaded_at: float = 0.0
        self._load_model()

    def _load_model(self) -> None:
        if os.path.exists(MODEL_PATH):
            try:
                with open(MODEL_PATH, "rb") as f:
                    payload = pickle.load(f)
                self.model = payload.get("model")
                self.cv_accuracy = float(payload.get("cv_accuracy", 0.0))
                self.trained_at = str(payload.get("trained_at", ""))
                logger.info(
                    f"PROFIT RUNNER ML | Loaded Upside Surge model (CV Acc: {self.cv_accuracy*100:.1f}%, trained: {self.trained_at})"
                )
            except Exception as e:
                logger.debug(f"PROFIT RUNNER ML | Could not load upside radar model: {e}")

    def _train_sync(
        self,
        closes: List[float],
        highs: List[float],
        lows: List[float],
        volumes: List[float],
        horizon: int = 6,
        up_pct: float = 0.45,
        down_pct: float = 0.35,
    ) -> Dict[str, Any]:
        feats = extract_upside_features_matrix(closes, highs, lows, volumes)
        if feats is None:
            return {"status": "skipped", "reason": "insufficient_bars"}

        n = len(closes)
        X_list: List[np.ndarray] = []
        y_list: List[int] = []

        # Label each bar i: 1 if price hits +up_pct before -down_pct within next `horizon` 5m bars (30m)
        for i in range(25, n - horizon):
            p0 = closes[i]
            if p0 <= 0:
                continue
            up_target = p0 * (1.0 + up_pct / 100.0)
            dn_target = p0 * (1.0 - down_pct / 100.0)
            label = 0
            for j in range(i + 1, i + 1 + horizon):
                if lows[j] <= dn_target:
                    label = 0
                    break
                if highs[j] >= up_target:
                    label = 1
                    break
            X_list.append(feats[i])
            y_list.append(label)

        if len(X_list) < 120 or len(set(y_list)) < 2:
            return {"status": "skipped", "reason": "insufficient_class_balance"}

        X = np.asarray(X_list, dtype=float)
        y = np.asarray(y_list, dtype=int)

        # Purged walk-forward CV
        tscv = TimeSeriesSplit(n_splits=4)
        accs: List[float] = []
        for tr_idx, va_idx in tscv.split(X):
            if len(tr_idx) <= horizon + 10:
                continue
            tr_purged = tr_idx[:-horizon]
            if len(set(y[tr_purged])) < 2:
                continue
            clf = HistGradientBoostingClassifier(
                max_iter=120, max_depth=4, learning_rate=0.06, min_samples_leaf=20, random_state=42
            )
            clf.fit(X[tr_purged], y[tr_purged])
            preds = clf.predict(X[va_idx])
            accs.append(float(np.mean(preds == y[va_idx])))

        cv_acc = float(np.mean(accs)) if accs else 0.5

        final_clf = HistGradientBoostingClassifier(
            max_iter=140, max_depth=4, learning_rate=0.06, min_samples_leaf=20, random_state=42
        )
        final_clf.fit(X, y)

        os.makedirs(os.path.dirname(MODEL_PATH), exist_ok=True)
        payload = {
            "model": final_clf,
            "feature_names": FEATURE_NAMES,
            "cv_accuracy": round(cv_acc, 4),
            "samples": len(y),
            "positive_rate": round(float(np.mean(y)), 4),
            "trained_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        }

        # Atomic save so Classic and Scalper never read partial pickle
        fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(MODEL_PATH), suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                pickle.dump(payload, f)
            os.replace(tmp_path, MODEL_PATH)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

        self.model = final_clf
        self.cv_accuracy = cv_acc
        self.trained_at = payload["trained_at"]
        return payload

    async def train_upside_model(self) -> Dict[str, Any]:
        """Fetch 1,000 live 5m BTCUSDC + ETHUSDC klines and train the Upside Surge Classifier."""
        try:
            from app.services.binance_client import binance_client

            all_c: List[float] = []
            all_h: List[float] = []
            all_l: List[float] = []
            all_v: List[float] = []

            # Train on BTCUSDC 5m (1000 bars ≈ 3.5 days of live regime microstructure)
            klines = await binance_client.request(
                "GET", "/api/v3/klines", params={"symbol": "BTCUSDC", "interval": "5m", "limit": 1000}, signed=False
            )
            if isinstance(klines, list) and len(klines) >= 150:
                for k in klines:
                    all_h.append(float(k[2]))
                    all_l.append(float(k[3]))
                    all_c.append(float(k[4]))
                    all_v.append(float(k[5]))

            res = await asyncio.to_thread(self._train_sync, all_c, all_h, all_l, all_v)
            if "cv_accuracy" in res:
                logger.info(
                    f"PROFIT RUNNER ML | Trained Upside Surge Radar: CV Acc={res['cv_accuracy']*100:.1f}% "
                    f"(samples={res['samples']}, surge_rate={res['positive_rate']*100:.1f}%)"
                )
            return res
        except Exception as e:
            logger.warning(f"PROFIT RUNNER ML | Training failed: {e}")
            return {"status": "error", "error": str(e)}

    def _read_micro_snapshot(self) -> Dict[str, Any]:
        """Read latest shared 5-minute Radar v2 microstructure snapshot (cached 20s in memory)."""
        now = time.time()
        if self._micro_cache and (now - self._micro_loaded_at) < 20.0:
            return self._micro_cache
        try:
            if os.path.exists(MICRO_SNAPSHOT_PATH):
                with open(MICRO_SNAPSHOT_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self._micro_cache = data
                    self._micro_loaded_at = now
                    return data
        except Exception:
            pass
        return self._micro_cache

    def get_upside_surge_score(self, symbol: str, obi: float = 0.0) -> Tuple[int, str]:
        """
        Compute live Upside Continuation Score (0-100) in <2ms:
          - Trained ML continuation probability (0-55 pts)
          - Live Futures Taker Buy/Sell + Spot OBI + BTC 15m momentum (0-45 pts)
          - Immediate 0-score safety veto if Crash Radar is HIGH/CRITICAL or heavy sellers appear.
        """
        if self.model is None and os.path.exists(MODEL_PATH):
            self._load_model()

        micro = self._read_micro_snapshot()
        crash_score = int(micro.get("crash_risk_score", 0) or 0)
        taker_r = micro.get("taker_buy_sell_ratio")
        btc_15m = micro.get("btc_ret_15m_pct")

        # Hard safety vetoes: NEVER suppress a ceiling exit during a dump or sell wall
        if crash_score >= 50:
            return 0, f"vetoed_by_crash_radar({crash_score})"
        if obi <= -0.25:
            return 0, f"vetoed_by_ask_wall(OBI={obi:+.2f})"
        if taker_r is not None and float(taker_r) <= 0.80:
            return 0, f"vetoed_by_futures_sellers(Taker={float(taker_r):.2f})"

        score = 0.0
        parts: List[str] = []

        # 1. Trained ML Continuation Probability (0-55 pts)
        ml_prob = None
        try:
            from app.services.multi_timeframe import multi_tf_manager
            sym_5m = multi_tf_manager.get_ml_symbol_data(symbol)
            if self.model is not None and sym_5m and len(sym_5m.closes) >= 35:
                mat = extract_upside_features_matrix(
                    list(sym_5m.closes)[-60:],
                    list(sym_5m.highs)[-60:],
                    list(sym_5m.lows)[-60:],
                    list(sym_5m.volumes)[-60:],
                )
                if mat is not None:
                    proba = self.model.predict_proba(mat[-1:].reshape(1, -1))[0]
                    ml_prob = float(proba[1]) if len(proba) > 1 else 0.5
                    ml_pts = min(55.0, max(0.0, ml_prob * 65.0))
                    score += ml_pts
                    parts.append(f"ML={ml_prob*100:.0f}%")
        except Exception as e:
            logger.debug(f"PROFIT RUNNER ML | Feature scoring error for {symbol}: {e}")

        # 2. Live Microstructure Bullish Surge (0-45 pts)
        if taker_r is not None:
            tr = float(taker_r)
            if tr >= 1.25:
                score += 18.0
                parts.append(f"Taker={tr:.2f}")
            elif tr >= 1.12:
                score += 10.0
                parts.append(f"Taker={tr:.2f}")

        if obi >= 0.25:
            score += 15.0
            parts.append(f"OBI={obi:+.2f}")
        elif obi >= 0.10:
            score += 8.0
            parts.append(f"OBI={obi:+.2f}")

        if btc_15m is not None:
            b15 = float(btc_15m)
            if b15 >= 0.35:
                score += 12.0
                parts.append(f"BTC15m={b15:+.2f}%")
            elif b15 >= 0.15:
                score += 6.0
                parts.append(f"BTC15m={b15:+.2f}%")

        final_score = max(0, min(100, int(round(score))))
        return final_score, ", ".join(parts) if parts else "neutral"


upside_radar = UpsideSurgeRadar()
