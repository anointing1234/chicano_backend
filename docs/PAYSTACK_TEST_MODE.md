# Chicano Cruise update: Paystack test payments, uploads, app names

This zip has everything since your last download:

- **Paystack test payments working in all four apps**
- **Photo and document uploads fixed** (profile pictures, licences, IDs)
- **New app names:** Chicano Cruise Driver / Dispatch / Delivery (passenger app stays Chicano Cruise)

Folders: `backend/` (the Django code, without your `.env` or database) and `Chicano-Mobile/` (the four apps).

---

## 1. Backend (do this first)

1. Copy everything in `backend/` over your backend folder. Your `.env`, database and `.venv` aren't in the zip, so they stay as they are.
2. In your backend `.env` **and** in Render > your service > Environment, set:
   ```
   PAYMENT_GATEWAY=paystack
   PAYSTACK_SECRET_KEY=sk_test_...      <- your TEST secret key
   ```
   Paystack Dashboard > Settings > API Keys & Webhooks > **Test Secret Key**.
   The apps talk to Render, so Render needs the key too, not just your laptop's `.env`.
   Nothing else is needed. A test key switches test mode on by itself:
   - Paystack's test bank is used.
   - There's no 48-hour payout hold.
   - No approval token is required.
3. Commit, push and let Render deploy. Make sure `python manage.py migrate` runs; there's one new migration, `core 0002_stored_file`.
4. If your Render **Start Command** has its own `--timeout`, remove it (uploads need up to 3 minutes; `gunicorn.conf.py` sets that).

### In the Paystack dashboard (test mode switched on)

- **Test Webhook URL:** `https://chicano-backend.onrender.com/api/v1/webhooks/psp/paystack/`
  (Settings > API Keys & Webhooks). Wallet top-ups, debt repayments and payouts are confirmed through it.
  The apps also check Paystack directly while their payment screen is open, so payments still show up without it, only slower.
- **Turn off OTP for transfers** (Settings > Preferences > Transfers). With it on, Paystack waits for a code the
  server can't type: the payout fails with a clear message and the money returns to the driver's balance.
- **Transfer approval URL:** leave empty in test mode.

---

## 2. The apps

Unzip `Chicano-Mobile/` over your four app folders. Your app `.env` files are left alone. The apps never hold a
Paystack key: payments go through the backend. In **each** app folder:

```powershell
npm.cmd install
eas.cmd build -p android --profile preview --clear-cache
```

You need a new build (a push update isn't enough): the apps have new names and a new image component.

---

## 3. How to test payments (no real money)

All money in test mode is paid from **Paystack's Demo Bank app**: https://demobank.paystackintegrations.com
- Sign in with account **1230001644**, PIN **0000**.
- Then transfer to the account number the app shows.
- The apps show these details on every pay screen while test mode is on.

| What | Where | How |
|---|---|---|
| Trip paid by transfer | Passenger app: choose **Bank transfer** when booking | Send the **exact** amount shown from Demo Bank. The trip starts within seconds. |
| Wallet top-up | Passenger app: Wallet > **Top up** > Get my account number | Send any amount from Demo Bank. The balance updates. |
| Payout account | Driver/Dispatch app: Account > Payout method > **Add** | Zenith Bank, account **1000000001** (or your own). The SMS code shows on screen; tap it. |
| Cash out | Driver/Dispatch app: Account > Payout method > Cash out | Needs at least ₦1,100 earned (from transfer/wallet trips). |
| Pay commission owed | Driver/Dispatch app: Earnings > Pay what you owe | Send from Demo Bank to the repayment account shown. |

---

## 4. Before going live (later)

- Replace the test key with your **live** key (`sk_live_...`) on Render. The live rules come back by themselves:
  - Live bank: `titan-paystack`.
  - 48-hour payout hold after an account change.
  - Bank-name checks.
- Set `PAYSTACK_TRANSFER_APPROVAL_TOKEN` to a long random string. With a live key the server won't start without it.
- Set the **Live** Webhook URL in Paystack.
- Set `OTP_RETURN_CODE_IN_RESPONSE=false` once SMS (Termii) works, so codes stop showing on screen.
- Test account numbers and test payout accounts don't exist in live mode. Customers tap "Get my account number"
  again, and drivers re-add their payout account.

---

## What changed in the backend (for your developer)

Paystack test mode:
- `config/settings.py`: test mode follows the key, and the startup checks were relaxed for test keys.
- `apps/payments/psp.py`: direct Paystack checks while trip and wallet screens are open, payouts that settle at once
  or need an OTP, on-screen payout-account codes, and a `test_mode` flag sent to the apps.
- `apps/payments/paystack.py`: uses the expiry time Paystack returns.
- `apps/rides/views_customer.py`: the escrow check while the trip's pay screen is open.
- `apps/accounts/services.py`: `codes_shown_on_screen()`.

Uploads:
- `gunicorn.conf.py` (new): longer upload timeout.
- `apps/core/storage.py` and `apps/core/media.py` (new): uploads kept in the database, plus the route that serves them.
- `apps/core/models.py` and migration `core 0002_stored_file`: the table for stored uploads.
- Size limits in the accounts and providers serializers.

Tests: 79 pass, including 12 new test-mode tests and 5 upload tests.
