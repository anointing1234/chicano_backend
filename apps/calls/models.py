"""
In-app calls between a customer and their driver/rider, made over LiveKit (WebRTC, audio only).

Every answered call is recorded (one audio file per call, both voices) for quality control and safety, as the Terms
of Service say. Recordings live in a private storage bucket (Cloudflare R2 or any S3-compatible store); staff play
them from Dashboard > Calls through a link that expires after a few minutes, and every play is in the audit log.
"""
from django.conf import settings
from django.db import models

from apps.core.models import BaseModel


class CallStatus(models.TextChoices):
    RINGING = "ringing", "Ringing"
    ONGOING = "ongoing", "In progress"
    ENDED = "ended", "Ended"
    MISSED = "missed", "Missed"
    DECLINED = "declined", "Declined"
    CANCELLED = "cancelled", "Cancelled by caller"
    FAILED = "failed", "Failed"


class RecordingStatus(models.TextChoices):
    NONE = "none", "Not recorded"
    RECORDING = "recording", "Recording"
    READY = "ready", "Ready"
    FAILED = "failed", "Failed"
    DELETED = "deleted", "Deleted (past retention)"


LIVE_STATUSES = [CallStatus.RINGING, CallStatus.ONGOING]


class Call(BaseModel):
    ride = models.ForeignKey("rides.Ride", on_delete=models.CASCADE, related_name="calls")
    caller = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="calls_made")
    callee = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="calls_received")
    caller_role = models.CharField(max_length=8, help_text="customer | provider")
    room_name = models.CharField(max_length=80, unique=True)
    status = models.CharField(max_length=10, choices=CallStatus.choices, default=CallStatus.RINGING, db_index=True)
    answered_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    ended_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    end_reason = models.CharField(max_length=40, blank=True)
    duration_s = models.PositiveIntegerField(default=0, help_text="Talk time, from answer to hang-up.")

    recording_status = models.CharField(max_length=10, choices=RecordingStatus.choices, default=RecordingStatus.NONE, db_index=True)
    egress_id = models.CharField(max_length=80, blank=True)
    recording_key = models.CharField(max_length=255, blank=True, help_text="Object key in the recordings bucket.")
    recording_bytes = models.PositiveBigIntegerField(default=0)
    recording_duration_s = models.PositiveIntegerField(default=0)
    recording_error = models.CharField(max_length=255, blank=True)

    class Meta(BaseModel.Meta):
        indexes = [models.Index(fields=["callee", "status"])]

    def __str__(self):
        return f"Call {self.room_name} ({self.status})"

    @property
    def service(self):
        return self.ride.service
