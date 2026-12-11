"""
Live chat: conversations started from the chat button on the public website.

One page, two panes: the inbox on the left (unanswered first, live every 4 s) and the open conversation on the right.
Replies are sent without reloading (dashboard/chat.js) and show on the visitor's page within 4 seconds; the visitor
sees typing dots while a team member types. Closing a chat tells the visitor and lets them start a new one.
Everything works without JavaScript too (plain form posts).
"""
from django.contrib import messages
from django.db.models import Case, IntegerField, OuterRef, Q, Subquery, When
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.views.decorators.http import require_POST

from apps.core.audit import log_action
from apps.support import webchat
from apps.support.models import WebChat, WebChatMessage, WebChatStatus

from ..access import is_fragment, staff_area

WAITING_FIRST = Case(When(status="open", staff_unread__gt=0, then=0), When(status="open", then=1), default=2, output_field=IntegerField())


def _wants_json(request) -> bool:
    return request.headers.get("Accept", "").startswith("application/json")


def _inbox_qs(request):
    g = request.GET
    show = g.get("show", "open")
    qs = WebChat.objects.select_related("assigned_to")
    if show in ("open", "closed"):
        qs = qs.filter(status=show)
    elif show == "mine":
        qs = qs.filter(assigned_to=request.user, status="open")
    if g.get("q"):
        s = g["q"].strip()
        digits = "".join(ch for ch in s if ch.isdigit())
        cond = Q(visitor_name__icontains=s) | Q(contact__icontains=s) | Q(messages__text__icontains=s)
        if len(digits) >= 4:
            cond |= Q(contact__icontains=digits.lstrip("0"))
        qs = qs.filter(cond).distinct()
    last = WebChatMessage.objects.filter(chat=OuterRef("pk")).order_by("-id")
    return show, qs.annotate(rank=WAITING_FIRST, last_text=Subquery(last.values("text")[:1]), last_sender=Subquery(last.values("sender")[:1])
                             ).order_by("rank", "-last_message_at")


def _thread_context(chat, request):
    msgs = list(chat.messages.select_related("agent").order_by("id"))
    return {"chat": chat, "thread": msgs, "last_id": msgs[-1].id if msgs else 0, "online": webchat.visitor_online(chat),
            "other_chats": WebChat.objects.filter(contact=chat.contact).exclude(pk=chat.pk).order_by("-last_message_at")[:5]}


@staff_area("support")
def inbox(request, pk=None):
    show, qs = _inbox_qs(request)
    chats = list(qs[:80])
    if is_fragment(request):            # live refresh of the inbox list
        return render(request, "dashboard/chat/list.html", {"chats": chats, "current": str(pk or request.GET.get("c") or ""), "show": show})
    chat = None
    if pk:
        chat = get_object_or_404(WebChat.objects.select_related("assigned_to", "closed_by"), pk=pk)
        webchat.mark_read(chat)
    counts = {"open": WebChat.objects.filter(status="open").count(), "waiting": WebChat.objects.filter(status="open", staff_unread__gt=0).count()}
    context = {"chats": chats, "show": show, "f": request.GET, "current": str(pk or ""), "counts": counts, "panel": "customer"}
    if chat:
        context.update(_thread_context(chat, request))
    return render(request, "dashboard/chat/inbox.html", context)


@staff_area("support")
def messages_since(request, pk):
    """JSON for chat.js: new messages after ?after=<id> as ready-made HTML, plus the visitor's state."""
    chat = get_object_or_404(WebChat, pk=pk)
    try:
        after = int(request.GET.get("after") or 0)
    except ValueError:
        after = 0
    new = list(chat.messages.select_related("agent").filter(id__gt=after).order_by("id"))
    if new and chat.staff_unread:
        webchat.mark_read(chat)         # the team member has it open, so it's read
    return JsonResponse({
        "html": render_to_string("dashboard/chat/messages.html", {"thread": new, "chat": chat}, request=request),
        "lastId": new[-1].id if new else after, "count": len(new),
        "visitor": any(m.sender == "visitor" for m in new),
        "online": webchat.visitor_online(chat), "status": chat.status})


@require_POST
@staff_area("support")
def reply(request, pk):
    chat = get_object_or_404(WebChat, pk=pk)
    text = (request.POST.get("text") or "").strip()
    if chat.status != WebChatStatus.OPEN:
        if _wants_json(request):
            return JsonResponse({"error": "This chat has ended. Reopen it to reply."}, status=409)
        messages.error(request, "This chat has ended. Reopen it to reply.")
    elif not text:
        if _wants_json(request):
            return JsonResponse({"error": "Write a reply first."}, status=400)
        messages.error(request, "Write a reply first.")
    else:
        webchat.agent_reply(chat, request.user, text)
        if _wants_json(request):
            return JsonResponse({"ok": True})
    return redirect("dashboard:chat_thread", pk=pk)


@require_POST
@staff_area("support")
def typing(request, pk):
    chat = get_object_or_404(WebChat, pk=pk)
    webchat.agent_typing(chat, request.user)
    return HttpResponse(status=204)


@require_POST
@staff_area("support")
def chat_action(request, pk, action):
    chat = get_object_or_404(WebChat, pk=pk)
    if action == "close":
        webchat.close_chat(chat, request.user)
        log_action(request, "webchat.close", chat, {"visitor": chat.visitor_name})
        messages.success(request, f"Chat with {chat.visitor_name} ended. They've been told and can start a new one.")
    elif action == "reopen":
        webchat.reopen_chat(chat)
        log_action(request, "webchat.reopen", chat, {"visitor": chat.visitor_name})
        messages.success(request, "Chat reopened. Your replies will reach the visitor if they still have the page.")
    elif action == "assign_me":
        WebChat.objects.filter(pk=chat.pk).update(assigned_to=request.user)
        messages.success(request, "You're now handling this chat.")
    else:
        messages.error(request, "Unknown action.")
    return redirect("dashboard:chat_thread", pk=pk)
