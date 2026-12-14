"""
Name your price (open negotiation) and in-app trip chat, end to end through the real API.

    test_capability_and_validation      switched on; wallet / out-of-range / not ₦50 / scheduled are refused
    test_driver_accepts_customer_price  accept = deal at once; price locked; names hidden before, shown after
    test_counter_and_customer_agrees    two drivers asked at once; one counters; customer agrees; the other is turned down
    test_customer_raises_offer          raise the offer (max 3 offers in all); counters now below it are dropped
    test_request_expires                nobody agrees: no_provider, drivers released
    test_customer_cancels_while_open    cancelling withdraws every request, no fee
    test_transfer_deal_waits_for_money  transfer: agreed -> awaiting_payment (driver held, unnamed) -> paid -> accepted, named
    test_transfer_deal_lapses           transfer never arrives: cancelled, driver released and told
    test_bikes_and_haulage_too          the same flow for a bike delivery and a haulage job
    test_trip_chat                      open after assignment; delivered both ways; contact details and off-app deals blocked
    test_dashboard_monitoring           Negotiations and Trip chats pages, trip panels, roles
"""
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.payments.paystack import FakePaystackClient
from apps.rides.models import Negotiation, Ride, RideOffer, TripMessage
from tests.test_dashboard import signed_in

pytestmark = pytest.mark.django_db
LEKKI = {"lat": "6.447400", "lng": "3.472300"}
VI = {"lat": "6.428100", "lng": "3.421900"}
PACKAGE = {"kind": "Documents", "size": "Small", "contents": "Contract", "fragile": False,
           "recipient_name": "Ngozi Okafor", "recipient_phone": "08034125567"}


def _quote(c, service="car", code=None, **extra):
    q = c.post("/api/v1/rides/estimate/", {"service": service, "pickup": LEKKI, "dropoff": VI, **extra}, format="json").json()
    return next(x for x in q if x["ride_type"]["code"] == code) if code else q[0]


def _bounds(fixed):
    rnd = lambda k: int(k / 5000 + 0.5) * 5000
    lo = max(5000, rnd(fixed * 0.7))
    return lo, max(lo, rnd(fixed * 1.3))


def _book(c, quote, offer, method="cash", **extra):
    return c.post("/api/v1/rides/", {"quote_id": quote["quote_id"], "payment_method": method, "pricing_mode": "negotiated",
                                     "offer_amount": offer, "pickup_address": "Admiralty Way", "dropoff_address": "VI", **extra},
                  format="json")


def _online(client, lat, lng):
    client.post("/api/v1/provider/status/", {"is_online": True}, format="json")
    client.post("/api/v1/provider/location/", {"lat": lat, "lng": lng, "heading": 0}, format="json")


def test_capability_and_validation(demo, client_for, user_by_phone):
    ada = client_for(user_by_phone("+2348030000001"))
    assert ada.get("/api/v1/payments/capabilities/").json()["negotiation"] is True
    q = _quote(ada)
    lo, hi = _bounds(q["total_amount"])
    assert _book(ada, q, lo, method="wallet").json()["error"]["code"] == "wallet_not_allowed"
    r = _book(ada, q, lo - 5000)
    assert r.status_code == 400 and r.json()["error"]["code"] == "offer_out_of_range"
    assert r.json()["error"]["details"] == {"min_amount": lo, "max_amount": hi}
    assert _book(ada, q, hi + 5000).json()["error"]["code"] == "offer_out_of_range"
    assert _book(ada, q, lo + 1234).json()["error"]["code"] == "offer_out_of_range"
    later = (timezone.now() + timedelta(hours=2)).isoformat()
    assert _book(ada, q, lo, scheduled_for=later).json()["error"]["code"] == "negotiation_not_for_scheduled"


def test_driver_accepts_customer_price(demo, client_for, user_by_phone):
    ada = client_for(user_by_phone("+2348030000001"))
    emeka = client_for(user_by_phone("+2348050000001"))
    q = _quote(ada)
    lo, _ = _bounds(q["total_amount"])
    r = _book(ada, q, lo)
    assert r.status_code == 201, r.content
    ride = r.json()
    assert ride["status"] == "negotiating" and ride["pricing_mode"] == "negotiated" and ride["identity_revealed"] is False
    assert ride["provider"] is None

    offer = emeka.get("/api/v1/provider/offers/current/").json()
    assert offer["pricing_mode"] == "negotiated" and offer["customer"]["first_name"] == "Customer"     # no name yet
    assert offer["negotiation"]["customer_offer_amount"] == lo and offer["negotiation"]["counter_min_amount"] == lo
    trip = emeka.post(f"/api/v1/provider/offers/{offer['id']}/accept/").json()
    assert trip["status"] == "accepted" and trip["agreed_amount"] == lo and trip["total_amount"] == lo
    assert trip["provider_amount"] == lo - round(lo * 0.15)

    neg = ada.get(f"/api/v1/rides/{ride['id']}/negotiation/").json()
    assert neg["status"] == "agreed" and neg["agreed_amount"] == lo
    r = ada.get(f"/api/v1/rides/{ride['id']}/").json()
    assert r["status"] == "accepted" and r["identity_revealed"] is True and r["provider"]["first_name"]
    assert r["agreed_amount"] == lo and r["total_amount"] == lo


def test_counter_and_customer_agrees(demo, client_for, user_by_phone):
    ada = client_for(user_by_phone("+2348030000001"))
    emeka, chidi = client_for(user_by_phone("+2348050000001")), client_for(user_by_phone("+2348050000002"))
    _online(chidi, "6.448000", "3.470000")
    q = _quote(ada)
    lo, hi = _bounds(q["total_amount"])
    ride = _book(ada, q, lo).json()
    o1, o2 = emeka.get("/api/v1/provider/offers/current/").json(), chidi.get("/api/v1/provider/offers/current/").json()
    assert o1["ride"] == o2["ride"] == ride["id"]                          # both asked at once
    assert Negotiation.objects.get(ride_id=ride["id"]).providers_asked == 2

    assert emeka.post(f"/api/v1/provider/offers/{o1['id']}/counter/", {"amount": hi + 5000}, format="json").status_code == 400
    c = emeka.post(f"/api/v1/provider/offers/{o1['id']}/counter/", {"amount": lo + 50000}, format="json").json()
    assert c["status"] == "countered" and c["amount"] == lo + 50000
    c2 = chidi.post(f"/api/v1/provider/offers/{o2['id']}/counter/", {"amount": lo + 100000}, format="json").json()
    assert emeka.get(f"/api/v1/provider/offers/{o1['id']}/").json()["status"] == "countered"

    neg = ada.get(f"/api/v1/rides/{ride['id']}/negotiation/").json()
    assert neg["status"] == "open" and [o["amount"] for o in neg["offers"]] == [lo + 50000, lo + 100000]
    first = neg["offers"][0]
    assert set(first) == {"id", "kind", "amount", "eta_seconds", "rating_avg", "total_trips", "vehicle_label", "expires_at"}   # anonymous
    assert ada.get(f"/api/v1/rides/{ride['id']}/").json()["provider"] is None

    r = ada.post(f"/api/v1/rides/{ride['id']}/negotiation/confirm/", {"offer_id": first["id"]}, format="json")
    assert r.status_code == 200 and r.json()["status"] == "accepted" and r.json()["agreed_amount"] == lo + 50000
    assert r.json()["provider"]["first_name"] == user_by_phone("+2348050000001").first_name
    again = ada.post(f"/api/v1/rides/{ride['id']}/negotiation/confirm/", {"offer_id": first["id"]}, format="json")
    assert again.status_code == 200                                        # double tap is harmless
    assert emeka.get("/api/v1/provider/trips/current/").json()["agreed_amount"] == lo + 50000
    assert chidi.get(f"/api/v1/provider/offers/{o2['id']}/").json()["status"] == "rejected"
    assert chidi.get("/api/v1/provider/trips/current/").status_code == 204
    other = neg["offers"][1]["id"]
    assert ada.post(f"/api/v1/rides/{ride['id']}/negotiation/confirm/", {"offer_id": other}, format="json").status_code == 409


def test_customer_raises_offer(demo, client_for, user_by_phone):
    ada = client_for(user_by_phone("+2348030000001"))
    emeka = client_for(user_by_phone("+2348050000001"))
    q = _quote(ada)
    lo, hi = _bounds(q["total_amount"])
    ride = _book(ada, q, lo).json()
    o = emeka.get("/api/v1/provider/offers/current/").json()
    emeka.post(f"/api/v1/provider/offers/{o['id']}/counter/", {"amount": lo + 20000}, format="json")
    n = ada.post(f"/api/v1/rides/{ride['id']}/negotiation/", {"offer_amount": lo + 30000}, format="json").json()
    assert n["customer_offer_amount"] == lo + 30000 and n["offers"] == [] and n["rounds_left"] == 1   # his counter is now below
    ada.post(f"/api/v1/rides/{ride['id']}/negotiation/", {"offer_amount": lo + 40000}, format="json")
    r = ada.post(f"/api/v1/rides/{ride['id']}/negotiation/", {"offer_amount": lo + 50000}, format="json")
    assert r.status_code == 409 and r.json()["error"]["code"] == "rounds_used"


def test_request_expires(demo, client_for, user_by_phone):
    ada = client_for(user_by_phone("+2348030000001"))
    emeka = client_for(user_by_phone("+2348050000001"))
    q = _quote(ada)
    ride = _book(ada, q, _bounds(q["total_amount"])[0]).json()
    o = emeka.get("/api/v1/provider/offers/current/").json()
    Negotiation.objects.filter(ride_id=ride["id"]).update(expires_at=timezone.now() - timedelta(seconds=1))
    n = ada.get(f"/api/v1/rides/{ride['id']}/negotiation/").json()
    assert n["status"] == "expired" and n["offers"] == []
    assert ada.get(f"/api/v1/rides/{ride['id']}/").json()["status"] == "no_provider"
    assert emeka.post(f"/api/v1/provider/offers/{o['id']}/accept/").status_code == 409


def test_customer_cancels_while_open(demo, client_for, user_by_phone):
    ada = client_for(user_by_phone("+2348030000001"))
    emeka = client_for(user_by_phone("+2348050000001"))
    q = _quote(ada)
    ride = _book(ada, q, _bounds(q["total_amount"])[0]).json()
    o = emeka.get("/api/v1/provider/offers/current/").json()
    r = ada.post(f"/api/v1/rides/{ride['id']}/cancel/", {"reason": "negotiation_cancelled"}, format="json").json()
    assert r["status"] == "cancelled" and r["cancellation_fee_amount"] == 0
    assert RideOffer.objects.get(pk=o["id"]).status == "withdrawn"
    assert ada.get(f"/api/v1/rides/{ride['id']}/negotiation/").json()["status"] == "cancelled"


def test_stale_requests_close(demo, client_for, user_by_phone):
    """A request whose ride was cancelled elsewhere, or that ran out of time, never stays "open" on the dashboard."""
    from apps.rides import negotiation
    ada = client_for(user_by_phone("+2348030000001"))
    q = _quote(ada)
    r1 = _book(ada, q, _bounds(q["total_amount"])[0]).json()
    Ride.objects.filter(pk=r1["id"]).update(status="cancelled")      # e.g. cancelled by staff
    negotiation.close_stale()
    assert Negotiation.objects.get(ride_id=r1["id"]).status == "cancelled"
    q = _quote(ada)
    r2 = _book(ada, q, _bounds(q["total_amount"])[0]).json()
    Negotiation.objects.filter(ride_id=r2["id"]).update(expires_at=timezone.now() - timedelta(seconds=1))
    negotiation.close_stale()
    assert Negotiation.objects.get(ride_id=r2["id"]).status == "expired"
    assert Ride.objects.get(pk=r2["id"]).status == "no_provider"


@pytest.fixture
def paystack(settings):
    settings.PAYMENT_GATEWAY = "fake"
    settings.PAYSTACK_SECRET_KEY = "sk_test_unit_tests_only"
    settings.PAYSTACK_WEBHOOK_SECRET = "whsec_test_secret_for_unit_tests"
    FakePaystackClient.charges.clear()
    yield


def test_transfer_deal_waits_for_money(demo, paystack, client_for, user_by_phone):
    from apps.payments.models import Escrow
    from tests.test_payments_paystack import _paystack_confirms, _signed_post
    ada = client_for(user_by_phone("+2348030000001"))
    emeka = client_for(user_by_phone("+2348050000001"))
    q = _quote(ada)
    lo, _ = _bounds(q["total_amount"])
    ride = _book(ada, q, lo, method="transfer").json()
    assert ride["status"] == "negotiating"
    o = emeka.get("/api/v1/provider/offers/current/").json()
    emeka.post(f"/api/v1/provider/offers/{o['id']}/counter/", {"amount": lo + 10000}, format="json")
    ans = ada.get(f"/api/v1/rides/{ride['id']}/negotiation/").json()["offers"][0]
    r = ada.post(f"/api/v1/rides/{ride['id']}/negotiation/confirm/", {"offer_id": ans["id"]}, format="json").json()
    assert r["status"] == "awaiting_payment" and r["provider"] is None and r["identity_revealed"] is False
    esc = ada.get(f"/api/v1/rides/{ride['id']}/escrow/").json()
    assert esc["amount"] == lo + 10000                                  # exactly the agreed price
    detail = emeka.get(f"/api/v1/provider/offers/{o['id']}/").json()
    assert detail["waiting_for_payment"] is True and detail["payment_due_at"]
    assert emeka.get("/api/v1/provider/trips/current/").status_code == 204       # not his trip until it's paid
    chidi = client_for(user_by_phone("+2348050000002"))
    _online(chidi, "6.448000", "3.470000")

    escrow = Escrow.objects.get(ride_id=ride["id"])
    _paystack_confirms(escrow.reference, escrow.amount, channel="bank_transfer")
    assert _signed_post({"event": "charge.success", "data": {"reference": escrow.reference, "amount": escrow.amount}}).status_code == 200
    r = ada.get(f"/api/v1/rides/{ride['id']}/").json()
    assert r["status"] == "accepted" and r["identity_revealed"] is True and r["provider"]["first_name"]
    assert emeka.get("/api/v1/provider/trips/current/").json()["status"] == "accepted"
    assert chidi.get("/api/v1/provider/offers/current/").status_code == 204        # nobody else was bothered


def test_transfer_deal_lapses(demo, paystack, client_for, user_by_phone):
    from apps.payments.models import Escrow
    ada = client_for(user_by_phone("+2348030000001"))
    emeka = client_for(user_by_phone("+2348050000001"))
    q = _quote(ada)
    lo, _ = _bounds(q["total_amount"])
    ride = _book(ada, q, lo, method="transfer").json()
    o = emeka.get("/api/v1/provider/offers/current/").json()
    emeka.post(f"/api/v1/provider/offers/{o['id']}/accept/")           # accepting the price = deal
    Escrow.objects.filter(ride_id=ride["id"]).update(expires_at=timezone.now() - timedelta(minutes=5))   # past the 2-minute grace
    assert ada.get(f"/api/v1/rides/{ride['id']}/escrow/").json()["status"] == "expired"
    assert Ride.objects.get(pk=ride["id"]).status == "cancelled"
    assert emeka.get(f"/api/v1/provider/offers/{o['id']}/").json()["status"] in ("rejected", "cancelled")
    from apps.support.models import Notification
    assert Notification.objects.filter(user=user_by_phone("+2348050000001"), title="Customer didn't pay").exists()


def test_bikes_and_haulage_too(demo, client_for, user_by_phone):
    ada = client_for(user_by_phone("+2348030000001"))
    tobi = client_for(user_by_phone("+2348070000001"))
    _online(tobi, "6.447800", "3.471000")              # the demo rider is in Yaba: bring him near the pickup
    q = _quote(ada, "bike")
    ride = _book(ada, q, _bounds(q["total_amount"])[1], package=PACKAGE).json()
    o = tobi.get("/api/v1/provider/offers/current/").json()
    assert o["pricing_mode"] == "negotiated" and o["package"]
    assert tobi.post(f"/api/v1/provider/offers/{o['id']}/accept/").json()["status"] == "accepted"
    assert ada.get(f"/api/v1/rides/{ride['id']}/").json()["provider"]["first_name"]
    # Haulage: a Dyna job, the haulage driver counters.
    ada.post(f"/api/v1/rides/{ride['id']}/cancel/", {"reason": "test"}, format="json")
    bello = client_for(user_by_phone("+2348090000001"))
    _online(bello, "6.447500", "3.472000")
    hq = _quote(ada, "haul", code="haul_dyna", helpers=1)
    lo, hi = _bounds(hq["total_amount"])
    job = _book(ada, hq, lo, haul={"description": "Fridge and sofas", "weight_kg": 1500}).json()
    o = bello.get("/api/v1/provider/offers/current/").json()
    assert o["haul"]["description"] == "Fridge and sofas" and o["negotiation"]["counter_max_amount"] == hi
    bello.post(f"/api/v1/provider/offers/{o['id']}/counter/", {"amount": lo + 500000}, format="json")
    a = ada.get(f"/api/v1/rides/{job['id']}/negotiation/").json()["offers"][0]
    assert a["vehicle_label"].startswith("Dyna")
    assert ada.post(f"/api/v1/rides/{job['id']}/negotiation/confirm/", {"offer_id": a["id"]}, format="json").json()["total_amount"] == lo + 500000


def test_trip_chat(demo, client_for, user_by_phone):
    ada = client_for(user_by_phone("+2348030000001"))
    emeka = client_for(user_by_phone("+2348050000001"))
    q = _quote(ada)
    ride = _book(ada, q, _bounds(q["total_amount"])[0]).json()
    # Before a deal: closed (and nobody to talk to).
    assert ada.post(f"/api/v1/rides/{ride['id']}/messages/", {"body": "hi"}, format="json").status_code == 409
    o = emeka.get("/api/v1/provider/offers/current/").json()
    emeka.post(f"/api/v1/provider/offers/{o['id']}/accept/")
    rid = ride["id"]
    m = ada.post(f"/api/v1/rides/{rid}/messages/", {"body": "I'm at the blue gate", "client_id": "c1"}, format="json").json()["message"]
    assert m["from"] == "me" and m["blocked"] is False
    assert ada.post(f"/api/v1/rides/{rid}/messages/", {"body": "I'm at the blue gate", "client_id": "c1"}, format="json").json()["message"]["id"] == m["id"]
    assert emeka.get(f"/api/v1/provider/trips/{rid}/messages/?peek=1").json() == {"unread": 1, "open": True}
    got = emeka.get(f"/api/v1/provider/trips/{rid}/messages/").json()
    assert emeka.get(f"/api/v1/provider/trips/{rid}/messages/?peek=1").json()["unread"] == 0
    assert got["open"] is True and [x["body"] for x in got["messages"]] == ["I'm at the blue gate"] and got["messages"][0]["from"] == "them"
    emeka.post(f"/api/v1/provider/trips/{rid}/messages/", {"body": "Coming, 2 minutes"}, format="json")
    for text, why in [("call me 0803 412 5567", "Phone"), ("my acct 0123456789 GTB", "Account"), ("send it to ada@mail.com", "Email"),
                      ("let's talk on WhatsApp", "safety"), ("pay me directly abeg", "safety")]:
        b = ada.post(f"/api/v1/rides/{rid}/messages/", {"body": text}, format="json").json()["message"]
        assert b["blocked"] is True and why in b["blocked_reason"], text
    theirs = emeka.get(f"/api/v1/provider/trips/{rid}/messages/").json()["messages"]
    assert [x["body"] for x in theirs] == ["I'm at the blue gate", "Coming, 2 minutes"]          # blocked ones never arrive
    mine = ada.get(f"/api/v1/rides/{rid}/messages/").json()["messages"]
    assert len(mine) == 7 and mine[1]["from"] == "them"                                            # sender sees their blocked ones, marked
    assert Ride.objects.get(pk=rid).events.filter(event="chat_flagged").exists()
    after = ada.get(f"/api/v1/rides/{rid}/messages/?after={mine[1]['id']}").json()["messages"]
    assert len(after) == 5
    stranger = client_for(user_by_phone("+2348030000002"))
    assert stranger.get(f"/api/v1/rides/{rid}/messages/").status_code == 404


def test_dashboard_monitoring(demo, client_for, user_by_phone):
    ada = client_for(user_by_phone("+2348030000001"))
    emeka = client_for(user_by_phone("+2348050000001"))
    q = _quote(ada)
    lo, _ = _bounds(q["total_amount"])
    ride = _book(ada, q, lo).json()
    o = emeka.get("/api/v1/provider/offers/current/").json()
    emeka.post(f"/api/v1/provider/offers/{o['id']}/counter/", {"amount": lo + 20000}, format="json")
    staff = signed_in("support")
    page = staff.get(reverse("dashboard:negotiations")).content.decode()
    assert "Open now" in page and f"#{ride['id'][:8]}".upper()[1:] in page.upper()
    for qs in ("?status=agreed", "?status=expired", "?service=car", "?q=ada"):
        assert staff.get(reverse("dashboard:negotiations") + qs).status_code == 200
    a = ada.get(f"/api/v1/rides/{ride['id']}/negotiation/").json()["offers"][0]
    ada.post(f"/api/v1/rides/{ride['id']}/negotiation/confirm/", {"offer_id": a["id"]}, format="json")
    ada.post(f"/api/v1/rides/{ride['id']}/messages/", {"body": "my number is 08034125567"}, format="json")
    ada.post(f"/api/v1/rides/{ride['id']}/messages/", {"body": "Thanks!"}, format="json")
    chats = staff.get(reverse("dashboard:trip_chats")).content.decode()
    assert "Blocked" in chats and "08034125567" in chats
    assert "Thanks!" not in staff.get(reverse("dashboard:trip_chats") + "?blocked=yes").content.decode()
    trip = staff.get(reverse("dashboard:trip_detail", args=[ride["id"]])).content.decode()
    assert "Name your price" in trip and "Chat on this trip" in trip and "Thanks!" in trip
    assert signed_in("finance").get(reverse("dashboard:trip_chats")).status_code == 403
    assert TripMessage.objects.filter(blocked=True).count() == 1
