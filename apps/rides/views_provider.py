"""
Trip endpoints for the Driver app · Cars and the Rider app · Bikes (dispatch: riders deliver packages).

    GET  /api/v1/provider/offers/current/            poll every 3 s while online (204 = nothing right now)
    POST /api/v1/provider/offers/{id}/accept/
    POST /api/v1/provider/offers/{id}/decline/
    GET  /api/v1/provider/trips/current/             the trip in progress (204 = none)
    GET  /api/v1/provider/trips/                     history
    POST /api/v1/provider/trips/{id}/arrive/
    POST /api/v1/provider/trips/{id}/package-collected/  bikes only: package in hand, required before start
    POST /api/v1/provider/trips/{id}/helmet-check/   old name of package-collected (kept for older rider apps)
    POST /api/v1/provider/trips/{id}/start/
    POST /api/v1/provider/trips/{id}/complete/
    POST /api/v1/provider/trips/{id}/collect-cash/   cash rides: confirm cash received
    POST /api/v1/provider/trips/{id}/cancel/         before pickup (ride is re-dispatched, customer not charged)
    POST /api/v1/provider/trips/{id}/no-show/        after the free wait at pickup (customer pays the fee)
    POST /api/v1/provider/trips/{id}/rate/           rate the customer
    POST /api/v1/provider/sos/                       emergency (provider side)
"""
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.exceptions import Conflict
from apps.core.permissions import IsApprovedProvider
from apps.core.schema import errors
from apps.payments.idempotency import idempotent
from apps.support.serializers import SOSAlertSerializer, SOSRequestSerializer
from apps.support.services import raise_sos

from . import dispatch, services
from .models import PROVIDER_BUSY_STATUSES, OfferStatus, RatingDirection, Ride, RideOffer, tied_up_provider_ids
from .serializers import CancelSerializer, OfferSerializer, ProviderTripSerializer, RateSerializer, RatingSerializer


def _my_trip(request, pk) -> Ride:
    return get_object_or_404(Ride, pk=pk, provider=request.user.provider_profile)


def _trip_response(request, ride):
    ride.refresh_from_db()
    return Response(ProviderTripSerializer(ride, context={"request": request}).data)


class CurrentOfferView(APIView):
    permission_classes = [IsApprovedProvider]

    @extend_schema(tags=["Provider trips"], summary="Incoming request (poll)",
                   description=("**GET /api/v1/provider/offers/current/** · Bearer (approved driver/rider).\n\n"
                                "Poll every 3 s while online and not on a trip (a push notification also arrives). "
                                "200 = show the full-screen request card with a countdown from `seconds_left`; "
                                "204 = nothing right now."),
                   responses={200: OfferSerializer, 204: None, **errors(401, 403)})
    def get(self, request):
        dispatch.tick()
        offer = (RideOffer.objects.filter(provider=request.user.provider_profile, status=OfferStatus.SENT, expires_at__gt=timezone.now())
                 .select_related("ride__ride_type", "ride__customer").first())
        if not offer:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(OfferSerializer(offer).data)


class OfferActionView(APIView):
    permission_classes = [IsApprovedProvider]
    offer_action = None   # "accept" | "decline" (set in urls.py)

    @extend_schema(tags=["Provider trips"], summary="Accept or decline a request",
                   description=("**POST /api/v1/provider/offers/{id}/accept/** returns the trip (200) → open navigation to pickup.\n\n"
                                "**POST /api/v1/provider/offers/{id}/decline/** returns 204. Declines and missed requests lower "
                                "the acceptance rate.\n\n409 `offer_expired` if the 15 s window passed or the customer cancelled."),
                   request=None, responses={200: ProviderTripSerializer, 204: None, **errors(401, 403, 404, 409)})
    @idempotent
    def post(self, request, pk):
        offer = get_object_or_404(RideOffer, pk=pk, provider=request.user.provider_profile)
        if self.offer_action == "accept":
            if offer.provider_id in set(tied_up_provider_ids()):
                raise Conflict("already_on_trip", "Finish your current trip first.")
            if offer.ride.pricing_mode == "negotiated":
                from .negotiation import provider_accepts
                ride = provider_accepts(offer)      # the customer's own price: a deal at once
            else:
                ride = services.accept_offer(offer)
            return _trip_response(request, ride)
        services.decline_offer(offer)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CurrentTripView(APIView):
    permission_classes = [IsApprovedProvider]

    @extend_schema(tags=["Provider trips"], summary="My current trip",
                   description=("**GET /api/v1/provider/trips/current/** · Bearer (approved driver/rider). Call on app start and "
                                "every 5 s during a trip (to catch customer cancellations). 204 = no active trip."),
                   responses={200: ProviderTripSerializer, 204: None, **errors(401, 403)})
    def get(self, request):
        ride = Ride.objects.filter(provider=request.user.provider_profile, status__in=PROVIDER_BUSY_STATUSES).first()
        if not ride:
            # A cash trip that was completed but not yet collected still needs the "Collect cash" screen.
            ride = Ride.objects.filter(provider=request.user.provider_profile, status="completed", payment_method="cash",
                                       cash_collected_at__isnull=True).first()
        if not ride:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(ProviderTripSerializer(ride, context={"request": request}).data)


class TripHistoryView(generics.ListAPIView):
    permission_classes = [IsApprovedProvider]
    serializer_class = ProviderTripSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Ride.objects.none()
        return Ride.objects.filter(provider=self.request.user.provider_profile).select_related("ride_type", "customer")

    @extend_schema(tags=["Provider trips"], summary="My trip history",
                   description="**GET /api/v1/provider/trips/?page=1** · Bearer (approved driver/rider). Paginated, newest first.",
                   responses={200: ProviderTripSerializer(many=True), **errors(401, 403)})
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


def _trip_action(name: str, doc: str, fn, request_serializer=None):
    """Build a small APIView for a single trip action (keeps the file readable and the docs consistent)."""

    class _View(APIView):
        permission_classes = [IsApprovedProvider]

        @extend_schema(tags=["Provider trips"], summary=doc.split("\n")[0], description=f"**POST /api/v1/provider/trips/{{id}}/{name}/** · Bearer (approved driver/rider).\n\n{doc}",
                       request=request_serializer, responses={200: ProviderTripSerializer, **errors(400, 401, 403, 404, 409)},
                       operation_id=f"provider_trip_{name.replace('-', '_')}")
        @idempotent
        def post(self, request, pk):
            ride = _my_trip(request, pk)
            payload = {}
            if request_serializer:
                s = request_serializer(data=request.data)
                s.is_valid(raise_exception=True)
                payload = s.validated_data
            fn(ride, payload, request)
            return _trip_response(request, ride)

    _View.__name__ = f"Trip{name.title().replace('-', '')}View"
    return _View


def _collect_cash(ride, payload, request):
    from apps.payments.services import collect_cash
    if ride.status != "completed":
        raise Conflict("invalid_state", "Complete the trip first.", details={"status": ride.status})
    collect_cash(ride)


ArriveView = _trip_action("arrive", "I've arrived at pickup\nNotifies the customer. Starts the free waiting timer.", lambda r, p, q: services.arrive(r))
PackageCollectedView = _trip_action(
    "package-collected", "Package collected (bike deliveries)\nThe rider has the package from the sender and it's secured. "
    "Required before `start` on bike deliveries (409 `package_not_collected` otherwise). Calling it twice is fine.",
    lambda r, p, q: services.confirm_package_collected(r))
HelmetCheckView = _trip_action(
    "helmet-check", "Package collected (old name)\nSame as `package-collected`. Kept so older Rider app builds keep working.",
    lambda r, p, q: services.confirm_package_collected(r))
StartView = _trip_action("start", "Start trip / delivery\nCars: the customer is on board. Bikes: the package is collected and the rider "
                         "heads to the recipient. Waiting charges (after the free wait) are added here.", lambda r, p, q: services.start(r))
CompleteView = _trip_action("complete", "Complete trip\nSettles the fare. Cash rides: then show 'Collect ₦X' using `cash_due_amount` and call collect-cash.",
                            lambda r, p, q: services.complete(r))
CollectCashView = _trip_action("collect-cash", "Confirm cash collected\nCash rides only. Records the cash against your earnings balance.", _collect_cash)
CancelTripView = _trip_action("cancel", "Cancel before pickup\nThe ride is offered to someone else; the customer isn't charged. Counts toward your cancellation rate.",
                              lambda r, p, q: services.cancel_by_provider(r, p.get("reason", "")), CancelSerializer)
NoShowView = _trip_action("no-show", "Customer / sender didn't show up\nAllowed after the free waiting time at pickup; the customer pays the cancellation fee (credited to you).",
                          lambda r, p, q: services.cancel_by_provider(r, "Customer no-show", no_show=True))


class RateCustomerView(APIView):
    permission_classes = [IsApprovedProvider]

    @extend_schema(tags=["Provider trips"], summary="Rate the customer",
                   description="**POST /api/v1/provider/trips/{id}/rate/** · Bearer (approved driver/rider). Once per trip. `tip_amount` is ignored here.",
                   request=RateSerializer, responses={201: RatingSerializer, **errors(400, 401, 403, 404, 409)})
    def post(self, request, pk):
        data = RateSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        v = data.validated_data
        rating = services.rate(_my_trip(request, pk), RatingDirection.PROVIDER_TO_CUSTOMER, v["stars"], v["tags"], v["comment"])
        return Response(RatingSerializer(rating).data, status=status.HTTP_201_CREATED)


class ProviderSOSView(APIView):
    permission_classes = [IsApprovedProvider]

    @extend_schema(tags=["Support & safety"], summary="SOS (driver/rider)",
                   description="**POST /api/v1/provider/sos/** · Bearer (approved driver/rider). Alerts the safety team; attaches the current trip if any.",
                   request=SOSRequestSerializer, responses={201: SOSAlertSerializer, **errors(400, 401, 403)})
    def post(self, request):
        data = SOSRequestSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        ride = Ride.objects.filter(provider=request.user.provider_profile, status__in=PROVIDER_BUSY_STATUSES).first()
        alert = raise_sos(request.user, ride, data.validated_data.get("lat"), data.validated_data.get("lng"))
        return Response(SOSAlertSerializer(alert).data, status=status.HTTP_201_CREATED)


class OfferDetailView(APIView):
    """GET /api/v1/provider/offers/{id}/ — the app polls this after countering (status countered → accepted | rejected | expired)."""
    permission_classes = [IsApprovedProvider]

    @extend_schema(tags=["Provider trips"], summary="One request (after a counter)", responses={200: OfferSerializer, **errors(401, 403, 404)})
    def get(self, request, pk):
        dispatch.tick()
        offer = get_object_or_404(RideOffer.objects.select_related("ride__ride_type", "ride__customer"), pk=pk,
                                  provider=request.user.provider_profile)
        data = OfferSerializer(offer).data
        ride = offer.ride
        if offer.status == OfferStatus.ACCEPTED and ride.status == "awaiting_payment":
            from apps.payments.psp import current_escrow
            escrow = current_escrow(ride)
            data["waiting_for_payment"] = True
            data["payment_due_at"] = escrow.expires_at.isoformat() if escrow else None
        if offer.status == OfferStatus.ACCEPTED and ride.status == "cancelled":
            data["status"] = "cancelled"
        return Response(data)


class CounterOfferView(APIView):
    permission_classes = [IsApprovedProvider]
    throttle_scope = "negotiation"

    @extend_schema(tags=["Provider trips"], summary="Name your price: counter the customer's price",
                   description=("**POST /api/v1/provider/offers/{id}/counter/** `{amount}` + Idempotency-Key. Between the customer's "
                                "offer and the ceiling (`negotiation.counter_min_amount`…`counter_max_amount`), ₦50 steps. Returns "
                                "`{status: countered, amount, expires_at}`: the customer has until then to agree; poll "
                                "GET /provider/trips/current/ (the trip appears) and GET /provider/offers/{id}/.\n\n"
                                "409 `offer_expired`, `debt_limit_reached`; 400 `offer_out_of_range`."),
                   responses={200: None, **errors(400, 401, 403, 404, 409)})
    @idempotent
    def post(self, request, pk):
        from .negotiation import provider_counters
        offer = get_object_or_404(RideOffer.objects.select_related("ride"), pk=pk, provider=request.user.provider_profile)
        if offer.ride.pricing_mode != "negotiated":
            raise Conflict("not_negotiable", "This trip has a fixed price.")
        try:
            amount = int(request.data.get("amount"))
        except (TypeError, ValueError):
            from apps.core.exceptions import ApiError
            raise ApiError("amount_required", "Choose your price.")
        answer = provider_counters(offer, amount)
        return Response({"status": "countered" if answer.kind == "counter" else "agreed", "amount": answer.amount,
                         "expires_at": answer.expires_at.isoformat()})


class TripMessagesView(APIView):
    """In-app chat with the customer (see apps/rides/chat.py)."""
    permission_classes = [IsApprovedProvider]
    throttle_scope = "trip_messages"

    @extend_schema(tags=["Provider trips"], summary="Chat with the customer", responses={200: None, **errors(401, 403, 404, 409)})
    def get(self, request, pk):
        from .chat import chat_open, listing, unread_count
        ride = _my_trip(request, pk)
        if request.query_params.get("peek"):      # badge on the Message button: count only, nothing marked read
            return Response({"unread": unread_count(ride, request.user), "open": chat_open(ride)})
        return Response(listing(ride, request.user, request.query_params.get("after")))

    def post(self, request, pk):
        from .chat import message_json, send
        m = send(_my_trip(request, pk), request.user, request.data.get("body", ""), request.data.get("client_id", ""))
        return Response({"message": message_json(m, request.user)}, status=status.HTTP_201_CREATED)
