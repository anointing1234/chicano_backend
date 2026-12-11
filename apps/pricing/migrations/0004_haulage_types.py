"""
Chicano Haulage vehicle classes and their starting fares.

Fares are based on 2026 Nigerian market rates (Lagos city jobs and the Lagos-Abuja corridor) and are a starting
point: change them any time in Super Admin > Settings > Fares. Amounts are kobo (₦1 = 100 kobo).
A fare is: max(minimum, base + per-km x km) + loaders. 30 free minutes for loading/offloading, then a waiting charge.
"""
from django.db import migrations

N = 100  # kobo per naira

# code, name, description, seats, category, capacity_kg, base, per_km, minimum, cancel_fee, wait_per_min, sort
CLASSES = [
    ("haul_mini", "Mini truck", "Pickup or mini truck · up to 2 tonnes", 2, "goods", 2000, 15_000, 300, 18_000, 2_000, 50, 1),
    ("haul_dyna", "Dyna", "3–5 tonnes · home moves, shop stock, furniture", 3, "goods", 5000, 45_000, 450, 50_000, 5_000, 100, 2),
    ("haul_10t", "10-ton truck", "Up to 10 tonnes · building materials, bulk stock", 3, "goods", 10000, 80_000, 650, 90_000, 8_000, 150, 3),
    ("haul_15t", "15-ton truck", "Up to 15 tonnes · bulk goods, interstate loads", 3, "goods", 15000, 110_000, 850, 125_000, 10_000, 200, 4),
    ("haul_trailer", "Trailer", "Up to 30 tonnes · containers, machinery, heavy loads", 2, "goods", 30000, 280_000, 1_500, 300_000, 20_000, 300, 5),
    ("haul_hiace", "Hiace bus", "Toyota Hiace · up to 14 passengers", 14, "people", None, 45_000, 350, 50_000, 5_000, 100, 6),
    ("haul_coaster", "Coaster bus", "Toyota Coaster · up to 30 passengers", 30, "people", None, 120_000, 600, 130_000, 10_000, 150, 7),
]


def add(apps, schema_editor):
    from django.conf import settings
    RideType = apps.get_model("pricing", "RideType")
    FareRule = apps.get_model("pricing", "FareRule")
    cities = set(FareRule.objects.filter(is_active=True).values_list("city", flat=True)) | {settings.DEFAULT_CITY}
    for code, name, desc, seats, cat, cap, base, per_km, minimum, cancel, wait, sort in CLASSES:
        rt, _ = RideType.objects.update_or_create(code=code, defaults={
            "service": "haul", "name": name, "description": desc, "seats": seats, "category": cat, "capacity_kg": cap,
            "is_active": True, "sort_order": sort})
        for city in cities:
            if FareRule.objects.filter(ride_type=rt, city=city, is_active=True).exists():
                continue
            FareRule.objects.create(
                ride_type=rt, city=city, base_amount=base * N, per_km_amount=per_km * N, per_min_amount=0,
                minimum_amount=minimum * N, booking_fee_amount=0, cancellation_fee_amount=cancel * N,
                cancellation_grace_seconds=300, free_wait_seconds=1800, wait_per_min_amount=wait * N, is_active=True)


def remove(apps, schema_editor):
    apps.get_model("pricing", "RideType").objects.filter(service="haul").delete()


class Migration(migrations.Migration):
    dependencies = [("pricing", "0003_haulage_fields")]
    operations = [migrations.RunPython(add, remove)]
