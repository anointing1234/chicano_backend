"""
Chicano Haulage: moving goods by truck, and group trips by minibus.

Haulage is the third service (Service.HAUL = "haul") next to cars and bikes. It reuses the whole trip engine
(quotes, dispatch, payments, escrow, ratings); what is specific to it lives here:

* Vehicle classes are RideTypes with service="haul" (created by migration rides 0005). Each has a `category`:
    goods  : pickup / mini truck, Dyna, 10-ton, 15-ton, trailer       -> load description, weight, loaders
    people : Hiace bus, Coaster bus                                    -> number of passengers
* Loaders ("helpers"): the customer can ask for 0-4 people to help load and offload goods. They are priced into
  the locked quote (HAUL_HELPER_FEE_AMOUNT each), so the total can't change after booking.
* Jobs can be booked now or scheduled (they often are); the existing `scheduled` status handles that.
"""
from django.conf import settings

from apps.core.exceptions import ApiError

GOODS, PEOPLE = "goods", "people"
MAX_HELPERS = 4


def helper_fee() -> int:
    """Kobo per loader (default ₦5,000)."""
    return int(getattr(settings, "HAUL_HELPER_FEE_AMOUNT", 500_000))


def helpers_amount(ride_type, helpers: int) -> int:
    if not ride_type or ride_type.service != "haul" or ride_type.category != GOODS:
        return 0
    return max(0, min(int(helpers or 0), MAX_HELPERS)) * helper_fee()


def haul_from_request(data: dict | None, ride_type, helpers: int) -> dict:
    """Validate the load details for a haulage booking and return Ride field values."""
    data = data or {}
    if ride_type.category == PEOPLE:
        passengers = data.get("passengers")
        if not passengers:
            raise ApiError("validation_error", "How many people are travelling?", details={"haul": {"passengers": ["Required."]}})
        if passengers > ride_type.seats:
            raise ApiError("validation_error", f"A {ride_type.name} seats up to {ride_type.seats} people. Choose a bigger bus.",
                           details={"haul": {"passengers": [f"Up to {ride_type.seats}."]}})
        return {"passengers": passengers, "cargo_description": (data.get("description") or "").strip()[:160],
                "helpers_count": 0, "cargo_weight_kg": None}
    description = (data.get("description") or "").strip()
    if len(description) < 3:
        raise ApiError("validation_error", "Tell the driver what you're moving.",
                       details={"haul": {"description": ["Describe the load, e.g. '40 bags of cement'."]}})
    weight = data.get("weight_kg")
    if weight and ride_type.capacity_kg and weight > ride_type.capacity_kg:
        raise ApiError("validation_error",
                       f"That's more than a {ride_type.name} can carry ({ride_type.capacity_kg:,} kg). Choose a bigger truck.",
                       details={"haul": {"weight_kg": [f"Up to {ride_type.capacity_kg:,} kg."]}})
    return {"cargo_description": description[:160], "cargo_weight_kg": weight or None,
            "helpers_count": max(0, min(int(helpers or 0), MAX_HELPERS)), "passengers": None}


def haul_payload(ride) -> dict | None:
    """What the apps show about a haulage job. None for cars and bikes."""
    if ride.service != "haul":
        return None
    rt = ride.ride_type
    return {
        "category": rt.category or GOODS,
        "description": ride.cargo_description,
        "weight_kg": ride.cargo_weight_kg,
        "helpers": ride.helpers_count,
        "helpers_amount": ride.helpers_count * helper_fee() if (rt.category or GOODS) == GOODS else 0,
        "passengers": ride.passengers,
        # What the vehicle class takes: kg for trucks, seats for buses.
        "capacity": rt.seats if rt.category == PEOPLE else rt.capacity_kg,
        "scheduled_for": ride.scheduled_for.isoformat() if ride.scheduled_for else None,
    }
