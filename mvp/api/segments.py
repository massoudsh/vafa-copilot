"""Dynamic audiences, churn/reorder predictions, and the customer-facing portal.

All figures are rule-based estimates over the synthetic snapshot; nothing is
sent and saved segments are tenant-scoped and persisted.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from threading import Lock
from typing import Annotated, Any, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from engine.next_best_action import Customer, churn_risk_ratio, load_customers, loyalty_tier

if __package__:
    from .customers import normalize
    from .loyalty import profile, points_balance, rfm_segment, _active_credit, _coupon_status, _state as loyalty_state
else:
    from customers import normalize
    from loyalty import profile, points_balance, rfm_segment, _active_credit, _coupon_status, _state as loyalty_state

try:
    from mvp.store import store
    from mvp.tenancy import current_tenant
except ModuleNotFoundError:  # imported as a top-level module by mvp/api/main.py
    from store import store
    from tenancy import current_tenant

router = APIRouter(tags=["growth"])

MAX_RULES = 12
MAX_SEGMENTS = 50
SAMPLE_SIZE = 50
REWARD_STEP_POINTS = 1_000

FIELDS = {
    "rfm_segment", "tier", "city", "churn_ratio", "churn_probability",
    "total_orders", "total_spend", "avg_order_value", "days_since_purchase",
    "accepts_marketing", "tag",
}
OPERATORS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "contains"}


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1, max_length=40)
    operator: str = Field(min_length=1, max_length=12)
    value: Any


class SegmentRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(min_length=1, max_length=60)
    rules: list[Rule] = Field(min_length=1, max_length=MAX_RULES)


class SegmentResponse(BaseModel):
    segment_id: int
    name: str
    rules: list[Rule]
    member_count: int


class Prediction(BaseModel):
    customer_id: str
    name: str
    churn_probability: float
    risk_band: str
    expected_next_purchase: date
    days_overdue: int
    replenishment_due: bool
    drivers_fa: str


class PortalResponse(BaseModel):
    customer_id: str
    name: str
    tier: str
    rfm_segment: str
    points_balance: int
    next_reward_points: int
    points_to_next_reward: int
    credit_toman: int
    active_coupons: list[str]
    referrals: int


@dataclass
class Segment:
    segment_id: int
    name: str
    rules: list[Rule]


MODULE = "segments"
_lock = Lock()


def _state(tenant: str | None = None) -> dict:
    return store.load(tenant or current_tenant(), MODULE, lambda: {"segments": {}, "next_id": 1})


def _save(state: dict, tenant: str | None = None) -> None:
    store.save(tenant or current_tenant(), MODULE, state)


def reset(tenant: str | None = None) -> None:
    store.clear(tenant or current_tenant(), MODULE)


def accepts_marketing(c: Customer) -> bool:
    return not c.do_not_disturb and (c.opt_in_sms or c.opt_in_whatsapp or c.opt_in_instagram)


def churn_probability(c: Customer, as_of: date) -> float:
    """Logistic curve over the churn ratio plus complaint and fatigue signals."""
    ratio = churn_risk_ratio(c, as_of)
    score = 1.45 * ratio - 2.05
    if c.messages_last_30d >= 4:
        score += 0.35
    return round(min(max(1 / (1 + math.exp(-score)), 0.02), 0.97), 3)


def risk_band(probability: float) -> str:
    if probability >= 0.7:
        return "critical"
    if probability >= 0.45:
        return "high"
    if probability >= 0.2:
        return "medium"
    return "low"


def churn_drivers(c: Customer, as_of: date) -> str:
    days = max((as_of - c.last_purchase_date).days, 0)
    parts = [f"{days} روز از آخرین خرید گذشته و چرخه‌ی معمول {c.typical_cycle_days} روز است"]
    if c.messages_last_30d >= 4:
        parts.append("سقف پیام ۳۰ روز پر شده")
    if not accepts_marketing(c):
        parts.append("رضایت بازاریابی ثبت نشده")
    return "؛ ".join(parts) + "."


def expected_next_purchase(c: Customer) -> date:
    return c.last_purchase_date + timedelta(days=max(c.typical_cycle_days, 1))


def prediction(c: Customer, as_of: date) -> Prediction:
    probability = churn_probability(c, as_of)
    expected = expected_next_purchase(c)
    overdue = max((as_of - expected).days, 0)
    return Prediction(
        customer_id=c.customer_id,
        name=c.name,
        churn_probability=probability,
        risk_band=risk_band(probability),
        expected_next_purchase=expected,
        days_overdue=overdue,
        replenishment_due=overdue > 0,
        drivers_fa=churn_drivers(c, as_of),
    )


def field_value(field_name: str, c: Customer, as_of: date, tags: dict[str, list[str]]) -> Any:
    if field_name == "rfm_segment":
        return rfm_segment(c, as_of)[0]
    if field_name == "tier":
        return loyalty_tier(c)
    if field_name == "city":
        return c.city
    if field_name == "churn_ratio":
        return round(churn_risk_ratio(c, as_of), 2)
    if field_name == "churn_probability":
        return churn_probability(c, as_of)
    if field_name == "total_orders":
        return c.total_orders
    if field_name == "total_spend":
        return c.total_spend
    if field_name == "avg_order_value":
        return c.avg_order_value
    if field_name == "days_since_purchase":
        return max((as_of - c.last_purchase_date).days, 0)
    if field_name == "accepts_marketing":
        return accepts_marketing(c)
    if field_name == "tag":
        return tags.get(c.customer_id, [])
    raise HTTPException(422, f"فیلد نامعتبر: {field_name}")


def _number(rule: Rule) -> float:
    try:
        return float(rule.value)
    except (TypeError, ValueError):
        raise HTTPException(422, f"مقدار عددی لازم است برای {rule.field}")


def matches(rule: Rule, actual: Any) -> bool:
    if rule.operator in {"gt", "gte", "lt", "lte"}:
        expected = _number(rule)
        if rule.operator == "gt":
            return actual > expected
        if rule.operator == "gte":
            return actual >= expected
        if rule.operator == "lt":
            return actual < expected
        return actual <= expected
    if rule.operator == "eq":
        return actual == rule.value if isinstance(actual, bool) else normalize(str(actual)) == normalize(str(rule.value))
    if rule.operator == "neq":
        return not matches(Rule(field=rule.field, operator="eq", value=rule.value), actual)
    if rule.operator == "in":
        if not isinstance(rule.value, list):
            raise HTTPException(422, f"مقدار فیلد {rule.field} باید فهرست باشد")
        return any(normalize(str(actual)) == normalize(str(item)) for item in rule.value)
    if rule.operator == "contains":
        return isinstance(actual, list) and any(normalize(str(rule.value)) == normalize(str(item)) for item in actual)
    raise HTTPException(422, f"عملگر نامعتبر: {rule.operator}")


def validate_rules(rules: list[Rule]) -> None:
    for rule in rules:
        if rule.field not in FIELDS:
            raise HTTPException(422, f"فیلد نامعتبر: {rule.field}")
        if rule.operator not in OPERATORS:
            raise HTTPException(422, f"عملگر نامعتبر: {rule.operator}")
        if rule.field == "tag" and rule.operator not in {"contains", "eq", "neq"}:
            raise HTTPException(422, "برای برچسب فقط contains، eq یا neq مجاز است")
        if rule.field in {"rfm_segment", "tier", "city"} and rule.operator not in {"eq", "neq", "in"}:
            raise HTTPException(422, f"برای {rule.field} فقط eq، neq یا in مجاز است")


def members(rules: list[Rule], as_of: date, tags: dict[str, list[str]]) -> list[Customer]:
    customers = load_customers()
    return [
        c for c in customers.values()
        if all(matches(rule, field_value(rule.field, c, as_of, tags)) for rule in rules)
    ]


def _tags() -> dict[str, list[str]]:
    try:
        if __package__:
            from . import customers as customer_module
        else:
            import customers as customer_module
        return dict(customer_module._state()["tags"])
    except Exception:
        return {}


def _segment_response(segment: Segment, as_of: date) -> SegmentResponse:
    return SegmentResponse(
        segment_id=segment.segment_id,
        name=segment.name,
        rules=segment.rules,
        member_count=len(members(segment.rules, as_of, _tags())),
    )


AsOf = Annotated[Optional[date], Query(description="Evaluation date; defaults to today.")]


@router.post("/segments/preview")
def preview_segment(request: SegmentRequest, as_of: AsOf = None):
    as_of = as_of or date.today()
    validate_rules(request.rules)
    found = members(request.rules, as_of, _tags())
    return {
        "name": request.name,
        "as_of": as_of,
        "member_count": len(found),
        "sample": [profile(c, as_of) for c in found[:SAMPLE_SIZE]],
    }


@router.post("/segments", response_model=SegmentResponse, status_code=201)
def create_segment(request: SegmentRequest, as_of: AsOf = None):
    as_of = as_of or date.today()
    validate_rules(request.rules)
    with _lock:
        state = _state()
        if len(state["segments"]) >= MAX_SEGMENTS:
            raise HTTPException(422, "سقف بخش‌های ذخیره‌شده پر شده است")
        if any(segment.name == request.name for segment in state["segments"].values()):
            raise HTTPException(409, "بخشی با این نام وجود دارد")
        segment = Segment(state["next_id"], request.name, request.rules)
        state["next_id"] += 1
        state["segments"][segment.segment_id] = segment
        _save(state)
    return _segment_response(segment, as_of)


@router.get("/segments", response_model=list[SegmentResponse])
def list_segments(as_of: AsOf = None):
    as_of = as_of or date.today()
    return [_segment_response(segment, as_of) for segment in _state()["segments"].values()]


@router.get("/segments/{segment_id}")
def get_segment(segment_id: int, as_of: AsOf = None):
    as_of = as_of or date.today()
    segment = _state()["segments"].get(segment_id)
    if segment is None:
        raise HTTPException(404, "بخش یافت نشد")
    found = members(segment.rules, as_of, _tags())
    return {
        **_segment_response(segment, as_of).model_dump(),
        "customers": [prediction(c, as_of) for c in found[:SAMPLE_SIZE]],
    }


@router.delete("/segments/{segment_id}", response_model=SegmentResponse)
def delete_segment(segment_id: int, as_of: AsOf = None):
    as_of = as_of or date.today()
    with _lock:
        state = _state()
        segment = state["segments"].pop(segment_id, None)
        if segment is None:
            raise HTTPException(404, "بخش یافت نشد")
        _save(state)
    return _segment_response(segment, as_of)


@router.get("/predictions", response_model=list[Prediction])
def list_predictions(as_of: AsOf = None, risk_band_: Annotated[Optional[str], Query(alias="risk_band")] = None):
    as_of = as_of or date.today()
    if risk_band_ is not None and risk_band_ not in {"low", "medium", "high", "critical"}:
        raise HTTPException(422, "باند ریسک نامعتبر است")
    results = [prediction(c, as_of) for c in load_customers().values()]
    results.sort(key=lambda item: item.churn_probability, reverse=True)
    return [item for item in results if risk_band_ is None or item.risk_band == risk_band_]


@router.get("/predictions/summary")
def prediction_summary(as_of: AsOf = None):
    as_of = as_of or date.today()
    results = [prediction(c, as_of) for c in load_customers().values()]
    bands: dict[str, int] = {"low": 0, "medium": 0, "high": 0, "critical": 0}
    for item in results:
        bands[item.risk_band] += 1
    return {
        "as_of": as_of,
        "total": len(results),
        "risk_bands": bands,
        "replenishment_due": sum(item.replenishment_due for item in results),
        "is_estimate": True,
        "model": "rule-based logistic over churn ratio, complaint and fatigue signals",
    }


@router.get("/predictions/{customer_id}", response_model=Prediction)
def one_prediction(customer_id: str, as_of: AsOf = None):
    as_of = as_of or date.today()
    c = load_customers().get(customer_id)
    if c is None:
        raise HTTPException(404, "مشتری یافت نشد")
    return prediction(c, as_of)


@router.get("/portal/{customer_id}", response_model=PortalResponse)
def customer_portal(customer_id: str, as_of: AsOf = None):
    as_of = as_of or date.today()
    c = load_customers().get(customer_id)
    if c is None:
        raise HTTPException(404, "مشتری یافت نشد")
    balance = points_balance(customer_id, as_of)
    credit = sum(grant.remaining_toman for grant in _active_credit(customer_id, as_of))
    coupons = [
        coupon.code for coupon in loyalty_state()["coupons"].values()
        if coupon.customer_id == customer_id and _coupon_status(coupon, as_of).value == "active"
    ]
    try:
        if __package__:
            from . import customers as customer_module
        else:
            import customers as customer_module
        referrals = sum(1 for referred in customer_module._state()["referrals"].values() if referred == customer_id)
    except Exception:
        referrals = 0
    next_reward = (balance // REWARD_STEP_POINTS + 1) * REWARD_STEP_POINTS
    return PortalResponse(
        customer_id=customer_id,
        name=c.name,
        tier=loyalty_tier(c),
        rfm_segment=rfm_segment(c, as_of)[0],
        points_balance=balance,
        next_reward_points=next_reward,
        points_to_next_reward=next_reward - balance,
        credit_toman=credit,
        active_coupons=coupons,
        referrals=referrals,
    )
