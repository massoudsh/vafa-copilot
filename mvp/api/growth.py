"""Customer lifetime value, cohort retention, forecast routes, and attribution.

Every number here is a rule-based estimate over the synthetic snapshot, labelled
as such; attribution uses recorded experiment outcomes rather than assumptions.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from engine.next_best_action import (
    churn_risk_ratio,
    decide,
    load_cart_events,
    load_conversations,
    load_customers,
)

try:
    from . import delivery, experiments
    from .loyalty import rfm_segment
    from .segments import churn_probability
except (ImportError, ModuleNotFoundError):
    import delivery
    import experiments
    from loyalty import rfm_segment
    from segments import churn_probability

router = APIRouter(tags=["growth"])

HORIZON_YEARS = 2
HIGH_VALUE_TOMAN = 3_000_000
MEDIUM_VALUE_TOMAN = 1_000_000


class ClvResponse(BaseModel):
    customer_id: str
    name: str
    rfm_segment: str
    churn_probability: float
    annual_value_toman: int
    clv_toman: int
    value_tier: str
    is_estimate: bool = True
    formula_fa: str


def lifetime_value(customer, as_of: date) -> ClvResponse:
    purchases_per_year = 365 / max(customer.typical_cycle_days, 1)
    annual_value = customer.avg_order_value * purchases_per_year
    survival = 1 - churn_probability(customer, as_of)
    clv = annual_value * HORIZON_YEARS * survival
    tier = "high" if clv >= HIGH_VALUE_TOMAN else "medium" if clv >= MEDIUM_VALUE_TOMAN else "low"
    return ClvResponse(
        customer_id=customer.customer_id,
        name=customer.name,
        rfm_segment=rfm_segment(customer, as_of)[0],
        churn_probability=round(churn_probability(customer, as_of), 3),
        annual_value_toman=round(annual_value),
        clv_toman=round(clv),
        value_tier=tier,
        formula_fa=(
            f"AOV × تعداد خرید در سال ({purchases_per_year:.1f}) × افق {HORIZON_YEARS} سال "
            f"× (۱ − احتمال ریزش). برآورد قاعده‌محور است، نه مدل آموزش‌دیده."
        ),
    )


@router.get("/clv", response_model=list[ClvResponse])
def list_clv(as_of: Annotated[Optional[date], Query()] = None,
             value_tier: Annotated[Optional[str], Query()] = None):
    as_of = as_of or date.today()
    if value_tier is not None and value_tier not in {"low", "medium", "high"}:
        raise HTTPException(422, "سطح ارزش نامعتبر است")
    rows = [lifetime_value(customer, as_of) for customer in load_customers().values()]
    rows.sort(key=lambda row: row.clv_toman, reverse=True)
    return [row for row in rows if value_tier is None or row.value_tier == value_tier]


@router.get("/clv/{customer_id}", response_model=ClvResponse)
def one_clv(customer_id: str, as_of: Annotated[Optional[date], Query()] = None):
    as_of = as_of or date.today()
    customer = load_customers().get(customer_id)
    if customer is None:
        raise HTTPException(404, "مشتری یافت نشد")
    return lifetime_value(customer, as_of)


@router.get("/cohorts")
def cohorts(as_of: Annotated[Optional[date], Query()] = None):
    """Observed current activity by first-purchase month.

    The snapshot has no order history, so this is not a historical retention
    curve: it is the share of each signup cohort that is still inside its usual
    purchase cycle today.
    """
    as_of = as_of or date.today()
    grouped: dict[str, dict] = {}
    for customer in load_customers().values():
        if customer.first_purchase_date is None:
            continue
        key = customer.first_purchase_date.strftime("%Y-%m")
        bucket = grouped.setdefault(key, {
            "cohort": key, "customers": 0, "active": 0, "total_spend_toman": 0, "total_orders": 0,
        })
        bucket["customers"] += 1
        bucket["total_spend_toman"] += customer.total_spend
        bucket["total_orders"] += customer.total_orders
        if churn_risk_ratio(customer, as_of) <= 1.0:
            bucket["active"] += 1
    rows = []
    for key in sorted(grouped):
        bucket = grouped[key]
        rows.append({
            **bucket,
            "retained_rate": round(bucket["active"] / bucket["customers"], 3),
            "avg_spend_toman": round(bucket["total_spend_toman"] / bucket["customers"]),
        })
    return {
        "as_of": as_of,
        "cohorts": rows,
        "is_estimate": True,
        "definition_fa": "نسبت مشتریانی از هر ماهِ اولین خرید که امروز هنوز داخل چرخه‌ی معمول خریدشان هستند؛ تاریخچه‌ی سفارش موجود نیست.",
    }


@router.get("/forecast")
def get_forecast(as_of: Annotated[Optional[date], Query()] = None):
    return experiments.forecast(as_of or date.today())


@router.get("/forecast/{customer_id}")
def customer_forecast(customer_id: str, as_of: Annotated[Optional[date], Query()] = None):
    as_of = as_of or date.today()
    customers = load_customers()
    if customer_id not in customers:
        raise HTTPException(404, "مشتری یافت نشد")
    action = decide(
        customers[customer_id], load_cart_events().get(customer_id, []),
        load_conversations().get(customer_id, []), as_of,
        delivery.effective_signals(customer_id, as_of),
    )
    rate = experiments.ACCEPTANCE_RATES.get(action.action_type)
    if rate is None:
        return {"customer_id": customer_id, "action_type": action.action_type,
                "estimated_revenue_toman": 0, "is_estimate": True,
                "note_fa": "برای این اقدام پیش‌بینی درآمد تعریف نشده است."}
    expected = customers[customer_id].avg_order_value * rate
    cost = expected * experiments.INCENTIVE_COST.get(action.action_type, 0.0)
    return {
        "customer_id": customer_id,
        "action_type": action.action_type,
        "assumed_acceptance_rate": rate,
        "estimated_revenue_toman": round(expected),
        "estimated_net_toman": round(expected - cost),
        "is_estimate": True,
        "note_fa": "برآورد بر پایه‌ی AOV و نرخ پذیرش فرضی؛ نتیجه‌ی قطعی نیست.",
    }


@router.get("/attribution")
def attribution():
    """Incremental lift measured against each experiment's holdout variant.

    Only experiments that define a holdout can produce an incremental estimate;
    everything else is reported as not measurable instead of being guessed.
    """
    customers = load_customers()
    rows = []
    for experiment in experiments.all_experiments():
        holdout = next((variant.name for variant in experiment.variants if variant.is_holdout), None)
        if holdout is None:
            continue
        rates = experiments._rates(experiment)
        holdout_exposures, holdout_hits = rates.get(holdout, (0, 0))
        if not holdout_exposures:
            rows.append({"experiment_id": experiment.experiment_id, "name": experiment.name,
                         "measurable": False, "note_fa": "هولداوت هنوز نمونه ندارد."})
            continue
        holdout_rate = holdout_hits / holdout_exposures
        variants = []
        incremental_conversions = 0.0
        incremental_revenue = 0.0
        for variant in experiment.variants:
            if variant.is_holdout:
                continue
            exposures, hits = rates.get(variant.name, (0, 0))
            if not exposures:
                continue
            rate = hits / exposures
            delta = rate - holdout_rate
            conversions = delta * exposures
            revenue = sum(experiment.revenue.get(key, 0) for key, name in experiment.exposures.items()
                          if name == variant.name)
            per_conversion = revenue / hits if hits else 0.0
            incremental_conversions += conversions
            incremental_revenue += conversions * per_conversion
            variants.append({
                "variant": variant.name,
                "exposures": exposures,
                "conversion_rate": round(rate, 4),
                "incremental_rate_vs_holdout": round(delta, 4),
                "incremental_conversions": round(conversions, 2),
                "incremental_revenue_toman": round(conversions * per_conversion),
            })
        rows.append({
            "experiment_id": experiment.experiment_id,
            "name": experiment.name,
            "measurable": True,
            "holdout": holdout,
            "holdout_rate": round(holdout_rate, 4),
            "variants": variants,
            "incremental_conversions": round(incremental_conversions, 2),
            "incremental_revenue_toman": round(incremental_revenue),
        })
    total = sum(row.get("incremental_revenue_toman", 0) for row in rows if row.get("measurable"))
    return {
        "is_estimate": True,
        "definition_fa": "درآمد افزایشی = (نرخ تبدیل نسخه − نرخ هولداوت) × تعداد مواجهه × درآمد هر تبدیل. فقط آزمایش‌های دارای هولداوت قابل اندازه‌گیری‌اند.",
        "experiments": rows,
        "incremental_revenue_toman": round(total),
        "customers_total": len(customers),
    }
