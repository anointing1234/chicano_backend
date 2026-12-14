"""
Monitoring what happens between customers and drivers/riders: Name your price negotiations and in-app trip chats.
(In-app calls have their own page: views/calls.py.)

    Negotiations  every Name-your-price request: open ones live at the top (refresh every 5 s), then history with
                  fixed fare vs. offer vs. agreed price, who answered with what, how long it took.
    Trip chats    every chat message; blocked ones (phone numbers, account numbers, off-app deals) highlighted, and
                  trips with 3+ blocked messages flagged for review.
"""
from datetime import timedelta

from django.db.models import Avg, Count, F, Q
from django.shortcuts import render
from django.utils import timezone

from apps.rides import negotiation as negotiation_rules
from apps.rides.models import Negotiation, NegotiationStatus, Ride, RideEvent, TripMessage

from ..access import current_service, is_fragment, paginate, staff_area


def _search_rides(qs, s: str, prefix: str):
    s = s.strip()
    digits = "".join(ch for ch in s if ch.isdigit()).lstrip("0")
    cond = (Q(**{f"{prefix}customer__first_name__icontains": s}) | Q(**{f"{prefix}customer__last_name__icontains": s})
            | Q(**{f"{prefix}provider__user__first_name__icontains": s}) | Q(**{f"{prefix}id__istartswith": s.lower().lstrip("#").removeprefix("tr-")}))
    if len(digits) >= 4:
        cond |= Q(**{f"{prefix}customer__phone__icontains": digits}) | Q(**{f"{prefix}provider__user__phone__icontains": digits})
    return qs.filter(cond)


@staff_area("support")
def negotiations(request):
    g = request.GET
    service = current_service(request)
    base = Negotiation.objects.select_related("ride", "ride__customer", "ride__provider__user", "ride__ride_type", "agreed_offer__provider__user")
    if service:
        base = base.filter(ride__service=service)
    negotiation_rules.close_stale()   # never show a request as open after it has run out of time
    live = list(base.filter(status=NegotiationStatus.OPEN).annotate(answers=Count("offers")).order_by("expires_at")[:30])
    if is_fragment(request):
        return render(request, "dashboard/monitoring/negotiations_live.html", {"live": live, "now": timezone.now()})
    qs = base.annotate(answers=Count("offers"))
    if g.get("status") in NegotiationStatus.values:
        qs = qs.filter(status=g["status"])
    if g.get("q"):
        qs = _search_rides(qs, g["q"], "ride__")
    week = base.filter(created_at__gte=timezone.now() - timedelta(days=7))
    total = week.count()
    agreed = week.filter(status=NegotiationStatus.AGREED)
    a = agreed.aggregate(avg_agreed=Avg("agreed_amount"), avg_fixed=Avg("fixed_amount"), avg_first=Avg("first_offer_amount"))
    secs = [(b - a).total_seconds() for a, b in agreed.values_list("created_at", "agreed_at")[:500] if b]
    stats = {
        "total": total,
        "agree_rate": f"{round(100 * agreed.count() / total)}%" if total else "—",
        "agree_desc": f"{agreed.count()} agreed · {week.filter(status=NegotiationStatus.EXPIRED).count()} expired",
        "vs_fixed": (f"{round(100 * a['avg_agreed'] / a['avg_fixed'])}%" if a["avg_agreed"] and a["avg_fixed"] else "—"),
        "vs_fixed_desc": (f"customers first offered {round(100 * a['avg_first'] / a['avg_fixed'])}% on average"
                          if a["avg_first"] and a["avg_fixed"] else "agreed price vs. the fixed fare"),
        "time": (f"{round(sum(secs) / len(secs))} s" if secs else "—"),
    }
    return render(request, "dashboard/monitoring/negotiations.html", {
        "page": paginate(request, qs.order_by("-created_at")), "live": live, "stats": stats, "f": g, "panel": "customer",
        "statuses": NegotiationStatus.choices, "now": timezone.now()})


@staff_area("support")
def trip_chats(request):
    g = request.GET
    service = current_service(request)
    qs = TripMessage.objects.select_related("ride", "ride__customer", "ride__provider__user", "sender")
    if service:
        qs = qs.filter(ride__service=service)
    if g.get("blocked") == "yes":
        qs = qs.filter(blocked=True)
    elif g.get("blocked") == "no":
        qs = qs.filter(blocked=False)
    if g.get("flagged") == "yes":
        flagged_rides = RideEvent.objects.filter(event="chat_flagged").values("ride_id")
        qs = qs.filter(ride_id__in=flagged_rides)
    if g.get("q"):
        s = g["q"].strip()
        qs = _search_rides(qs, s, "ride__") | qs.filter(body__icontains=s)
    since = timezone.now() - timedelta(days=7)
    week = TripMessage.objects.filter(created_at__gte=since)
    if service:
        week = week.filter(ride__service=service)
    flagged = RideEvent.objects.filter(event="chat_flagged", created_at__gte=since)
    stats = {"total": week.count(), "trips": week.values("ride_id").distinct().count(),
             "blocked": week.filter(blocked=True).count(), "flagged": flagged.count(),
             "reasons": dict(week.filter(blocked=True).values_list("block_reason").annotate(n=Count("id")))}
    return render(request, "dashboard/monitoring/trip_chats.html", {
        "page": paginate(request, qs.distinct().order_by("-created_at")), "stats": stats, "f": g, "panel": "customer"})
