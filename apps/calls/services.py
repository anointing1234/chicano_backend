"""
Call rules and lifecycle.

Who can call whom: only the customer and the driver/rider of the same trip, while it's live (driver on the way,
at pickup, on the trip) and for CALL_AFTER_TRIP_MINUTES after it ends (lost items). Nobody sees the other's number.

    start(ride, caller)  -> ringing call; the caller joins the room at once and hears ringing
    accept(call, user)   -> ongoing; recording starts (if a bucket is set up)
    decline / end        -> declined / cancelled / ended; recording stops, the room closes
    expire_stale()       -> unanswered after RING_TIMEOUT_S = missed (+ "Missed call" notification)

Recording failures never break a call: the call goes on and the row says why it wasn't recorded.
"""
import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.core.exceptions import ApiError, Conflict
from apps.rides.models import Ride, RideEvent, RideStatus
from apps.support.services import notify

from . import livekit, storage
from .models import LIVE_STATUSES, Call, CallStatus, RecordingStatus

log = logging.getLogger(__name__)

RING_TIMEOUT_S = 45
MAX_CALL_S = 3 * 60 * 60
CALLABLE_STATUSES = [RideStatus.ACCEPTED, RideStatus.ARRIVED, RideStatus.IN_PROGRESS]


def recording_on() -> bool:
    return livekit.enabled() and storage.enabled() and settings.CALL_RECORDING_ENABLED


def _role(ride: Ride, user) -> str | None:
    if ride.customer_id == user.pk:
        return "customer"
    if ride.provider_id and ride.provider.user_id == user.pk:
        return "provider"
    return None


def _other(ride: Ride, role: str):
    return ride.provider.user if role == "customer" else ride.customer


def can_call(ride: Ride, user) -> bool:
    """True if `user` may call the other side of this trip right now."""
    if not _role(ride, user) or not ride.provider_id:
        return False
    if ride.status in CALLABLE_STATUSES:
        return True
    if ride.status == RideStatus.COMPLETED and ride.completed_at:
        return ride.completed_at > timezone.now() - timedelta(minutes=settings.CALL_AFTER_TRIP_MINUTES)
    return False


def expire_stale(qs=None) -> int:
    """Ringing too long -> missed; impossibly long calls -> ended. Cheap; run on every poll."""
    now = timezone.now()
    n = 0
    for call in (qs if qs is not None else Call.objects).filter(status=CallStatus.RINGING, created_at__lt=now - timedelta(seconds=RING_TIMEOUT_S)).select_related("caller", "callee"):
        if Call.objects.filter(pk=call.pk, status=CallStatus.RINGING).update(status=CallStatus.MISSED, ended_at=now, end_reason="no_answer"):
            n += 1
            _event(call, "call_missed")
            _safe_close(call)
            notify(call.callee, "Missed call", f"You missed a call from {call.caller.first_name or 'your trip'}.",
                   {"type": "missed_call", "call_id": str(call.pk), "ride_id": str(call.ride_id)})
    for call in Call.objects.filter(status=CallStatus.ONGOING, answered_at__lt=now - timedelta(seconds=MAX_CALL_S)):
        _finish(call, None, "max_length")
    return n


def start(ride: Ride, caller) -> Call:
    if not livekit.enabled():
        raise ApiError("calls_unavailable", "Calling isn't switched on yet. Please try again later.", status_code=503)
    role = _role(ride, caller)
    if not role:
        raise ApiError("not_your_trip", "You can only call people on your own trip.", status_code=403)
    if not can_call(ride, caller):
        raise Conflict("call_not_allowed", "Calls are available once a driver has accepted, and for a short while after the trip.")
    expire_stale(Call.objects.filter(ride=ride))
    callee = _other(ride, role)
    with transaction.atomic():
        live = Call.objects.select_for_update().filter(ride=ride, status__in=LIVE_STATUSES).first()
        if live:
            if live.caller_id == caller.pk:
                return live                                   # pressed Call twice: same call
            raise Conflict("call_in_progress", f"{callee.first_name or 'They'} is already calling you. Answer that call instead.",
                           {"call_id": str(live.pk)})
        if Call.objects.filter(status__in=LIVE_STATUSES, callee=callee).exclude(ride=ride).exists() or \
                Call.objects.filter(status=CallStatus.ONGOING, caller=callee).exists():
            raise Conflict("callee_busy", f"{callee.first_name or 'They'} is on another call. Try again in a moment.")
        call = Call.objects.create(ride=ride, caller=caller, callee=callee, caller_role=role,
                                   room_name=f"call-{uuid.uuid4().hex[:20]}")
    _event(call, "call_started")
    who = caller.first_name or ("Your driver" if role == "provider" else "Your customer")
    notify(callee, "Incoming call", f"{who} is calling about your trip.",
           {"type": "incoming_call", "call_id": str(call.pk), "ride_id": str(ride.pk)})
    return call


def accept(call: Call, user) -> Call:
    if call.callee_id != user.pk:
        raise ApiError("not_your_call", "This call isn't for you.", status_code=403)
    expire_stale(Call.objects.filter(pk=call.pk))
    now = timezone.now()
    if not Call.objects.filter(pk=call.pk, status=CallStatus.RINGING).update(status=CallStatus.ONGOING, answered_at=now):
        call.refresh_from_db()
        raise Conflict("call_over", "This call has ended." if call.status != CallStatus.ONGOING else "Already answered.")
    call.refresh_from_db()
    _event(call, "call_answered")
    if recording_on():
        try:
            egress = livekit.start_recording(call)
            Call.objects.filter(pk=call.pk).update(egress_id=egress, recording_status=RecordingStatus.RECORDING,
                                                   recording_key=storage.recording_key(call))
        except livekit.LiveKitError as e:
            log.warning("Recording didn't start for %s: %s", call.pk, e)
            Call.objects.filter(pk=call.pk).update(recording_status=RecordingStatus.FAILED, recording_error=str(e)[:255])
        call.refresh_from_db()
    return call


def decline(call: Call, user) -> Call:
    if call.callee_id != user.pk:
        raise ApiError("not_your_call", "This call isn't for you.", status_code=403)
    if Call.objects.filter(pk=call.pk, status=CallStatus.RINGING).update(status=CallStatus.DECLINED, ended_at=timezone.now(),
                                                                         ended_by=user, end_reason="declined"):
        _event(call, "call_declined")
        _safe_close(call)
    call.refresh_from_db()
    return call


def end(call: Call, user) -> Call:
    """Hang up (either side). Before an answer this is the caller cancelling."""
    if user.pk not in (call.caller_id, call.callee_id):
        raise ApiError("not_your_call", "This call isn't yours.", status_code=403)
    if call.status == CallStatus.RINGING:
        if user.pk == call.callee_id:
            return decline(call, user)
        if Call.objects.filter(pk=call.pk, status=CallStatus.RINGING).update(status=CallStatus.CANCELLED, ended_at=timezone.now(),
                                                                             ended_by=user, end_reason="caller_hung_up"):
            _event(call, "call_cancelled")
            _safe_close(call)
            notify(call.callee, "Missed call", f"You missed a call from {call.caller.first_name or 'your trip'}.",
                   {"type": "missed_call", "call_id": str(call.pk), "ride_id": str(call.ride_id)})
    elif call.status == CallStatus.ONGOING:
        _finish(call, user, "hung_up")
    call.refresh_from_db()
    return call


def _finish(call: Call, user, reason: str) -> None:
    now = timezone.now()
    duration = int((now - call.answered_at).total_seconds()) if call.answered_at else 0
    if not Call.objects.filter(pk=call.pk, status=CallStatus.ONGOING).update(
            status=CallStatus.ENDED, ended_at=now, ended_by=user, end_reason=reason, duration_s=duration):
        return
    _event(call, "call_ended", {"duration_s": duration, "reason": reason})
    if call.egress_id:
        try:
            livekit.stop_recording(call.egress_id)
        except livekit.LiveKitError as e:       # LiveKit also stops it when the room closes
            log.info("StopEgress for %s: %s", call.pk, e)
    _safe_close(call)


def _safe_close(call: Call) -> None:
    if not livekit.enabled():
        return
    try:
        livekit.close_room(call)
    except livekit.LiveKitError as e:
        log.info("DeleteRoom for %s: %s", call.pk, e)


def _event(call: Call, name: str, data: dict | None = None) -> None:
    RideEvent.objects.create(ride_id=call.ride_id, event=name, actor=None,
                             data={"call_id": str(call.pk), "caller_role": call.caller_role, **(data or {})})


# --------------------------------------------------------------------------- LiveKit webhook
def _get(d: dict, *names, default=None):
    for n in names:
        if isinstance(d, dict) and n in d:
            return d[n]
    return default


def handle_webhook(event: dict) -> str:
    kind = event.get("event", "")
    if kind == "egress_ended":
        info = _get(event, "egressInfo", "egress_info", default={}) or {}
        egress_id = _get(info, "egressId", "egress_id", default="")
        call = Call.objects.filter(egress_id=egress_id).first() if egress_id else None
        if not call:
            return "unknown egress"
        files = _get(info, "fileResults", "file_results", default=[]) or []
        f = files[0] if files else (_get(info, "file", default={}) or {})
        status = str(_get(info, "status", default=""))
        if status in ("EGRESS_COMPLETE", "3") and f:
            ns = int(_get(f, "duration", default=0) or 0)
            Call.objects.filter(pk=call.pk).update(recording_status=RecordingStatus.READY,
                                                   recording_bytes=int(_get(f, "size", default=0) or 0),
                                                   recording_duration_s=round(ns / 1e9) if ns > 10_000 else ns,
                                                   recording_key=_get(f, "filename", default="") or call.recording_key)
            return "recording ready"
        Call.objects.filter(pk=call.pk).update(recording_status=RecordingStatus.FAILED,
                                               recording_error=str(_get(info, "error", default="") or status)[:255])
        return "recording failed"
    if kind in ("room_finished", "participant_left"):
        room = _get(event, "room", default={}) or {}
        name = _get(room, "name", default="")
        call = Call.objects.filter(room_name=name, status__in=LIVE_STATUSES).first() if name else None
        if not call:
            return "no live call"
        if call.status == CallStatus.ONGOING:
            _finish(call, None, "left" if kind == "participant_left" else "room_closed")
        elif kind == "room_finished":
            Call.objects.filter(pk=call.pk, status=CallStatus.RINGING).update(status=CallStatus.CANCELLED, ended_at=timezone.now(),
                                                                             end_reason="room_closed")
        return "ended"
    return "ignored"


# --------------------------------------------------------------------------- retention
def purge_old_recordings(days: int | None = None) -> int:
    """Delete recordings older than CALL_RECORDING_RETENTION_DAYS from the bucket (the call row stays, marked deleted)."""
    days = settings.CALL_RECORDING_RETENTION_DAYS if days is None else days
    cutoff = timezone.now() - timedelta(days=days)
    n = 0
    from apps.support.models import SupportTicket
    held = SupportTicket.objects.exclude(status__in=["resolved", "closed"]).values("ride_id")   # kept while a complaint is open
    for call in Call.objects.filter(recording_status=RecordingStatus.READY, created_at__lt=cutoff).exclude(recording_key="").exclude(ride_id__in=held):
        if storage.delete(call.recording_key):
            Call.objects.filter(pk=call.pk).update(recording_status=RecordingStatus.DELETED)
            n += 1
    return n
