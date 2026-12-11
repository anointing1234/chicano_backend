"""
Calls: every in-app call between customers and drivers/riders, with its recording.

Quality control and safety: filter by service, outcome and whether it was recorded; search by name, phone or trip;
play the recording in the page. Playing goes through /calls/<id>/recording/, which checks the staff member's role,
writes an audit-log entry ("call.recording.play") and redirects to a link to the private bucket that expires in 5 minutes.
"""
from datetime import timedelta

from django.contrib import messages
from django.db.models import Count, Q, Sum
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.calls import services, storage
from apps.calls.models import Call, CallStatus, RecordingStatus
from apps.core.audit import log_action

from ..access import current_service, paginate, staff_area


@staff_area("support")
def calls(request):
    g = request.GET
    qs = Call.objects.select_related("caller", "callee", "ride", "ride__provider__user")
    service = current_service(request) or (g.get("service") if g.get("service") in ("car", "bike", "haul") else None)
    if service:
        qs = qs.filter(ride__service=service)
    if g.get("status") in CallStatus.values:
        qs = qs.filter(status=g["status"])
    if g.get("recorded") == "yes":
        qs = qs.filter(recording_status=RecordingStatus.READY)
    elif g.get("recorded") == "no":
        qs = qs.exclude(recording_status=RecordingStatus.READY)
    if g.get("q"):
        s = g["q"].strip()
        digits = "".join(ch for ch in s if ch.isdigit()).lstrip("0")
        cond = (Q(caller__first_name__icontains=s) | Q(callee__first_name__icontains=s) | Q(caller__last_name__icontains=s)
                | Q(callee__last_name__icontains=s) | Q(ride__id__istartswith=s.lower().replace("#", "").replace("tr-", "")))
        if len(digits) >= 4:
            cond |= Q(caller__phone__icontains=digits) | Q(callee__phone__icontains=digits)
        qs = qs.filter(cond)
    since = timezone.now() - timedelta(days=7)
    week = Call.objects.filter(created_at__gte=since)
    if service:
        week = week.filter(ride__service=service)
    stats = week.aggregate(total=Count("id"), answered=Count("id", filter=Q(answered_at__isnull=False)),
                           missed=Count("id", filter=Q(status=CallStatus.MISSED)), talk=Sum("duration_s"),
                           recorded=Count("id", filter=Q(recording_status=RecordingStatus.READY)),
                           failed=Count("id", filter=Q(recording_status=RecordingStatus.FAILED)))
    stats["answer_rate"] = round(100 * stats["answered"] / stats["total"]) if stats["total"] else None
    stats["talk_min"] = round((stats["talk"] or 0) / 60)
    stats["rate_txt"] = f'{stats["answer_rate"]}%' if stats["answer_rate"] is not None else "—"
    stats["answered_desc"] = f'{stats["answered"]} answered · {stats["missed"]} missed'
    talk = stats["talk"] or 0
    stats["talk_txt"] = f'{stats["talk_min"]:,} min' if talk >= 60 else f"{talk} s"
    stats["failed_desc"] = f'{stats["failed"]} failed to record' if stats["failed"] else "every answered call, both voices"
    return render(request, "dashboard/calls/list.html", {
        "page": paginate(request, qs.order_by("-created_at")), "f": g, "stats": stats, "panel": "customer",
        "statuses": CallStatus.choices, "calling_on": services.livekit.enabled(), "recording_on": services.recording_on()})


@staff_area("support")
def call_recording(request, pk):
    call = get_object_or_404(Call, pk=pk)
    if call.recording_status != RecordingStatus.READY or not call.recording_key or not storage.enabled():
        raise Http404("No recording")
    log_action(request, "call.recording.play", call, {"ride_id": str(call.ride_id)})
    return redirect(storage.presigned_url(call.recording_key, expires=300))
