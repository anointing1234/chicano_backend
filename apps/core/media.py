"""
GET /media/<name>: serves uploaded files from DatabaseStorage.

* Profile photos (avatars/...) are public: drivers and customers see each other's photo during a trip.
  Their names are random, so they can't be listed or guessed. Cached for a year (names never change).
* Everything else (licences, IDs, insurance, support attachments) is private: only staff signed in to
  the dashboard, or the owner using their app's Bearer token, can open it.
"""
from django.http import Http404, HttpResponse, HttpResponseForbidden
from django.views.decorators.http import require_GET

from apps.core.models import StoredFile
from apps.core.roles import is_staff_member

PUBLIC_PREFIXES = ("avatars/",)


def _app_user(request):
    """The user from an `Authorization: Bearer` header, or None."""
    try:
        from rest_framework_simplejwt.authentication import JWTAuthentication

        result = JWTAuthentication().authenticate(request)
        return result[0] if result else None
    except Exception:
        return None


def _owner_allowed(user, name: str) -> bool:
    if not user:
        return False
    from django.db.models import Q

    if name.startswith("provider_documents/"):
        from apps.providers.models import ProviderDocument

        return ProviderDocument.objects.filter(Q(file=name) | Q(back_file=name), provider__user=user).exists()
    if name.startswith("ticket_attachments/"):
        from apps.support.models import TicketMessage

        return TicketMessage.objects.filter(attachment=name, ticket__user=user).exists()
    return False


@require_GET
def serve_media(request, name: str):
    public = name.startswith(PUBLIC_PREFIXES)
    if not public and not is_staff_member(request.user) and not _owner_allowed(_app_user(request), name):
        return HttpResponseForbidden("Not allowed.")
    row = StoredFile.objects.filter(name=name).only("content", "content_type").first()
    if row is None:
        raise Http404("File not found.")
    response = HttpResponse(bytes(row.content), content_type=row.content_type)
    response["Cache-Control"] = "public, max-age=31536000, immutable" if public else "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response
