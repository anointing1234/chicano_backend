"""Website live chat (public, token per conversation). Mounted at /api/v1/chat/. See apps/support/webchat.py."""
from django.urls import path

from .webchat import ConversationMessagesView, StartConversationView

urlpatterns = [
    path("conversations", StartConversationView.as_view(), name="webchat-start"),
    path("conversations/<uuid:pk>/messages", ConversationMessagesView.as_view(), name="webchat-messages"),
]
