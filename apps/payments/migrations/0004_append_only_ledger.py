"""
PostgreSQL triggers that refuse UPDATE and DELETE on money records (spec 7.4).

Even code that bypasses Django (a raw SQL session, a mistaken admin script) can't change history: corrections
must be new reversing entries. SQLite (local tests) is skipped; the models also refuse updates in Python.
Also recommended in production: give the web app's database user INSERT/SELECT only on these tables.
"""
from django.db import migrations

TABLES = ["payments_journal", "payments_journalline", "payments_providerledgerentry", "payments_inboundpayment"]

# No "%" anywhere in this SQL: Django passes it through psycopg, which treats "%" as a parameter placeholder.
CREATE = """
CREATE OR REPLACE FUNCTION chicano_refuse_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION USING MESSAGE = 'Money records are append-only: post a reversing entry instead (table ' || TG_TABLE_NAME || ')';
END;
$$ LANGUAGE plpgsql;
"""


def forwards(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(CREATE)
    for table in TABLES:
        schema_editor.execute(f"DROP TRIGGER IF EXISTS {table}_append_only ON {table};")
        schema_editor.execute(f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON {table} "
                              f"FOR EACH ROW EXECUTE FUNCTION chicano_refuse_change();")


def backwards(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for table in TABLES:
        schema_editor.execute(f"DROP TRIGGER IF EXISTS {table}_append_only ON {table};")


class Migration(migrations.Migration):
    dependencies = [("payments", "0003_paystack")]
    operations = [migrations.RunPython(forwards, backwards)]
