from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
import hashlib
import json
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..features.silver_indicators import SilverFeatureRow
from ..market_data.models import ensure_decimal


class MarketRegime(str, Enum):
    TREND_UP = "TREND_UP"
    TREND_DOWN = "TREND_DOWN"
    RANGE_BOUND = "RANGE_BOUND"
    HIGH_VOLATILITY_SHOCK = "HIGH_VOLATILITY_SHOCK"


ALL_REGIMES: Tuple[MarketRegime, ...] = (
    MarketRegime.TREND_UP,
    MarketRegime.TREND_DOWN,
    MarketRegime.RANGE_BOUND,
    MarketRegime.HIGH_VOLATILITY_SHOCK,
)


@dataclass(frozen=True)
class RegimeModelWeights:
    model_id: str = "silver_regime_l2_classifier"
    model_version: str = "1.0.0"
    temperature: Decimal = Decimal("1.00")
    adx_trend_pivot: Decimal = Decimal("20.0")
    atr_shock_ticks_pivot: Decimal = Decimal("35.0")
    trend_slope_scale: Decimal = Decimal("2.5")
    range_bias: Decimal = Decimal("1.2")

    def __post_init__(self) -> None:
        for dec_f in (
            "temperature",
            "adx_trend_pivot",
            "atr_shock_ticks_pivot",
            "trend_slope_scale",
            "range_bias",
        ):
            object.__setattr__(self, dec_f, ensure_decimal(getattr(self, dec_f), dec_f))
        if self.temperature <= Decimal("0"):
            raise ValueError("Calibration temperature must be > 0.")

    def to_canonical_dict(self) -> Dict[str, Any]:
        return {
            "adx_trend_pivot": str(self.adx_trend_pivot),
            "atr_shock_ticks_pivot": str(self.atr_shock_ticks_pivot),
            "governance_level": "LEVEL_2_READ_ONLY_REGIME_ADVISORY",
            "model_id": self.model_id,
            "model_version": self.model_version,
            "range_bias": str(self.range_bias),
            "temperature": str(self.temperature),
            "trend_slope_scale": str(self.trend_slope_scale),
        }

    def compute_artifact_sha256(self) -> str:
        raw = json.dumps(self.to_canonical_dict(), separators=(",", ":"), sort_keys=True).encode(
            "utf-8"
        )
        return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class RegimePrediction:
    regime: MarketRegime
    confidence: Decimal
    probabilities: Dict[str, Decimal]
    model_version: str
    artifact_sha256: str
    is_read_only_advisory: bool = True
    can_bypass_risk_engine: bool = False


class SilverMarketRegimeClassifier:
    """
    Level-2 Governed Read-Only Silver Market Regime Classifier.

    Outputs calibrated regime probabilities across:
    - `TREND_UP`
    - `TREND_DOWN`
    - `RANGE_BOUND`
    - `HIGH_VOLATILITY_SHOCK`

    NEVER places orders or overrides the Risk Engine (`can_bypass_risk_engine = False`).
    """

    def __init__(self, weights: Optional[RegimeModelWeights] = None):
        self.weights = weights or RegimeModelWeights()
        self._artifact_sha256 = self.weights.compute_artifact_sha256()

    @property
    def can_bypass_risk_engine(self) -> bool:
        return False

    @property
    def can_auto_deploy_live(self) -> bool:
        return False

    @property
    def artifact_sha256(self) -> str:
        return self._artifact_sha256

    def _raw_logits(self, row: SilverFeatureRow) -> Dict[MarketRegime, float]:
        atr_px = max(float(row.atr_14_price), 1e-6)
        raw_ema_diff = float(row.ema_21 - row.ema_50) / atr_px
        ema_diff_norm = max(-2.2, min(2.2, raw_ema_diff))
        adx_excess = max(
            -1.5, min(2.0, (float(row.adx_14) - float(self.weights.adx_trend_pivot)) / 10.0)
        )
        rsi_centered = (float(row.rsi_14) - 50.0) / 25.0
        slope_scale = float(self.weights.trend_slope_scale)

        bar_atr_ratio = float(row.bar_range_ticks) / max(float(row.atr_14_ticks), 1.0)
        shock_score = -1.5
        trend_attenuation = 1.0
        if row.is_macro_whipsaw_shock:
            shock_score = 6.5 + min(3.5, max(0.0, bar_atr_ratio - 2.5) * 1.2)
            trend_attenuation = 0.35
        else:
            atr_ratio = float(row.atr_14_ticks) / max(
                float(self.weights.atr_shock_ticks_pivot), 1.0
            )
            if atr_ratio > 1.0:
                shock_score += min(4.0, (atr_ratio - 1.0) * 2.5)

        trend_up_score = trend_attenuation * (
            (slope_scale * max(0.0, ema_diff_norm)) + adx_excess + (0.5 * rsi_centered)
        )
        trend_down_score = trend_attenuation * (
            (slope_scale * max(0.0, -ema_diff_norm)) + adx_excess - (0.5 * rsi_centered)
        )
        range_score = (
            float(self.weights.range_bias)
            - abs(ema_diff_norm * 1.4)
            - max(0.0, adx_excess)
        )

        return {
            MarketRegime.TREND_UP: trend_up_score,
            MarketRegime.TREND_DOWN: trend_down_score,
            MarketRegime.RANGE_BOUND: range_score,
            MarketRegime.HIGH_VOLATILITY_SHOCK: shock_score,
        }

    def predict(self, row: SilverFeatureRow) -> RegimePrediction:
        logits = self._raw_logits(row)
        temp = float(self.weights.temperature)
        scaled = {k: v / temp for k, v in logits.items()}
        max_l = max(scaled.values())
        exps = {k: math.exp(v - max_l) for k, v in scaled.items()}
        denom = sum(exps.values())

        q4 = Decimal("0.0001")
        probs: Dict[str, Decimal] = {}
        running_sum = Decimal("0")
        regimes_list = list(ALL_REGIMES)
        for reg in regimes_list[:-1]:
            p = Decimal(str(exps[reg] / denom)).quantize(q4, rounding=ROUND_HALF_UP)
            probs[reg.value] = p
            running_sum += p
        # Last bucket absorbs rounding residual so probabilities sum strictly to 1.0000
        last_reg = regimes_list[-1]
        probs[last_reg.value] = max(Decimal("0"), Decimal("1.0000") - running_sum)

        best_reg = max(ALL_REGIMES, key=lambda r: probs[r.value])
        conf = probs[best_reg.value]
        return RegimePrediction(
            regime=best_reg,
            confidence=conf,
            probabilities=probs,
            model_version=self.weights.model_version,
            artifact_sha256=self._artifact_sha256,
            is_read_only_advisory=True,
            can_bypass_risk_engine=False,
        )

    def fit_temperature_calibration(
        self,
        val_rows: Sequence[SilverFeatureRow],
        val_labels: Sequence[MarketRegime],
        candidate_temperatures: Tuple[Decimal, ...] = (
            Decimal("0.60"),
            Decimal("0.85"),
            Decimal("1.00"),
            Decimal("1.25"),
            Decimal("1.60"),
        ),
    ) -> "SilverMarketRegimeClassifier":
        """
        Offline-only temperature scaling minimizing multiclass Brier score on a validation split.
        Returns a new immutable calibrated classifier instance with updated SHA-256 artifact hash.
        """
        if len(val_rows) != len(val_labels) or not val_rows:
            raise ValueError("val_rows and val_labels must be non-empty and equal length.")

        best_cls = self
        best_brier, _ = self.compute_brier_and_ece(val_rows, val_labels)
        for cand_t in candidate_temperatures:
            cand_w = RegimeModelWeights(
                model_id=self.weights.model_id,
                model_version=self.weights.model_version,
                temperature=cand_t,
                adx_trend_pivot=self.weights.adx_trend_pivot,
                atr_shock_ticks_pivot=self.weights.atr_shock_ticks_pivot,
                trend_slope_scale=self.weights.trend_slope_scale,
                range_bias=self.weights.range_bias,
            )
            cand_cls = SilverMarketRegimeClassifier(cand_w)
            brier, _ = cand_cls.compute_brier_and_ece(val_rows, val_labels)
            if brier < best_brier:
                best_brier = brier
                best_cls = cand_cls
        return best_cls

    def compute_brier_and_ece(
        self,
        eval_rows: Sequence[SilverFeatureRow],
        eval_labels: Sequence[MarketRegime],
        num_bins: int = 5,
    ) -> Tuple[Decimal, Decimal]:
        """
        Computes exact Decimal Multiclass Brier Score and Expected Calibration Error (ECE).
        """
        if len(eval_rows) != len(eval_labels) or not eval_rows:
            raise ValueError("eval_rows and eval_labels must be non-empty and equal length.")

        n = len(eval_rows)
        brier_acc = Decimal("0")
        preds_and_correct: List[Tuple[Decimal, Decimal]] = []

        for row, true_reg in zip(eval_rows, eval_labels):
            pred = self.predict(row)
            sample_sq = Decimal("0")
            for reg in ALL_REGIMES:
                y_k = Decimal("1") if reg == true_reg else Decimal("0")
                p_k = pred.probabilities[reg.value]
                diff = p_k - y_k
                sample_sq += diff * diff
            brier_acc += sample_sq / Decimal(str(len(ALL_REGIMES)))
            is_correct = Decimal("1") if pred.regime == true_reg else Decimal("0")
            preds_and_correct.append((pred.confidence, is_correct))

        q4 = Decimal("0.0001")
        brier_score = (brier_acc / Decimal(str(n))).quantize(q4, rounding=ROUND_HALF_UP)

        # Expected Calibration Error across confidence bins [0, 1]
        ece_acc = Decimal("0")
        dec_n = Decimal(str(n))
        for b_idx in range(num_bins):
            lo = Decimal(str(b_idx)) / Decimal(str(num_bins))
            hi = Decimal(str(b_idx + 1)) / Decimal(str(num_bins))
            bucket = [
                item
                for item in preds_and_correct
                if (lo <= item[0] < hi) or (b_idx == num_bins - 1 and item[0] == hi)
            ]
            if not bucket:
                continue
            b_cnt = Decimal(str(len(bucket)))
            avg_conf = sum((x[0] for x in bucket), Decimal("0")) / b_cnt
            avg_acc = sum((x[1] for x in bucket), Decimal("0")) / b_cnt
            ece_acc += (b_cnt / dec_n) * abs(avg_acc - avg_conf)

        ece = ece_acc.quantize(q4, rounding=ROUND_HALF_UP)
        return brier_score, ece

    @staticmethod
    def compute_feature_drift_psi(
        baseline_rows: Sequence[SilverFeatureRow],
        current_rows: Sequence[SilverFeatureRow],
    ) -> Decimal:
        """
        Computes Population Stability Index (PSI) on `atr_14_ticks` across 4 quantile buckets
        to detect volatility regime drift between training baseline and live/evaluation data.
        """
        if len(baseline_rows) < 4 or len(current_rows) < 4:
            return Decimal("0.0000")

        base_vals = sorted(float(r.atr_14_ticks) for r in baseline_rows)
        nb = len(base_vals)
        cuts = [base_vals[nb // 4], base_vals[nb // 2], base_vals[(3 * nb) // 4]]

        def _bucket_props(vals: List[float]) -> List[float]:
            counts = [0, 0, 0, 0]
            for v in vals:
                if v <= cuts[0]:
                    counts[0] += 1
                elif v <= cuts[1]:
                    counts[1] += 1
                elif v <= cuts[2]:
                    counts[2] += 1
                else:
                    counts[3] += 1
            tot = float(len(vals))
            return [max(1e-4, c / tot) for c in counts]

        p_base = _bucket_props(base_vals)
        p_curr = _bucket_props([float(r.atr_14_ticks) for r in current_rows])

        psi_val = 0.0
        for pb, pc in zip(p_base, p_curr):
            psi_val += (pc - pb) * math.log(pc / pb)

        return Decimal(str(max(0.0, psi_val))).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )


def derive_ground_truth_regime_label(
    features: Sequence[SilverFeatureRow], index: int
) -> MarketRegime:
    """
    Canonical offline regime labeler categorizing observable Silver market state into
    `HIGH_VOLATILITY_SHOCK`, `TREND_UP`, `TREND_DOWN`, or `RANGE_BOUND` for calibration evaluation.
    """
    row = features[index]
    if row.is_macro_whipsaw_shock:
        return MarketRegime.HIGH_VOLATILITY_SHOCK
    ema_sep = abs(row.ema_21 - row.ema_50)
    min_sep = row.atr_14_price * Decimal("0.30")
    if row.adx_14 >= Decimal("16") and ema_sep >= min_sep:
        if row.ema_21 > row.ema_50:
            return MarketRegime.TREND_UP
        return MarketRegime.TREND_DOWN
    return MarketRegime.RANGE_BOUND
