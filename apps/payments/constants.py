"""
Money rules that must never change at runtime.

COMMISSION_PERCENT is Chicano's share of every trip fare. It is a constant on purpose:
no screen, API, admin page or environment variable can change it. Changing it needs a code
release (and a recorded business decision). tests/test_payments_rules.py fails if it changes.
"""
COMMISSION_PERCENT = 15

# Commission debt from cash trips above which a driver/rider can't go online or accept trips (kobo).
# Finance may choose a value inside these bounds with PROVIDER_DEBT_LIMIT_AMOUNT; anything outside is refused at startup.
DEBT_LIMIT_DEFAULT = 500_000          # ₦5,000
DEBT_LIMIT_MIN = 0
DEBT_LIMIT_MAX = 2_000_000            # ₦20,000

# Name your price: allowed offer range around the fixed quote (shown to the apps; negotiation itself is a later phase).
NEGOTIATION_MIN_PERCENT = 70
NEGOTIATION_MAX_PERCENT = 130
