"""A fresh live database gets car and bike ride types (with fares), so vehicles can be approved and booked."""
import importlib

import pytest
from django.apps import apps as django_apps
from django.urls import reverse

from apps.pricing.models import FareRule, RideType
from apps.providers.models import Vehicle
from tests.test_dashboard import signed_in

pytestmark = pytest.mark.django_db
migration = importlib.import_module("apps.pricing.migrations.0007_default_car_bike_types")


def test_adds_car_and_bike_types_when_a_service_has_none():
    RideType.objects.filter(service__in=["car", "bike"]).delete()
    FareRule.objects.create(ride_type=RideType.objects.filter(service="haul").first(), city="Benin City",
                            base_amount=1, per_km_amount=1, per_min_amount=0, minimum_amount=1)
    migration.add(django_apps, None)
    bike = RideType.objects.get(code="bike")
    assert bike.is_active and RideType.objects.filter(service="car", is_active=True).count() == 3
    rules = FareRule.objects.filter(ride_type=bike)
    assert {"Lagos", "Benin City"} <= set(rules.values_list("city", flat=True))
    assert all(r.commission_percent == 10 for r in rules)


def test_leaves_services_staff_set_up_alone():
    RideType.objects.filter(service="bike").delete()
    mine = RideType.objects.create(code="bike_express", service="bike", name="Express", seats=1, is_active=True)
    migration.add(django_apps, None)
    assert list(RideType.objects.filter(service="bike").values_list("code", flat=True)) == [mine.code]


def test_approve_dialog_explains_when_there_are_no_ride_types(demo):
    v = Vehicle.objects.filter(kind="bike").first()
    v.status = "pending"; v.save(update_fields=["status"])
    RideType.objects.filter(service="bike").update(is_active=False)
    staff = signed_in("admin")
    page = staff.get(reverse("dashboard:provider_detail", args=[v.provider_id]) + "?tab=documents")
    assert b"There are no active bike ride types yet" in page.content
    r = staff.post(reverse("dashboard:vehicle_action", args=[v.pk, "approve"]), follow=True)
    v.refresh_from_db()
    assert v.status == "pending" and b"Settings" in r.content
