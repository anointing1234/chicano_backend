"""
Website live chat: the public API the website's chat button calls (src/lib/chat.js in chicano-landing),
and the Dashboard → Live chat inbox staff answer from.

    test_full_conversation        start → staff sees it (unread) → reply → visitor polls it → typing dots → end chat
    test_token_is_required        no token / wrong token / another chat's token: 403, nothing leaks
    test_resend_is_stored_once    the same clientId twice ("Try again") gives back the same message
    test_validation               name + contact + text are required; text is cut to 1000 characters
    test_closed_chat_refuses_messages  after "End chat" the visitor gets 409; reopening lets them write again
    test_cors_for_website         the website's origin may call the API with X-Chat-Token
    test_start_is_rate_limited    one IP can't flood the inbox with new chats
    test_inbox_pages              list, search, filters and live fragments render; support role only
"""
import pytest
from django.core.cache import cache
from django.urls import reverse
from rest_framework.test import APIClient

from apps.support.models import WebChat, WebChatMessage
from tests.test_dashboard import signed_in

pytestmark = pytest.mark.django_db
BASE = "/api/v1/chat"


def start(api, name="Ada Obi", contact="+2349168008005", text="Hi, can I book a Dyna for Saturday?", client_id="c-1"):
    return api.post(f"{BASE}/conversations", {"visitor": {"name": name, "contact": contact, "contactType": "phone"},
                                               "message": {"clientId": client_id, "text": text}, "page": "https://chicanocruise.com/#haulage"},
                    format="json")


def test_full_conversation(demo, client, staff_by_email):
    api = APIClient()
    r = start(api)
    assert r.status_code == 201
    d = r.json()
    cid, token = d["conversationId"], d["token"]
    assert [m["from"] for m in d["messages"]] == ["visitor", "system"]
    assert d["messages"][0]["clientId"] == "c-1" and d["messages"][0]["text"].startswith("Hi, can I book")
    chat = WebChat.objects.get(pk=cid)
    assert chat.staff_unread == 1 and chat.page.endswith("#haulage") and chat.token_hash != token   # only the hash is kept

    # Staff: the inbox shows it waiting, the sidebar has a badge.
    client = signed_in("support")
    page = client.get(reverse("dashboard:chat")).content.decode()
    assert "Ada Obi" in page and "1 waiting for a reply" in page
    # Opening it marks it read; the thread shows the message and where they wrote from.
    page = client.get(reverse("dashboard:chat_thread", args=[cid])).content.decode()
    assert "can I book a Dyna" in page and "chicanocruise.com/#haulage" in page
    assert WebChat.objects.get(pk=cid).staff_unread == 0

    # Typing: the visitor's poll shows the dots.
    assert client.post(reverse("dashboard:chat_typing", args=[cid])).status_code == 204
    after = d["messages"][-1]["id"]
    p = api.get(f"{BASE}/conversations/{cid}/messages?after={after}", HTTP_X_CHAT_TOKEN=token).json()
    assert p == {"messages": [], "agentTyping": True, "status": "open"}

    # Reply (the inbox posts it with fetch and asks for JSON).
    r = client.post(reverse("dashboard:chat_reply", args=[cid]), {"text": "Yes! Open Chicano Haulage and pick Dyna."}, HTTP_ACCEPT="application/json")
    assert r.status_code == 200 and r.json() == {"ok": True}
    chat.refresh_from_db()
    assert chat.assigned_to == staff_by_email("support")          # first reply takes the chat

    p = api.get(f"{BASE}/conversations/{cid}/messages?after={after}", HTTP_X_CHAT_TOKEN=token).json()
    assert len(p["messages"]) == 1 and p["agentTyping"] is False
    m = p["messages"][0]
    assert m["from"] == "agent" and m["text"].startswith("Yes!") and m["agentName"] and "at" in m and int(m["id"]) > int(after)

    # Visitor answers; the dashboard's JSON poll returns it as HTML and says it came from the visitor.
    r = api.post(f"{BASE}/conversations/{cid}/messages", {"clientId": "c-2", "text": "Great, thanks"}, format="json", HTTP_X_CHAT_TOKEN=token)
    assert r.status_code == 201 and r.json()["message"]["clientId"] == "c-2"
    j = client.get(reverse("dashboard:chat_messages", args=[cid]) + f"?after={m['id']}").json()
    assert j["count"] == 1 and j["visitor"] is True and "Great, thanks" in j["html"] and j["online"] is True

    # End chat: the visitor's page sees status closed and a goodbye line.
    client.post(reverse("dashboard:chat_action", args=[cid, "close"]))
    p = api.get(f"{BASE}/conversations/{cid}/messages?after={j['lastId']}", HTTP_X_CHAT_TOKEN=token).json()
    assert p["status"] == "closed" and p["messages"][-1]["from"] == "system"


def test_token_is_required(db):
    api = APIClient()
    a, b = start(api).json(), start(api, name="Bola", client_id="x").json()
    url = f"{BASE}/conversations/{a['conversationId']}/messages"
    assert api.get(url).status_code == 403
    assert api.get(url, HTTP_X_CHAT_TOKEN="nope").status_code == 403
    assert api.get(url, HTTP_X_CHAT_TOKEN=b["token"]).status_code == 403                  # another chat's token
    assert api.post(url, {"text": "hi"}, format="json", HTTP_X_CHAT_TOKEN=b["token"]).status_code == 403
    assert api.get(f"{BASE}/conversations/00000000-0000-0000-0000-000000000000/messages", HTTP_X_CHAT_TOKEN=a["token"]).status_code == 403
    assert api.get(url, HTTP_X_CHAT_TOKEN=a["token"]).status_code == 200


def test_resend_is_stored_once(db):
    api = APIClient()
    a = start(api).json()
    url = f"{BASE}/conversations/{a['conversationId']}/messages"
    one = api.post(url, {"clientId": "same", "text": "Hello?"}, format="json", HTTP_X_CHAT_TOKEN=a["token"]).json()["message"]
    two = api.post(url, {"clientId": "same", "text": "Hello?"}, format="json", HTTP_X_CHAT_TOKEN=a["token"]).json()["message"]
    assert one["id"] == two["id"]
    assert WebChatMessage.objects.filter(client_id="same").count() == 1
    assert WebChat.objects.get(pk=a["conversationId"]).staff_unread == 2       # first message + this one, not three


def test_validation(db):
    api = APIClient()
    assert start(api, name="").status_code == 400
    assert start(api, contact="").status_code == 400
    assert start(api, text="   ").status_code == 400
    r = start(api, text="x" * 1500)
    assert r.status_code == 201 and len(r.json()["messages"][0]["text"]) == 1000
    a = r.json()
    url = f"{BASE}/conversations/{a['conversationId']}/messages"
    assert api.post(url, {"clientId": "e", "text": ""}, format="json", HTTP_X_CHAT_TOKEN=a["token"]).status_code == 400


def test_closed_chat_refuses_messages(demo, client, staff_by_email):
    api = APIClient()
    a = start(api).json()
    url = f"{BASE}/conversations/{a['conversationId']}/messages"
    client = signed_in("support")
    client.post(reverse("dashboard:chat_action", args=[a["conversationId"], "close"]))
    assert api.post(url, {"clientId": "late", "text": "one more thing"}, format="json", HTTP_X_CHAT_TOKEN=a["token"]).status_code == 409
    r = client.post(reverse("dashboard:chat_reply", args=[a["conversationId"]]), {"text": "hi"}, HTTP_ACCEPT="application/json")
    assert r.status_code == 409
    client.post(reverse("dashboard:chat_action", args=[a["conversationId"], "reopen"]))
    assert api.post(url, {"clientId": "late", "text": "one more thing"}, format="json", HTTP_X_CHAT_TOKEN=a["token"]).status_code == 201


def test_cors_for_website(db, settings):
    api = APIClient()
    r = api.options(f"{BASE}/conversations", HTTP_ORIGIN="http://localhost:5173", HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
                    HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type,x-chat-token")
    assert r.headers.get("Access-Control-Allow-Origin") == "http://localhost:5173"
    assert "x-chat-token" in r.headers.get("Access-Control-Allow-Headers", "").lower()


def test_start_is_rate_limited(db, monkeypatch):
    from rest_framework.throttling import ScopedRateThrottle
    monkeypatch.setattr(ScopedRateThrottle, "THROTTLE_RATES", {**ScopedRateThrottle.THROTTLE_RATES, "webchat_start": "3/hour"})
    cache.clear()
    api = APIClient()
    codes = [start(api, client_id=f"r{i}").status_code for i in range(4)]
    assert codes == [201, 201, 201, 429]


def test_inbox_pages(demo, client, staff_by_email):
    api = APIClient()
    a = start(api).json()
    start(api, name="Chinedu Eze", contact="chinedu@example.com", text="Do you have trucks in Abuja?", client_id="z")
    client = signed_in("support")
    for q in ("", "?show=mine", "?show=closed", "?show=all", "?q=abuja", "?q=0916800"):
        assert client.get(reverse("dashboard:chat") + q).status_code == 200
    assert "Chinedu" in client.get(reverse("dashboard:chat") + "?q=abuja").content.decode()
    assert "Chinedu" not in client.get(reverse("dashboard:chat") + "?q=0916800").content.decode()
    frag = client.get(reverse("dashboard:chat"), HTTP_X_FRAGMENT="1").content.decode()
    assert "wc-item" in frag and "<html" not in frag
    client.post(reverse("dashboard:chat_action", args=[a["conversationId"], "assign_me"]))
    assert "Ada Obi" in client.get(reverse("dashboard:chat") + "?show=mine").content.decode()
    # Finance staff don't handle support.
    client = signed_in("finance")
    assert client.get(reverse("dashboard:chat")).status_code in (302, 403)
