"""
LiveKit (https://livekit.io) without an SDK: access tokens are JWTs signed with the API secret, and the server APIs
are Twirp JSON endpoints. Used for:

    join_token(call, user)      what an app needs to join the call's room (audio only)
    start_recording(call)       one audio file per call (both voices mixed), written straight to the recordings bucket
    stop_recording(call)        when the call ends (LiveKit also stops it when the room closes)
    close_room(call)            hang up for everyone
    verify_webhook(body, auth)  LiveKit signs webhooks with the API secret; anything else is refused

Settings: LIVEKIT_URL (wss://<project>.livekit.cloud), LIVEKIT_API_KEY, LIVEKIT_API_SECRET.
"""
import base64
import hashlib
import json
import logging
import time

import jwt
import requests
from django.conf import settings

from . import storage

log = logging.getLogger(__name__)
TOKEN_TTL_S = 2 * 60 * 60


class LiveKitError(Exception):
    pass


def enabled() -> bool:
    return bool(settings.LIVEKIT_URL and settings.LIVEKIT_API_KEY and settings.LIVEKIT_API_SECRET)


def _token(grants: dict, identity: str = "", name: str = "", ttl: int = TOKEN_TTL_S, metadata: str = "") -> str:
    now = int(time.time())
    claims = {"iss": settings.LIVEKIT_API_KEY, "nbf": now - 10, "exp": now + ttl, "video": grants}
    if identity:
        claims.update(sub=identity, jti=f"{identity}-{now}")
    if name:
        claims["name"] = name
    if metadata:
        claims["metadata"] = metadata
    return jwt.encode(claims, settings.LIVEKIT_API_SECRET, algorithm="HS256")


def join_token(call, user) -> str:
    """Audio-only access to this call's room. Identity = the user's id; name = first name (shown on the other phone)."""
    return _token({"room": call.room_name, "roomJoin": True, "canPublish": True, "canSubscribe": True,
                   "canPublishData": False, "canPublishSources": ["microphone"]},
                  identity=str(user.pk), name=user.first_name or "Chicano")


def http_url() -> str:
    u = settings.LIVEKIT_URL.rstrip("/")
    return "https://" + u[6:] if u.startswith("wss://") else ("http://" + u[5:] if u.startswith("ws://") else u)


def _twirp(service: str, method: str, body: dict, grants: dict) -> dict:
    url = f"{http_url()}/twirp/livekit.{service}/{method}"
    try:
        r = requests.post(url, json=body, timeout=10, headers={"Authorization": f"Bearer {_token(grants, ttl=600)}"})
    except requests.RequestException as e:
        raise LiveKitError(f"LiveKit unreachable: {e}") from e
    if r.status_code >= 400:
        raise LiveKitError(f"LiveKit {method} answered {r.status_code}: {r.text[:200]}")
    return r.json() if r.content else {}


def start_recording(call) -> str:
    """Room-composite, audio-only egress to an OGG file in the bucket. Returns the egress id."""
    key = storage.recording_key(call)
    s3 = storage.egress_target()
    info = _twirp("Egress", "StartRoomCompositeEgress", {
        "room_name": call.room_name,
        "audio_only": True,
        "file_outputs": [{"file_type": "OGG", "filepath": key, "s3": s3}],
    }, {"roomRecord": True})
    egress_id = info.get("egress_id") or info.get("egressId") or ""
    if not egress_id:
        raise LiveKitError("LiveKit did not return an egress id")
    return egress_id


def stop_recording(egress_id: str) -> None:
    if egress_id:
        _twirp("Egress", "StopEgress", {"egress_id": egress_id}, {"roomRecord": True})


def close_room(call) -> None:
    _twirp("RoomService", "DeleteRoom", {"room": call.room_name}, {"roomCreate": True, "roomAdmin": True, "room": call.room_name})


def verify_webhook(body: bytes, auth_header: str) -> dict:
    """LiveKit sends Authorization: <JWT signed with the API secret> whose `sha256` claim is base64(sha256(body))."""
    token = (auth_header or "").removeprefix("Bearer ").strip()
    if not token:
        raise LiveKitError("missing signature")
    try:
        claims = jwt.decode(token, settings.LIVEKIT_API_SECRET, algorithms=["HS256"], options={"verify_aud": False}, leeway=60)
    except jwt.PyJWTError as e:
        raise LiveKitError(f"bad signature: {e}") from e
    if claims.get("iss") != settings.LIVEKIT_API_KEY:
        raise LiveKitError("wrong API key")
    digest = base64.b64encode(hashlib.sha256(body).digest()).decode()
    if claims.get("sha256") != digest:
        raise LiveKitError("body does not match signature")
    return json.loads(body or b"{}")
