from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
import hashlib
import json
from typing import Any, Dict, Optional, Sequence, Tuple

from commodity_quant.market_data.models import (
    InstrumentProductGroup,
    VersionedInstrumentSpec,
    ensure_decimal,
    ensure_utc,
    parse_iso_utc,
)
from commodity_quant.market_data.session_calendar import (
    hours_until_mandatory_close,
    select_active_front_month,
)


class CapitalTier(str, Enum):
    TIER_1_NANO_UNDER_200M = "TIER_1_NANO_UNDER_200M"
    TIER_2_MICRO_MINI_200M_500M = "TIER_2_MICRO_MINI_200M_500M"
    TIER_3_BESPOKE_OVER_500M = "TIER_3_BESPOKE_OVER_500M"


def compute_advisory_mandate_checksum(
    *,
    mandate_id: str,
    account_id: str,
    profile_version: int,
    approved_symbols: Sequence[str],
    max_lots_per_symbol: Dict[str, int],
) -> str:
    canonical = {
        "account_id": str(account_id),
        "approved_symbols": sorted(str(s) for s in approved_symbols),
        "mandate_id": str(mandate_id),
        "max_lots_per_symbol": {
            str(k): int(v) for k, v in sorted(max_lots_per_symbol.items(), key=lambda kv: kv[0])
        },
        "profile_version": int(profile_version),
    }
    raw = json.dumps(canonical, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class AdvisoryMandate:
    """
    Tier-3 (`> 500M VND`) Bespoke Advisory Mandate requiring BOTH advisor approval
    and explicit customer confirmation plus SHA-256 payload integrity verification.
    """

    mandate_id: str
    account_id: str
    profile_version: int
    approved_symbols: Tuple[str, ...]
    max_lots_per_symbol: Dict[str, int]
    advisor_approved: bool
    customer_confirmed: bool
    checksum_sha256: str
    expires_at_utc: Optional[datetime] = None

    def expected_checksum(self) -> str:
        return compute_advisory_mandate_checksum(
            mandate_id=self.mandate_id,
            account_id=self.account_id,
            profile_version=self.profile_version,
            approved_symbols=self.approved_symbols,
            max_lots_per_symbol=self.max_lots_per_symbol,
        )

    def validate_for_order(
        self,
        *,
        account_id: str,
        spec: VersionedInstrumentSpec,
        projected_qty_lots: int,
        now_utc: datetime,
    ) -> Tuple[bool, str, str]:
        if self.account_id != account_id:
            return (
                False,
                "BESPOKE_ADVISORY_ACCOUNT_MISMATCH",
                "AdvisoryMandate account_id does not match trading account.",
            )
        if not self.advisor_approved:
            return (
                False,
                "BESPOKE_ADVISORY_APPROVAL_REQUIRED",
                "Tier-3 Bespoke Advisory mandate lacks advisor_approved=True.",
            )
        if not self.customer_confirmed:
            return (
                False,
                "BESPOKE_ADVISORY_APPROVAL_REQUIRED",
                "Tier-3 Bespoke Advisory mandate lacks customer_confirmed=True.",
            )
        if self.checksum_sha256 != self.expected_checksum():
            return (
                False,
                "BESPOKE_ADVISORY_CHECKSUM_INVALID",
                "AdvisoryMandate checksum_sha256 failed integrity verification.",
            )
        if self.expires_at_utc is not None and ensure_utc(now_utc) > ensure_utc(
            self.expires_at_utc
        ):
            return (
                False,
                "BESPOKE_ADVISORY_MANDATE_EXPIRED",
                "Tier-3 Bespoke Advisory mandate has expired.",
            )

        approved_set = {s.upper() for s in self.approved_symbols}
        sym_match = (
            spec.instrument_id.upper() in approved_set
            or spec.canonical_symbol.upper() in approved_set
        )
        if not sym_match:
            return (
                False,
                "BESPOKE_ADVISORY_SYMBOL_NOT_APPROVED",
                f"Instrument {spec.instrument_id} ({spec.canonical_symbol}) is not in approved_symbols.",
            )

        max_lots = self.max_lots_per_symbol.get(spec.instrument_id)
        if max_lots is None:
            max_lots = self.max_lots_per_symbol.get(spec.canonical_symbol)
        if max_lots is None or projected_qty_lots > int(max_lots):
            return (
                False,
                "BESPOKE_ADVISORY_MAX_LOTS_EXCEEDED",
                f"Projected lots ({projected_qty_lots}) exceed bespoke mandate cap ({max_lots}).",
            )
        return True, "APPROVED", "Tier-3 Bespoke Advisory mandate verified."

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "AdvisoryMandate":
        return cls(
            mandate_id=str(raw["mandate_id"]),
            account_id=str(raw["account_id"]),
            profile_version=int(raw.get("profile_version", 1)),
            approved_symbols=tuple(str(s) for s in (raw.get("approved_symbols") or [])),
            max_lots_per_symbol={
                str(k): int(v) for k, v in (raw.get("max_lots_per_symbol") or {}).items()
            },
            advisor_approved=bool(raw.get("advisor_approved", False)),
            customer_confirmed=bool(raw.get("customer_confirmed", False)),
            checksum_sha256=str(raw.get("checksum_sha256") or ""),
            expires_at_utc=(
                parse_iso_utc(str(raw["expires_at_utc"]))
                if raw.get("expires_at_utc")
                else None
            ),
        )


@dataclass(frozen=True)
class CapitalTierPolicyConfig:
    """
    Versioned configuration for the 3-Tier Silver-First Capital Routing Engine.
    """

    policy_version: int = 1
    tier1_max_equity_vnd: Decimal = Decimal("200000000")
    tier2_max_equity_vnd: Decimal = Decimal("500000000")
    hysteresis_buffer_vnd: Decimal = Decimal("10000000")
    max_single_contract_margin_pct: Decimal = Decimal("0.35")
    pre_fnd_cutoff_hours: Decimal = Decimal("48")
    dynamic_nano_downshift_enabled: bool = True
    max_downshift_nano_lots: int = 5
    tier1_allowed_groups: Tuple[InstrumentProductGroup, ...] = field(
        default_factory=lambda: (InstrumentProductGroup.SILVER_NANO,)
    )
    tier2_allowed_groups: Tuple[InstrumentProductGroup, ...] = field(
        default_factory=lambda: (
            InstrumentProductGroup.SILVER_NANO,
            InstrumentProductGroup.SILVER_MICRO,
            InstrumentProductGroup.AGRI_MINI,
        )
    )

    def __post_init__(self) -> None:
        for dec_f in (
            "tier1_max_equity_vnd",
            "tier2_max_equity_vnd",
            "hysteresis_buffer_vnd",
            "max_single_contract_margin_pct",
            "pre_fnd_cutoff_hours",
        ):
            object.__setattr__(self, dec_f, ensure_decimal(getattr(self, dec_f), dec_f))
        if self.tier1_max_equity_vnd >= self.tier2_max_equity_vnd:
            raise ValueError("tier1_max_equity_vnd must be < tier2_max_equity_vnd.")
        if self.hysteresis_buffer_vnd < Decimal("0"):
            raise ValueError("hysteresis_buffer_vnd must be >= 0.")
        if self.max_downshift_nano_lots < 1:
            raise ValueError("max_downshift_nano_lots must be >= 1.")


@dataclass(frozen=True)
class SilverRoutingDecision:
    allowed: bool
    capital_tier: CapitalTier
    downshifted: bool
    original_spec: VersionedInstrumentSpec
    routed_spec: VersionedInstrumentSpec
    requested_qty_lots: int
    routed_qty_lots: int
    reason_code: str
    message: str
    open_position_action: str = "DRAIN_AND_PROTECT"


def classify_capital_tier_with_hysteresis(
    equity_vnd: Decimal,
    previous_tier: Optional[CapitalTier] = None,
    policy: Optional[CapitalTierPolicyConfig] = None,
) -> CapitalTier:
    """
    Classifies account equity (VND) into the 3 Silver-First Capital Tiers while applying
    a `±hysteresis_buffer_vnd` deadband around the 200M and 500M thresholds to prevent
    rapid tier oscillation on intraday PnL swings.
    """
    cfg = policy or CapitalTierPolicyConfig()
    eq = ensure_decimal(equity_vnd, "equity_vnd")
    t1_max = cfg.tier1_max_equity_vnd
    t2_max = cfg.tier2_max_equity_vnd
    buf = cfg.hysteresis_buffer_vnd

    if previous_tier is None:
        if eq < t1_max:
            return CapitalTier.TIER_1_NANO_UNDER_200M
        if eq <= t2_max:
            return CapitalTier.TIER_2_MICRO_MINI_200M_500M
        return CapitalTier.TIER_3_BESPOKE_OVER_500M

    if previous_tier == CapitalTier.TIER_1_NANO_UNDER_200M:
        if eq > t2_max + buf:
            return CapitalTier.TIER_3_BESPOKE_OVER_500M
        if eq >= t1_max + buf:
            return CapitalTier.TIER_2_MICRO_MINI_200M_500M
        return CapitalTier.TIER_1_NANO_UNDER_200M

    if previous_tier == CapitalTier.TIER_2_MICRO_MINI_200M_500M:
        if eq < t1_max - buf:
            return CapitalTier.TIER_1_NANO_UNDER_200M
        if eq > t2_max + buf:
            return CapitalTier.TIER_3_BESPOKE_OVER_500M
        return CapitalTier.TIER_2_MICRO_MINI_200M_500M

    # previous_tier == TIER_3_BESPOKE_OVER_500M
    if eq < t1_max - buf:
        return CapitalTier.TIER_1_NANO_UNDER_200M
    if eq <= t2_max - buf:
        return CapitalTier.TIER_2_MICRO_MINI_200M_500M
    return CapitalTier.TIER_3_BESPOKE_OVER_500M


def evaluate_silver_contract_routing(
    *,
    account_id: str,
    account_equity_vnd: Decimal,
    target_spec: VersionedInstrumentSpec,
    requested_qty_lots: int,
    catalog: Dict[str, VersionedInstrumentSpec],
    now_utc: datetime,
    policy: Optional[CapitalTierPolicyConfig] = None,
    previous_tier: Optional[CapitalTier] = None,
    advisory_mandate: Optional[AdvisoryMandate] = None,
    available_margin_vnd: Optional[Decimal] = None,
    max_exposure_per_instrument_pct: Optional[Decimal] = None,
    existing_lots_by_instrument: Optional[Dict[str, int]] = None,
    stop_loss_ticks: Optional[int] = None,
    risk_per_trade_pct: Optional[Decimal] = None,
    fx_rate_usd_vnd: Optional[Decimal] = None,
) -> SilverRoutingDecision:
    """
    Evaluates 3-Tier Capital Suitability and Tier-2 Dynamic Silver Nano Down-Shift:
    - Tier 1 (`< 200M VND`): ONLY `SILVER_NANO` (`SI5CO`) allowed. Blocks `SIL`, `XC`, `XB`, standard.
    - Tier 2 (`200M – 500M VND`): Allows `SIL`, `XC`, `XB`, `SI5CO`.
      Automatically down-shifts `SIL` (`1,000 oz`) -> `1..max_downshift_nano_lots` of `SI5CO` (`100 oz`)
      when `sil_spec.effective_initial_margin_vnd / account_equity_vnd > policy.max_single_contract_margin_pct`
      OR `hours_until_mandatory_close(sil_spec) <= policy.pre_fnd_cutoff_hours`.
    - Tier 3 (`> 500M VND`): Bespoke Advisory Mode — blocks unless valid confirmed `AdvisoryMandate` is active.
    """
    cfg = policy or CapitalTierPolicyConfig()
    eq = ensure_decimal(account_equity_vnd, "account_equity_vnd")
    ts_utc = ensure_utc(now_utc, "now_utc")
    existing_map = existing_lots_by_instrument or {}

    if eq <= Decimal("0"):
        return SilverRoutingDecision(
            allowed=False,
            capital_tier=CapitalTier.TIER_1_NANO_UNDER_200M,
            downshifted=False,
            original_spec=target_spec,
            routed_spec=target_spec,
            requested_qty_lots=requested_qty_lots,
            routed_qty_lots=0,
            reason_code="NON_POSITIVE_ACCOUNT_EQUITY",
            message="Account equity must be positive to open new positions.",
        )

    tier = classify_capital_tier_with_hysteresis(eq, previous_tier=previous_tier, policy=cfg)

    # ------------------------------------------------------------------
    # TIER 1 (< 200,000,000 VND): ONLY Silver Nano (SI5CO)
    # ------------------------------------------------------------------
    if tier == CapitalTier.TIER_1_NANO_UNDER_200M:
        if target_spec.product_group not in cfg.tier1_allowed_groups:
            return SilverRoutingDecision(
                allowed=False,
                capital_tier=tier,
                downshifted=False,
                original_spec=target_spec,
                routed_spec=target_spec,
                requested_qty_lots=requested_qty_lots,
                routed_qty_lots=0,
                reason_code="CAPITAL_TIER_INSTRUMENT_FORBIDDEN",
                message=(
                    f"Account in {tier.value} (equity={eq} VND < {cfg.tier1_max_equity_vnd} VND) "
                    f"may ONLY open SILVER_NANO (SI5CO); {target_spec.instrument_id} is forbidden."
                ),
            )
        return SilverRoutingDecision(
            allowed=True,
            capital_tier=tier,
            downshifted=False,
            original_spec=target_spec,
            routed_spec=target_spec,
            requested_qty_lots=requested_qty_lots,
            routed_qty_lots=requested_qty_lots,
            reason_code="TIER_1_NANO_APPROVED",
            message="Tier-1 Silver Nano suitability approved.",
        )

    # ------------------------------------------------------------------
    # TIER 2 (200,000,000 – 500,000,000 VND): Micro/Mini + Dynamic Nano Down-Shift
    # ------------------------------------------------------------------
    if tier == CapitalTier.TIER_2_MICRO_MINI_200M_500M:
        if target_spec.product_group not in cfg.tier2_allowed_groups:
            return SilverRoutingDecision(
                allowed=False,
                capital_tier=tier,
                downshifted=False,
                original_spec=target_spec,
                routed_spec=target_spec,
                requested_qty_lots=requested_qty_lots,
                routed_qty_lots=0,
                reason_code="CAPITAL_TIER_INSTRUMENT_FORBIDDEN",
                message=(
                    f"Account in {tier.value} cannot trade {target_spec.product_group.value} "
                    f"({target_spec.instrument_id})."
                ),
            )

        if target_spec.product_group == InstrumentProductGroup.SILVER_MICRO:
            single_lot_margin_ratio = target_spec.effective_initial_margin_vnd / eq
            total_req_margin_ratio = (
                target_spec.effective_initial_margin_vnd * Decimal(str(requested_qty_lots))
            ) / eq
            rem_fnd_hours = hours_until_mandatory_close(target_spec, ts_utc)

            margin_exceeded = (
                single_lot_margin_ratio > cfg.max_single_contract_margin_pct
                or total_req_margin_ratio > cfg.max_single_contract_margin_pct
            )
            fnd_approaching = (
                rem_fnd_hours is not None and rem_fnd_hours <= cfg.pre_fnd_cutoff_hours
            )

            if margin_exceeded or fnd_approaching:
                if not cfg.dynamic_nano_downshift_enabled:
                    code = (
                        "PRE_FND_MANDATORY_CLOSE_CUTOFF"
                        if fnd_approaching
                        else "SIL_SINGLE_CONTRACT_MARGIN_CAP_EXCEEDED"
                    )
                    return SilverRoutingDecision(
                        allowed=False,
                        capital_tier=tier,
                        downshifted=False,
                        original_spec=target_spec,
                        routed_spec=target_spec,
                        requested_qty_lots=requested_qty_lots,
                        routed_qty_lots=0,
                        reason_code=code,
                        message=(
                            f"SIL margin/FND threshold exceeded and dynamic_nano_downshift_enabled=False."
                        ),
                    )

                nano_candidates = [
                    s
                    for s in catalog.values()
                    if s.product_group == InstrumentProductGroup.SILVER_NANO
                ]
                active_nano = select_active_front_month(
                    nano_candidates,
                    as_of_utc=ts_utc,
                    rollover_buffer_hours=cfg.pre_fnd_cutoff_hours,
                )
                if active_nano is None:
                    return SilverRoutingDecision(
                        allowed=False,
                        capital_tier=tier,
                        downshifted=False,
                        original_spec=target_spec,
                        routed_spec=target_spec,
                        requested_qty_lots=requested_qty_lots,
                        routed_qty_lots=0,
                        reason_code="SIL_DOWNSHIFT_NO_ACTIVE_NANO_CONTRACT",
                        message=(
                            "SIL requires Dynamic Nano Down-Shift, but no active SI5CO contract "
                            "with safe trading window is available."
                        ),
                    )

                # Equivalent silver ounces capped to max_downshift_nano_lots
                target_oz = target_spec.contract_size * Decimal(str(requested_qty_lots))
                equiv_nano_lots = max(1, int(target_oz // active_nano.contract_size))
                cap_pct = cfg.max_single_contract_margin_pct
                if max_exposure_per_instrument_pct is not None:
                    cap_pct = min(
                        cap_pct,
                        ensure_decimal(
                            max_exposure_per_instrument_pct, "max_exposure_per_instrument_pct"
                        ),
                    )

                existing_nano_lots = int(existing_map.get(active_nano.instrument_id, 0))
                existing_nano_margin = active_nano.effective_initial_margin_vnd * Decimal(
                    str(existing_nano_lots)
                )
                max_inst_margin_budget = max(Decimal("0"), (eq * cap_pct) - existing_nano_margin)
                if available_margin_vnd is not None:
                    max_inst_margin_budget = min(
                        max_inst_margin_budget,
                        max(Decimal("0"), ensure_decimal(available_margin_vnd, "available_margin_vnd")),
                    )

                margin_affordable_lots = int(
                    max_inst_margin_budget // active_nano.effective_initial_margin_vnd
                )
                candidate_lots = min(
                    cfg.max_downshift_nano_lots,
                    equiv_nano_lots,
                    margin_affordable_lots,
                )

                if (
                    stop_loss_ticks is not None
                    and stop_loss_ticks > 0
                    and risk_per_trade_pct is not None
                    and fx_rate_usd_vnd is not None
                ):
                    risk_budget_vnd = eq * ensure_decimal(risk_per_trade_pct, "risk_per_trade_pct")
                    per_lot_risk_vnd = Decimal(str(stop_loss_ticks)) * active_nano.tick_value_vnd(
                        ensure_decimal(fx_rate_usd_vnd, "fx_rate_usd_vnd")
                    )
                    if per_lot_risk_vnd > Decimal("0"):
                        risk_affordable_lots = int(risk_budget_vnd // per_lot_risk_vnd)
                        candidate_lots = min(candidate_lots, risk_affordable_lots)

                if candidate_lots < 1:
                    return SilverRoutingDecision(
                        allowed=False,
                        capital_tier=tier,
                        downshifted=False,
                        original_spec=target_spec,
                        routed_spec=active_nano,
                        requested_qty_lots=requested_qty_lots,
                        routed_qty_lots=0,
                        reason_code="DOWNSHIFT_NANO_INSUFFICIENT_MARGIN_OR_RISK_BUDGET",
                        message=(
                            "Dynamic Silver Nano Down-Shift triggered, but account margin/risk budget "
                            "cannot support even 1 lot of SI5CO."
                        ),
                    )

                trigger_desc = (
                    f"SIL margin {single_lot_margin_ratio:.2%} > {cfg.max_single_contract_margin_pct:.2%}"
                    if margin_exceeded
                    else f"SIL pre-FND remaining {rem_fnd_hours:.1f}h <= {cfg.pre_fnd_cutoff_hours}h"
                )
                return SilverRoutingDecision(
                    allowed=True,
                    capital_tier=tier,
                    downshifted=True,
                    original_spec=target_spec,
                    routed_spec=active_nano,
                    requested_qty_lots=requested_qty_lots,
                    routed_qty_lots=candidate_lots,
                    reason_code="DYNAMIC_SILVER_NANO_DOWNSHIFT",
                    message=(
                        f"Auto down-shifted {requested_qty_lots} lot {target_spec.instrument_id} -> "
                        f"{candidate_lots} lots {active_nano.instrument_id} ({trigger_desc})."
                    ),
                )

        return SilverRoutingDecision(
            allowed=True,
            capital_tier=tier,
            downshifted=False,
            original_spec=target_spec,
            routed_spec=target_spec,
            requested_qty_lots=requested_qty_lots,
            routed_qty_lots=requested_qty_lots,
            reason_code="TIER_2_APPROVED",
            message="Tier-2 contract suitability approved.",
        )

    # ------------------------------------------------------------------
    # TIER 3 (> 500,000,000 VND): Bespoke Advisory Mode
    # ------------------------------------------------------------------
    if advisory_mandate is None:
        return SilverRoutingDecision(
            allowed=False,
            capital_tier=tier,
            downshifted=False,
            original_spec=target_spec,
            routed_spec=target_spec,
            requested_qty_lots=requested_qty_lots,
            routed_qty_lots=0,
            reason_code="BESPOKE_ADVISORY_APPROVAL_REQUIRED",
            message=(
                f"Account in {tier.value} (equity={eq} VND > {cfg.tier2_max_equity_vnd} VND) "
                "requires a signed, customer-confirmed AdvisoryMandate before opening trades."
            ),
        )

    projected_lots = int(existing_map.get(target_spec.instrument_id, 0)) + int(requested_qty_lots)
    mandate_ok, mandate_code, mandate_msg = advisory_mandate.validate_for_order(
        account_id=account_id,
        spec=target_spec,
        projected_qty_lots=projected_lots,
        now_utc=ts_utc,
    )
    if not mandate_ok:
        return SilverRoutingDecision(
            allowed=False,
            capital_tier=tier,
            downshifted=False,
            original_spec=target_spec,
            routed_spec=target_spec,
            requested_qty_lots=requested_qty_lots,
            routed_qty_lots=0,
            reason_code=mandate_code,
            message=mandate_msg,
        )

    return SilverRoutingDecision(
        allowed=True,
        capital_tier=tier,
        downshifted=False,
        original_spec=target_spec,
        routed_spec=target_spec,
        requested_qty_lots=requested_qty_lots,
        routed_qty_lots=requested_qty_lots,
        reason_code="TIER_3_BESPOKE_MANDATE_APPROVED",
        message=mandate_msg,
    )


class CapitalTierRouter:
    """
    Stateful per-account Capital Tier tracker maintaining hysteresis memory across ticks
    while guaranteeing `DRAIN_AND_PROTECT` (never force-closing positions on tier dip).
    """

    def __init__(self, policy: Optional[CapitalTierPolicyConfig] = None):
        self.policy = policy or CapitalTierPolicyConfig()
        self._tier_by_account: Dict[str, CapitalTier] = {}
        self._mandates_by_account: Dict[str, AdvisoryMandate] = {}

    def get_account_tier(self, account_id: str) -> Optional[CapitalTier]:
        return self._tier_by_account.get(account_id)

    def install_advisory_mandate(self, mandate: AdvisoryMandate) -> None:
        self._mandates_by_account[mandate.account_id] = mandate

    def clear_advisory_mandate(self, account_id: str) -> None:
        self._mandates_by_account.pop(account_id, None)

    def update_tier(self, account_id: str, equity_vnd: Decimal) -> Tuple[CapitalTier, str]:
        prev = self._tier_by_account.get(account_id)
        new_tier = classify_capital_tier_with_hysteresis(
            equity_vnd, previous_tier=prev, policy=self.policy
        )
        self._tier_by_account[account_id] = new_tier
        return new_tier, "DRAIN_AND_PROTECT"

    def evaluate_routing(
        self,
        *,
        account_id: str,
        account_equity_vnd: Decimal,
        target_spec: VersionedInstrumentSpec,
        requested_qty_lots: int,
        catalog: Dict[str, VersionedInstrumentSpec],
        now_utc: datetime,
        policy_override: Optional[CapitalTierPolicyConfig] = None,
        advisory_mandate_override: Optional[AdvisoryMandate] = None,
        available_margin_vnd: Optional[Decimal] = None,
        max_exposure_per_instrument_pct: Optional[Decimal] = None,
        existing_lots_by_instrument: Optional[Dict[str, int]] = None,
        stop_loss_ticks: Optional[int] = None,
        risk_per_trade_pct: Optional[Decimal] = None,
        fx_rate_usd_vnd: Optional[Decimal] = None,
    ) -> SilverRoutingDecision:
        cfg = policy_override or self.policy
        prev = self._tier_by_account.get(account_id)
        mandate = (
            advisory_mandate_override
            if advisory_mandate_override is not None
            else self._mandates_by_account.get(account_id)
        )
        decision = evaluate_silver_contract_routing(
            account_id=account_id,
            account_equity_vnd=account_equity_vnd,
            target_spec=target_spec,
            requested_qty_lots=requested_qty_lots,
            catalog=catalog,
            now_utc=now_utc,
            policy=cfg,
            previous_tier=prev,
            advisory_mandate=mandate,
            available_margin_vnd=available_margin_vnd,
            max_exposure_per_instrument_pct=max_exposure_per_instrument_pct,
            existing_lots_by_instrument=existing_lots_by_instrument,
            stop_loss_ticks=stop_loss_ticks,
            risk_per_trade_pct=risk_per_trade_pct,
            fx_rate_usd_vnd=fx_rate_usd_vnd,
        )
        self._tier_by_account[account_id] = decision.capital_tier
        return decision
