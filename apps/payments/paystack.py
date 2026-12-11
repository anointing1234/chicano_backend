"""
Paystack, the payment provider behind every naira that isn't cash.

    get_client()  -> PaystackClient      PAYMENT_GATEWAY=paystack (real money; keys from the environment)
                  -> FakePaystackClient  PAYMENT_GATEWAY=fake     (DEBUG only: try the apps end to end without Paystack)
                  -> None                PAYMENT_GATEWAY=dummy    (no transfers, no virtual accounts: the apps hide those features)

Rules (spec section 11.7):
* The secret key lives only in the server environment (Render). Never log it, never send it to an app.
* Amounts are integers in kobo, as Paystack expects.
* Every call has a 15 s timeout. Only GETs are retried automatically. A POST that times out is checked with
  the matching verify call before anything is tried again, so money is never sent twice.
* Logs carry references and status codes only: never full account numbers, BVNs or keys.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime

import requests
from django.conf import settings

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 15
# Paystack's published webhook source addresses (spec 11.4 step 2). An extra check only, never instead of the signature.
PAYSTACK_WEBHOOK_IPS = {"52.31.139.75", "52.49.173.169", "52.214.14.220"}


class PaystackError(Exception):
    """Paystack said no, or couldn't be reached. `message` is safe to log; it never contains secrets."""

    def __init__(self, message: str, status_code: int | None = None, timed_out: bool = False):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.timed_out = timed_out


@dataclass
class BankTransferAccount:
    reference: str
    bank_name: str
    account_number: str
    account_name: str
    expires_at: datetime


class PaystackClient:
    name = "paystack"

    def __init__(self, secret_key: str | None = None, base_url: str | None = None):
        self.secret_key = secret_key or settings.PAYSTACK_SECRET_KEY
        self.base_url = (base_url or settings.PAYSTACK_BASE_URL).rstrip("/")
        if not self.secret_key:
            raise PaystackError("PAYSTACK_SECRET_KEY is not set.")

    # ------------------------------------------------------------------ transport
    def _request(self, method: str, path: str, *, params: dict | None = None, json: dict | None = None) -> dict:
        url = f"{self.base_url}{path}"
        headers = {"Authorization": f"Bearer {self.secret_key}", "Content-Type": "application/json"}
        attempts = 2 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                res = requests.request(method, url, params=params, json=json, headers=headers, timeout=TIMEOUT_SECONDS)
            except requests.Timeout as exc:
                if attempt + 1 < attempts:
                    time.sleep(0.5)
                    continue
                log.warning("Paystack %s %s timed out", method, path)
                raise PaystackError("Paystack didn't answer in time.", timed_out=True) from exc
            except requests.RequestException as exc:
                if attempt + 1 < attempts:
                    time.sleep(0.5)
                    continue
                log.warning("Paystack %s %s failed: %s", method, path, exc.__class__.__name__)
                raise PaystackError("Couldn't reach Paystack.") from exc
            break
        try:
            body = res.json()
        except ValueError:
            body = {}
        if res.status_code >= 400 or body.get("status") is False:
            message = str(body.get("message") or f"HTTP {res.status_code}")[:200]
            log.warning("Paystack %s %s -> %s %s", method, path, res.status_code, message)
            raise PaystackError(message, status_code=res.status_code)
        return body

    # ------------------------------------------------------------------ banks and payout accounts
    def list_banks(self) -> list[dict]:
        out, cursor = [], None
        for _ in range(10):   # Paystack pages the list; Nigeria fits in a few pages
            params = {"country": "nigeria", "currency": "NGN", "perPage": 100}
            if cursor:
                params["next"] = cursor
            body = self._request("GET", "/bank", params=params)
            out += [{"code": b["code"], "name": b["name"], "slug": b.get("slug", "")} for b in body.get("data", [])
                    if b.get("active", True) and not b.get("is_deleted")]
            cursor = (body.get("meta") or {}).get("next")
            if not cursor:
                break
        return out

    def resolve_account(self, account_number: str, bank_code: str) -> str:
        """Return the name the bank has on this account."""
        body = self._request("GET", "/bank/resolve", params={"account_number": account_number, "bank_code": bank_code})
        return body["data"]["account_name"]

    def create_transfer_recipient(self, name: str, account_number: str, bank_code: str) -> str:
        body = self._request("POST", "/transferrecipient", json={
            "type": "nuban", "name": name, "account_number": account_number, "bank_code": bank_code, "currency": "NGN"})
        return body["data"]["recipient_code"]

    # ------------------------------------------------------------------ payouts
    def initiate_transfer(self, amount: int, recipient_code: str, reference: str, reason: str) -> dict:
        """`reference` is our Payout id: Paystack treats a repeated reference as the same transfer."""
        body = self._request("POST", "/transfer", json={
            "source": "balance", "amount": amount, "recipient": recipient_code, "reference": reference, "reason": reason})
        return body["data"]

    def verify_transfer(self, reference: str) -> dict:
        return self._request("GET", f"/transfer/verify/{reference}")["data"]

    # ------------------------------------------------------------------ money in
    def charge_bank_transfer(self, *, email: str, amount: int, reference: str, expires_at: datetime, metadata: dict) -> BankTransferAccount:
        """Pay with Transfer: a one-time account number for exactly this amount (escrow for one trip)."""
        body = self._request("POST", "/charge", json={
            "email": email, "amount": amount, "reference": reference, "metadata": metadata,
            "bank_transfer": {"account_expires_at": expires_at.strftime("%Y-%m-%dT%H:%M:%SZ")}})
        data = body["data"]
        account = data.get("account") or data
        bank = account.get("bank") or {}
        return BankTransferAccount(
            reference=data.get("reference", reference),
            bank_name=bank.get("name") or account.get("bank_name", ""),
            account_number=account.get("account_number", ""),
            account_name=account.get("account_name", ""),
            # Paystack moves expiry times outside 15 min - 8 h into that window: use the time it actually set.
            expires_at=_parse_time(account.get("account_expires_at") or data.get("account_expires_at")) or expires_at,
        )

    def verify_transaction(self, reference: str) -> dict:
        return self._request("GET", f"/transaction/verify/{reference}")["data"]

    def assign_dedicated_account(self, *, email: str, first_name: str, last_name: str, phone: str, preferred_bank: str) -> dict:
        """One-step DVA. The account number arrives later in the dedicatedaccount.assign.success webhook."""
        body = self._request("POST", "/dedicated_account/assign", json={
            "email": email, "first_name": first_name, "last_name": last_name, "phone": phone,
            "preferred_bank": preferred_bank, "country": "NG"})
        return body.get("data") or {}

    def fetch_customer(self, email: str) -> dict:
        return self._request("GET", f"/customer/{email}")["data"]

    # ------------------------------------------------------------------ reconciliation
    def balance(self) -> int:
        rows = self._request("GET", "/balance").get("data", [])
        return sum(int(r.get("balance", 0)) for r in rows if r.get("currency", "NGN") == "NGN")

    def list_transactions(self, start: datetime, end: datetime) -> list[dict]:
        return self._paged("/transaction", {"from": start.isoformat(), "to": end.isoformat(), "status": "success"})

    def list_transfers(self, start: datetime, end: datetime) -> list[dict]:
        return self._paged("/transfer", {"from": start.isoformat(), "to": end.isoformat()})

    def _paged(self, path: str, params: dict) -> list[dict]:
        out, page = [], 1
        while page <= 200:
            body = self._request("GET", path, params={**params, "perPage": 100, "page": page})
            rows = body.get("data", [])
            out += rows
            meta = body.get("meta") or {}
            if not rows or page >= int(meta.get("pageCount") or 1):
                break
            page += 1
        return out


class FakePaystackClient:
    """
    A stand-in for Paystack so the apps can be tried end to end before the Paystack business account is live.
    DEBUG only (settings refuse PAYMENT_GATEWAY=fake otherwise). Every name check succeeds; account numbers are
    made up; incoming money is simulated with `python manage.py simulate_transfer <account_number> <naira>`.
    """
    name = "fake"
    charges: dict[str, dict] = {}      # reference -> what verify_transaction returns (filled by simulate_transfer)
    transfers: dict[str, dict] = {}

    def list_banks(self) -> list[dict]:
        return [{"code": "044", "name": "Access Bank", "slug": "access-bank"},
                {"code": "058", "name": "Guaranty Trust Bank", "slug": "guaranty-trust-bank"},
                {"code": "011", "name": "First Bank of Nigeria", "slug": "first-bank-of-nigeria"},
                {"code": "033", "name": "United Bank For Africa", "slug": "united-bank-for-africa"},
                {"code": "057", "name": "Zenith Bank", "slug": "zenith-bank"},
                {"code": "50515", "name": "Moniepoint MFB", "slug": "moniepoint-mfb-ng"},
                {"code": "999992", "name": "OPay Digital Services Limited (OPay)", "slug": "paycom"}]

    def resolve_account(self, account_number: str, bank_code: str) -> str:
        return getattr(self, "resolved_name", "") or "TEST ACCOUNT HOLDER"

    def create_transfer_recipient(self, name: str, account_number: str, bank_code: str) -> str:
        return f"RCP_fake{account_number[-6:]}"

    def initiate_transfer(self, amount: int, recipient_code: str, reference: str, reason: str) -> dict:
        data = {"reference": reference, "transfer_code": f"TRF_fake{uuid.uuid4().hex[:10]}", "status": "pending", "amount": amount}
        self.transfers[reference] = {**data, "status": "success"}
        return data

    def verify_transfer(self, reference: str) -> dict:
        return self.transfers.get(reference) or {"reference": reference, "status": "failed", "amount": 0}

    def charge_bank_transfer(self, *, email: str, amount: int, reference: str, expires_at: datetime, metadata: dict) -> BankTransferAccount:
        digits = str(int(hashlib.sha256(reference.encode()).hexdigest(), 16))[-8:]
        return BankTransferAccount(reference, "Test Bank (Paystack sandbox)", "99" + digits, "Chicano Cruise Escrow", expires_at)

    def verify_transaction(self, reference: str) -> dict:
        return self.charges.get(reference) or {"reference": reference, "status": "failed", "amount": 0}

    def assign_dedicated_account(self, *, email: str, first_name: str, last_name: str, phone: str, preferred_bank: str) -> dict:
        return {}

    def fetch_customer(self, email: str) -> dict:
        digits = str(int(hashlib.sha256(email.encode()).hexdigest(), 16))[-8:]
        return {"customer_code": f"CUS_fake{digits}", "dedicated_account": None}

    def balance(self) -> int:
        return 10_000_000_00

    def list_transactions(self, start, end) -> list[dict]:
        return list(self.charges.values())

    def list_transfers(self, start, end) -> list[dict]:
        return list(self.transfers.values())


def _parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def get_client():
    gateway = settings.PAYMENT_GATEWAY
    if gateway == "paystack":
        return PaystackClient()
    if gateway == "fake":
        return FakePaystackClient()
    return None


def paystack_enabled() -> bool:
    return settings.PAYMENT_GATEWAY in ("paystack", "fake")


# ---------------------------------------------------------------------- webhook signatures
class BadSignature(Exception):
    pass


def verify_webhook_signature(headers, raw_body: bytes, now: float | None = None) -> str:
    """
    Check a webhook really came from Paystack. Returns the scheme used ("v1" or "legacy"); raises BadSignature.

    v1:      Paystack-Signature: t=<unix seconds>,v1=<signature>[,v1=<signature during key rotation>]
             signature = HMAC-SHA512(PAYSTACK_WEBHOOK_SECRET, f"{t}.{raw body}") in hex. A v1 value may be written
             "<key id>:<signature>". Timestamps more than 5 minutes off are refused (replays).
    legacy:  X-Paystack-Signature = HMAC-SHA512(PAYSTACK_SECRET_KEY, raw body) in hex.
    Confirm the exact v1 format against Paystack's webhook docs when you switch the signing secret on.
    """
    header = headers.get("Paystack-Signature")
    if header and settings.PAYSTACK_WEBHOOK_SECRET:
        parts = [p.strip() for p in header.split(",") if "=" in p]
        timestamp = next((p.split("=", 1)[1] for p in parts if p.startswith("t=")), "")
        candidates = [p.split("=", 1)[1] for p in parts if p.startswith("v1=")]
        if not timestamp.isdigit() or not candidates:
            raise BadSignature("Malformed Paystack-Signature header.")
        if abs((now or time.time()) - int(timestamp)) > settings.PAYSTACK_WEBHOOK_TOLERANCE_SECONDS:
            raise BadSignature("Webhook timestamp too old or in the future.")
        expected = hmac.new(settings.PAYSTACK_WEBHOOK_SECRET.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha512).hexdigest()
        for candidate in candidates:
            sig = candidate.rsplit(":", 1)[-1]
            if hmac.compare_digest(sig, expected):
                return "v1"
        raise BadSignature("Signature doesn't match.")
    legacy = headers.get("X-Paystack-Signature")
    if legacy and settings.PAYSTACK_SECRET_KEY and settings.PAYSTACK_ACCEPT_LEGACY_SIGNATURE:
        expected = hmac.new(settings.PAYSTACK_SECRET_KEY.encode(), raw_body, hashlib.sha512).hexdigest()
        if hmac.compare_digest(legacy, expected):
            return "legacy"
    raise BadSignature("Missing or invalid signature.")
