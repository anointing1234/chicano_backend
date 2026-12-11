"""
/api/v1/calls/ — in-app calls (all six apps). See services.py for the rules.

    GET  config/            {enabled, recorded, notice}: whether to show Call buttons
    POST /                  {ride_id} -> 201 call (+ LiveKit url/token for the caller)
    GET  incoming/          the call ringing for me right now, or 204 (apps check every few seconds while open)
    GET  <id>/              current state (the caller watches for "ongoing" / "declined" / "missed")
    POST <id>/accept/       -> call + LiveKit url/token for the person answering
    POST <id>/decline/
    POST <id>/end/          hang up (or cancel before it's answered)
    POST /api/v1/webhooks/livekit/   LiveKit room and recording events (signed)
"""
from django.conf import settings
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.rides.models import Ride

from . import livekit, services
from .models import Call, CallStatus
from .serializers import StartCallSerializer, call_json

NOTICE = "Calls are recorded for quality and safety."


def _mine(request, pk) -> Call:
    return get_object_or_404(Call.objects.select_related("caller", "callee", "ride").filter(Q(caller=request.user) | Q(callee=request.user)), pk=pk)


class CallConfigView(APIView):
    def get(self, request):
        return Response({"enabled": livekit.enabled(), "recorded": services.recording_on(), "notice": NOTICE,
                         "after_trip_minutes": settings.CALL_AFTER_TRIP_MINUTES})


class StartCallView(APIView):
    throttle_scope = "calls"

    def post(self, request):
        s = StartCallSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        ride = get_object_or_404(Ride.objects.select_related("provider__user", "customer"), pk=s.validated_data["ride_id"])
        call = services.start(ride, request.user)
        call = Call.objects.select_related("caller", "callee", "ride").get(pk=call.pk)
        return Response(call_json(call, request.user, with_token=True), status=status.HTTP_201_CREATED)


class IncomingCallView(APIView):
    def get(self, request):
        services.expire_stale(Call.objects.filter(callee=request.user))
        call = Call.objects.select_related("caller", "callee", "ride").filter(callee=request.user, status=CallStatus.RINGING).order_by("-created_at").first()
        if not call:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(call_json(call, request.user))


class CallDetailView(APIView):
    def get(self, request, pk):
        call = _mine(request, pk)
        services.expire_stale(Call.objects.filter(pk=call.pk))
        call.refresh_from_db()
        return Response(call_json(call, request.user))


class CallActionView(APIView):
    action = ""

    def post(self, request, pk):
        call = _mine(request, pk)
        fn = {"accept": services.accept, "decline": services.decline, "end": services.end}[self.action]
        call = fn(call, request.user)
        call = Call.objects.select_related("caller", "callee", "ride").get(pk=call.pk)
        return Response(call_json(call, request.user, with_token=self.action == "accept"))


class LiveKitWebhookView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        try:
            event = livekit.verify_webhook(request.body, request.headers.get("Authorization", ""))
        except livekit.LiveKitError as e:
            return Response({"error": {"code": "bad_signature", "message": str(e)}}, status=status.HTTP_401_UNAUTHORIZED)
        return Response({"ok": True, "result": services.handle_webhook(event)})
