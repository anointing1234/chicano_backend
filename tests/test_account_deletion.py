"""Account deletion requested on the website (no login), handled by staff on the dashboard."""
from django.core.cache import cache
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import AccountDeletionRequest, User
from tests.test_dashboard import signed_in

URL = "/api/v1/account-deletion/"


def test_request_never_reveals_if_an_account_exists(demo):
    cache.clear()
    c = APIClient()
    a = c.post(URL, {"phone": "0803 000 0001", "name": "Ada", "reason": "Moving abroad"}, format="json")
    b = c.post(URL, {"phone": "0809 999 9999"}, format="json")
    assert a.status_code == b.status_code == 202 and a.json() == b.json()
    known = AccountDeletionRequest.objects.get(phone="+2348030000001")
    assert known.user and known.user.phone == "+2348030000001" and known.status == "pending"
    assert AccountDeletionRequest.objects.get(phone="+2348099999999").user is None
    # A second request for the same number while one is open doesn't create another.
    c.post(URL, {"phone": "+2348030000001"}, format="json")
    assert AccountDeletionRequest.objects.filter(phone="+2348030000001").count() == 1
    assert c.post(URL, {"phone": "12"}, format="json").status_code == 400


def test_request_is_rate_limited(demo):
    cache.clear()
    c = APIClient()
    codes = [c.post(URL, {"phone": f"0809 000 00{i:02d}"}, format="json").status_code for i in range(7)]
    assert codes[:5] == [202] * 5 and codes[-1] == 429
    cache.clear()


def test_staff_delete_and_reject(demo):
    cache.clear()
    c = APIClient()
    c.post(URL, {"phone": "0803 000 0001"}, format="json")
    c.post(URL, {"phone": "0809 999 9999"}, format="json")
    staff = signed_in("ops")
    page = staff.get(reverse("dashboard:deletion_requests"))
    assert page.status_code == 200 and b"+2348030000001" in page.content
    req = AccountDeletionRequest.objects.get(phone="+2348030000001")
    r = staff.post(reverse("dashboard:deletion_delete", args=[req.pk]), {"reason": "Confirmed by phone"})
    assert r.status_code == 302
    req.refresh_from_db()
    assert req.status == "deleted" and req.handled_by is not None
    user = User.objects.get(pk=req.user_id)
    assert not user.is_active and user.phone.startswith("deleted-") and user.email is None
    other = AccountDeletionRequest.objects.get(phone="+2348099999999")
    staff.post(reverse("dashboard:deletion_reject", args=[other.pk]), {"reason": "No account"})
    other.refresh_from_db()
    assert other.status == "rejected"
    # Support staff can see requests but not delete accounts.
    sup = signed_in("support")
    assert sup.get(reverse("dashboard:deletion_requests")).status_code == 200
    third = AccountDeletionRequest.objects.create(phone="+2348030000002", user=User.objects.get(phone="+2348030000002"))
    assert sup.post(reverse("dashboard:deletion_delete", args=[third.pk])).status_code == 403
    cache.clear()


def test_app_delete_me_still_works(demo, client_for, user_by_phone):
    u = user_by_phone("+2348030000002")
    assert client_for(u).delete("/api/v1/auth/me/").status_code == 204
    u.refresh_from_db()
    assert not u.is_active and u.first_name == "Deleted"
