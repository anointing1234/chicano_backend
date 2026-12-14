"""
In-app chat between the customer and their driver/rider (alongside in-app calls), for every service.

    GET  /api/v1/rides/{id}/messages/?after=<id>            customer
    POST /api/v1/rides/{id}/messages/  {body, client_id}
    GET  /api/v1/provider/trips/{id}/messages/?after=<id>   driver/rider
    POST /api/v1/provider/trips/{id}/messages/

Open from when a driver/rider is assigned (after the price is agreed, for Name your price) until
CALL_AFTER_TRIP_MINUTES after the trip, like calls.

Safety filter: phone numbers, bank account numbers, emails, links and words for moving off the app
(WhatsApp, Telegram, "pay me directly"...) are blocked. The message is kept for the safety team (Dashboard > Trip chats)
but never delivered, and the sender is told why. Three blocked messages on one trip flag it for review.
"""
import re
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core.exceptions import ApiError, Conflict
from apps.support.services import send_push

from .models import Ride, RideEvent, RideStatus, TripMessage

MAX_BODY = 600
CHAT_STATUSES = [RideStatus.ACCEPTED, RideStatus.ARRIVED, RideStatus.IN_PROGRESS]

_PHONE = re.compile(r"(?:\+?234[\s\-.]*|\b0)[789][01](?:[\s\-.]*\d){8}\b")
_DIGITS = re.compile(r"(?:\d[\s\-.]*){10,}")              # 10+ digits: account (NUBAN) or phone in any format
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]{2,}")
_LINK = re.compile(r"(https?://|www\.|wa\.me|t\.me|\b[\w-]+\.(com|ng|net|org|me)\b)", re.I)
_OFF_APP = re.compile(r"\b(whats\s*app|watsapp|whatsapp|telegram|signal app|imo|pay (me )?direct(ly)?|transfer (it )?to my|"
                      r"my (account|acct|number|line) (is|na)|call me on|cancel (the )?(trip|ride|booking) (and|&)|"
                      r"outside (the )?app|off the app|without the app)\b", re.I)

REASONS = {
    "phone": "Phone numbers can't be shared in chat. Use the in-app Call button: it's free and your number stays private.",
    "account": "Account and long numbers can't be shared in chat. Pay only through the Chicano app.",
    "email": "Email addresses can't be shared in chat.",
    "link": "Links can't be shared in chat.",
    "off_app": "For everyone's safety, arrange everything inside the Chicano app. Deals outside the app aren't protected.",
}


def screen(body: str) -> str:
    """'' if the message can be delivered, else why not (phone | account | email | link | off_app)."""
    if _PHONE.search(body):
        return "phone"
    if _DIGITS.search(body):
        return "account"
    if _EMAIL.search(body):
        return "email"
    if _LINK.search(body):
        return "link"
    if _OFF_APP.search(body):
        return "off_app"
    return ""


def role_in(ride: Ride, user) -> str | None:
    if ride.customer_id == user.pk:
        return "customer"
    if ride.provider_id and ride.provider.user_id == user.pk:
        return "provider"
    return None


def chat_open(ride: Ride) -> bool:
    if not ride.provider_id:
        return False
    if ride.pricing_mode == "negotiated" and not ride.identity_revealed_at:
        return False
    if ride.status in CHAT_STATUSES:
        return True
    if ride.status == RideStatus.COMPLETED and ride.completed_at:
        return ride.completed_at > timezone.now() - timedelta(minutes=settings.CALL_AFTER_TRIP_MINUTES)
    return False


def message_json(m: TripMessage, me) -> dict:
    mine = m.sender_id == me.pk
    return {"id": str(m.pk), "client_id": m.client_id or None, "from": "me" if mine else ("system" if m.sender_role == "system" else "them"),
            "body": m.body, "at": m.created_at.isoformat(), "read": bool(m.read_at),
            "blocked": m.blocked if mine else False, "blocked_reason": REASONS.get(m.block_reason) if mine and m.blocked else None}


def listing(ride: Ride, me, after: str | None) -> dict:
    """Messages for this person (the other side's blocked messages are never shown), and marks theirs as read."""
    msgs = [m for m in ride.messages.order_by("created_at") if not m.blocked or m.sender_id == me.pk]
    if after:
        ids = [str(m.pk) for m in msgs]
        if after in ids:
            msgs = msgs[ids.index(after) + 1:]
    TripMessage.objects.filter(ride=ride, read_at__isnull=True, blocked=False).exclude(sender=me).update(read_at=timezone.now())
    return {"messages": [message_json(m, me) for m in msgs], "open": chat_open(ride), "other_name": _other_name(ride, me)}


def unread_count(ride: Ride, me) -> int:
    return TripMessage.objects.filter(ride=ride, read_at__isnull=True, blocked=False).exclude(sender=me).count()


def _other_name(ride: Ride, me) -> str:
    if role_in(ride, me) == "customer":
        return ride.provider.user.first_name if ride.provider_id else ""
    return ride.customer.first_name or "Customer"


def send(ride: Ride, me, body: str, client_id: str = "") -> TripMessage:
    role = role_in(ride, me)
    if not role:
        raise ApiError("not_your_trip", "You can only message people on your own trip.", status_code=403)
    body = (body or "").strip()[:MAX_BODY]
    if not body:
        raise ApiError("body_required", "Write a message first.")
    client_id = (client_id or "")[:64]
    if client_id:
        existing = TripMessage.objects.filter(ride=ride, sender=me, client_id=client_id).first()
        if existing:
            return existing
    if not chat_open(ride):
        raise Conflict("chat_closed", "Chat is open while the trip is on, and for a short time after.")
    reason = screen(body)
    try:
        with transaction.atomic():
            m = TripMessage.objects.create(ride=ride, sender=me, sender_role=role, body=body, client_id=client_id,
                                           blocked=bool(reason), block_reason=reason)
    except IntegrityError:
        return TripMessage.objects.get(ride=ride, sender=me, client_id=client_id)
    if reason:
        RideEvent.objects.create(ride=ride, event="chat_blocked", actor=me, data={"reason": reason, "role": role})
        blocked = TripMessage.objects.filter(ride=ride, blocked=True).count()
        if blocked == 3:
            RideEvent.objects.create(ride=ride, event="chat_flagged", data={"blocked_messages": blocked})
        return m
    other = ride.provider.user if role == "customer" else ride.customer
    who = me.first_name or ("Your driver" if role == "provider" else "Your customer")
    try:    # a push only (not an Inbox item for every line); the apps also check every few seconds
        send_push(other, f"Message from {who}", body[:120], {"type": "trip_message", "ride_id": str(ride.pk)})
    except Exception:   # noqa: BLE001 - a failed push never loses the message
        pass
    return m
