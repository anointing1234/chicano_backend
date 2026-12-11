"""
In-app calls (apps/calls): customer <-> driver/rider on the same trip, recorded, shown in Dashboard > Calls.

LiveKit's server API is faked (every Twirp call is recorded), so these tests check exactly what we ask LiveKit to do.

    test_full_call_is_recorded        start -> callee sees it -> accept (recording starts, both get tokens) -> end -> webhook -> ready
    test_tokens_are_scoped            the join token only opens this call's room, audio only, for this user
    test_who_can_call                 strangers, before a driver accepts, long after the trip: refused
    test_missed_and_declined          no answer in 45 s = missed (+ notification); decline; caller cancels
    test_busy_and_double_press        pressing Call twice is one call; calling someone already on a call is refused
    test_webhook_signature            unsigned or tampered LiveKit webhooks are refused
    test_calls_off_and_no_bucket      no LiveKit keys: 503 + config says off; no bucket: calls work, not recorded
    test_presigned_url                playback links are signed (checked against AWS's own signer when available)
    test_retention                    old recordings are deleted from the bucket, except trips with an open complaint
    test_dashboard_calls              Calls page, filters, trip panel, playback redirect + audit log, roles
"""
import base64
import datetime as dt
import hashlib
import json
import time
from datetime import timedelta

import jwt
import pytest
from django.urls import reverse
from django.utils import timezone

from apps.calls import storage
from apps.calls.models import Call
from apps.core.models import AuditLog
from apps.rides.models import Ride
from apps.support.models import Notification, SupportTicket
from tests.test_dashboard import signed_in

pytestmark = pytest.mark.django_db
KEY, SECRET = "APIkeyTEST", "s3cr3t-for-tests-only-0123456789abcdef"


@pytest.fixture
def lk(settings, monkeypatch):
    settings.LIVEKIT_URL = "wss://chicano-test.livekit.cloud"
    settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET = KEY, SECRET
    settings.RECORDING_S3_ENDPOINT = "https://acc123.r2.cloudflarestorage.com"
    settings.RECORDING_S3_BUCKET = "chicano-calls"
    settings.RECORDING_S3_ACCESS_KEY, settings.RECORDING_S3_SECRET_KEY = "AKIDTEST", "SECRETTEST"
    calls = []

    class R:
        def __init__(self, body, code=200):
            self.status_code, self._b = code, body
            self.content = json.dumps(body).encode()
            self.text = self.content.decode()

        def json(self):
            return self._b

    def fake_post(url, json=None, timeout=None, headers=None):
        method = url.rsplit("/", 1)[1]
        calls.append({"url": url, "method": method, "body": json, "auth": headers["Authorization"]})
        return R({"egress_id": "EG_test123", "status": "EGRESS_STARTING"} if method == "StartRoomCompositeEgress" else {})

    monkeypatch.setattr("apps.calls.livekit.requests.post", fake_post)
    return calls


def _accepted_ride(client_for, user_by_phone, service="car"):
    customer = client_for(user_by_phone("+2348030000001"))
    q = customer.post("/api/v1/rides/estimate/", {"service": service, "pickup": {"lat": "6.447400", "lng": "3.472300"},
                                                  "dropoff": {"lat": "6.428100", "lng": "3.421900"}}, format="json").json()
    ride = customer.post("/api/v1/rides/", {"quote_id": q[0]["quote_id"], "payment_method": "cash",
                                            "pickup_address": "A", "dropoff_address": "B"}, format="json").json()
    driver = client_for(user_by_phone("+2348050000001"))
    offer = driver.get("/api/v1/provider/offers/current/").json()
    assert driver.post(f"/api/v1/provider/offers/{offer['id']}/accept/").status_code == 200
    return ride["id"], customer, driver


def _signed(body: dict, secret=SECRET, key=KEY):
    raw = json.dumps(body).encode()
    token = jwt.encode({"iss": key, "nbf": int(time.time()) - 5, "exp": int(time.time()) + 300,
                        "sha256": base64.b64encode(hashlib.sha256(raw).digest()).decode()}, secret, algorithm="HS256")
    return raw, token


def test_full_call_is_recorded(demo, lk, client_for, user_by_phone, client):
    ride_id, customer, driver = _accepted_ride(client_for, user_by_phone)
    assert customer.get("/api/v1/calls/config/").json() == {"enabled": True, "recorded": True,
                                                             "notice": "Calls are recorded for quality and safety.", "after_trip_minutes": 30}
    r = customer.post("/api/v1/calls/", {"ride_id": ride_id}, format="json")
    assert r.status_code == 201, r.content
    c = r.json()
    assert c["status"] == "ringing" and c["direction"] == "outgoing" and c["other"]["role"] == "driver"
    assert c["livekit"]["url"] == "wss://chicano-test.livekit.cloud" and c["livekit"]["token"]
    # The driver's phone: a notification and the incoming call (no token until they answer).
    note = Notification.objects.filter(user=user_by_phone("+2348050000001"), title="Incoming call").latest("created_at")
    assert note.data["type"] == "incoming_call" and note.data["call_id"] == c["id"]
    inc = driver.get("/api/v1/calls/incoming/").json()
    assert inc["id"] == c["id"] and inc["direction"] == "incoming" and inc["other"]["role"] == "customer" and inc["livekit"] is None
    assert customer.get("/api/v1/calls/incoming/").status_code == 204

    a = driver.post(f"/api/v1/calls/{c['id']}/accept/").json()
    assert a["status"] == "ongoing" and a["livekit"]["token"]
    eg = next(x for x in lk if x["method"] == "StartRoomCompositeEgress")
    call = Call.objects.get(pk=c["id"])
    assert eg["url"] == "https://chicano-test.livekit.cloud/twirp/livekit.Egress/StartRoomCompositeEgress"
    assert eg["body"]["room_name"] == call.room_name and eg["body"]["audio_only"] is True
    out = eg["body"]["file_outputs"][0]
    assert out["file_type"] == "OGG" and out["filepath"] == f"calls/{call.created_at:%Y/%m}/{call.pk}.ogg"
    assert out["s3"]["bucket"] == "chicano-calls" and out["s3"]["force_path_style"] is True
    assert jwt.decode(eg["auth"].split()[1], SECRET, algorithms=["HS256"])["video"] == {"roomRecord": True}
    assert call.recording_status == "recording" and call.egress_id == "EG_test123"
    assert customer.get(f"/api/v1/calls/{c['id']}/").json()["status"] == "ongoing"     # the caller sees the answer

    Call.objects.filter(pk=call.pk).update(answered_at=timezone.now() - timedelta(seconds=83))
    e = customer.post(f"/api/v1/calls/{c['id']}/end/").json()
    assert e["status"] == "ended" and e["duration_s"] == 83
    assert [x["method"] for x in lk][-2:] == ["StopEgress", "DeleteRoom"]
    assert Ride.objects.get(pk=ride_id).events.filter(event="call_ended").exists()

    raw, token = _signed({"event": "egress_ended", "egressInfo": {"egressId": "EG_test123", "status": "EGRESS_COMPLETE",
                          "fileResults": [{"filename": call.recording_key, "size": "245760", "duration": "83000000000"}]}})
    w = client.post("/api/v1/webhooks/livekit/", raw, content_type="application/webhook+json", HTTP_AUTHORIZATION=token)
    assert w.status_code == 200 and w.json()["result"] == "recording ready"
    call.refresh_from_db()
    assert call.recording_status == "ready" and call.recording_bytes == 245760 and call.recording_duration_s == 83


def test_tokens_are_scoped(demo, lk, client_for, user_by_phone):
    ride_id, customer, driver = _accepted_ride(client_for, user_by_phone)
    c = customer.post("/api/v1/calls/", {"ride_id": ride_id}, format="json").json()
    claims = jwt.decode(c["livekit"]["token"], SECRET, algorithms=["HS256"])
    ada = user_by_phone("+2348030000001")
    assert claims["iss"] == KEY and claims["sub"] == str(ada.pk) and claims["name"] == ada.first_name
    assert claims["video"]["room"] == Call.objects.get(pk=c["id"]).room_name
    assert claims["video"]["canPublishSources"] == ["microphone"] and not claims["video"]["canPublishData"]
    assert claims["exp"] - claims["nbf"] <= 2 * 3600 + 20


def test_who_can_call(demo, lk, client_for, user_by_phone):
    # Before a driver accepts: nobody to call.
    customer = client_for(user_by_phone("+2348030000001"))
    q = customer.post("/api/v1/rides/estimate/", {"service": "car", "pickup": {"lat": "6.447400", "lng": "3.472300"},
                                                  "dropoff": {"lat": "6.428100", "lng": "3.421900"}}, format="json").json()
    ride = customer.post("/api/v1/rides/", {"quote_id": q[0]["quote_id"], "payment_method": "cash",
                                            "pickup_address": "A", "dropoff_address": "B"}, format="json").json()
    assert customer.post("/api/v1/calls/", {"ride_id": ride["id"]}, format="json").status_code == 409
    driver = client_for(user_by_phone("+2348050000001"))
    offer = driver.get("/api/v1/provider/offers/current/").json()
    driver.post(f"/api/v1/provider/offers/{offer['id']}/accept/")
    # A stranger (another customer, another driver) can't call into this trip or read its calls.
    stranger = client_for(user_by_phone("+2348030000002"))
    assert stranger.post("/api/v1/calls/", {"ride_id": ride["id"]}, format="json").status_code == 403
    other_driver = client_for(user_by_phone("+2348050000002"))
    assert other_driver.post("/api/v1/calls/", {"ride_id": ride["id"]}, format="json").status_code == 403
    c = driver.post("/api/v1/calls/", {"ride_id": ride["id"]}, format="json").json()      # driver -> customer works
    assert c["other"]["role"] == "customer"
    assert stranger.get(f"/api/v1/calls/{c['id']}/").status_code == 404
    assert stranger.post(f"/api/v1/calls/{c['id']}/accept/").status_code == 404
    assert driver.post(f"/api/v1/calls/{c['id']}/accept/").status_code == 403           # can't answer your own call
    driver.post(f"/api/v1/calls/{c['id']}/end/")
    # After the trip: allowed for 30 minutes (lost items), then not.
    for step in ("arrive", "start", "complete", "collect-cash"):
        driver.post(f"/api/v1/provider/trips/{ride['id']}/{step}/")
    c2 = customer.post("/api/v1/calls/", {"ride_id": ride["id"]}, format="json")
    assert c2.status_code == 201
    customer.post(f"/api/v1/calls/{c2.json()['id']}/end/")
    Ride.objects.filter(pk=ride["id"]).update(completed_at=timezone.now() - timedelta(minutes=31))
    assert customer.post("/api/v1/calls/", {"ride_id": ride["id"]}, format="json").status_code == 409


def test_missed_and_declined(demo, lk, client_for, user_by_phone):
    ride_id, customer, driver = _accepted_ride(client_for, user_by_phone)
    c = customer.post("/api/v1/calls/", {"ride_id": ride_id}, format="json").json()
    Call.objects.filter(pk=c["id"]).update(created_at=timezone.now() - timedelta(seconds=50))
    assert driver.get("/api/v1/calls/incoming/").status_code == 204
    assert customer.get(f"/api/v1/calls/{c['id']}/").json()["status"] == "missed"
    assert Notification.objects.filter(user=user_by_phone("+2348050000001"), title="Missed call").exists()
    assert driver.post(f"/api/v1/calls/{c['id']}/accept/").status_code == 409

    c = customer.post("/api/v1/calls/", {"ride_id": ride_id}, format="json").json()
    d = driver.post(f"/api/v1/calls/{c['id']}/decline/").json()
    assert d["status"] == "declined" and customer.get(f"/api/v1/calls/{c['id']}/").json()["status"] == "declined"

    c = driver.post("/api/v1/calls/", {"ride_id": ride_id}, format="json").json()
    assert driver.post(f"/api/v1/calls/{c['id']}/end/").json()["status"] == "cancelled"
    assert Call.objects.get(pk=c["id"]).recording_status == "none"            # never answered, never recorded


def test_busy_and_double_press(demo, lk, client_for, user_by_phone):
    ride_id, customer, driver = _accepted_ride(client_for, user_by_phone)
    a = customer.post("/api/v1/calls/", {"ride_id": ride_id}, format="json").json()
    b = customer.post("/api/v1/calls/", {"ride_id": ride_id}, format="json").json()
    assert a["id"] == b["id"] and Call.objects.count() == 1
    r = driver.post("/api/v1/calls/", {"ride_id": ride_id}, format="json")
    assert r.status_code == 409 and r.json()["error"]["code"] == "call_in_progress"


def test_webhook_signature(demo, lk, client):
    raw, token = _signed({"event": "egress_ended", "egressInfo": {"egressId": "x"}})
    assert client.post("/api/v1/webhooks/livekit/", raw, content_type="application/json").status_code == 401
    _, wrong = _signed({"event": "egress_ended"}, secret="not-the-secret-not-the-secret-12")
    assert client.post("/api/v1/webhooks/livekit/", raw, content_type="application/json", HTTP_AUTHORIZATION=wrong).status_code == 401
    assert client.post("/api/v1/webhooks/livekit/", raw + b" ", content_type="application/json", HTTP_AUTHORIZATION=token).status_code == 401
    assert client.post("/api/v1/webhooks/livekit/", raw, content_type="application/json", HTTP_AUTHORIZATION=token).status_code == 200


def test_calls_off_and_no_bucket(demo, lk, settings, client_for, user_by_phone):
    ride_id, customer, driver = _accepted_ride(client_for, user_by_phone)
    settings.RECORDING_S3_BUCKET = ""
    assert customer.get("/api/v1/calls/config/").json()["recorded"] is False
    c = customer.post("/api/v1/calls/", {"ride_id": ride_id}, format="json").json()
    driver.post(f"/api/v1/calls/{c['id']}/accept/")
    assert Call.objects.get(pk=c["id"]).recording_status == "none"
    assert not any(x["method"] == "StartRoomCompositeEgress" for x in lk)
    driver.post(f"/api/v1/calls/{c['id']}/end/")
    settings.LIVEKIT_URL = ""
    assert customer.get("/api/v1/calls/config/").json()["enabled"] is False
    r = customer.post("/api/v1/calls/", {"ride_id": ride_id}, format="json")
    assert r.status_code == 503 and r.json()["error"]["code"] == "calls_unavailable"


def test_presigned_url(lk, settings):
    now = dt.datetime(2026, 12, 11, 15, 0, tzinfo=dt.timezone.utc)
    url = storage.presigned_url("calls/2026/12/abc.ogg", now=now)
    assert url.startswith("https://acc123.r2.cloudflarestorage.com/chicano-calls/calls/2026/12/abc.ogg?X-Amz-Algorithm=AWS4-HMAC-SHA256")
    assert "X-Amz-Expires=300" in url and "X-Amz-Signature=" in url
    try:
        from botocore.auth import S3SigV4QueryAuth
        from botocore.awsrequest import AWSRequest
        from botocore.credentials import Credentials
    except ImportError:
        return
    from unittest import mock

    import botocore.auth as ba

    class Frozen(dt.datetime):        # botocore reads the clock itself
        @classmethod
        def utcnow(cls):
            return dt.datetime(2026, 12, 11, 15, 0)

        @classmethod
        def now(cls, tz=None):
            return dt.datetime(2026, 12, 11, 15, 0, tzinfo=tz) if tz else dt.datetime(2026, 12, 11, 15, 0)

    req = AWSRequest(method="GET", url="https://acc123.r2.cloudflarestorage.com/chicano-calls/calls/2026/12/abc.ogg")
    with mock.patch.object(ba.datetime, "datetime", Frozen):
        S3SigV4QueryAuth(Credentials("AKIDTEST", "SECRETTEST"), "s3", "auto", expires=300).add_auth(req)
    assert url.split("X-Amz-Signature=")[1] == req.url.split("X-Amz-Signature=")[1]


def test_retention(demo, lk, client_for, user_by_phone, monkeypatch):
    deleted = []
    monkeypatch.setattr("apps.calls.storage.delete", lambda key: deleted.append(key) or True)
    ride_id, customer, driver = _accepted_ride(client_for, user_by_phone)
    c = customer.post("/api/v1/calls/", {"ride_id": ride_id}, format="json").json()
    driver.post(f"/api/v1/calls/{c['id']}/accept/")
    customer.post(f"/api/v1/calls/{c['id']}/end/")
    Call.objects.filter(pk=c["id"]).update(recording_status="ready", created_at=timezone.now() - timedelta(days=200))
    SupportTicket.objects.create(user=user_by_phone("+2348030000001"), ride_id=ride_id, category="driver", subject="Rude")
    from django.core.management import call_command
    call_command("purge_call_recordings")
    assert deleted == []                                                   # open complaint: kept
    SupportTicket.objects.update(status="resolved")
    call_command("purge_call_recordings")
    assert len(deleted) == 1 and Call.objects.get(pk=c["id"]).recording_status == "deleted"


def test_dashboard_calls(demo, lk, client_for, user_by_phone):
    ride_id, customer, driver = _accepted_ride(client_for, user_by_phone)
    c = customer.post("/api/v1/calls/", {"ride_id": ride_id}, format="json").json()
    driver.post(f"/api/v1/calls/{c['id']}/accept/")
    customer.post(f"/api/v1/calls/{c['id']}/end/")
    Call.objects.filter(pk=c["id"]).update(recording_status="ready", recording_bytes=120000, recording_duration_s=61)
    staff = signed_in("support")
    page = staff.get(reverse("dashboard:calls")).content.decode()
    assert "Recorded" in page and c["id"] in page
    for q in ("?recorded=yes", "?status=ended", "?service=car", "?q=0803", "?status=missed"):
        assert staff.get(reverse("dashboard:calls") + q).status_code == 200
    trip = staff.get(reverse("dashboard:trip_detail", args=[ride_id])).content.decode()
    assert "Calls on this trip" in trip and reverse("dashboard:call_recording", args=[c["id"]]) in trip
    r = staff.get(reverse("dashboard:call_recording", args=[c["id"]]))
    assert r.status_code == 302 and r["Location"].startswith("https://acc123.r2.cloudflarestorage.com/chicano-calls/calls/")
    assert AuditLog.objects.filter(action="call.recording.play").count() == 1
    assert signed_in("finance").get(reverse("dashboard:calls")).status_code == 403
