"""Uploads are kept in the database, shrunk, and served with the right access rules."""
import io

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.models import User
from apps.core.models import StoredFile
from apps.providers.models import ProviderProfile

pytestmark = pytest.mark.django_db


def jpeg(w=3000, h=2000):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (120, 90, 60)).save(buf, format="JPEG", quality=95)
    return SimpleUploadedFile("pic.jpg", buf.getvalue(), content_type="image/jpeg")


def client_for(user):
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
    return c


@pytest.fixture
def driver():
    u = User.objects.create(phone="+2348011111111", first_name="Ade", last_name="Driver")
    ProviderProfile.objects.create(user=u, service="car", city="benin")
    return u


def test_profile_photo_is_stored_shrunk_and_public(driver):
    res = client_for(driver).patch("/api/v1/auth/me/", {"photo": jpeg()}, format="multipart")
    assert res.status_code == 200, res.content
    url = res.json()["photo"]
    assert "/media/avatars/" in url
    row = StoredFile.objects.get()
    with Image.open(io.BytesIO(bytes(row.content))) as im:
        assert max(im.size) == 800
    got = APIClient().get(url.split("testserver")[-1])
    assert got.status_code == 200 and got["Content-Type"] == "image/jpeg"
    assert "immutable" in got["Cache-Control"]


def test_documents_are_private(driver):
    other = User.objects.create(phone="+2348022222222", first_name="B", last_name="O")
    res = client_for(driver).post("/api/v1/provider/documents/", {"doc_type": "drivers_licence", "file": jpeg()}, format="multipart")
    assert res.status_code == 201, res.content
    path = res.json()["file"].split("testserver")[-1]
    assert APIClient().get(path).status_code == 403
    assert client_for(other).get(path).status_code == 403
    ok = client_for(driver).get(path)
    assert ok.status_code == 200 and ok["Cache-Control"] == "private, no-store"


def test_staff_can_open_documents(driver):
    res = client_for(driver).post("/api/v1/provider/documents/", {"doc_type": "drivers_licence", "file": jpeg()}, format="multipart")
    path = res.json()["file"].split("testserver")[-1]
    staff = User.objects.create(phone="+2348033333333", first_name="S", last_name="Taff", is_staff=True, staff_role="super_admin")
    c = APIClient()
    c.force_login(staff)
    assert c.get(path).status_code == 200


def test_too_large_upload_is_refused(driver, settings):
    settings.MAX_UPLOAD_BYTES = 1000
    res = client_for(driver).patch("/api/v1/auth/me/", {"photo": jpeg(400, 400)}, format="multipart")
    assert res.status_code == 400
    assert "too large" in str(res.json()).lower()


def test_unknown_file_is_404():
    assert APIClient().get("/media/avatars/nope.jpg").status_code == 404
