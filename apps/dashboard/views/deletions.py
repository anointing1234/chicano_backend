"""Account deletion requests made on the website (chicanocruise.com/delete-account/)."""
from django.contrib import messages
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounts import services as account_services
from apps.accounts.models import AccountDeletionRequest, DeletionRequestStatus
from apps.core.audit import log_action

from ..access import paginate, run_action, staff_area


@staff_area("users.view")
def deletion_requests(request):
    g = request.GET
    qs = AccountDeletionRequest.objects.select_related("user", "handled_by")
    status = g.get("status", "pending")
    if status in DeletionRequestStatus.values:
        qs = qs.filter(status=status)
    if g.get("q"):
        q = g["q"].strip()
        qs = qs.filter(Q(phone__icontains=q.lstrip("0")) | Q(name__icontains=q) | Q(email__icontains=q))
    counts = {s: AccountDeletionRequest.objects.filter(status=s).count() for s in DeletionRequestStatus.values}
    return render(request, "dashboard/users/deletion_requests.html", {
        "page": paginate(request, qs), "f": g, "status": status, "counts": counts, "statuses": DeletionRequestStatus.choices,
        "panel": "customer"})


def _close(request, req, new_status, note):
    req.status, req.handled_by, req.handled_at, req.staff_note = new_status, request.user, timezone.now(), (note or "")[:255]
    req.save(update_fields=["status", "handled_by", "handled_at", "staff_note", "updated_at"])


@require_POST
@staff_area("users.change")
def deletion_delete(request, pk):
    req = get_object_or_404(AccountDeletionRequest, pk=pk, status=DeletionRequestStatus.PENDING)
    note = request.POST.get("reason", "")
    if not req.user or not req.user.is_active:
        messages.error(request, "There's no active account with this phone number. Reject the request instead.")
        return redirect("dashboard:deletion_requests")

    def do():
        user = req.user
        log_action(request, "account.deleted_on_request", user, {"request": str(req.pk), "note": note[:200]})
        account_services.delete_account(user)
        _close(request, req, DeletionRequestStatus.DELETED, note)

    run_action(request, do, "Account deleted. Personal details are removed; trip and payment records are kept.")
    return redirect("dashboard:deletion_requests")


@require_POST
@staff_area("users.change")
def deletion_reject(request, pk):
    req = get_object_or_404(AccountDeletionRequest, pk=pk, status=DeletionRequestStatus.PENDING)
    note = request.POST.get("reason", "")
    log_action(request, "account.deletion_rejected", req, {"note": note[:200]})
    _close(request, req, DeletionRequestStatus.REJECTED, note)
    messages.success(request, "Request rejected. Nothing was deleted.")
    return redirect("dashboard:deletion_requests")
