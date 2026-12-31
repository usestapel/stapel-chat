"""Every path that answers with attachments, for every kind of reader.

The stapel-cdn that is installed answers: its uploads, its ``cdn.ownership``,
its ``cdn.describe_many`` and its signed-media route. A participant's link is
opened, not only looked at. Rows written before the ownership rule are made by
hand (``_stored``), as no send makes them any more.
"""
from __future__ import annotations

import json

import pytest
from asgiref.sync import async_to_sync
from channels.testing.websocket import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient
from stapel_core.comm import function, function_registry
from stapel_core.django.cdn import claims

from stapel_chat import realtime, services
from stapel_chat.consumers import ChatConsumer, _replay
from stapel_chat.functions import message_for_user, moderation_content
from stapel_chat.models import ConversationParticipant, Message

from .siblings import requires
from .test_room_access import SCOPE, AccessScope

requires_cdn = requires("stapel_cdn", "stapel-cdn")
pytestmark = pytest.mark.django_db

PREFIX = "/chat/api/v1/conversations"
SIGNED = "/cdn/api/v1/media/signed/"


@pytest.fixture(autouse=True)
def real_cdn(settings, tmp_path):
    from stapel_cdn import functions as cdn

    settings.MEDIA_ROOT = str(tmp_path)
    settings.MEDIA_URL = "/media/"
    settings.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": 0}
    saved = dict(function_registry._providers)
    for name, provider, schema in (
        ("cdn.describe_many", cdn.describe_many, cdn.DESCRIBE_MANY_SCHEMA),
        ("cdn.ownership", cdn.ownership, cdn.OWNERSHIP_SCHEMA),
    ):
        function_registry._providers.pop(name, None)
        function(name, schema=schema)(provider)
    yield settings
    function_registry._providers.clear()
    function_registry._providers.update(saved)


def _user(name):
    return get_user_model().objects.create_user(
        username=name, email=f"{name}@example.com", password="x"
    )


def _client(user=None):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user=user)
    return client


def _bytes(name):
    return b"OggS" + name.encode() * 200


def _upload(user, name=None):
    r = _client(user).post(
        "/cdn/api/v1/upload/audio/",
        {"file": SimpleUploadedFile(
            "voice.ogg", _bytes(name or user.username), content_type="audio/ogg")},
        format="multipart",
    )
    assert r.status_code == 201, r.content
    return r.json()["audio"]["ref"]


def _send(user, conv, *refs, **extra):
    return _client(user).post(
        f"{PREFIX}/{conv.id}/messages",
        {"body": "", "attachments": [{"key": r, "type": "audio"} for r in refs], **extra},
        format="json",
    )


def _stored(conv, sender, *refs, **fields):
    """A row as an earlier release could have left it."""
    conv.refresh_from_db()
    conv.last_seq += 1
    conv.save(update_fields=["last_seq"])
    return Message.objects.create(
        conversation=conv, sender=sender, seq=conv.last_seq, rev_seq=conv.last_seq,
        attachments=[{"key": r, "type": "audio", "duration_ms": 4200, "meta_status": "ok"}
                     for r in refs],
        **fields,
    )


def _opens(url, content) -> bool:
    r = _client().get(url)
    if r.status_code != 200:
        return False
    body = b"".join(r.streaming_content) if hasattr(r, "streaming_content") else r.content
    return body == content


def _link(attachment):
    urls = [v["url"] for v in attachment["variants"] if v.get("url")]
    return urls[0] if urls else None


def _assert_linkless(attachment, ref):
    assert attachment["key"] == ref
    assert attachment["variants"] == [] and attachment["poster_url"] is None
    assert attachment["href"] is None
    assert attachment["meta_reason"] == "not_authorized"
    assert attachment["duration_ms"] == 4200, "its stored facts are still drawn"


@pytest.fixture
def mate(db):
    return _user("mate")


@pytest.fixture
def thread(user, other_user, mate):
    """alice, bob and mate; mate is removed afterwards."""
    conv = services.create_group(owner=user, participant_ids=[other_user.pk, mate.pk])
    r = _send(user, conv, _upload(user))
    assert r.status_code == 201, r.content
    ConversationParticipant.objects.filter(conversation=conv, user=mate).delete()
    return conv, Message.objects.get(pk=r.json()["id"])


@pytest.fixture
def outsiders(mate):
    return {"stranger": _user("mallory"), "removed": mate, "guest": None}


def _reads(conv, msg):
    base = f"{PREFIX}/{conv.id}"
    return {
        "history": ("get", f"{base}/messages", None),
        "around": ("get", f"{base}/messages?anchor={msg.seq}&direction=center", None),
        "message": ("get", f"{base}/messages/{msg.pk}", None),
        "link": ("get", f"{base}/messages/{msg.pk}/attachments/0", None),
        "send": ("post", f"{base}/messages", {"body": "hi", "reply_to": str(msg.pk)}),
        "edit": ("patch", f"{base}/messages/{msg.pk}", {"body": "hi"}),
        "delete": ("delete", f"{base}/messages/{msg.pk}", None),
        "hide": ("post", f"{base}/messages/{msg.pk}/hide", {}),
        "unhide": ("post", f"{base}/messages/{msg.pk}/unhide", {}),
        "conversation": ("get", base, None),
        "inbox": ("get", PREFIX, None),
        "search": ("get", f"{PREFIX}?search=voice", None),
        "left": ("get", f"{PREFIX}?left=true", None),
    }


READS = ("history", "around", "message", "link", "send", "edit", "delete", "hide",
         "unhide", "conversation", "inbox", "search", "left")


@requires_cdn
class TestOutsiders:
    @pytest.mark.parametrize("who", ["stranger", "removed", "guest"])
    @pytest.mark.parametrize("path", READS)
    def test_no_link_over_rest(self, thread, outsiders, who, path):
        conv, msg = thread
        assert set(_reads(conv, msg)) == set(READS)
        method, url, body = _reads(conv, msg)[path]
        r = getattr(_client(outsiders[who]), method)(url, body, format="json")
        text = r.content.decode()
        assert r.status_code != 302
        assert SIGNED not in text and "/attachments/0" not in text
        assert msg.attachments[0]["key"] not in text

    @pytest.mark.parametrize("who", ["stranger", "removed", "guest"])
    @pytest.mark.django_db(transaction=True)
    def test_the_socket_is_refused(self, thread, outsiders, who):
        conv, _ = thread

        async def connect():
            comm = WebsocketCommunicator(ChatConsumer.as_asgi(), f"/ws/chat/{conv.id}")
            comm.scope["url_route"] = {"kwargs": {"conversation_id": str(conv.id)}}
            comm.scope["user"] = outsiders[who] or AnonymousUser()
            connected, _code = await comm.connect()
            await comm.disconnect()
            return connected

        assert async_to_sync(connect)() is False

    def test_the_inbox_frame_goes_to_participants(
        self, thread, outsiders, user, other_user, monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        conv, msg = thread
        reached = []
        monkeypatch.setattr(realtime, "_deliver_frame", lambda *a, **k: True)
        monkeypatch.setattr(
            realtime, "_signal", lambda stream, type_, payload: reached.append(stream)
        )
        with django_capture_on_commit_callbacks(execute=True):
            services.edit_message(message=msg, editor=user, body="again")
        assert set(reached) == {
            realtime.user_stream(user.pk), realtime.user_stream(other_user.pk)
        }

    def test_the_read_by_id_for_a_push(self, thread, outsiders):
        _, msg = thread
        for who in ("stranger", "removed"):
            answer = message_for_user(
                {"message_id": str(msg.pk), "user_id": str(outsiders[who].pk)}
            )
            assert answer == {"status": "not_participant", "message": None}


@requires_cdn
class TestParticipant:
    def _check(self, attachment, user, reader):
        assert _opens(_link(attachment), _bytes(user.username))
        r = _client(reader).get(attachment["href"])
        assert r.status_code == 302 and _opens(r["Location"], _bytes(user.username))

    def test_rest(self, thread, user, other_user):
        conv, msg = thread
        reads = _reads(conv, msg)
        for path in ("history", "around"):
            [item] = _client(other_user).get(reads[path][1]).json()["items"]
            self._check(item["attachments"][0], user, other_user)
        one = _client(other_user).get(reads["message"][1]).json()
        self._check(one["attachments"][0], user, other_user)
        edited = _client(user).patch(reads["edit"][1], {"body": "hi"}, format="json").json()
        self._check(edited["attachments"][0], user, user)
        sent = _send(other_user, conv, _upload(other_user)).json()
        self._check(sent["attachments"][0], other_user, user)

    def test_the_frame_and_the_replay(
        self, thread, user, other_user, monkeypatch, django_capture_on_commit_callbacks
    ):
        conv, msg = thread
        frames = []
        monkeypatch.setattr(
            realtime, "_deliver_frame",
            lambda stream, payload, seq: frames.append((stream, payload)) or True,
        )
        with django_capture_on_commit_callbacks(execute=True):
            services.edit_message(message=msg, editor=user, body="again")
        [(stream, frame)] = frames
        assert stream == realtime.conversation_stream(conv.id)
        self._check(frame["attachments"][0], user, other_user)
        [row] = _replay(conv.id, 0, 50, user_id=other_user.pk)
        self._check(row.payload["attachments"][0], user, other_user)

    def test_what_is_kept_holds_the_stable_link_only(
        self, thread, user, other_user, real_cdn, captured_events
    ):
        """The quote, the inbox line, the push read, the events and the
        moderation card."""
        conv, msg = thread
        real_cdn.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": 0, "EVENTS_CARRY_CONTENT": True}
        captured_events.clear()
        reply = _client(other_user).post(
            f"{PREFIX}/{conv.id}/messages",
            {"body": "", "reply_to": str(msg.pk),
             "attachments": [{"key": _upload(other_user), "type": "audio"}]},
            format="json",
        ).json()
        kept = {
            "quote": reply["reply_preview"],
            "inbox": _client(user).get(PREFIX).json(),
            "push": message_for_user(
                {"message_id": str(msg.pk), "user_id": str(other_user.pk)}),
            "events": [e.payload for e in captured_events],
            "moderation": moderation_content({"message_id": str(msg.pk)}),
        }
        assert kept["events"] and kept["push"]["status"] == "ok"
        for name, value in kept.items():
            text = json.dumps(value, default=str)
            assert SIGNED not in text and "/media/" not in text, name


@requires_cdn
class TestStoredBeforeTheRule:
    """What the row says is checked again on every read."""

    def _attachment(self, reader, conv, msg):
        r = _client(reader).get(f"{PREFIX}/{conv.id}/messages/{msg.pk}")
        assert r.status_code == 200, r.content
        [attachment] = r.json()["attachments"]
        return attachment

    def test_a_file_its_author_uploaded(self, thread, user, other_user):
        conv, _ = thread
        msg = _stored(conv, other_user, _upload(other_user))
        assert _opens(_link(self._attachment(user, conv, msg)), _bytes("bob"))

    def test_a_file_nobody_here_uploaded(self, thread, user, other_user, outsiders):
        conv, first = thread
        ref = _upload(outsiders["stranger"])
        msg = _stored(conv, other_user, ref, body="see this")
        for reader in (user, other_user):
            _assert_linkless(self._attachment(reader, conv, msg), ref)
            r = _client(reader).get(f"{PREFIX}/{conv.id}/messages/{msg.pk}/attachments/0")
            assert r.status_code == 404
        items = _client(user).get(f"{PREFIX}/{conv.id}/messages").json()["items"]
        by_id = {m["id"]: m for m in items}
        assert by_id[str(msg.pk)]["body"] == "see this"
        _assert_linkless(by_id[str(msg.pk)]["attachments"][0], ref)
        assert _link(by_id[str(first.pk)]["attachments"][0]), "the others keep theirs"
        rows = _replay(conv.id, 0, 50, user_id=user.pk)
        assert all(ref not in json.dumps(r.payload["attachments"]) or
                   not r.payload["attachments"][0]["variants"] for r in rows)
        payload = realtime.message_payload(
            msg, conv, attachments=realtime.resolve_message(msg))
        _assert_linkless(payload["attachments"][0], ref)

    def test_a_quote_of_a_file_its_uploader_shared_here(self, thread, user, other_user):
        conv, first = thread
        msg = _stored(conv, other_user, first.attachments[0]["key"])
        assert _opens(_link(self._attachment(other_user, conv, msg)), _bytes("alice"))

    def test_a_quote_whose_original_is_gone(self, thread, user, other_user):
        conv, first = thread
        ref = first.attachments[0]["key"]
        msg = _stored(conv, other_user, ref)
        services.delete_message(message=first, actor=user)
        _assert_linkless(self._attachment(other_user, conv, msg), ref)

    def test_the_uploaders_other_conversation_is_not_this_one(
        self, thread, user, other_user, mate
    ):
        conv, first = thread
        elsewhere = services.create_direct(owner=other_user, other_user_id=mate.pk)
        ref = first.attachments[0]["key"]
        msg = _stored(elsewhere, other_user, ref)
        _assert_linkless(self._attachment(mate, elsewhere, msg), ref)

    def test_the_same_bytes_uploaded_twice(self, thread, user, other_user, outsiders):
        """The CDN names the oldest upload; the author has one too."""
        conv, _ = thread
        ref = _upload(outsiders["stranger"], "same")
        assert _upload(other_user, "same") == ref
        msg = _stored(conv, other_user, ref)
        assert _opens(_link(self._attachment(user, conv, msg)), _bytes("same"))

    def test_a_line_of_the_server(self, thread, user, outsiders):
        conv, _ = thread
        ref = _upload(outsiders["stranger"])
        msg = _stored(conv, None, ref, kind="system", body="report.ready")
        assert _link(self._attachment(user, conv, msg))

    def test_a_text_without_a_sender(self, thread, user, outsiders):
        conv, _ = thread
        ref = _upload(outsiders["stranger"])
        _assert_linkless(self._attachment(user, conv, _stored(conv, None, ref)), ref)

    def test_a_ref_of_the_first_releases(self, thread, user, other_user):
        """A bare string instead of a descriptor."""
        conv, first = thread
        ref = _upload(other_user)
        msg = _stored(conv, other_user)
        claims.update(Message.objects.filter(pk=msg.pk), attachments=[ref])
        r = _client(user).get(f"{PREFIX}/{conv.id}/messages/{msg.pk}/attachments/0")
        assert r.status_code == 302

    def test_a_moved_message_and_a_quote_left_behind(self, settings, user, other_user):
        settings.STAPEL_CHAT = {
            "ATTACHMENT_URL_CACHE_S": 0,
            "SCOPE_PROVIDER": f"{AccessScope.__module__}.AccessScope",
        }
        AccessScope.members = {str(user.pk), str(other_user.pk)}
        source, target = (
            services.create_room(scope_key=SCOPE, title=t, creator=user) for t in "AB"
        )
        ref = _upload(user)
        original = services.post_message(
            conversation=source, sender=user, attachments=[{"key": ref, "type": "audio"}])
        quote = _stored(source, other_user, ref)
        moved_quote = _stored(source, other_user, ref)
        services.move_message(message=original, target=target, actor=user)
        assert _opens(_link(self._attachment(user, source, quote)), _bytes("alice"))
        copy = services.move_message(message=moved_quote, target=target, actor=user)
        assert _opens(_link(self._attachment(user, target, copy)), _bytes("alice"))


@requires_cdn
class TestNoAnswer:
    def _broken(self, *names, fail=True):
        for name in names:
            function_registry._providers.pop(name)
            if fail:
                def _down(payload):
                    raise ConnectionError("cdn down")
                function_registry.register(name, _down)

    @pytest.mark.parametrize("names", [
        ("cdn.ownership",), ("cdn.describe_many",), ("cdn.ownership", "cdn.describe_many"),
    ])
    @pytest.mark.parametrize("fail", [True, False], ids=["failing", "absent"])
    def test_a_read_shows_the_message_without_a_link(
        self, thread, other_user, names, fail
    ):
        conv, msg = thread
        self._broken(*names, fail=fail)
        r = _client(other_user).get(f"{PREFIX}/{conv.id}/messages")
        assert r.status_code == 200
        [item] = r.json()["items"]
        [attachment] = item["attachments"]
        assert attachment["variants"] == [] and attachment["key"]
        assert attachment["meta_reason"] == "cdn_unavailable"
        link = _client(other_user).get(attachment["href"])
        assert link.status_code == 503
        [row] = _replay(conv.id, 0, 50, user_id=other_user.pk)
        assert row.payload["attachments"][0]["variants"] == []

    def test_a_send_is_refused_and_stores_nothing(self, thread, user):
        conv, _ = thread
        ref = _upload(user, "second")
        self._broken("cdn.ownership")
        before = Message.objects.count()
        assert _send(user, conv, ref).status_code == 503
        assert Message.objects.count() == before

    def test_a_send_needs_no_description(self, thread, user):
        conv, _ = thread
        ref = _upload(user, "second")
        self._broken("cdn.describe_many")
        assert _send(user, conv, ref).status_code == 201


@requires_cdn
class TestWhatTheCdnIsAsked:
    def _spy(self, name):
        calls = []
        provider = function_registry._providers.pop(name)

        def spy(payload):
            calls.append(dict(payload))
            return provider(payload)

        function_registry.register(name, spy)
        return calls

    def test_consent_goes_with_the_proven_refs_only(self, thread, user, other_user, outsiders):
        conv, first = thread
        foreign = _upload(outsiders["stranger"])
        _stored(conv, other_user, foreign)
        described = self._spy("cdn.describe_many")
        _client(user).get(f"{PREFIX}/{conv.id}/messages")
        assert described == [{
            "refs": [first.attachments[0]["key"]], "consumer": "stapel-chat",
            "allow_private_urls": True, "owner_id": str(user.pk),
        }]

    def test_a_page_costs_one_question_and_one_describe(self, thread, user, other_user):
        conv, _ = thread
        for i in range(4):
            author = (user, other_user)[i % 2]
            _stored(conv, author, _upload(author, f"clip{i}"))
        asked, described = self._spy("cdn.ownership"), self._spy("cdn.describe_many")
        items = _client(user).get(f"{PREFIX}/{conv.id}/messages").json()["items"]
        assert len(items) == 5 and all(_link(m["attachments"][0]) for m in items)
        assert (len(asked), len(described)) == (1, 1)

    def test_a_cached_page_asks_nothing(self, thread, user, other_user, real_cdn, outsiders):
        real_cdn.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": 60}
        conv, _ = thread
        foreign = _upload(outsiders["stranger"])
        msg = _stored(conv, other_user, foreign)
        client = _client(user)
        client.get(f"{PREFIX}/{conv.id}/messages")
        asked = self._spy("cdn.ownership")
        items = client.get(f"{PREFIX}/{conv.id}/messages").json()["items"]
        assert asked == []
        [item] = [m for m in items if m["id"] == str(msg.pk)]
        _assert_linkless(item["attachments"][0], foreign)
        elsewhere = services.create_direct(
            owner=outsiders["stranger"], other_user_id=user.pk)
        own = _stored(elsewhere, outsiders["stranger"], foreign)
        r = client.get(f"{PREFIX}/{elsewhere.id}/messages/{own.pk}")
        assert _link(r.json()["attachments"][0])
        items = client.get(f"{PREFIX}/{conv.id}/messages").json()["items"]
        [item] = [m for m in items if m["id"] == str(msg.pk)]
        _assert_linkless(item["attachments"][0], foreign)
