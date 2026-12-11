"""Chicano Haulage: trucks and buses on the same trip engine (service="haul")."""
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.payments.models import Escrow
from apps.payments.paystack import FakePaystackClient
from apps.providers.models import REQUIRED_DOCUMENTS, ProviderProfile
from apps.rides.models import Ride, RideOffer

pytestmark = pytest.mark.django_db

LEKKI = {"lat": "6.447400", "lng": "3.472300"}
IKEJA = {"lat": "6.601800", "lng": "3.351500"}
BELLO = "+2348090000001"     # Dyna driver, Lekki (seed_demo)
FEMI = "+2348090000002"      # Hiace bus driver, Victoria Island
ADA = "+2348030000001"


def _estimate(c, helpers=0, dropoff=IKEJA):
    r = c.post("/api/v1/rides/estimate/", {"service": "haul", "pickup": LEKKI, "dropoff": dropoff, "helpers": helpers}, format="json")
    assert r.status_code == 200, r.content
    return {q["ride_type"]["code"]: q for q in r.json()}


def _book(c, quote, **extra):
    body = {"quote_id": quote["quote_id"], "payment_method": "cash", "pickup_address": "14 Admiralty Way, Lekki",
            "dropoff_address": "Allen Avenue, Ikeja", **extra}
    return c.post("/api/v1/rides/", body, format="json", HTTP_IDEMPOTENCY_KEY=f"k-{quote['quote_id']}")


def test_estimate_offers_every_vehicle_class(demo, client_for, user_by_phone):
    quotes = _estimate(client_for(user_by_phone(ADA)))
    assert list(quotes) == ["haul_mini", "haul_dyna", "haul_10t", "haul_15t", "haul_trailer", "haul_hiace", "haul_coaster"] or \
        set(quotes) == {"haul_mini", "haul_dyna", "haul_10t", "haul_15t", "haul_trailer", "haul_hiace", "haul_coaster"}
    assert quotes["haul_dyna"]["ride_type"]["category"] == "goods" and quotes["haul_dyna"]["ride_type"]["capacity_kg"] == 5000
    assert quotes["haul_hiace"]["ride_type"]["category"] == "people" and quotes["haul_hiace"]["ride_type"]["seats"] == 14
    # Bigger vehicles cost more.
    assert quotes["haul_mini"]["total_amount"] < quotes["haul_dyna"]["total_amount"] < quotes["haul_15t"]["total_amount"] \
        < quotes["haul_trailer"]["total_amount"]


def test_loaders_are_priced_into_the_quote(demo, client_for, user_by_phone):
    c = client_for(user_by_phone(ADA))
    plain, helped = _estimate(c), _estimate(c, helpers=2)
    assert helped["haul_dyna"]["total_amount"] - plain["haul_dyna"]["total_amount"] == 2 * 500_000
    assert helped["haul_dyna"]["helpers_count"] == 2 and helped["haul_dyna"]["breakdown"]["helpers"] == 1_000_000
    assert helped["haul_hiace"]["total_amount"] == plain["haul_hiace"]["total_amount"]      # buses: no loaders
    r = c.post("/api/v1/rides/estimate/", {"service": "haul", "pickup": LEKKI, "dropoff": IKEJA, "helpers": 9}, format="json")
    assert r.status_code == 400


def test_goods_job_goes_to_the_right_truck(demo, client_for, user_by_phone):
    c = client_for(user_by_phone(ADA))
    q = _estimate(c, helpers=1)["haul_dyna"]
    r = _book(c, q, haul={"description": "Fridge, bed and 12 boxes", "weight_kg": 800})
    assert r.status_code == 201, r.content
    ride = r.json()
    assert ride["service"] == "haul" and ride["haul"]["description"] == "Fridge, bed and 12 boxes"
    assert ride["haul"]["helpers"] == 1 and ride["haul"]["weight_kg"] == 800 and ride["total_amount"] == q["total_amount"]
    offer = RideOffer.objects.get(ride_id=ride["id"])
    assert offer.provider.user.phone == BELLO                       # the Dyna driver, not a car driver or the bus
    driver = client_for(user_by_phone(BELLO))
    current = driver.get("/api/v1/provider/offers/current/").json()
    assert current["haul"]["description"] == "Fridge, bed and 12 boxes" and current["haul"]["helpers"] == 1
    assert client_for(user_by_phone("+2348050000001")).get("/api/v1/provider/offers/current/").status_code == 204


def test_goods_job_needs_a_description_and_fits_the_truck(demo, client_for, user_by_phone):
    c = client_for(user_by_phone(ADA))
    quotes = _estimate(c)
    r = _book(c, quotes["haul_dyna"], haul={"description": ""})
    assert r.status_code == 400 and r.json()["error"]["details"]["haul"]["description"]
    r = _book(c, _estimate(c)["haul_dyna"], haul={"description": "Cement", "weight_kg": 9000})
    assert r.status_code == 400 and "bigger truck" in r.json()["error"]["message"]


def test_bus_job_needs_passengers_within_seats(demo, client_for, user_by_phone):
    c = client_for(user_by_phone(ADA))
    r = _book(c, _estimate(c)["haul_hiace"], haul={"passengers": 20})
    assert r.status_code == 400 and "bigger bus" in r.json()["error"]["message"]
    r = _book(c, _estimate(c)["haul_hiace"], haul={"passengers": 12, "description": "Church outing"})
    assert r.status_code == 201, r.content
    assert r.json()["haul"]["passengers"] == 12 and r.json()["haul"]["category"] == "people"
    assert RideOffer.objects.get(ride_id=r.json()["id"]).provider.user.phone == FEMI


def test_scheduled_job_paid_by_transfer_waits_for_its_time(demo, client_for, user_by_phone, settings):
    settings.PAYMENT_GATEWAY = "fake"
    FakePaystackClient.charges.clear()
    c = client_for(user_by_phone(ADA))
    when = (timezone.now() + timedelta(days=2)).replace(microsecond=0)
    q = _estimate(c)["haul_15t"]
    r = c.post("/api/v1/rides/", {"quote_id": q["quote_id"], "payment_method": "transfer", "pickup_address": "Lekki",
                                  "dropoff_address": "Ikeja", "scheduled_for": when.isoformat(),
                                  "haul": {"description": "300 bags of rice", "weight_kg": 15000}},
               format="json", HTTP_IDEMPOTENCY_KEY="sched-1")
    assert r.status_code == 201, r.content
    assert r.json()["status"] == "awaiting_payment"
    escrow = Escrow.objects.get(ride_id=r.json()["id"])
    FakePaystackClient.charges[escrow.reference] = {"reference": escrow.reference, "status": "success",
                                                    "amount": escrow.amount, "currency": "NGN"}
    from django.core.cache import cache
    cache.clear()
    c.get(f"/api/v1/rides/{r.json()['id']}/escrow/")
    ride = Ride.objects.get(pk=r.json()["id"])
    assert ride.status == "scheduled" and ride.payment_status == "paid"   # money held; no driver yet
    assert not RideOffer.objects.filter(ride=ride).exists()


def test_scheduled_haulage_starts_an_hour_ahead(demo, client_for, user_by_phone):
    from apps.rides.dispatch import start_due_scheduled_rides
    c = client_for(user_by_phone(ADA))
    when = timezone.now() + timedelta(minutes=50)
    q = _estimate(c)["haul_dyna"]
    ride = Ride.objects.get(pk=_book(c, q, haul={"description": "Generator"}, scheduled_for=(timezone.now() + timedelta(hours=3)).isoformat()).json()["id"])
    assert ride.status == "scheduled"
    Ride.objects.filter(pk=ride.pk).update(scheduled_for=when)     # 50 minutes away: haulage starts searching
    assert start_due_scheduled_rides() == 1
    ride.refresh_from_db()
    assert ride.status in ("searching", "no_provider") or RideOffer.objects.filter(ride=ride).exists()


def test_haulage_driver_signup(demo, client_for, user_by_phone):
    from apps.accounts.models import User
    user = User.objects.create(phone="+2348091112222", first_name="Ifeanyi", last_name="Eze")
    c = client_for(user)
    r = c.post("/api/v1/provider/apply/", {"service": "haul", "city": "Lagos"}, format="json")
    assert r.status_code == 201, r.content
    onboarding = c.get("/api/v1/provider/onboarding/").json()
    vehicle_step = next(s for s in onboarding["steps"] if s["key"] == "vehicle")
    assert vehicle_step["title"] == "Your truck or bus"
    docs = next(s for s in onboarding["steps"] if s["key"] == "documents")["documents"]
    assert [d["doc_type"] for d in docs] == list(REQUIRED_DOCUMENTS["haul"]) and "roadworthiness" in [d["doc_type"] for d in docs]
    bad = c.post("/api/v1/provider/vehicles/", {"make": "Mercedes", "model": "Actros", "year": 2017, "color": "Blue",
                                                "plate_number": "abc123xy"}, format="json")
    assert bad.status_code == 400 and bad.json()["error"]["message"] == "Choose your truck or bus type."
    r = c.post("/api/v1/provider/vehicles/", {"make": "Mercedes", "model": "Actros", "year": 2017, "color": "Blue",
                                              "plate_number": "abc123xy", "requested_ride_type": "haul_15t"}, format="json")
    assert r.status_code == 201, r.content
    assert r.json()["requested_ride_type"] == "haul_15t" and r.json()["capacity_kg"] == 15000 and r.json()["kind"] == "haul"
    assert ProviderProfile.objects.get(user=user).kind == "driver"


def test_haulage_customer_login_creates_profile(db, settings):
    c = APIClient()
    code = c.post("/api/v1/auth/otp/request/", {"phone": "08097776666"}, format="json").json()["debug_code"]
    r = c.post("/api/v1/auth/otp/verify/", {"phone": "08097776666", "code": code, "app": "user_haul"}, format="json")
    assert r.status_code == 200, r.content
    assert "customer" in r.json()["user"]["roles"]


def test_ride_types_list_haul(demo, client_for, user_by_phone):
    r = client_for(user_by_phone(ADA)).get("/api/v1/ride-types/?service=haul")
    assert r.status_code == 200
    rows = r.json()["results"] if isinstance(r.json(), dict) else r.json()
    assert {t["code"] for t in rows} >= {"haul_dyna", "haul_trailer", "haul_coaster"}
