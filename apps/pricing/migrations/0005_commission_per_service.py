"""Chicano's commission is now set per service (cars 15%, bikes 10%, haulage 20%).
Updates the copy shown on each fare rule. The real rule is apps.payments.constants.COMMISSION_PERCENT_BY_SERVICE."""
from django.db import migrations

RATES = {"car": 15, "bike": 10, "haul": 20}


def forwards(apps, schema_editor):
    FareRule = apps.get_model("pricing", "FareRule")
    for service, pct in RATES.items():
        FareRule.objects.filter(ride_type__service=service).update(commission_percent=pct)


def backwards(apps, schema_editor):
    apps.get_model("pricing", "FareRule").objects.update(commission_percent=15)


class Migration(migrations.Migration):
    dependencies = [("pricing", "0004_haulage_types")]
    operations = [migrations.RunPython(forwards, backwards)]
