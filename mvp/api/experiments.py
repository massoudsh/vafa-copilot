"""A/B experiments with power planning, an optional holdout, and incrementality.

Experiments assign customers deterministically, record exposures and outcomes,
and report per-variant conversion with a two-proportion z-test. A variant marked
as holdout receives no treatment and is used to estimate incremental lift.
All state is tenant-scoped and persisted; nothing is sent.
"""

from __future__ import annotations

import math
import zlib
from dataclasses import dataclass, field
from threading import Lock
from typing import Annotated, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from engine.next_best_action import load_customers

try:
    from mvp.store import store
    from mvp.tenancy import current_tenant
except ModuleNotFoundError:  # imported as a top-level module by mvp/api/main.py
    from store import store
    from tenancy import current_tenant

router = APIRouter(tags=["growth"])

MODULE = "experiments"
MIN_VARIANTS = 2
MAX_VARIANTS = 4
MAX_EXPERIMENTS = 30
MIN_EXPOSURES = 30
ALPHA = 0.05
Z_ALPHA = 1.959964  # two-sided 95%
Z_POWER = 0.841621  # 80% power

# Documented assumptions, not measured results. Acceptance rates are per action
# type and are deliberately conservative; the forecast is labelled as an estimate.
ACCEPTANCE_RATES = {
    "bnpl": 0.18,
    "free_shipping": 0.22,
    "cashback": 0.16,
    "reminder": 0.12,
    "discount_timeboxed": 0.14,
    "loyalty_no_discount": 0.30,
    "care": 0.40,
}
# The share of the quoted incentive the merchant actually pays, used to estimate net revenue.
INCENTIVE_COST = {
    "bnpl": 0.03,
    "free_shipping": 0.05,
    "cashback": 0.08,
    "reminder": 0.0,
    "discount_timeboxed": 0.10,
    "loyalty_no_discount": 0.0,
    "care": 0.0,
}

_lock = Lock()


class VariantIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(min_length=1, max_length=40)
    weight: int = Field(default=1, ge=1, le=100)
    is_holdout: bool = False


class ExperimentRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(min_length=1, max_length=60)
    variants: list[VariantIn] = Field(min_length=MIN_VARIANTS, max_length=MAX_VARIANTS)
    baseline_rate: Optional[float] = Field(default=None, gt=0, lt=1)
    minimum_detectable_effect: Optional[float] = Field(default=None, gt=0, lt=1)


class OutcomeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: str = Field(min_length=1, max_length=40)
    converted: bool
    revenue_toman: int = Field(default=0, ge=0, le=10_000_000_000)


class VariantResult(BaseModel):
    name: str
    weight: int
    is_holdout: bool
    exposures: int
    conversions: int
    conversion_rate: float
    revenue_toman: int
    lift_vs_control: Optional[float] = None
    lift_vs_holdout: Optional[float] = None
    p_value: Optional[float] = None
    is_significant: bool = False


class ExperimentResponse(BaseModel):
    experiment_id: int
    name: str
    variants: list[VariantResult]
    leader: Optional[str] = None
    is_conclusive: bool = False
    required_sample_per_variant: Optional[int] = None
    min_exposures: int
    note_fa: str


@dataclass
class Experiment:
    experiment_id: int
    name: str
    variants: list[VariantIn]
    exposures: dict[str, str] = field(default_factory=dict)
    conversions: dict[str, bool] = field(default_factory=dict)
    revenue: dict[str, int] = field(default_factory=dict)
    baseline_rate: Optional[float] = None
    minimum_detectable_effect: Optional[float] = None


def _state(tenant: str | None = None) -> dict:
    return store.load(tenant or current_tenant(), MODULE,
                      lambda: {"experiments": {}, "next_id": 1})


def _save(state: dict, tenant: str | None = None) -> None:
    store.save(tenant or current_tenant(), MODULE, state)


def reset(tenant: str | None = None) -> None:
    store.clear(tenant or current_tenant(), MODULE)


def required_sample(baseline_rate: float, mde: float) -> int:
    """Sample size per variant for a two-sided test at 95% confidence and 80% power.

    ``mde`` is a relative effect: 0.1 means a 10% lift over the baseline.
    """
    p1 = baseline_rate
    p2 = min(baseline_rate * (1 + mde), 0.999)
    delta = abs(p2 - p1)
    if delta == 0:
        raise HTTPException(status_code=422, detail="اثر قابل تشخیص باید بزرگ‌تر از صفر باشد")
    numerator = (Z_ALPHA + Z_POWER) ** 2 * (p1 * (1 - p1) + p2 * (1 - p2))
    return int(math.ceil(numerator / delta ** 2))


def assign_variant(experiment: Experiment, customer_id: str) -> str:
    total = sum(variant.weight for variant in experiment.variants)
    bucket = zlib.crc32(f"{experiment.experiment_id}:{customer_id}".encode()) % total
    for variant in experiment.variants:
        if bucket < variant.weight:
            return variant.name
        bucket -= variant.weight
    return experiment.variants[-1].name


def two_proportion_p(control_hits: int, control_n: int, test_hits: int, test_n: int) -> Optional[float]:
    """Normal-approximation two-sided z-test; None when a sample is too small."""
    if control_n < 5 or test_n < 5:
        return None
    control_rate, test_rate = control_hits / control_n, test_hits / test_n
    pooled = (control_hits + test_hits) / (control_n + test_n)
    if pooled in (0.0, 1.0):
        return None
    standard_error = math.sqrt(pooled * (1 - pooled) * (1 / control_n + 1 / test_n))
    if standard_error == 0:
        return None
    z = abs(test_rate - control_rate) / standard_error
    return round(math.erfc(z / math.sqrt(2)), 4)


def _rates(experiment: Experiment) -> dict[str, tuple[int, int]]:
    counts: dict[str, list[int]] = {variant.name: [0, 0] for variant in experiment.variants}
    for customer_id, variant in experiment.exposures.items():
        if variant not in counts:
            continue
        counts[variant][0] += 1
        if experiment.conversions.get(customer_id):
            counts[variant][1] += 1
    return {name: (exposures, hits) for name, (exposures, hits) in counts.items()}


def summarize(experiment: Experiment) -> ExperimentResponse:
    rates = _rates(experiment)
    variants = experiment.variants
    holdout = next((variant.name for variant in variants if variant.is_holdout), None)
    control = next((variant.name for variant in variants if not variant.is_holdout), None)
    control_n, control_hits = rates.get(control, (0, 0)) if control else (0, 0)
    holdout_n, holdout_hits = rates.get(holdout, (0, 0)) if holdout else (0, 0)
    required = None
    if experiment.baseline_rate and experiment.minimum_detectable_effect:
        required = required_sample(experiment.baseline_rate, experiment.minimum_detectable_effect)

    results: list[VariantResult] = []
    for variant in variants:
        exposures, hits = rates[variant.name]
        revenue = sum(experiment.revenue.get(key, 0) for key, name in experiment.exposures.items()
                      if name == variant.name)
        rate = round(hits / exposures, 4) if exposures else 0.0
        lift = lift_holdout = p_value = None
        significant = False
        if variant.name != control and exposures and control_n:
            control_rate = control_hits / control_n
            lift = round((rate - control_rate) / control_rate, 4) if control_rate else None
            p_value = two_proportion_p(control_hits, control_n, hits, exposures)
            significant = p_value is not None and p_value < ALPHA
        if holdout and variant.name != holdout and exposures and holdout_n:
            holdout_rate = holdout_hits / holdout_n
            lift_holdout = round((rate - holdout_rate) / holdout_rate, 4) if holdout_rate else None
        if required and exposures < required:
            significant = False  # stopping rule: never declare before the planned sample
        results.append(VariantResult(
            name=variant.name, weight=variant.weight, is_holdout=variant.is_holdout,
            exposures=exposures, conversions=hits, conversion_rate=rate,
            revenue_toman=revenue, lift_vs_control=lift, lift_vs_holdout=lift_holdout,
            p_value=p_value, is_significant=significant,
        ))

    conclusive = [item for item in results if item.is_significant and not item.is_holdout]
    leader = conclusive[0].name if conclusive else None
    if not any(item.exposures for item in results):
        note = "هنوز هیچ مشتری به این آزمایش اختصاص داده نشده است."
    elif required and any(item.exposures < required for item in results):
        note = f"حجم نمونه به حد برنامه‌ریزی‌شده ({required} در هر نسخه) نرسیده؛ نتیجه نگیرید."
    elif leader:
        note = f"«{leader}» تفاوت معناداری با گروه کنترل دارد (p < 0.05)، اما این نتیجه ساختگی و کوچک‌مقیاس است."
    else:
        note = "تفاوت معناداری دیده نمی‌شود؛ تا رسیدن به حجم نمونه‌ی کافی نتیجه نگیرید."
    return ExperimentResponse(
        experiment_id=experiment.experiment_id, name=experiment.name, variants=results,
        leader=leader, is_conclusive=bool(leader), required_sample_per_variant=required,
        min_exposures=MIN_EXPOSURES, note_fa=note,
    )


def _find(experiment_id: int) -> Experiment:
    experiment = _state()["experiments"].get(experiment_id)
    if experiment is None:
        raise HTTPException(404, "آزمایش یافت نشد")
    return experiment


def all_experiments() -> list[Experiment]:
    return list(_state()["experiments"].values())


@router.get("/experiments/sample-size")
def sample_size(
    baseline_rate: Annotated[float, Query(gt=0, lt=1, description="Control conversion rate")],
    minimum_detectable_effect: Annotated[float, Query(gt=0, lt=1, description="Relative lift to detect, e.g. 0.1")],
):
    return {
        "baseline_rate": baseline_rate,
        "minimum_detectable_effect": minimum_detectable_effect,
        "alpha": ALPHA,
        "power": 0.8,
        "required_per_variant": required_sample(baseline_rate, minimum_detectable_effect),
        "note_fa": "برای دو نسخه، حداقل دو برابر این عدد لازم است؛ این محاسبه فرض نمونه‌ی مستقل دارد.",
    }


@router.get("/experiments")
def list_experiments():
    return [summarize(experiment) for experiment in all_experiments()]


@router.post("/experiments", response_model=ExperimentResponse, status_code=201)
def create_experiment(request: ExperimentRequest):
    names = [variant.name for variant in request.variants]
    if len(set(names)) != len(names):
        raise HTTPException(422, "نام نسخه‌ها باید یکتا باشد")
    holdouts = [variant for variant in request.variants if variant.is_holdout]
    if len(holdouts) > 1:
        raise HTTPException(422, "فقط یک نسخه می‌تواند هولداوت باشد")
    if holdouts and len(request.variants) < 3:
        raise HTTPException(422, "با هولداوت، آزمایش باید حداقل سه نسخه داشته باشد")
    if holdouts and request.variants[0].is_holdout:
        raise HTTPException(422, "نسخه‌ی اول باید گروه کنترل باشد، نه هولداوت")
    if request.baseline_rate is not None and request.minimum_detectable_effect is None:
        raise HTTPException(422, "برای برنامه‌ریزی نمونه، هر دو نرخ پایه و اثر قابل تشخیص لازم است")
    with _lock:
        state = _state()
        if len(state["experiments"]) >= MAX_EXPERIMENTS:
            raise HTTPException(422, "سقف آزمایش‌های فعال پر شده است")
        experiment = Experiment(
            state["next_id"], request.name, request.variants,
            baseline_rate=request.baseline_rate,
            minimum_detectable_effect=request.minimum_detectable_effect,
        )
        state["next_id"] += 1
        state["experiments"][experiment.experiment_id] = experiment
        _save(state)
    return summarize(experiment)


@router.get("/experiments/{experiment_id}", response_model=ExperimentResponse)
def get_experiment(experiment_id: int):
    return summarize(_find(experiment_id))


@router.post("/experiments/{experiment_id}/assign")
def assign(experiment_id: int, customer_id: str = Query(min_length=1, max_length=40)):
    experiment = _find(experiment_id)
    if customer_id not in load_customers():
        raise HTTPException(404, "مشتری یافت نشد")
    with _lock:
        state = _state()
        experiment = state["experiments"][experiment_id]
        variant = assign_variant(experiment, customer_id)
        experiment.exposures.setdefault(customer_id, variant)
        _save(state)
    return {"experiment_id": experiment_id, "customer_id": customer_id,
            "variant": experiment.exposures[customer_id]}


@router.post("/experiments/{experiment_id}/outcomes", response_model=ExperimentResponse)
def record_outcome(experiment_id: int, request: OutcomeRequest):
    _find(experiment_id)
    with _lock:
        state = _state()
        experiment = state["experiments"][experiment_id]
        if request.customer_id not in experiment.exposures:
            raise HTTPException(409, "این مشتری هنوز به آزمایش اختصاص داده نشده است")
        experiment.conversions[request.customer_id] = request.converted
        experiment.revenue[request.customer_id] = request.revenue_toman if request.converted else 0
        _save(state)
    return summarize(experiment)


def forecast(as_of):
    from engine.next_best_action import run_all

    customers = load_customers()
    actions = run_all(as_of)
    rows = []
    gross = net = 0.0
    for action in actions:
        rate = ACCEPTANCE_RATES.get(action.action_type)
        if rate is None:
            continue
        customer = customers[action.customer_id]
        expected = customer.avg_order_value * rate
        cost = expected * INCENTIVE_COST.get(action.action_type, 0.0)
        rows.append({
            "action_type": action.action_type,
            "customers": 1,
            "assumed_acceptance_rate": rate,
            "estimated_conversions": round(rate, 3),
            "estimated_revenue_toman": round(expected),
            "estimated_net_toman": round(expected - cost),
        })
        gross += expected
        net += expected - cost
    grouped: dict[str, dict] = {}
    for row in rows:
        key = row["action_type"]
        if key not in grouped:
            grouped[key] = {**row, "customers": 0, "estimated_conversions": 0.0,
                            "estimated_revenue_toman": 0, "estimated_net_toman": 0}
        grouped[key]["customers"] += 1
        grouped[key]["estimated_conversions"] = round(grouped[key]["estimated_conversions"] + row["assumed_acceptance_rate"], 3)
        grouped[key]["estimated_revenue_toman"] += row["estimated_revenue_toman"]
        grouped[key]["estimated_net_toman"] += row["estimated_net_toman"]
    return {
        "as_of": as_of,
        "is_estimate": True,
        "currency": "IRT",
        "assumptions": {
            "acceptance_rates": ACCEPTANCE_RATES,
            "incentive_cost_share": INCENTIVE_COST,
            "note": "نرخ‌ها فرض مستند هستند، نه نتیجه‌ی اندازه‌گیری‌شده؛ برای تصمیم مالی از آن استفاده نکنید.",
        },
        "customers_forecast": len(rows),
        "estimated_revenue_toman": round(gross),
        "estimated_net_toman": round(net),
        "by_action": sorted(grouped.values(), key=lambda row: -row["estimated_net_toman"]),
    }
