"""
POST /api/v1/webhooks/psp/paystack/                       Paystack events (no login; signature checked)
POST /api/v1/webhooks/psp/paystack/approve/<token>/       Paystack transfer approval URL (spec 11.6)

Order of work for every event (spec 11.4):
  1. read the raw body as bytes (before any JSON parsing)
  2. optionally check the source IP is Paystack's
  3. check the signature (Paystack-Signature, or the older X-Paystack-Signature)    -> 401 if wrong
  4. store a WebhookEvent, unique per (event, reference): a replay of a processed event returns 200 and stops
  5. process it: money is posted only after re-querying Paystack (psp.handle_event)
  6. 200 when done; 500 if processing failed, so Paystack retries (it retries for up to 72 hours)
"""
import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from .models import WebhookEvent
from .paystack import PAYSTACK_WEBHOOK_IPS, BadSignature, verify_webhook_signature

log = logging.getLogger(__name__)


def _client_ip(request) -> str:
    # Behind Render's proxy the real address is the last entry the proxy appended (NUM_PROXIES from the right).
    forwarded = [p.strip() for p in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if p.strip()]
    hops = settings.REST_FRAMEWORK.get("NUM_PROXIES") or 0
    if forwarded and hops:
        return forwarded[-min(hops, len(forwarded))]
    return request.META.get("REMOTE_ADDR", "")


def _event_reference(event: str, data: dict) -> str:
    customer = data.get("customer") or {}
    return str(data.get("reference") or data.get("transfer_code") or data.get("id")
               or f"{customer.get('customer_code', '')}:{(data.get('dedicated_account') or {}).get('account_number', '')}")[:160]


@method_decorator(csrf_exempt, name="dispatch")
class PaystackWebhookView(View):
    http_method_names = ["post"]

    def post(self, request):
        raw = request.body
        if settings.PAYSTACK_CHECK_WEBHOOK_IP and _client_ip(request) not in PAYSTACK_WEBHOOK_IPS:
            log.warning("Paystack webhook from unexpected IP %s", _client_ip(request))
            return HttpResponse(status=403)
        try:
            scheme = verify_webhook_signature(request.headers, raw)
        except BadSignature as exc:
            log.warning("Paystack webhook rejected: %s", exc)
            return HttpResponse(status=401)
        try:
            payload = json.loads(raw)
            event, data = str(payload["event"]), payload.get("data") or {}
        except (ValueError, KeyError, TypeError):
            return HttpResponse(status=400)
        reference = _event_reference(event, data)
        try:
            with transaction.atomic():
                record = WebhookEvent.objects.create(event=event[:60], reference=reference, signature_scheme=scheme,
                                                     body_sha256=hashlib.sha256(raw).hexdigest(), payload=payload)
        except IntegrityError:
            record = WebhookEvent.objects.get(event=event[:60], reference=reference)
            if record.processed_at:
                return HttpResponse(status=200)       # replay: already done
        from .psp import handle_event
        try:
            outcome = handle_event(event, data)
        except Exception:
            log.exception("Paystack webhook %s %s failed; Paystack will retry", event, reference)
            return HttpResponse(status=500)
        WebhookEvent.objects.filter(pk=record.pk).update(processed_at=timezone.now(), outcome=str(outcome)[:255])
        return HttpResponse(status=200)


@method_decorator(csrf_exempt, name="dispatch")
class PaystackTransferApprovalView(View):
    """Paystack asks before every transfer. 200 = approve, 400 = decline (and an alert: someone used the key outside the app)."""
    http_method_names = ["post"]

    def post(self, request, token):
        expected = settings.PAYSTACK_TRANSFER_APPROVAL_TOKEN
        if not expected or not hmac.compare_digest(token, expected):
            return HttpResponse(status=404)
        try:
            body = json.loads(request.body)
        except ValueError:
            return HttpResponse(status=400)
        data = body.get("data", body) if isinstance(body, dict) else {}
        transfers = data if isinstance(data, list) else [data]
        from .psp import _alert_finance, approve_transfer
        if transfers and all(isinstance(t, dict) and approve_transfer(t) for t in transfers):
            return JsonResponse({"status": "approved"}, status=200)
        refs = ", ".join(str(t.get("reference")) for t in transfers if isinstance(t, dict))
        _alert_finance(f"Declined a Paystack transfer the backend didn't create: {refs or 'unknown reference'}")
        return JsonResponse({"status": "declined"}, status=400)
