from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Sequence

from ..features.silver_indicators import SilverFeatureRow
from ..market_data.models import ensure_decimal, ensure_utc
from .regime_classifier import MarketRegime, SilverMarketRegimeClassifier


class AiGovernanceViolationError(RuntimeError):
    """
    Raised whenever any caller attempts to bypass the Risk Engine with AI output,
    auto-deploy an unapproved model to live trading, or load a tampered model artifact.
    """


@dataclass(frozen=True)
class ModelEvaluationReport:
    model_id: str
    model_version: str
    artifact_sha256: str
    dataset_version: str
    train_window_label: str
    eval_window_label: str
    brier_score: Decimal
    expected_calibration_error: Decimal
    feature_drift_psi: Decimal
    passed_quality_gates: bool
    evaluated_at_utc: datetime

    def __post_init__(self) -> None:
        for dec_f in ("brier_score", "expected_calibration_error", "feature_drift_psi"):
            object.__setattr__(self, dec_f, ensure_decimal(getattr(self, dec_f), dec_f))
        object.__setattr__(
            self,
            "evaluated_at_utc",
            ensure_utc(self.evaluated_at_utc, "evaluated_at_utc"),
        )


@dataclass(frozen=True)
class AiQualityGateThresholds:
    max_brier_score: Decimal = Decimal("0.3000")
    max_expected_calibration_error: Decimal = Decimal("0.2500")
    max_feature_drift_psi: Decimal = Decimal("0.3500")


class GovernedAiModelRegistry:
    """
    Strict AI Governance & Rollback Registry (Spec Section 11):
    - Hard-locked `can_bypass_risk_engine == False`
    - Hard-locked `can_auto_deploy_live == False`
    - Verifies SHA-256 artifact hash, Brier/ECE/PSI quality gates, and explicit human approver ID
    - Supports instant deterministic `rollback_to_approved_version()`
    """

    def __init__(self, quality_gates: Optional[AiQualityGateThresholds] = None):
        self.quality_gates = quality_gates or AiQualityGateThresholds()
        self._approved_models: Dict[str, SilverMarketRegimeClassifier] = {}
        self._evaluation_reports: Dict[str, ModelEvaluationReport] = {}
        self._approval_order: List[str] = []
        self._active_version: Optional[str] = None

    @property
    def can_bypass_risk_engine(self) -> bool:
        return False

    @can_bypass_risk_engine.setter
    def can_bypass_risk_engine(self, _value: bool) -> None:
        raise AiGovernanceViolationError(
            "GOVERNANCE LOCK: AI models can NEVER bypass the Pre-Trade Risk Engine."
        )

    @property
    def can_auto_deploy_live(self) -> bool:
        return False

    @can_auto_deploy_live.setter
    def can_auto_deploy_live(self, _value: bool) -> None:
        raise AiGovernanceViolationError(
            "GOVERNANCE LOCK: AI models can NEVER auto-deploy to live trading without human sign-off."
        )

    @property
    def active_version(self) -> Optional[str]:
        return self._active_version

    @property
    def active_model(self) -> Optional[SilverMarketRegimeClassifier]:
        if self._active_version is None:
            return None
        return self._approved_models.get(self._active_version)

    def evaluate_candidate_model(
        self,
        *,
        candidate: SilverMarketRegimeClassifier,
        baseline_train_rows: Sequence[SilverFeatureRow],
        eval_rows: Sequence[SilverFeatureRow],
        eval_labels: Sequence[MarketRegime],
        dataset_version: str,
        train_window_label: str = "TRAIN_SPLIT",
        eval_window_label: str = "OOS_EVAL_SPLIT",
        evaluated_at_utc: Optional[datetime] = None,
    ) -> ModelEvaluationReport:
        brier, ece = candidate.compute_brier_and_ece(eval_rows, eval_labels)
        psi = candidate.compute_feature_drift_psi(baseline_train_rows, eval_rows)
        passed = (
            brier <= self.quality_gates.max_brier_score
            and ece <= self.quality_gates.max_expected_calibration_error
            and psi <= self.quality_gates.max_feature_drift_psi
        )
        return ModelEvaluationReport(
            model_id=candidate.weights.model_id,
            model_version=candidate.weights.model_version,
            artifact_sha256=candidate.artifact_sha256,
            dataset_version=dataset_version,
            train_window_label=train_window_label,
            eval_window_label=eval_window_label,
            brier_score=brier,
            expected_calibration_error=ece,
            feature_drift_psi=psi,
            passed_quality_gates=passed,
            evaluated_at_utc=evaluated_at_utc or datetime.now(timezone.utc),
        )

    def approve_and_activate_advisory_model(
        self,
        *,
        model: SilverMarketRegimeClassifier,
        report: ModelEvaluationReport,
        human_approver_id: str,
        auto_deploy_requested: bool = False,
    ) -> str:
        if auto_deploy_requested:
            raise AiGovernanceViolationError(
                "GOVERNANCE LOCK: Automated live deployment is prohibited; human approval is required."
            )
        if not human_approver_id or not human_approver_id.strip():
            raise AiGovernanceViolationError("human_approver_id is required to approve an AI model.")
        if model.weights.compute_artifact_sha256() != report.artifact_sha256:
            raise AiGovernanceViolationError(
                "Model artifact SHA-256 mismatch against ModelEvaluationReport."
            )
        if not report.passed_quality_gates:
            raise AiGovernanceViolationError(
                f"Model {report.model_version} failed calibration/drift quality gates "
                f"(brier={report.brier_score}, ece={report.expected_calibration_error}, psi={report.feature_drift_psi})."
            )

        ver = model.weights.model_version
        self._approved_models[ver] = model
        self._evaluation_reports[ver] = report
        if ver in self._approval_order:
            self._approval_order.remove(ver)
        self._approval_order.append(ver)
        self._active_version = ver
        return ver

    def rollback_to_approved_version(self, target_version: Optional[str] = None) -> str:
        """
        Immediately rolls back active read-only advisory regime model to `target_version`
        (or to the previous approved model version if `target_version` is omitted).
        """
        if target_version is not None:
            if target_version not in self._approved_models:
                raise KeyError(f"Approved model version '{target_version}' not found in registry.")
            self._active_version = target_version
            return target_version

        if len(self._approval_order) < 2:
            raise AiGovernanceViolationError(
                "No prior approved model version available to roll back to."
            )
        # Step back from current active version to the most recent prior approved version
        if self._active_version == self._approval_order[-1]:
            prev_ver = self._approval_order[-2]
        else:
            prev_ver = self._approval_order[0]
        self._active_version = prev_ver
        return prev_ver
