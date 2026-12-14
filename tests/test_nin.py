"""Every driver and rider gives their NIN: an 11-digit number plus a photo, checked by hand on the dashboard."""
from django.urls import reverse

from apps.providers.models import REQUIRED_DOCUMENTS, ProviderDocument
from tests.test_dashboard import signed_in
from tests.test_media_uploads import client_for, driver, jpeg  # noqa: F401  (driver is a fixture)

import pytest

pytestmark = pytest.mark.django_db

URL = "/api/v1/provider/documents/"


def test_nin_is_required_for_every_service():
    for service, docs in REQUIRED_DOCUMENTS.items():
        assert "national_id" in docs, service


def test_nin_needs_eleven_digits(driver):  # noqa: F811
    c = client_for(driver)
    missing = c.post(URL, {"doc_type": "national_id", "file": jpeg(800, 500)}, format="multipart")
    assert missing.status_code == 400 and "number" in missing.json()["error"]["details"]
    short = c.post(URL, {"doc_type": "national_id", "number": "1234567", "file": jpeg(800, 500)}, format="multipart")
    assert short.status_code == 400
    ok = c.post(URL, {"doc_type": "national_id", "number": "123 4567 8901", "file": jpeg(800, 500),
                      "expires_at": "2030-01-01"}, format="multipart")
    assert ok.status_code == 201, ok.content
    body = ok.json()
    assert body["number"] == "12345678901" and body["expires_at"] is None and body["status"] == "pending"


def test_other_documents_dont_need_a_nin(driver):  # noqa: F811
    res = client_for(driver).post(URL, {"doc_type": "drivers_licence", "file": jpeg(800, 500)}, format="multipart")
    assert res.status_code == 201


def test_staff_see_and_approve_the_nin(demo, driver):  # noqa: F811
    client_for(driver).post(URL, {"doc_type": "national_id", "number": "12345678901", "file": jpeg(800, 500)}, format="multipart")
    doc = ProviderDocument.objects.get(doc_type="national_id", provider__user=driver)
    staff = signed_in("compliance")
    page = staff.get(reverse("dashboard:document_review", args=[doc.pk]))
    assert page.status_code == 200 and b"12345678901" in page.content and b"Expiry date missing" not in page.content
    r = staff.post(reverse("dashboard:document_action", args=[doc.pk, "approve"]))
    assert r.status_code == 302
    doc.refresh_from_db()
    assert doc.status == "approved"
