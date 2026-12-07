"""
Idempotency-Key support for booking and money POSTs (spec rule S2).

The apps send a fresh `Idempotency-Key` per action and the SAME key when retrying after a dropped connection.
The first successful response is stored for 24 hours and replayed for a retry, so a weak network can never
book twice, tip twice or cash out twice.

    class InstantPayoutView(APIView):
        @idempotent
        def post(self, request): ...

* No header: the request runs normally (older app builds).
* Same key, different endpoint: 422 `idempotency_key_reused`.
* Same key while the first request is still running: 409 `request_in_progress`.
* Errors are not stored, so the app can fix the problem and try again.
"""
import functools
import json
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from apps.core.exceptions import ApiError, Conflict

from .models import IdempotencyRecord

TTL = timedelta(hours=24)


def idempotent(view_method):
    @functools.wraps(view_method)
    def wrapper(self, request, *args, **kwargs):
        key = (request.headers.get("Idempotency-Key") or "").strip()
        if not key or not request.user.is_authenticated:
            return view_method(self, request, *args, **kwargs)
        if len(key) > 100:
            raise ApiError("validation_error", "Idempotency-Key is too long.", details={"Idempotency-Key": ["Max 100 characters."]})
        path = request.path[:200]
        record = IdempotencyRecord.objects.filter(user=request.user, key=key, created_at__gte=timezone.now() - TTL).first()
        if record:
            if record.path != path:
                raise ApiError("idempotency_key_reused", "This request key was already used for something else.", status_code=422)
            if record.status_code == 0:
                raise Conflict("request_in_progress", "We're still working on this. Try again in a moment.")
            return Response(record.body, status=record.status_code)
        IdempotencyRecord.objects.filter(user=request.user, key=key).delete()   # an expired one
        try:
            with transaction.atomic():
                record = IdempotencyRecord.objects.create(user=request.user, key=key, path=path, status_code=0, body={})
        except IntegrityError:
            raise Conflict("request_in_progress", "We're still working on this. Try again in a moment.") from None
        try:
            response = view_method(self, request, *args, **kwargs)
        except BaseException:
            IdempotencyRecord.objects.filter(pk=record.pk).delete()
            raise
        if 200 <= response.status_code < 300:
            body = json.loads(JSONRenderer().render(response.data) or b"null") if response.data is not None else None
            IdempotencyRecord.objects.filter(pk=record.pk).update(status_code=response.status_code, body=body)
        else:
            IdempotencyRecord.objects.filter(pk=record.pk).delete()
        return response
    return wrapper


def purge_old() -> int:
    return IdempotencyRecord.objects.filter(created_at__lt=timezone.now() - TTL).delete()[0]
