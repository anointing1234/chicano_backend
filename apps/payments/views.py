"""
Wallet & payments (User apps) and earnings & payouts (Driver/Rider apps).

User apps:
    GET  /api/v1/wallet/                          balance
    GET  /api/v1/wallet/transactions/             history (paginated)
    POST /api/v1/wallet/top-up/                   charge a saved card into the wallet
    GET/POST /api/v1/wallet/payment-methods/      saved cards
    DELETE   /api/v1/wallet/payment-methods/{id}/
    POST /api/v1/wallet/promos/validate/          check a code before estimating

Driver/Rider apps:
    GET  /api/v1/provider/earnings/summary/?period=day|week|month
    GET  /api/v1/provider/earnings/ledger/        every credit/debit (paginated)
    GET  /api/v1/provider/payouts/                payout history
    POST /api/v1/provider/payouts/instant/        cash out now (₦100 fee)
    GET  /api/v1/provider/incentives/             bonus progress
"""
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.exceptions import ApiError
from apps.core.permissions import IsApprovedProvider, IsCustomer, IsProvider
from apps.core.schema import errors

from . import services
from .models import PaymentMethod, WalletTransaction
from .idempotency import idempotent
from .serializers import (BankAccountConfirmSerializer, BankAccountStartSerializer, BankChallengeSerializer, BankSerializer,
                          CapabilitiesSerializer, ConsentSerializer, EarningsSummarySerializer, IncentiveProgressSerializer,
                          LedgerEntrySerializer, PaymentMethodSerializer, PayoutSerializer, PromoPublicSerializer,
                          PromoValidateSerializer, ProviderBalanceSerializer, VirtualAccountSerializer, WalletSerializer,
                          WalletTransactionSerializer)


# =========================================================================== customer
class WalletView(APIView):
    permission_classes = [IsCustomer]

    @extend_schema(tags=["Wallet & payments"], summary="Wallet balance",
                   description="**GET /api/v1/wallet/** · Bearer (customer). `balance_amount` in kobo; can be negative if a cancellation fee is owed.",
                   responses={200: WalletSerializer, **errors(401, 403)})
    def get(self, request):
        return Response(WalletSerializer(services.ensure_wallet(request.user)).data)


class WalletTransactionsView(generics.ListAPIView):
    permission_classes = [IsCustomer]
    serializer_class = WalletTransactionSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return WalletTransaction.objects.none()
        return WalletTransaction.objects.filter(wallet__user=self.request.user)

    @extend_schema(tags=["Wallet & payments"], summary="Wallet history",
                   description="**GET /api/v1/wallet/transactions/** · Bearer (customer). Paginated.",
                   responses={200: WalletTransactionSerializer(many=True), **errors(401, 403)})
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


def _card_retired():
    return Response({"error": {"code": "card_retired", "message": "Card payments are no longer available. Top up by bank transfer "
                                                                  "to your own Chicano account number (Wallet › Top up).", "details": {}}},
                    status=status.HTTP_410_GONE)


class TopUpView(APIView):
    permission_classes = [IsCustomer]

    @extend_schema(tags=["Wallet & payments"], summary="Top up the wallet by card (retired)",
                   description=("**POST /api/v1/wallet/top-up/** · Retired: 410 `card_retired`. "
                                "Use GET/POST /wallet/funding-account/ and transfer from any bank app."),
                   request=None, responses={410: None})
    def post(self, request):
        return _card_retired()


class FundingAccountView(APIView):
    permission_classes = [IsCustomer]

    @extend_schema(tags=["Wallet & payments"], summary="My wallet top-up account number",
                   description=("**GET /api/v1/wallet/funding-account/** · Bearer (customer). `status`: none (not created) | "
                                "pending (Paystack is assigning it) | active | failed. Any transfer to an active account tops up the wallet."),
                   responses={200: VirtualAccountSerializer, **errors(401, 403)})
    def get(self, request):
        from .psp import get_virtual_account, virtual_account_payload
        return Response(virtual_account_payload(get_virtual_account(request.user, "wallet")))

    @extend_schema(tags=["Wallet & payments"], summary="Create my wallet top-up account number",
                   description=("**POST /api/v1/wallet/funding-account/** · Bearer (customer) · body `{consent: true}` · Idempotency-Key. "
                                "Only after the customer agreed: Paystack creates the account with their name and phone number. "
                                "400 `consent_required`, `name_required`, `payments_unavailable`; 502 `payment_provider_unavailable`."),
                   request=ConsentSerializer, responses={200: VirtualAccountSerializer, **errors(400, 401, 403, 502)})
    @idempotent
    def post(self, request):
        from .psp import create_virtual_account, virtual_account_payload
        data = ConsentSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        return Response(virtual_account_payload(create_virtual_account(request.user, "wallet", data.validated_data["consent"])))


class PaymentMethodListView(APIView):
    permission_classes = [IsCustomer]

    @extend_schema(tags=["Wallet & payments"], summary="My saved cards",
                   description="**GET /api/v1/wallet/payment-methods/** · Bearer (customer). Cash and wallet are always available and not listed here.",
                   responses={200: PaymentMethodSerializer(many=True), **errors(401, 403)})
    def get(self, request):
        return Response(PaymentMethodSerializer(request.user.payment_methods.order_by("-is_default", "-created_at"), many=True).data)

    @extend_schema(tags=["Wallet & payments"], summary="Save a card (retired)",
                   description="**POST /api/v1/wallet/payment-methods/** · Retired: 410 `card_retired`. Customers pay by cash, bank transfer or wallet.",
                   request=None, responses={410: None})
    def post(self, request):
        return _card_retired()


class PaymentMethodDeleteView(APIView):
    permission_classes = [IsCustomer]

    @extend_schema(tags=["Wallet & payments"], summary="Remove a saved card",
                   description="**DELETE /api/v1/wallet/payment-methods/{id}/** · Bearer (customer).",
                   responses={204: None, **errors(401, 403, 404)})
    def delete(self, request, pk):
        get_object_or_404(PaymentMethod, pk=pk, user=request.user).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class PromoValidateView(APIView):
    permission_classes = [IsCustomer]

    @extend_schema(tags=["Wallet & payments"], summary="Check a promo code",
                   description=("**POST /api/v1/wallet/promos/validate/** · Bearer (customer). Returns the promo if usable; "
                                "otherwise 400 with a specific code: promo_invalid, promo_expired, promo_not_started, promo_used, "
                                "promo_wrong_service, promo_exhausted, promo_first_ride_only. Then pass `promo_code` to /rides/estimate/."),
                   request=PromoValidateSerializer, responses={200: PromoPublicSerializer, **errors(400, 401, 403)})
    def post(self, request):
        data = PromoValidateSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        promo = services.validate_promo(request.user, data.validated_data["code"], data.validated_data["service"])
        return Response(PromoPublicSerializer(promo).data)


# =========================================================================== provider
class EarningsSummaryView(APIView):
    permission_classes = [IsProvider]

    @extend_schema(tags=["Provider earnings"], summary="Earnings summary",
                   description=("**GET /api/v1/provider/earnings/summary/?period=day|week|month** · Bearer (driver/rider).\n\n"
                                "Powers the Earnings screen: totals, bar chart (`by_day`) and the current balance."),
                   parameters=[OpenApiParameter("period", str, enum=["day", "week", "month"], default="week")],
                   responses={200: EarningsSummarySerializer, **errors(401, 403)})
    def get(self, request):
        period = request.query_params.get("period", "week")
        if period not in ("day", "week", "month"):
            raise ApiError("validation_error", "period must be day, week or month.", details={"period": ["Invalid value."]})
        return Response(EarningsSummarySerializer(services.earnings_summary(request.user.provider_profile, period)).data)


class LedgerView(generics.ListAPIView):
    permission_classes = [IsProvider]
    serializer_class = LedgerEntrySerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            from .models import ProviderLedgerEntry
            return ProviderLedgerEntry.objects.none()
        return self.request.user.provider_profile.ledger.all()

    @extend_schema(tags=["Provider earnings"], summary="Earnings ledger",
                   description="**GET /api/v1/provider/earnings/ledger/** · Bearer (driver/rider). Every credit/debit (fare, commission, tip, cash collected, payouts). Paginated.",
                   responses={200: LedgerEntrySerializer(many=True), **errors(401, 403)})
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class PayoutListView(APIView):
    permission_classes = [IsProvider]

    @extend_schema(tags=["Provider earnings"], summary="My payouts",
                   description="**GET /api/v1/provider/payouts/** · Bearer (driver/rider).",
                   responses={200: PayoutSerializer(many=True), **errors(401, 403)})
    def get(self, request):
        return Response(PayoutSerializer(request.user.provider_profile.payouts.all()[:50], many=True).data)


class InstantPayoutView(APIView):
    permission_classes = [IsApprovedProvider]

    @extend_schema(tags=["Provider earnings"], summary="Cash out now",
                   description=("**POST /api/v1/provider/payouts/instant/** · Bearer (approved driver/rider) · Idempotency-Key. Sends the "
                                "whole balance minus a ₦100 fee to the one verified payout account (Paystack transfer). "
                                "409 `balance_too_low`, `bank_details_missing`, `bank_account_under_review`, `payout_on_hold`."),
                   request=None, responses={201: PayoutSerializer, **errors(401, 403, 409)})
    @idempotent
    def post(self, request):
        return Response(PayoutSerializer(services.request_instant_payout(request.user.provider_profile)).data, status=status.HTTP_201_CREATED)


class IncentivesView(APIView):
    permission_classes = [IsProvider]

    @extend_schema(tags=["Provider earnings"], summary="My incentives",
                   description="**GET /api/v1/provider/incentives/** · Bearer (driver/rider). Active and recent bonuses with progress.",
                   responses={200: IncentiveProgressSerializer(many=True), **errors(401, 403)})
    def get(self, request):
        return Response(IncentiveProgressSerializer(services.incentive_progress(request.user.provider_profile), many=True).data)


# =========================================================================== Paystack: shared + provider
class CapabilitiesView(APIView):
    @extend_schema(tags=["Wallet & payments"], summary="Payment features switched on",
                   description=("**GET /api/v1/payments/capabilities/** · Bearer (any signed-in user). The apps read this after sign-in "
                                "and show only the features that are on. `commission_percent` is the signed-in driver's/rider's rate "
                                "(cars 15, bikes 10, haulage 20); `commission_percent_by_service` lists all three."),
                   responses={200: CapabilitiesSerializer, **errors(401)})
    def get(self, request):
        from .psp import capabilities
        profile = getattr(request.user, "provider_profile", None)
        return Response(capabilities(profile.service if profile else None))


class BanksView(APIView):
    @extend_schema(tags=["Wallet & payments"], summary="Nigerian banks (for the payout account)",
                   description="**GET /api/v1/payments/banks/** · Bearer. Paystack's bank list, cached 24 h: `[{code, name}]`.",
                   responses={200: BankSerializer(many=True), **errors(400, 401, 502)})
    def get(self, request):
        from .psp import banks
        return Response(banks())


class ProviderBalanceView(APIView):
    permission_classes = [IsProvider]

    @extend_schema(tags=["Provider earnings"], summary="My balance and debt",
                   description=("**GET /api/v1/provider/balance/** · Bearer (driver/rider). `debt_amount` is commission owed from cash trips; "
                                "above `debt_limit_amount` you can't go online or accept trips (409 `debt_limit_reached`)."),
                   responses={200: ProviderBalanceSerializer, **errors(401, 403)})
    def get(self, request):
        from .psp import provider_money
        return Response(provider_money(request.user.provider_profile))


class RepaymentAccountView(APIView):
    permission_classes = [IsProvider]

    @extend_schema(tags=["Provider earnings"], summary="My repayment account number",
                   description=("**GET /api/v1/provider/repayment-account/** · Bearer (driver/rider). Your own account number for "
                                "paying the commission you owe. `status`: none | pending | active | failed."),
                   responses={200: VirtualAccountSerializer, **errors(401, 403)})
    def get(self, request):
        from .psp import get_virtual_account, virtual_account_payload
        return Response(virtual_account_payload(get_virtual_account(request.user, "repayment")))

    @extend_schema(tags=["Provider earnings"], summary="Create my repayment account number",
                   description="**POST /api/v1/provider/repayment-account/** · body `{consent: true}` · Idempotency-Key.",
                   request=ConsentSerializer, responses={200: VirtualAccountSerializer, **errors(400, 401, 403, 502)})
    @idempotent
    def post(self, request):
        from .psp import create_virtual_account, virtual_account_payload
        data = ConsentSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        return Response(virtual_account_payload(create_virtual_account(request.user, "repayment", data.validated_data["consent"])))


class BankAccountStartView(APIView):
    permission_classes = [IsProvider]
    throttle_scope = "bank_account"

    @extend_schema(tags=["Provider earnings"], summary="Add or change my payout account (step 1)",
                   description=("**POST /api/v1/provider/bank-account/** · Bearer (driver/rider) · Idempotency-Key. Paystack checks the "
                                "account with the bank and returns the name on it; we text a code to the registered phone. "
                                "400 `account_not_found`, `validation_error`; 409 `bank_account_in_use`; 502 `payment_provider_unavailable`."),
                   request=BankAccountStartSerializer, responses={200: BankChallengeSerializer, **errors(400, 401, 403, 409, 502)})
    @idempotent
    def post(self, request):
        from .psp import start_bank_account
        data = BankAccountStartSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        return Response(BankChallengeSerializer(start_bank_account(request.user.provider_profile, data.validated_data["bank_code"],
                                                                   data.validated_data["account_number"])).data)


class BankAccountConfirmView(APIView):
    permission_classes = [IsProvider]
    throttle_scope = "bank_account"

    @extend_schema(tags=["Provider earnings"], summary="Confirm my payout account (step 2)",
                   description=("**POST /api/v1/provider/bank-account/confirm/** · Bearer (driver/rider) · Idempotency-Key. With the SMS "
                                "code. The old account is retired; payouts pause for 48 hours after a change; an SMS goes to the phone. "
                                "400 `otp_invalid`, `otp_expired`, `otp_locked`; 409 `challenge_expired`."),
                   request=BankAccountConfirmSerializer, responses={200: None, **errors(400, 401, 403, 409, 502)})
    @idempotent
    def post(self, request):
        from apps.providers.serializers import ProviderProfileSerializer

        from .psp import confirm_bank_account
        data = BankAccountConfirmSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        provider = confirm_bank_account(request.user.provider_profile, data.validated_data["challenge_id"], data.validated_data["otp"])
        return Response(ProviderProfileSerializer(provider, context={"request": request}).data)
