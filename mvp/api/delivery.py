"""Delivery ledger: the record of what was (simulated as) sent.

Frequency caps, consent and unsubscribes are evaluated against this ledger
rather than the static CSV aggregate, and idempotency keys make retries safe.
Nothing leaves the process; "delivered" means recorded.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import Enum
from threading import Lock
from typing import Annotated, Optional

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from engine.next_best_action import load_customers

try:
    from mvp.store import store
    from mvp.tenancy import current_tenant
except ModuleNotFoundError:  # imported as a top-level module by mvp/api/main.py
    from store import store
    from tenancy import current_tenant

router = APIRouter(prefix="/delivery", tags=["delivery"])
campaign_router = APIRouter(prefix="/campaigns", tags=["delivery"])

MODULE = "delivery"
CAP_WINDOW_DAYS = 30
MAX_MESSAGES_PER_WINDOW = 4
MAX_MESSAGE_LENGTH = 1000
CHANNELS = {"sms", "whatsapp", "instagram_dm"}

_lock = Lock()


class SendStatus(str, Enum):
    queued = "queued"
    delivered = "delivered"
    failed = "failed"
    cancelled = "cancelled"


TERMINAL = {SendStatus.delivered, SendStatus.failed, SendStatus.cancelled}


class SendRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    customer_id: str = Field(min_length=1, max_length=40)
    channel: str = Field(min_length=1, max_length=20)
    message_fa: str = Field(min_length=1, max_length=MAX_MESSAGE_LENGTH)
    campaign_id: Optional[int] = Field(default=None, ge=0)


class StatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: SendStatus


class UnsubscribeRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    customer_id: str = Field(min_length=1, max_length=40)
    channels: list[str] = Field(default_factory=lambda: sorted(CHANNELS), max_length=3)


class SendResponse(BaseModel):
    send_id: int
    customer_id: str
    campaign_id: Optional[int]
    channel: str
    message_fa: str
    status: SendStatus
    sent_on: date
    idempotency_key: str


@dataclass
class Send:
    send_id: int
    customer_id: str
    campaign_id: Optional[int]
    channel: str
    message_fa: str
    status: SendStatus
    sent_on: date
    idempotency_key: str


@dataclass
class OptOut:
    customer_id: str
    channels: list[str] = field(default_factory=list)
    recorded_on: date = field(default_factory=date.today)


def _state(tenant: str | None = None) -> dict:
    return store.load(tenant or current_tenant(), MODULE,
                      lambda: {"sends": [], "next_id": 1, "keys": {}, "opt_outs": {}})


def _save(state: dict, tenant: str | None = None) -> None:
    store.save(tenant or current_tenant(), MODULE, state)


def reset(tenant: str | None = None) -> None:
    store.clear(tenant or current_tenant(), MODULE)


def _response(send: Send) -> SendResponse:
    return SendResponse(**{item: getattr(send, item) for item in SendResponse.model_fields})


def _count_in_window(sends: list[Send], customer_id: str, as_of: date) -> int:
    start = as_of - timedelta(days=CAP_WINDOW_DAYS)
    return sum(
        1 for send in sends
        if send.customer_id == customer_id
        and send.status != SendStatus.cancelled
        and start <= send.sent_on <= as_of
    )


def messages_last_30d(customer_id: str, as_of: date) -> int:
    return _count_in_window(_state()["sends"], customer_id, as_of)


def opt_out(customer_id: str) -> Optional[OptOut]:
    return _state()["opt_outs"].get(customer_id)


def effective_signals(customer_id: str, as_of: date) -> dict:
    """Signals the decision engine should use, combining CSV consent with the ledger.

    The static CSV aggregate is a floor, never a ceiling: real sends can only
    increase the observed message count, and an unsubscribe always wins.
    """
    customer = load_customers().get(customer_id)
    if customer is None:
        return {}
    state = _state()
    blocked = state["opt_outs"].get(customer_id)
    blocked_channels = set(blocked.channels) if blocked else set()
    overrides: dict = {
        "messages_last_30d": max(customer.messages_last_30d, _count_in_window(state["sends"], customer_id, as_of)),
    }
    if "sms" in blocked_channels:
        overrides["opt_in_sms"] = False
    if "whatsapp" in blocked_channels:
        overrides["opt_in_whatsapp"] = False
    if "instagram_dm" in blocked_channels:
        overrides["opt_in_instagram"] = False
    if blocked_channels >= CHANNELS:
        overrides["do_not_disturb"] = True
    return overrides


def _blocking_reason(customer_id: str, channel: str, as_of: date, sends: list[Send]) -> Optional[str]:
    customer = load_customers().get(customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="مشتری یافت نشد")
    if channel not in CHANNELS:
        raise HTTPException(status_code=422, detail=f"کانال نامعتبر: {channel}")
    if customer.do_not_disturb:
        raise HTTPException(status_code=422, detail="مشتری در لیست عدم ارسال پیام است")
    consent = {"sms": customer.opt_in_sms, "whatsapp": customer.opt_in_whatsapp,
               "instagram_dm": customer.opt_in_instagram}
    blocked = _state()["opt_outs"].get(customer_id)
    if blocked and channel in blocked.channels:
        raise HTTPException(status_code=422, detail="مشتری از این کانال انصراف داده است")
    if not consent.get(channel):
        raise HTTPException(status_code=422, detail="رضایت ارسال پیام در این کانال ثبت نشده است")
    if _count_in_window(sends, customer_id, as_of) >= MAX_MESSAGES_PER_WINDOW:
        return f"سقف {MAX_MESSAGES_PER_WINDOW} پیام در {CAP_WINDOW_DAYS} روز پر شده است"
    return None


def record_send(customer_id: str, channel: str, message_fa: str, idempotency_key: str,
                as_of: date, campaign_id: Optional[int] = None) -> tuple[SendResponse, bool]:
    """Creates a queued send. Returns (send, created) where created is False on replay."""
    if not idempotency_key or len(idempotency_key) > 120:
        raise HTTPException(status_code=422, detail="کلید یکتای ارسال (Idempotency-Key) لازم است")
    with _lock:
        state = _state()
        existing = state["keys"].get(idempotency_key)
        if existing is not None:
            for send in state["sends"]:
                if send.send_id == existing:
                    return _response(send), False
        reason = _blocking_reason(customer_id, channel, as_of, state["sends"])
        if reason:
            raise HTTPException(status_code=422, detail=reason)
        send = Send(state["next_id"], customer_id, campaign_id, channel, message_fa,
                    SendStatus.queued, as_of, idempotency_key)
        state["next_id"] += 1
        state["sends"].append(send)
        state["keys"][idempotency_key] = send.send_id
        _save(state)
    return _response(send), True


@router.post("/sends", response_model=SendResponse)
def create_send(
    request: SendRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    as_of: Annotated[Optional[date], Query()] = None,
):
    send, created = record_send(request.customer_id, request.channel, request.message_fa,
                                idempotency_key, as_of or date.today(), request.campaign_id)
    return send


@router.get("/sends", response_model=list[SendResponse])
def list_sends(customer_id: Annotated[Optional[str], Query()] = None,
               as_of: Annotated[Optional[date], Query()] = None):
    as_of = as_of or date.today()
    return [
        _response(send) for send in _state()["sends"]
        if (customer_id is None or send.customer_id == customer_id) and send.sent_on <= as_of
    ]


@router.get("/caps/{customer_id}")
def caps(customer_id: str, as_of: Annotated[Optional[date], Query()] = None):
    if customer_id not in load_customers():
        raise HTTPException(status_code=404, detail="مشتری یافت نشد")
    as_of = as_of or date.today()
    used = messages_last_30d(customer_id, as_of)
    return {
        "customer_id": customer_id,
        "window_days": CAP_WINDOW_DAYS,
        "limit": MAX_MESSAGES_PER_WINDOW,
        "used": used,
        "remaining": max(MAX_MESSAGES_PER_WINDOW - used, 0),
    }


@router.post("/sends/{send_id}/status", response_model=SendResponse)
def set_status(send_id: int, request: StatusRequest):
    with _lock:
        state = _state()
        send = next((item for item in state["sends"] if item.send_id == send_id), None)
        if send is None:
            raise HTTPException(status_code=404, detail="ارسال یافت نشد")
        if send.status in TERMINAL:
            raise HTTPException(status_code=409, detail="وضعیت این ارسال نهایی شده است")
        send.status = request.status
        _save(state)
    return _response(send)


@router.post("/unsubscribe")
def unsubscribe(request: UnsubscribeRequest):
    if request.customer_id not in load_customers():
        raise HTTPException(status_code=404, detail="مشتری یافت نشد")
    invalid = [channel for channel in request.channels if channel not in CHANNELS]
    if invalid:
        raise HTTPException(status_code=422, detail=f"کانال نامعتبر: {', '.join(invalid)}")
    with _lock:
        state = _state()
        current = state["opt_outs"].get(request.customer_id)
        channels = sorted(set(current.channels if current else []) | set(request.channels))
        state["opt_outs"][request.customer_id] = OptOut(request.customer_id, channels, date.today())
        _save(state)
    return {"customer_id": request.customer_id, "channels": channels}


@router.post("/resubscribe")
def resubscribe(request: UnsubscribeRequest):
    if request.customer_id not in load_customers():
        raise HTTPException(status_code=404, detail="مشتری یافت نشد")
    with _lock:
        state = _state()
        current = state["opt_outs"].get(request.customer_id)
        if current is None:
            raise HTTPException(status_code=404, detail="انصرافی برای این مشتری ثبت نشده است")
        remaining = sorted(set(current.channels) - set(request.channels))
        if remaining:
            state["opt_outs"][request.customer_id] = OptOut(request.customer_id, remaining, current.recorded_on)
        else:
            state["opt_outs"].pop(request.customer_id, None)
        _save(state)
    return {"customer_id": request.customer_id, "channels": remaining}


@router.get("/summary")
def delivery_summary():
    state = _state()
    return {
        "total": len(state["sends"]),
        "status_counts": dict(Counter(send.status.value for send in state["sends"])),
        "channel_counts": dict(Counter(send.channel for send in state["sends"])),
        "unsubscribed_customers": len(state["opt_outs"]),
        "limit_per_window": MAX_MESSAGES_PER_WINDOW,
        "window_days": CAP_WINDOW_DAYS,
        "sends_messages": False,
    }


@campaign_router.post("/{campaign_id}/send", response_model=SendResponse)
def send_campaign(
    campaign_id: int,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    as_of: Annotated[Optional[date], Query()] = None,
):
    """Queues an approved campaign. Idempotent: replaying the key returns the same send."""
    try:
        from . import campaigns as campaign_module
    except ImportError:
        import campaigns as campaign_module
    state = campaign_module._state()
    campaign = campaign_module._find(state, campaign_id)
    if campaign.status.value != "approved":
        raise HTTPException(status_code=409, detail="فقط کمپین تأییدشده قابل ارسال است")
    send, created = record_send(campaign.customer_id, campaign.channel, campaign.message_fa,
                                idempotency_key, as_of or date.today(), campaign_id)
    return send
