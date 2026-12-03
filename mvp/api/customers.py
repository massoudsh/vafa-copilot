"""Synthetic customer workspace; mutations are review-only and lost on restart."""

from datetime import date
from threading import RLock

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from engine.next_best_action import load_customers, load_cart_events, load_conversations, decide
if __package__:
    from .loyalty import profile, points_balance
else:
    from loyalty import profile, points_balance

try:
    from mvp.store import store
    from mvp.tenancy import current_tenant
except ModuleNotFoundError:  # imported as a top-level module by mvp/api/main.py
    from store import store
    from tenancy import current_tenant

router = APIRouter(prefix="/customers", tags=["customers"])
MODULE = "customers"
_lock = RLock()
MAX_ACTIVE_REFERRALS = 5


class TextModel(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")


class Tags(TextModel):
    tags: list[str] = Field(max_length=10)


class Referral(TextModel):
    referred_id: str = Field(min_length=1, max_length=40)


class Feedback(TextModel):
    score: int = Field(ge=0, le=10, strict=True)
    comment: str = Field(default="", max_length=500)


def _state(tenant: str | None = None) -> dict:
    return store.load(tenant or current_tenant(), MODULE,
                      lambda: {"tags": {}, "referrals": {}, "feedback": {}})


def _save(state: dict, tenant: str | None = None) -> None:
    store.save(tenant or current_tenant(), MODULE, state)


def reset(tenant: str | None = None) -> None:
    store.clear(tenant or current_tenant(), MODULE)


def customer(customer_id):
    value = load_customers().get(customer_id)
    if value is None:
        raise HTTPException(404, "مشتری یافت نشد")
    return value


def normalize(value):
    return value.casefold().replace("ي", "ی").replace("ك", "ک").strip()


@router.get("")
def directory(q: str = Query(default="", max_length=100), tag: str | None = None,
              as_of: date | None = None):
    as_of = as_of or date.today()
    state = _state()
    return [
        {**profile(c, as_of).model_dump(), "tags": state["tags"].get(c.customer_id, []),
         "points": points_balance(c.customer_id, as_of)}
        for c in load_customers().values()
        if normalize(q) in normalize(f"{c.customer_id} {c.name} {c.city}")
        and (tag is None or normalize(tag) in state["tags"].get(c.customer_id, []))
    ]


@router.get("/feedback/summary")
def feedback_summary():
    scores = [item["score"] for item in _state()["feedback"].values()]
    count = len(scores)
    promoters = sum(score >= 9 for score in scores)
    detractors = sum(score <= 6 for score in scores)
    return {"responses": count, "promoters": promoters, "detractors": detractors,
            "passives": count - promoters - detractors,
            "nps": round(100 * (promoters - detractors) / count, 1) if count else None,
            "data_source": "synthetic_manual_feedback"}


@router.get("/{customer_id}")
def customer_360(customer_id: str, as_of: date | None = None):
    c = customer(customer_id)
    as_of = as_of or date.today()
    carts = [e for e in load_cart_events().get(customer_id, []) if date.fromisoformat(e["date"]) <= as_of]
    conversations = [e for e in load_conversations().get(customer_id, []) if date.fromisoformat(e["date"]) <= as_of]
    state = _state()
    return {"profile": profile(c, as_of), "points": points_balance(customer_id, as_of),
                "tags": state["tags"].get(customer_id, []), "cart_events": carts,
                "conversations": conversations, "recommendation": decide(c, carts, conversations, as_of),
                "consent": {"sms": c.opt_in_sms, "whatsapp": c.opt_in_whatsapp,
                            "instagram_dm": c.opt_in_instagram, "do_not_disturb": c.do_not_disturb},
                "referrals": [key for key, value in state["referrals"].items() if value == customer_id],
                "referred_by": state["referrals"].get(customer_id), "feedback": state["feedback"].get(customer_id),
                "as_of": as_of, "synthetic": True}


@router.put("/{customer_id}/tags")
def set_tags(customer_id: str, request: Tags):
    customer(customer_id)
    tags = list(dict.fromkeys(normalize(tag) for tag in request.tags))
    if any(not tag or len(tag) > 40 for tag in tags):
        raise HTTPException(422, "برچسب باید ۱ تا ۴۰ نویسه باشد")
    with _lock:
        state = _state()
        state["tags"][customer_id] = tags
        _save(state)
    return {"customer_id": customer_id, "tags": tags}


@router.post("/{customer_id}/referrals", status_code=201)
def add_referral(customer_id: str, request: Referral):
    customer(customer_id)
    customer(request.referred_id)
    if customer_id == request.referred_id:
        raise HTTPException(422, "معرف و دعوت‌شده باید متفاوت باشند")
    with _lock:
        state = _state()
        referrals = state["referrals"]
        active_count = sum(value == customer_id for value in referrals.values())
        if active_count >= MAX_ACTIVE_REFERRALS:
            raise HTTPException(422, "سقف دعوت فعال این مشتری پر شده است")
        if request.referred_id in referrals:
            raise HTTPException(409, "برای این مشتری معرف ثبت شده است")
        ancestor = customer_id
        while ancestor in referrals:
            ancestor = referrals[ancestor]
            if ancestor == request.referred_id:
                raise HTTPException(422, "زنجیره دعوت نمی‌تواند حلقه داشته باشد")
        referrals[request.referred_id] = customer_id
        _save(state)
    return {"referrer_id": customer_id, "referred_id": request.referred_id,
            "reward_issued": False, "status": "recorded_for_review"}


@router.put("/{customer_id}/feedback")
def save_feedback(customer_id: str, request: Feedback):
    customer(customer_id)
    with _lock:
        state = _state()
        state["feedback"][customer_id] = {**request.model_dump(), "recorded_on": date.today()}
        _save(state)
        return {"customer_id": customer_id, **state["feedback"][customer_id]}
