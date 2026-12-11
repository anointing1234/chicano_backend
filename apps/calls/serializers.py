from django.conf import settings
from rest_framework import serializers

from . import livekit
from .models import Call


def call_json(call: Call, user, with_token: bool = False) -> dict:
    """What an app needs to show and join a call. The token is only handed out to someone allowed in the room now."""
    me_caller = call.caller_id == user.pk
    other = call.callee if me_caller else call.caller
    photo = ""
    if getattr(other, "photo", None):
        try:
            photo = other.photo.url
        except ValueError:
            photo = ""
    out = {
        "id": str(call.pk),
        "ride_id": str(call.ride_id),
        "service": call.ride.service,
        "status": call.status,
        "direction": "outgoing" if me_caller else "incoming",
        "other": {"first_name": other.first_name or "", "photo": photo,
                  "role": ("driver" if call.ride.service != "bike" else "rider") if call.caller_role == ("customer" if me_caller else "provider") else "customer"},
        "recorded": True,
        "created_at": call.created_at.isoformat(),
        "answered_at": call.answered_at.isoformat() if call.answered_at else None,
        "ended_at": call.ended_at.isoformat() if call.ended_at else None,
        "duration_s": call.duration_s,
        "end_reason": call.end_reason,
        "ring_timeout_s": 45,
        "livekit": None,
    }
    if with_token and call.status in ("ringing", "ongoing"):
        out["livekit"] = {"url": settings.LIVEKIT_URL, "token": livekit.join_token(call, user)}
    return out


class StartCallSerializer(serializers.Serializer):
    ride_id = serializers.UUIDField()
