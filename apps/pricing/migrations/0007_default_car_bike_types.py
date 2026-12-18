"""
Standard car and bike ride types, with starting fares, for live servers.

Until now only the demo data command created them, so a fresh live database had no car or bike ride types:
vehicles couldn't be approved ("Choose at least one ride type") and customers couldn't book cars or bikes.

Only adds a service's defaults when that service has NO active ride type, so ride types staff created or edited are
never touched. Fares go to Lagos and every city that already has fares. Change them any time in Settings › Fares.
Amounts are kobo (₦1 = 100 kobo).
"""
from django.db import migrations

# code, service, name, description, seats, min_year, sort, base, per_km, per_min, minimum, booking, cancel, wait/min
DEFAULTS = [
    ("car_standard", "car", "Cruise", "Affordable everyday rides", 4, 2008, 1, 50000, 15000, 2000, 150000, 10000, 50000, 3000),
    ("car_xl", "car", "Cruise XL", "Bigger cars for up to 6", 6, 2010, 2, 80000, 22000, 3000, 250000, 10000, 70000, 4000),
    ("car_premium", "car", "Cruise Premium", "Newer cars, top-rated drivers", 4, 2019, 3, 120000, 30000, 4000, 400000, 15000, 100000, 5000),
    ("bike", "bike", "Bike", "Fast package delivery across town", 1, None, 1, 20000, 8000, 1000, 50000, 5000, 20000, 1500),
]
COMMISSION = {"car": 15, "bike": 10}   # matches apps.payments.constants.COMMISSION_PERCENT_BY_SERVICE


def add(apps, schema_editor):
    from django.conf import settings
    RideType = apps.get_model("pricing", "RideType")
    FareRule = apps.get_model("pricing", "FareRule")
    cities = set(FareRule.objects.filter(is_active=True).values_list("city", flat=True)) | {settings.DEFAULT_CITY}
    for service in ("car", "bike"):
        if RideType.objects.filter(service=service, is_active=True).exists():
            continue   # staff already set this service up
        for code, svc, name, desc, seats, min_year, sort, base, per_km, per_min, minimum, booking, cancel, wait in DEFAULTS:
            if svc != service:
                continue
            rt, created = RideType.objects.get_or_create(code=code, defaults={
                "service": svc, "name": name, "description": desc, "seats": seats, "min_vehicle_year": min_year,
                "sort_order": sort, "is_active": True})
            if not created and not rt.is_active:
                rt.is_active = True
                rt.save(update_fields=["is_active"])
            for city in cities:
                if FareRule.objects.filter(ride_type=rt, city=city, is_active=True).exists():
                    continue
                FareRule.objects.create(
                    ride_type=rt, city=city, base_amount=base, per_km_amount=per_km, per_min_amount=per_min,
                    minimum_amount=minimum, booking_fee_amount=booking, cancellation_fee_amount=cancel,
                    wait_per_min_amount=wait, commission_percent=COMMISSION[svc], is_active=True)


class Migration(migrations.Migration):
    dependencies = [("pricing", "0006_commission_help_text")]
    operations = [migrations.RunPython(add, migrations.RunPython.noop)]
