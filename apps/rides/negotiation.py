"""
Name your price (open negotiation), for cars, bikes and haulage.

    1. The customer books with pricing_mode=negotiated and offer_amount inside 70%–130% of the fixed fare (₦50 steps).
       The ride is `negotiating`; up to NEGOTIATION_FANOUT nearby drivers/riders get the request at once.
    2. A driver/rider sees the customer's price (no name), and either
         - accepts it: that's a deal at once (the customer offered it), or
         - counters with a price between the customer's offer and the 130% ceiling; the customer has
           NEGOTIATION_COUNTER_SECONDS to agree.
    3. The customer agrees one counter (POST /rides/{id}/negotiation/confirm/). The price is locked for good; every
       other answer is turned down.
    4. Cash: the trip is assigned and both sides see each other now.
       Transfer: the ride waits for the exact agreed amount (escrow). The driver is held; names show once it's paid.
       Not paid in time: the deal lapses and the driver is released.
    5. Nobody agreed within NEGOTIATION_WINDOW_SECONDS: the request expires (status no_provider).

Every step is a RideEvent, so Dashboard > Negotiations and the trip timeline show the whole story.
"""
import math
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.core.exceptions import ApiError, Conflict
from apps.payments.constants import NEGOTIATION_MAX_PERCENT, NEGOTIATION_MIN_PERCENT
from apps.support.services import notify

from .models import (Negotiation, NegotiationOffer, NegotiationOfferStatus, NegotiationStatus, OfferStatus, Ride, RideEvent,
                     RideOffer, RideStatus, tied_up_provider_ids)

STEP = 5000          # ₦50


def round_offer(kobo: float) -> int:
    """Same rounding as the apps (JavaScript Math.round to the nearest ₦50)."""
    return int(math.floor(kobo / STEP + 0.5)) * STEP


def bounds(fixed: int) -> tuple[int, int]:
    lo = max(STEP, round_offer(fixed * NEGOTIATION_MIN_PERCENT / 100))
    hi = max(lo, round_offer(fixed * NEGOTIATION_MAX_PERCENT / 100))
    return lo, hi


def enabled() -> bool:
    return settings.NEGOTIATION_ENABLED


def _noun(ride) -> str:
    return {"bike": "rider"}.get(ride.service, "driver")


def validate_request(quote, payment_method: str, offer_amount, scheduled_for) -> int:
    """Checks before booking. Returns the offer (kobo)."""
    if not enabled():
        raise ApiError("negotiation_unavailable", "Name your price isn't available right now. Book at the fixed price.")
    if payment_method == "wallet":
        raise ApiError("wallet_not_allowed", "Name your price can be paid by cash or bank transfer.")
    if scheduled_for:
        raise ApiError("negotiation_not_for_scheduled", "Name your price is for trips right now. Book ahead at the fixed price.")
    if offer_amount is None:
        raise ApiError("offer_required", "Choose the price you want to offer.", details={"offer_amount": ["Required."]})
    lo, hi = bounds(quote.total_amount)
    if not (lo <= int(offer_amount) <= hi) or int(offer_amount) % STEP:
        raise ApiError("offer_out_of_range", f"Offer between ₦{lo // 100:,} and ₦{hi // 100:,}, in ₦50 steps.",
                       details={"min_amount": lo, "max_amount": hi})
    return int(offer_amount)


def open_for(ride: Ride, offer_amount: int) -> Negotiation:
    """Called from request_ride inside its transaction."""
    lo, hi = bounds(ride.quote.total_amount)
    neg = Negotiation.objects.create(
        ride=ride, fixed_amount=ride.quote.total_amount, customer_offer_amount=offer_amount, first_offer_amount=offer_amount,
        min_amount=lo, max_amount=hi, expires_at=timezone.now() + timedelta(seconds=settings.NEGOTIATION_WINDOW_SECONDS))
    RideEvent.objects.create(ride=ride, event="negotiation_opened", actor=ride.customer,
                             data={"offer_amount": offer_amount, "fixed_amount": neg.fixed_amount})
    broadcast(ride)
    return neg


def broadcast(ride: Ride) -> int:
    """Send the request to nearby drivers/riders until NEGOTIATION_FANOUT are looking at it (or have answered)."""
    from . import dispatch
    neg = ride.negotiation
    if neg.status != NegotiationStatus.OPEN or ride.status != RideStatus.NEGOTIATING:
        return 0
    live = RideOffer.objects.filter(ride=ride, status__in=[OfferStatus.SENT, OfferStatus.COUNTERED]).count()
    room = settings.NEGOTIATION_FANOUT - live
    if room <= 0:
        return 0
    sent = 0
    for provider, km in dispatch.find_candidates(ride, limit=room):
        offer = dispatch.create_offer(ride, provider, km)
        offer.expires_at = min(neg.expires_at, timezone.now() + timedelta(seconds=settings.NEGOTIATION_OFFER_SECONDS))
        offer.save(update_fields=["expires_at", "updated_at"])
        sent += 1
    if sent:
        Negotiation.objects.filter(pk=neg.pk).update(providers_asked=F("providers_asked") + sent)
    return sent


def offer_terms(ride: Ride) -> dict | None:
    """What the driver/rider app shows on a Name-your-price request (OfferSerializer.negotiation)."""
    neg = getattr(ride, "negotiation", None)
    if ride.pricing_mode != "negotiated" or not neg:
        return None
    return {"customer_offer_amount": neg.customer_offer_amount, "counter_min_amount": neg.customer_offer_amount,
            "counter_max_amount": neg.max_amount, "fixed_amount": neg.fixed_amount}


@transaction.atomic
def provider_accepts(offer: RideOffer) -> Ride:
    """Accepting the customer's own price is a deal straight away."""
    offer = RideOffer.objects.select_for_update().select_related("provider").get(pk=offer.pk)
    _check_answerable(offer)
    neg = Negotiation.objects.select_for_update().get(ride_id=offer.ride_id)
    answer = NegotiationOffer.objects.create(negotiation=neg, ride_offer=offer, provider=offer.provider, kind="accept",
                                             amount=neg.customer_offer_amount, expires_at=neg.expires_at)
    RideEvent.objects.create(ride_id=offer.ride_id, event="negotiation_accepted", actor=offer.provider.user,
                             data={"provider_id": str(offer.provider_id), "amount": answer.amount})
    return _agree(neg, answer, by=offer.provider.user)


@transaction.atomic
def provider_counters(offer: RideOffer, amount: int) -> NegotiationOffer:
    offer = RideOffer.objects.select_for_update().select_related("provider", "ride").get(pk=offer.pk)
    _check_answerable(offer)
    neg = Negotiation.objects.select_for_update().get(ride_id=offer.ride_id)
    lo, hi = neg.customer_offer_amount, neg.max_amount
    if not (lo <= amount <= hi) or amount % STEP:
        raise ApiError("offer_out_of_range", f"Counter between ₦{lo // 100:,} and ₦{hi // 100:,}, in ₦50 steps.",
                       details={"min_amount": lo, "max_amount": hi})
    if amount == neg.customer_offer_amount:
        return _accept_instead(offer, neg)      # countering with the customer's own price = accepting it
    expires = min(neg.expires_at + timedelta(seconds=30), timezone.now() + timedelta(seconds=settings.NEGOTIATION_COUNTER_SECONDS))
    answer = NegotiationOffer.objects.create(negotiation=neg, ride_offer=offer, provider=offer.provider, kind="counter",
                                             amount=amount, expires_at=expires)
    offer.status, offer.responded_at = OfferStatus.COUNTERED, timezone.now()
    offer.save(update_fields=["status", "responded_at", "updated_at"])
    RideEvent.objects.create(ride_id=offer.ride_id, event="negotiation_countered", actor=offer.provider.user,
                             data={"provider_id": str(offer.provider_id), "amount": amount})
    notify(offer.ride.customer, "New price offer", f"A {_noun(offer.ride)} offered ₦{amount // 100:,}. Tap to see it.",
           {"type": "negotiation", "ride_id": str(offer.ride_id)})
    return answer


def _accept_instead(offer: RideOffer, neg: Negotiation) -> NegotiationOffer:
    """A "counter" at exactly the customer's price is an acceptance."""
    answer = NegotiationOffer.objects.create(negotiation=neg, ride_offer=offer, provider=offer.provider, kind="accept",
                                             amount=neg.customer_offer_amount, expires_at=neg.expires_at)
    _agree(neg, answer, by=offer.provider.user)
    answer.refresh_from_db()
    return answer


def _check_answerable(offer: RideOffer) -> None:
    if offer.status != OfferStatus.SENT or offer.expires_at < timezone.now():
        raise Conflict("offer_expired", "This request is no longer available.", details={"offer_status": offer.status})
    ride = Ride.objects.select_for_update().get(pk=offer.ride_id)
    if ride.status != RideStatus.NEGOTIATING:
        raise Conflict("offer_expired", "This request is no longer available.")
    from apps.payments.psp import check_debt_limit
    check_debt_limit(offer.provider)
    if offer.provider_id in set(tied_up_provider_ids()):
        raise Conflict("already_on_trip", "Finish your current trip first.")


@transaction.atomic
def customer_confirms(ride: Ride, answer_id) -> Ride:
    neg = Negotiation.objects.select_for_update().get(ride=ride)
    answer = NegotiationOffer.objects.select_for_update().select_related("provider__user").filter(pk=answer_id, negotiation=neg).first()
    if not answer:
        raise ApiError("offer_withdrawn", "That offer isn't available any more.", status_code=404)
    if neg.status == NegotiationStatus.AGREED and neg.agreed_offer_id == answer.pk:
        return Ride.objects.get(pk=ride.pk)                  # pressed Agree twice
    if neg.status != NegotiationStatus.OPEN or answer.status != NegotiationOfferStatus.OPEN:
        raise Conflict("offer_withdrawn", "That offer isn't available any more.")
    if answer.expires_at < timezone.now():
        raise Conflict("offer_expired", f"That {_noun(ride)}'s offer has expired. Pick another.")
    if answer.provider_id in set(tied_up_provider_ids()):
        answer.status = NegotiationOfferStatus.REJECTED
        answer.save(update_fields=["status", "updated_at"])
        raise Conflict("offer_withdrawn", f"That {_noun(ride)} just took another trip. Pick another offer.")
    return _agree(neg, answer, by=ride.customer)


def _agree(neg: Negotiation, answer: NegotiationOffer, by) -> Ride:
    """Lock the price and the driver/rider. Everyone else is turned down."""
    from .services import _customer_notify, _transition
    ride = Ride.objects.select_for_update().get(pk=neg.ride_id)
    now = timezone.now()
    neg.status, neg.agreed_offer, neg.agreed_amount, neg.agreed_at = NegotiationStatus.AGREED, answer, answer.amount, now
    neg.save()
    NegotiationOffer.objects.filter(pk=answer.pk).update(status=NegotiationOfferStatus.AGREED)
    others = NegotiationOffer.objects.filter(negotiation=neg, status=NegotiationOfferStatus.OPEN).exclude(pk=answer.pk)
    losing = list(others.select_related("provider__user"))
    others.update(status=NegotiationOfferStatus.REJECTED)
    RideOffer.objects.filter(pk=answer.ride_offer_id).update(status=OfferStatus.ACCEPTED, responded_at=now)
    RideOffer.objects.filter(ride=ride, status__in=[OfferStatus.SENT, OfferStatus.COUNTERED]).exclude(pk=answer.ride_offer_id) \
        .update(status=OfferStatus.REJECTED, responded_at=now)
    for lost in losing:
        notify(lost.provider.user, "Customer chose another offer", "Your price wasn't picked this time. Stay online for more requests.",
               {"type": "negotiation_lost", "ride_id": str(ride.pk)})

    provider = answer.provider
    ride.agreed_amount = answer.amount
    ride.gross_amount, ride.discount_amount, ride.total_amount = answer.amount, 0, answer.amount
    ride.provider = provider
    ride.vehicle = provider.vehicles.filter(is_active=True).first()
    ride.needs_manual_dispatch = False
    type(provider).objects.filter(pk=provider.pk).update(offers_accepted=F("offers_accepted") + 1)
    if ride.payment_method == "transfer":
        _transition(ride, RideStatus.AWAITING_PAYMENT, by, "negotiation_agreed", amount=answer.amount, provider_id=provider.pk)
        ride.save()
        from apps.payments.psp import create_escrow
        create_escrow(ride)                       # one-time account for the exact agreed amount
        notify(provider.user, "Price agreed", f"₦{answer.amount // 100:,} agreed. Waiting for the customer's transfer; "
               "you'll get the trip as soon as it's paid.", {"type": "negotiation_agreed", "ride_id": str(ride.pk)})
    else:
        _transition(ride, RideStatus.ACCEPTED, by, "negotiation_agreed", amount=answer.amount, provider_id=provider.pk)
        ride.accepted_at = ride.identity_revealed_at = now
        ride.save()
        notify(provider.user, "Price agreed: trip is yours", f"₦{answer.amount // 100:,} · head to {ride.pickup_address}",
               {"type": "negotiation_agreed", "ride_id": str(ride.pk)})
        plate = ride.vehicle.plate_number if ride.vehicle else ""
        _customer_notify(ride, f"Price agreed: ₦{answer.amount // 100:,}", f"{provider.user.first_name} · {plate} is on the way")
    return ride


def reveal_after_payment(ride: Ride) -> Ride:
    """Transfer arrived for an agreed price: the trip is now assigned and both sides can see each other."""
    from .services import _customer_notify, _transition
    now = timezone.now()
    _transition(ride, RideStatus.ACCEPTED, None, "payment_received", provider_id=ride.provider_id)
    ride.payment_status = "paid"
    ride.accepted_at = ride.identity_revealed_at = now
    ride.save()
    notify(ride.provider.user, "Paid: the trip is yours", f"Head to {ride.pickup_address}",
           {"type": "negotiation_paid", "ride_id": str(ride.pk)})
    plate = ride.vehicle.plate_number if ride.vehicle else ""
    _customer_notify(ride, "Payment received", f"{ride.provider.user.first_name} · {plate} is on the way")
    return ride


@transaction.atomic
def customer_raises(ride: Ride, amount: int) -> Negotiation:
    """The customer changes their offer while nobody has agreed (max NEGOTIATION_MAX_ROUNDS offers in all)."""
    neg = Negotiation.objects.select_for_update().get(ride=ride)
    if neg.status != NegotiationStatus.OPEN:
        raise Conflict("negotiation_closed", "This request has already closed.")
    if neg.rounds_used >= settings.NEGOTIATION_MAX_ROUNDS:
        raise Conflict("rounds_used", "You've already changed your offer the most times allowed.")
    if not (neg.min_amount <= amount <= neg.max_amount) or amount % STEP:
        raise ApiError("offer_out_of_range", f"Offer between ₦{neg.min_amount // 100:,} and ₦{neg.max_amount // 100:,}, in ₦50 steps.",
                       details={"min_amount": neg.min_amount, "max_amount": neg.max_amount})
    neg.customer_offer_amount, neg.rounds_used = amount, neg.rounds_used + 1
    neg.expires_at = max(neg.expires_at, timezone.now() + timedelta(seconds=settings.NEGOTIATION_OFFER_SECONDS * 2))
    neg.save()
    # Counters now at or below the new offer are pointless: the customer would agree; drop them.
    NegotiationOffer.objects.filter(negotiation=neg, status=NegotiationOfferStatus.OPEN, amount__lte=amount).update(
        status=NegotiationOfferStatus.REJECTED)
    RideEvent.objects.create(ride=ride, event="negotiation_raised", actor=ride.customer, data={"offer_amount": amount})
    broadcast(Ride.objects.get(pk=ride.pk))
    return neg


def close_cancelled(ride: Ride) -> None:
    """Customer cancelled while negotiating."""
    neg = getattr(ride, "negotiation", None)
    if not neg or neg.status != NegotiationStatus.OPEN:
        return
    Negotiation.objects.filter(pk=neg.pk).update(status=NegotiationStatus.CANCELLED)
    NegotiationOffer.objects.filter(negotiation=neg, status=NegotiationOfferStatus.OPEN).update(status=NegotiationOfferStatus.REJECTED)
    RideOffer.objects.filter(ride=ride, status__in=[OfferStatus.SENT, OfferStatus.COUNTERED]).update(status=OfferStatus.WITHDRAWN)


def release_unpaid(ride: Ride) -> None:
    """Agreed by transfer, but the money never came: the driver/rider is free again."""
    if ride.pricing_mode != "negotiated" or not ride.provider_id:
        return
    RideOffer.objects.filter(ride=ride, provider_id=ride.provider_id, status=OfferStatus.ACCEPTED).update(status=OfferStatus.REJECTED)
    notify(ride.provider.user, "Customer didn't pay", "The transfer didn't arrive in time, so the trip is off. You're free for new requests.",
           {"type": "negotiation_lapsed", "ride_id": str(ride.pk)})
    RideEvent.objects.create(ride=ride, event="negotiation_lapsed", data={"provider_id": str(ride.provider_id)})


def tick() -> None:
    """Expire answers and requests, and keep asking new drivers/riders while a request is open (dispatch.tick)."""
    now = timezone.now()
    for answer in NegotiationOffer.objects.filter(status=NegotiationOfferStatus.OPEN, expires_at__lt=now):
        NegotiationOffer.objects.filter(pk=answer.pk, status=NegotiationOfferStatus.OPEN).update(status=NegotiationOfferStatus.EXPIRED)
        RideOffer.objects.filter(pk=answer.ride_offer_id, status=OfferStatus.COUNTERED).update(status=OfferStatus.EXPIRED)
    close_stale()
    for neg in Negotiation.objects.filter(status=NegotiationStatus.OPEN).select_related("ride"):
        broadcast(neg.ride)


def close_stale() -> None:
    """Close requests that ran out of time or whose ride moved on (safe to call from anywhere, sends no offers)."""
    now = timezone.now()
    for neg in Negotiation.objects.filter(status=NegotiationStatus.OPEN).select_related("ride"):
        if neg.ride.status == RideStatus.CANCELLED:
            close_cancelled(neg.ride)
        elif neg.expires_at < now or neg.ride.status != RideStatus.NEGOTIATING:
            _expire(neg)


@transaction.atomic
def _expire(neg: Negotiation) -> None:
    neg = Negotiation.objects.select_for_update().select_related("ride").get(pk=neg.pk)
    if neg.status != NegotiationStatus.OPEN:
        return
    neg.status = NegotiationStatus.EXPIRED
    neg.save(update_fields=["status", "updated_at"])
    ride = Ride.objects.select_for_update().get(pk=neg.ride_id)
    NegotiationOffer.objects.filter(negotiation=neg, status=NegotiationOfferStatus.OPEN).update(status=NegotiationOfferStatus.EXPIRED)
    RideOffer.objects.filter(ride=ride, status__in=[OfferStatus.SENT, OfferStatus.COUNTERED]).update(status=OfferStatus.EXPIRED)
    if ride.status == RideStatus.NEGOTIATING:
        ride.status = RideStatus.NO_PROVIDER
        ride.save(update_fields=["status", "updated_at"])
        RideEvent.objects.create(ride=ride, event="negotiation_expired", data={"answers": neg.offers.count()})
        notify(ride.customer, "No one agreed a price", "Try a higher offer, or book at the fixed price.",
               {"type": "ride_update", "ride_id": str(ride.pk), "status": ride.status})


def customer_view(neg: Negotiation) -> dict:
    """GET /rides/{id}/negotiation/ — answers are anonymous: no name, photo, phone or plate."""
    now = timezone.now()
    offers = []
    if neg.status == NegotiationStatus.OPEN:
        for a in neg.offers.filter(status=NegotiationOfferStatus.OPEN, expires_at__gt=now).select_related("provider", "ride_offer"):
            v = a.provider.vehicles.filter(is_active=True).first()
            label = neg.ride.ride_type.name + (f" · {v.make}" if v and v.make else "")
            offers.append({"id": str(a.pk), "kind": a.kind, "amount": a.amount, "eta_seconds": a.ride_offer.eta_to_pickup_s,
                           "rating_avg": str(a.provider.rating_avg), "total_trips": a.provider.total_trips,
                           "vehicle_label": label, "expires_at": a.expires_at.isoformat()})
    return {"id": str(neg.pk), "status": neg.status, "fixed_amount": neg.fixed_amount,
            "customer_offer_amount": neg.customer_offer_amount, "min_amount": neg.min_amount, "max_amount": neg.max_amount,
            "expires_at": neg.expires_at.isoformat(), "agreed_amount": neg.agreed_amount, "offers": offers,
            "rounds_left": max(0, settings.NEGOTIATION_MAX_ROUNDS - neg.rounds_used), "providers_asked": neg.providers_asked}
