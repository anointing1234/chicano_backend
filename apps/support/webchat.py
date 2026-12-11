"""
Website live chat: the public API the chat button on the website talks to, and the actions staff take on it.

The website (chicano-landing, src/lib/chat.js) sets VITE_CHAT_API_URL to  https://<this server>/api/v1/chat  and calls:

    POST /conversations                          {visitor: {name, contact, contactType}, message: {clientId, text}, page}
        -> 201 {conversationId, token, messages: [Message]}
    POST /conversations/<id>/messages            {clientId, text}           header X-Chat-Token
        -> 201 {message: Message}
    GET  /conversations/<id>/messages?after=<id>                            header X-Chat-Token
        -> 200 {messages: [Message], agentTyping, status: "open" | "closed"}

    Message = {id, clientId?, from: "visitor" | "agent" | "system", text, at, agentName?}

No sign-in: each conversation has a random token the visitor's browser keeps. Only its SHA-256 is stored.
A wrong or missing token gets 403 and reveals nothing. Rate limits per IP stop someone flooding the inbox.
Staff answer from Dashboard → Live chat (apps/dashboard/views/chat.py), which uses the functions at the bottom.
"""
import hashlib
import hmac
import secrets
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from .models import WebChat, WebChatMessage, WebChatStatus

MAX_TEXT = 1000
TYPING_SECONDS = 6
WELCOME = "Thanks for your message. Someone from the Chicano team will reply right here, usually within a few minutes."
CLOSED_TEXT = "This chat has ended. If you need anything else, start a new chat any time."


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def message_json(m: WebChatMessage) -> dict:
    out = {"id": str(m.id), "from": m.sender, "text": m.text, "at": m.created_at.isoformat()}
    if m.client_id:
        out["clientId"] = m.client_id
    if m.sender == "agent":
        out["agentName"] = (m.agent.first_name if m.agent and m.agent.first_name else "Chicano team")
    return out


def _error(message: str, code: int, error: str):
    return Response({"error": error, "detail": message}, status=code)


def _clean_text(raw) -> str:
    return str(raw or "").replace("\r\n", "\n").strip()[:MAX_TEXT]


def _client_ip(request):
    return request.META.get("REMOTE_ADDR") or None


class _ChatView(APIView):
    """Public: no JWT, no session (so no CSRF), throttled per IP."""
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]

    def _chat(self, request, pk):
        """The conversation, if the X-Chat-Token header matches. Same 403 for a wrong token and an unknown id."""
        token = request.headers.get("X-Chat-Token", "")
        chat = WebChat.objects.filter(pk=pk).first() if token else None
        if not chat or not hmac.compare_digest(chat.token_hash, _hash(token)):
            return None
        return chat


class StartConversationView(_ChatView):
    throttle_scope = "webchat_start"

    def post(self, request):
        d = request.data if isinstance(request.data, dict) else {}
        visitor = d.get("visitor") if isinstance(d.get("visitor"), dict) else {}
        message = d.get("message") if isinstance(d.get("message"), dict) else {}
        name = str(visitor.get("name") or "").strip()[:80]
        contact = str(visitor.get("contact") or "").strip()[:120]
        contact_type = visitor.get("contactType") if visitor.get("contactType") in ("phone", "email") else "unknown"
        text = _clean_text(message.get("text"))
        if not name or not contact:
            return _error("Add your name and a phone number or email so we can reply.", 400, "visitor_required")
        if not text:
            return _error("Write a message first.", 400, "text_required")
        token = secrets.token_urlsafe(32)
        now = timezone.now()
        with transaction.atomic():
            chat = WebChat.objects.create(
                visitor_name=name, contact=contact, contact_type=contact_type, page=str(d.get("page") or "")[:300],
                token_hash=_hash(token), last_message_at=now, staff_unread=1, visitor_seen_at=now,
                ip_address=_client_ip(request), user_agent=request.headers.get("User-Agent", "")[:200])
            first = WebChatMessage.objects.create(chat=chat, sender="visitor", text=text, client_id=str(message.get("clientId") or "")[:64])
            welcome = WebChatMessage.objects.create(chat=chat, sender="system", text=WELCOME)
        return Response({"conversationId": str(chat.pk), "token": token, "messages": [message_json(first), message_json(welcome)]},
                        status=status.HTTP_201_CREATED)


class ConversationMessagesView(_ChatView):
    def get_throttles(self):
        self.throttle_scope = "webchat_poll" if self.request.method == "GET" else "webchat_send"
        return super().get_throttles()

    def get(self, request, pk):
        chat = self._chat(request, pk)
        if not chat:
            return _error("This chat can't be found.", 403, "bad_token")
        try:
            after = int(request.query_params.get("after") or 0)
        except ValueError:
            after = 0
        now = timezone.now()
        WebChat.objects.filter(pk=chat.pk).update(visitor_seen_at=now)
        msgs = chat.messages.select_related("agent").filter(id__gt=after).order_by("id")[:200]
        typing = bool(chat.status == WebChatStatus.OPEN and chat.agent_typing_until and chat.agent_typing_until > now)
        return Response({"messages": [message_json(m) for m in msgs], "agentTyping": typing, "status": chat.status})

    def post(self, request, pk):
        chat = self._chat(request, pk)
        if not chat:
            return _error("This chat can't be found.", 403, "bad_token")
        d = request.data if isinstance(request.data, dict) else {}
        client_id = str(d.get("clientId") or "")[:64]
        if client_id:
            existing = chat.messages.filter(client_id=client_id).first()
            if existing:        # "Try again" after a dropped connection: same message, stored once
                return Response({"message": message_json(existing)}, status=status.HTTP_201_CREATED)
        if chat.status != WebChatStatus.OPEN:
            return _error("This chat has ended. Start a new chat to keep talking.", 409, "chat_closed")
        text = _clean_text(d.get("text"))
        if not text:
            return _error("Write a message first.", 400, "text_required")
        try:
            with transaction.atomic():
                m = WebChatMessage.objects.create(chat=chat, sender="visitor", text=text, client_id=client_id)
                WebChat.objects.filter(pk=chat.pk).update(last_message_at=m.created_at, visitor_seen_at=m.created_at,
                                                          staff_unread=F("staff_unread") + 1)
        except IntegrityError:  # two copies of the same clientId at once
            m = chat.messages.get(client_id=client_id)
        return Response({"message": message_json(m)}, status=status.HTTP_201_CREATED)


# --------------------------------------------------------------------------- staff side (dashboard)
def agent_reply(chat: WebChat, user, text: str) -> WebChatMessage:
    text = _clean_text(text)
    with transaction.atomic():
        m = WebChatMessage.objects.create(chat=chat, sender="agent", text=text, agent=user)
        fields = {"last_message_at": m.created_at, "agent_typing_until": None, "staff_unread": 0}
        if not chat.assigned_to_id:
            fields["assigned_to"] = user
        WebChat.objects.filter(pk=chat.pk).update(**fields)
    return m


def agent_typing(chat: WebChat, user) -> None:
    WebChat.objects.filter(pk=chat.pk, status=WebChatStatus.OPEN).update(
        agent_typing_until=timezone.now() + timedelta(seconds=TYPING_SECONDS), agent_typing_name=(user.first_name or "")[:60])


def mark_read(chat: WebChat) -> None:
    if chat.staff_unread:
        WebChat.objects.filter(pk=chat.pk).update(staff_unread=0)
        chat.staff_unread = 0


def close_chat(chat: WebChat, user) -> None:
    if chat.status == WebChatStatus.CLOSED:
        return
    now = timezone.now()
    with transaction.atomic():
        WebChatMessage.objects.create(chat=chat, sender="system", text=CLOSED_TEXT)
        WebChat.objects.filter(pk=chat.pk).update(status=WebChatStatus.CLOSED, closed_at=now, closed_by=user, agent_typing_until=None,
                                                  staff_unread=0, last_message_at=now)


def reopen_chat(chat: WebChat) -> None:
    WebChat.objects.filter(pk=chat.pk).update(status=WebChatStatus.OPEN, closed_at=None, closed_by=None)


def visitor_online(chat: WebChat) -> bool:
    """The visitor's page polls every 4 s while open and 15 s while minimised; 40 s of silence means they've gone."""
    return bool(chat.visitor_seen_at and chat.visitor_seen_at > timezone.now() - timedelta(seconds=40))
