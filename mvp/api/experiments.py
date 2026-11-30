"""A/B experiments and a revenue forecast with explicit assumptions.

Experiments assign customers deterministically, record exposures and outcomes,
and report per-variant conversion with a two-proportion z-test. Nothing is sent
and all state is in memory.
"""

from __future__ import annotations

import math
import zlib
from dataclasses import dataclass, field
from datetime import date
from threading import Lock
from typing import Annotated, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from engine.next_best_action import decide, load_cart_events, load_conversations, load_customers, run_all

router = APIRouter(tags=["growth"])

MIN_VARIANTS = 2
MAX_VARIANTS = 4
MAX_EXPERIMENTS = 30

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


class VariantIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(min_length=1, max_length=40)
    weight: int = Field(default=1, ge=1, le=100)


class ExperimentRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(min_length=1, max_length=60)
    variants: list[VariantIn] = Field(min_length=MIN_VARIANTS, max_length=MAX_VARIANTS)


class OutcomeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: str = Field(min_length=1, max_length=40)
    converted: bool
    revenue_toman: int = Field(default=0, ge=0, le=10_000_000_000)


class VariantResult(BaseModel):
    name: str
    weight: int
    exposures: int
    conversions: int
    conversion_rate: float
    revenue_toman: int
    lift_vs_control: Optional[float] = None
    p_value: Optional[float] = None
    is_significant: bool = False


class ExperimentResponse(BaseModel):
    experiment_id: int
    name: str
    variants: list[VariantResult]
    leader: Optional[str] = None
    is_conclusive: bool = False
    note_fa: str


@dataclass
class Experiment:
    experiment_id: int
    name: str
    variants: list[VariantIn]
    exposures: dict[str, str] = field(default_factory=dict)
    conversions: dict[str, bool] = field(default_factory=dict)
    revenue: dict[str, int] = field(default_factory=dict)


_experiments: dict[int, Experiment] = {}
_next_id = 1
_lock = Lock()


def reset() -> None:
    global _next_id
    with _lock:
        _experiments.clear()
        _next_id = 1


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


def summarize(experiment: Experiment) -> ExperimentResponse:
    results: list[VariantResult] = []
    control = experiment.variants[0].name
    control_hits = sum(1 for key, value in experiment.conversions.items()
                       if experiment.exposures.get(key) == control and value)
    control_n = sum(1 for value in experiment.exposures.values() if value == control)
    for variant in experiment.variants:
        exposed = [key for key, name in experiment.exposures.items() if name == variant.name]
        hits = sum(1 for key in exposed if experiment.conversions.get(key))
        revenue = sum(experiment.revenue.get(key, 0) for key in exposed)
        rate = round(hits / len(exposed), 4) if exposed else 0.0
        lift = p_value = None
        significant = False
        if variant.name != control and exposed and control_n:
            control_rate = control_hits / control_n
            lift = round((rate - control_rate) / control_rate, 4) if control_rate else None
            p_value = two_proportion_p(control_hits, control_n, hits, len(exposed))
            significant = p_value is not None and p_value < 0.05
        results.append(VariantResult(
            name=variant.name, weight=variant.weight, exposures=len(exposed), conversions=hits,
            conversion_rate=rate, revenue_toman=revenue, lift_vs_control=lift,
            p_value=p_value, is_significant=significant,
        ))
    conclusive = [item for item in results[1:] if item.is_significant]
    leader = conclusive[0].name if conclusive else None
    if not any(item.exposures for item in results):
        note = "هنوز هیچ مشتری به این آزمایش اختصاص داده نشده است."
    elif leader:
        note = f"«{leader}» تفاوت معناداری با گروه کنترل دارد (p < 0.05)، اما این نتیجه ساختگی و کوچک‌مقیاس است."
    else:
        note = "تفاوت معناداری دیده نمی‌شود؛ تا رسیدن به حجم نمونه‌ی کافی نتیجه نگیرید."
    return ExperimentResponse(
        experiment_id=experiment.experiment_id, name=experiment.name,
        variants=results, leader=leader, is_conclusive=bool(leader), note_fa=note,
    )


def _find(experiment_id: int) -> Experiment:
    experiment = _experiments.get(experiment_id)
    if experiment is None:
        raise HTTPException(404, "آزمایش یافت نشد")
    return experiment


@router.get("/experiments")
def list_experiments():
    return [summarize(experiment) for experiment in _experiments.values()]


@router.post("/experiments", response_model=ExperimentResponse, status_code=201)
def create_experiment(request: ExperimentRequest):
    names = [variant.name for variant in request.variants]
    if len(set(names)) != len(names):
        raise HTTPException(422, "نام نسخه‌ها باید یکتا باشد")
    global _next_id
    with _lock:
        if len(_experiments) >= MAX_EXPERIMENTS:
            raise HTTPException(422, "سقف آزمایش‌های فعال پر شده است")
        experiment = Experiment(_next_id, request.name, request.variants)
        _next_id += 1
        _experiments[experiment.experiment_id] = experiment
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
        variant = assign_variant(experiment, customer_id)
        experiment.exposures.setdefault(customer_id, variant)
    return {"experiment_id": experiment_id, "customer_id": customer_id, "variant": experiment.exposures[customer_id]}


@router.post("/experiments/{experiment_id}/outcomes", response_model=ExperimentResponse)
def record_outcome(experiment_id: int, request: OutcomeRequest):
    experiment = _find(experiment_id)
    if request.customer_id not in experiment.exposures:
        raise HTTPException(409, "این مشتری هنوز به آزمایش اختصاص داده نشده است")
    with _lock:
        experiment.conversions[request.customer_id] = request.converted
        experiment.revenue[request.customer_id] = request.revenue_toman if request.converted else 0
    return summarize(experiment)


def forecast(as_of: date) -> dict:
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


@router.get("/forecast")
def get_forecast(as_of: Annotated[Optional[date], Query()] = None):
    return forecast(as_of or date.today())


@router.get("/forecast/{customer_id}")
def customer_forecast(customer_id: str, as_of: Annotated[Optional[date], Query()] = None):
    as_of = as_of or date.today()
    customers = load_customers()
    if customer_id not in customers:
        raise HTTPException(404, "مشتری یافت نشد")
    action = decide(customers[customer_id], load_cart_events().get(customer_id, []),
                    load_conversations().get(customer_id, []), as_of)
    rate = ACCEPTANCE_RATES.get(action.action_type)
    if rate is None:
        return {"customer_id": customer_id, "action_type": action.action_type,
                "estimated_revenue_toman": 0, "is_estimate": True, "note_fa": "برای این اقدام پیش‌بینی درآمد تعریف نشده است."}
    expected = customers[customer_id].avg_order_value * rate
    cost = expected * INCENTIVE_COST.get(action.action_type, 0.0)
    return {
        "customer_id": customer_id,
        "action_type": action.action_type,
        "assumed_acceptance_rate": rate,
        "estimated_revenue_toman": round(expected),
        "estimated_net_toman": round(expected - cost),
        "is_estimate": True,
        "note_fa": "برآورد بر پایه‌ی AOV و نرخ پذیرش فرضی؛ نتیجه‌ی قطعی نیست.",
    }
