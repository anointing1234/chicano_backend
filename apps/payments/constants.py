"""
Money rules that must never change at runtime.

COMMISSION_PERCENT_BY_SERVICE is Chicano's share of every trip fare, per service. It is a constant on
purpose: no screen, API, admin page or environment variable can change it. Changing it needs a code
release (and a recorded business decision). tests/test_payments_paystack.py fails if it changes.
"""
COMMISSION_PERCENT_BY_SERVICE = {
    "car": 15,     # Chicano Cruise (cars)
    "bike": 10,    # Chicano dispatch (bikes)
    "haul": 20,    # Chicano Haulage (trucks and buses)
}
COMMISSION_PERCENT = COMMISSION_PERCENT_BY_SERVICE["car"]   # kept for older code paths; use commission_percent_for()


def commission_percent_for(service: str | None) -> int:
    """Chicano's commission for a service ("car", "bike" or "haul"). Unknown → the car rate."""
    return COMMISSION_PERCENT_BY_SERVICE.get(service or "car", COMMISSION_PERCENT_BY_SERVICE["car"])

# Commission debt from cash trips above which a driver/rider can't go online or accept trips (kobo).
# Finance may choose a value inside these bounds with PROVIDER_DEBT_LIMIT_AMOUNT; anything outside is refused at startup.
DEBT_LIMIT_DEFAULT = 500_000          # ₦5,000
DEBT_LIMIT_MIN = 0
DEBT_LIMIT_MAX = 2_000_000            # ₦20,000

# Name your price: allowed offer range around the fixed quote (shown to the apps; negotiation itself is a later phase).
NEGOTIATION_MIN_PERCENT = 70
NEGOTIATION_MAX_PERCENT = 130
