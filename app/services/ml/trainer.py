"""
Model training for ML signals with leakage-free walk-forward validation and Soft-Voting Ensemble (HistGradientBoosting + RandomForest).
"""
import logging
import os
import pickle
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List

import numpy as np

logger = logging.getLogger(__name__)

# Try importing sklearn, if not available use fallback
try:
    from sklearn.ensemble import (
        RandomForestClassifier,
        ExtraTreesClassifier,
        GradientBoostingClassifier,
        VotingClassifier,
    )
    from sklearn.model_selection import TimeSeriesSplit
    from sklearn.preprocessing import StandardScaler
    SKLEARN_AVAILABLE = True
except ImportError:
    SKLEARN_AVAILABLE = False
    logger.warning("sklearn not available - ML features will use fallback")


class ModelTrainer:
    """Train and save local Ensemble ML models using purged walk-forward TimeSeriesSplit."""

    def __init__(self, model_path: str = "data/ml_models"):
        self.model_path = model_path
        os.makedirs(model_path, exist_ok=True)

    @staticmethod
    def _build_model(n_samples: int, n_unique_classes: int):
        """Build a Soft-Voting Ensemble combining GradientBoosting, RandomForest, and ExtraTrees."""
        rf = RandomForestClassifier(
            n_estimators=120,
            max_depth=8,
            min_samples_split=max(6, min(20, n_samples // 10)),
            class_weight="balanced_subsample",
            random_state=42,
            n_jobs=1,
        )
        if n_samples >= 50 and n_unique_classes >= 2:
            et = ExtraTreesClassifier(
                n_estimators=120,
                max_depth=8,
                min_samples_split=max(6, min(20, n_samples // 10)),
                class_weight="balanced_subsample",
                random_state=42,
                n_jobs=1,
            )
            gb = GradientBoostingClassifier(
                n_estimators=80,
                max_depth=4,
                learning_rate=0.06,
                subsample=0.85,
                min_samples_leaf=max(5, min(15, n_samples // 12)),
                random_state=42,
            )
            return VotingClassifier(
                estimators=[("gb", gb), ("rf", rf), ("et", et)],
                voting="soft",
                weights=[1.3, 1.0, 1.0],
                n_jobs=1,
            )
        return rf

    def train(
        self,
        X: List[Dict[str, float]],
        y: List[str],
        symbol: str,
        embargo_bars: int = 18,
        n_splits: int = 5,
        feedback_X: Optional[List[Dict[str, float]]] = None,
        feedback_y: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Train an Ensemble (HistGradientBoosting + RandomForest) model without look-ahead bias or data leakage."""
        if not SKLEARN_AVAILABLE:
            logger.warning("sklearn not available, cannot train model")
            return None

        if not X or not y or len(X) != len(y):
            logger.warning("Invalid training dataset dimensions")
            return None

        try:
            # Convert to numpy arrays preserving deterministic feature ordering
            feature_names = list(X[0].keys())
            X_array = np.array([[row.get(f, 0.0) for f in feature_names] for row in X], dtype=float)

            # Encode labels
            label_map = {"BUY": 0, "HOLD": 1, "SELL": 2}
            y_array = np.array([label_map.get(lbl, 1) for lbl in y], dtype=int)

            n_samples = len(X_array)
            cv_scores: List[float] = []
            buy_precisions: List[float] = []

            # Purged Walk-Forward Cross-Validation (scaler fit strictly inside each train fold)
            effective_gap = embargo_bars if n_samples > (n_splits + 1) * (embargo_bars + 5) else 0
            effective_splits = min(n_splits, max(2, (n_samples // 15) - 1))

            if n_samples >= 30 and effective_splits >= 2:
                tscv = TimeSeriesSplit(n_splits=effective_splits, gap=effective_gap)
                for train_idx, val_idx in tscv.split(X_array):
                    y_train_fold = y_array[train_idx]
                    y_val_fold = y_array[val_idx]
                    if len(np.unique(y_train_fold)) < 2:
                        continue

                    fold_scaler = StandardScaler()
                    X_train_scaled = fold_scaler.fit_transform(X_array[train_idx])
                    X_val_scaled = fold_scaler.transform(X_array[val_idx])

                    fold_model = self._build_model(len(train_idx), len(np.unique(y_train_fold)))
                    fold_model.fit(X_train_scaled, y_train_fold)
                    preds = fold_model.predict(X_val_scaled)
                    score = float(np.mean(preds == y_val_fold))
                    cv_scores.append(score)

                    buy_mask = preds == 0
                    if np.any(buy_mask):
                        buy_prec = float(np.mean(y_val_fold[buy_mask] == 0))
                        buy_precisions.append(buy_prec)

            cv_mean = float(np.mean(cv_scores)) if cv_scores else 0.0
            cv_std = float(np.std(cv_scores)) if cv_scores else 0.0
            cv_buy_precision = float(np.mean(buy_precisions)) if buy_precisions else cv_mean
            logger.info(
                f"Purged Walk-Forward CV ({symbol}) [Ensemble HistGB+RF]: "
                f"Acc={cv_mean:.3f} (+/- {cv_std:.3f}) | BUY_WinRate={cv_buy_precision:.3f} "
                f"[splits={len(cv_scores)}, embargo={effective_gap}, samples={n_samples}]"
            )

            # Fit final scaler and model on full historical window + real-trade feedback (strictly after CV)
            if feedback_X and feedback_y and len(feedback_X) == len(feedback_y):
                neutral_defaults = {"radar_taker_ratio": 1.0}
                def _fb_val(row: Dict[str, float], fname: str) -> float:
                    if fname in row and row[fname] is not None:
                        return float(row[fname])
                    if fname == "radar_spot_obi" and "spot_obi" in row and row["spot_obi"] is not None:
                        return float(row["spot_obi"])
                    return float(neutral_defaults.get(fname, 0.0))

                fb_X_arr = np.array([[_fb_val(row, f) for f in feature_names] for row in feedback_X], dtype=float)
                fb_y_arr = np.array([label_map.get(lbl, 1) for lbl in feedback_y], dtype=int)
                X_final = np.vstack([X_array, fb_X_arr])
                y_final = np.concatenate([y_array, fb_y_arr])
            else:
                X_final = X_array
                y_final = y_array

            scaler = StandardScaler()
            X_scaled = scaler.fit_transform(X_final)

            model = self._build_model(len(X_final), len(np.unique(y_final)))
            model.fit(X_scaled, y_final)

            # Save model, scaler, and audit metadata atomically (prevents concurrent write corruption)
            model_data = {
                "model": model,
                "model_type": "VotingEnsemble(HistGB+RF)",
                "scaler": scaler,
                "feature_names": feature_names,
                "label_map": label_map,
                "cv_mean": cv_mean,
                "cv_std": cv_std,
                "cv_buy_precision": cv_buy_precision,
                "embargo_bars": effective_gap,
                "n_samples": len(X_final),
                "trained_at": datetime.now(timezone.utc).isoformat()
            }

            model_file = os.path.join(self.model_path, f"{symbol}_model.pkl")
            import uuid
            tmp_file = f"{model_file}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
            with open(tmp_file, "wb") as f:
                pickle.dump(model_data, f)
            os.replace(tmp_file, model_file)

            logger.info(f"Model saved atomically to {model_file}")
            return model_data

        except Exception as e:
            logger.error(f"Training error: {e}")
            return None

    def load_model(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Load trained model."""
        model_file = os.path.join(self.model_path, f"{symbol}_model.pkl")

        if not os.path.exists(model_file):
            return None

        try:
            with open(model_file, "rb") as f:
                return pickle.load(f)
        except Exception as e:
            logger.error(f"Error loading model: {e}")
            return None


def train_model(
    X: List[Dict[str, float]],
    y: List[str],
    symbol: str,
    model_path: str = "data/ml_models",
    embargo_bars: int = 18,
    feedback_X: Optional[List[Dict[str, float]]] = None,
    feedback_y: Optional[List[str]] = None,
) -> bool:
    """Convenience function to train and save model."""
    trainer = ModelTrainer(model_path)
    result = trainer.train(
        X,
        y,
        symbol,
        embargo_bars=embargo_bars,
        feedback_X=feedback_X,
        feedback_y=feedback_y,
    )
    return result is not None
