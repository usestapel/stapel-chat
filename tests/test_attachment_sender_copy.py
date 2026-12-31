"""An attachment is described as its sender's copy.

Several people may upload the same bytes: one ref, one stored copy per person,
each under the name its owner gave it. The installed stapel-cdn answers here.
One before 0.37 does not know ``owner_id`` and describes the oldest copy.
"""
from __future__ import annotations

import json
import math
import re

import pytest
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from stapel_core.comm import function_registry

from stapel_chat import realtime, services
from stapel_chat.consumers import _replay
from stapel_chat.functions import message_for_user, moderation_content
from stapel_chat.models import ConversationParticipant, Message

from .siblings import requires
from .test_attachment_paths import PREFIX, _client, _user, real_cdn  # noqa: F401

requires_cdn = requires("stapel_cdn", "stapel-cdn")
pytestmark = pytest.mark.django_db

TOKEN = re.compile(r"/cdn/api/v1/media/signed/([^/\"\s]+)/")
PUBLIC = re.compile(r"/media/(?:avatar|product)/[0-9a-f]+/([^/\"\s]+)")
ROUTES = {"file": "upload/file/", "audio": "upload/audio/", "avatar": "images/avatar/upload/",
          "product": "images/product/upload/"}
EXT = {"file": "pdf", "audio": "ogg", "avatar": "png", "product": "png"}
PICTURES = ("avatar", "product")


def _names_owners() -> bool:
    from stapel_cdn.functions import DESCRIBE_MANY_SCHEMA

    return "owner_id" in DESCRIBE_MANY_SCHEMA["properties"]


def _content(kind, seed=0):
    if kind in PICTURES:
        from stapel_cdn.testing import _png

        return _png(31 + seed, 31)
    return {"file": b"%PDF-1.4 ", "audio": b"OggS"}[kind] + b"%d same " % seed * 90


def _upload(user, kind="file", seed=0):
    """``user``'s copy, named after them."""
    r = _client(user).post(
        "/cdn/api/v1/" + ROUTES[kind],
        {"file": SimpleUploadedFile(f"{user.username}.{EXT[kind]}", _content(kind, seed))},
        format="multipart",
    )
    assert r.status_code in (200, 201), r.content
    return re.search(rf"{kind}/[0-9a-f]{{64}}", r.content.decode()).group(0)


def _item(ref):
    kind = ref.split("/")[0]
    return {"key": ref, "type": "image" if kind in PICTURES else kind}


def _send(user, conv, *refs, **extra):
    return _client(user).post(
        f"{PREFIX}/{conv.id}/messages",
        {"body": "words", "attachments": [_item(r) for r in refs], **extra}, format="json",
    )


def _stored(conv, sender, *refs, **fields):
    conv.refresh_from_db()
    conv.last_seq += 1
    conv.save(update_fields=["last_seq"])
    return Message.objects.create(
        conversation=conv, sender=sender, seq=conv.last_seq, rev_seq=conv.last_seq,
        attachments=[_item(r) for r in refs], **fields,
    )


def _names(answer) -> set[str]:
    """Whose copies the links in ``answer`` lead to, read off the opened file."""
    text = json.dumps(answer, default=str)
    found = {m.rsplit(".", 1)[0] for m in PUBLIC.findall(text) if m.endswith(".png")}
    for token in TOKEN.findall(text):
        r = _client().get(f"/cdn/api/v1/media/signed/{token}/")
        assert r.status_code == 200
        found.add(re.search(r'filename="([^"]+)\.\w+"', r["Content-Disposition"]).group(1))
    return found


def _page(reader, conv, **query):
    r = _client(reader).get(f"{PREFIX}/{conv.id}/messages", {"limit": 100, **query})
    assert r.status_code == 200, r.content
    return {m["id"]: m for m in r.json()["items"]}


def _spy(name):
    calls = []
    provider = function_registry._providers.pop(name)
    function_registry.register(name, lambda p: calls.append(dict(p)) or provider(p))
    return calls


@pytest.fixture
def first(db):
    """Uploaded the bytes before anybody in the conversation did."""
    return _user("first")


@pytest.fixture
def thread(user, other_user):
    return services.create_group(owner=user, participant_ids=[other_user.pk])


@pytest.fixture
def cached(real_cdn):  # noqa: F811
    real_cdn.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": 60}


@requires_cdn
@pytest.mark.parametrize("kind", ["file", "audio", "avatar"])
def test_every_answer_with_a_link(
    kind, first, thread, user, other_user, real_cdn, monkeypatch,  # noqa: F811
    captured_events, django_capture_on_commit_callbacks,
):
    real_cdn.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": 0, "EVENTS_CARRY_CONTENT": True}
    ref = _upload(first, kind)
    assert _upload(user, kind) == ref
    frames = []
    monkeypatch.setattr(realtime, "_deliver_frame", lambda s, p, seq: frames.append(p) or True)
    captured_events.clear()
    with django_capture_on_commit_callbacks(execute=True):
        sent = _send(user, thread, ref)
    assert sent.status_code == 201, sent.content
    msg = Message.objects.get(pk=sent.json()["id"])
    base = f"{PREFIX}/{thread.id}"
    one = _client(other_user).get(f"{base}/messages/{msg.pk}").json()
    href = _client(other_user).get(one["attachments"][0]["href"])
    quote = _send(other_user, thread, reply_to=str(msg.pk)).json()
    linked = {
        "send": sent.json(), "frame": frames[0], "history": _page(other_user, thread),
        "message": one, "href": href["Location"],
        "replay": [r.payload for r in _replay(thread.id, 0, 50, user_id=other_user.pk)],
    }
    expected = {user.username if _names_owners() else "first"}
    assert {k: _names(v) for k, v in linked.items()} == dict.fromkeys(linked, expected)

    person = {"message_id": str(msg.pk), "user_id": str(other_user.pk)}
    others = {
        "row": msg.attachments, "events": [e.payload for e in captured_events],
        "list": _client(other_user).get(PREFIX).json(),
        "conversation": _client(other_user).get(base).json(),
        "search": _client(other_user).get(f"{PREFIX}?search=words").json(),
        "quote": quote["reply_preview"], "push": message_for_user(person),
        "moderation": moderation_content({"message_id": str(msg.pk)}),
    }
    for name, answer in others.items():
        assert "first." not in json.dumps(answer, default=str), name
        assert _names(answer) == set(), name


@requires_cdn
@pytest.mark.parametrize("cache_s", [0, 60])
@pytest.mark.parametrize("kind", ["file", "avatar"])
def test_two_senders_of_one_ref_on_one_page(
    kind, cache_s, thread, user, other_user, real_cdn  # noqa: F811
):
    real_cdn.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": cache_s}
    ref = _upload(user, kind)
    assert _upload(other_user, kind) == ref
    mine, theirs = _stored(thread, user, ref), _stored(thread, other_user, ref)
    for _ in range(2):
        page = _page(user, thread)
        assert _names(page[str(mine.pk)]) == {user.username}
        assert _names(page[str(theirs.pk)]) == {
            other_user.username if _names_owners() else user.username}


@requires_cdn
def test_what_was_kept_for_one_copy_is_not_served_for_another(
    first, thread, user, other_user, cached
):
    """A quote is described without a name; when the copy it got has gone, the
    oldest one is the sender's, and what was kept is not theirs."""
    ref = _upload(first)
    _upload(user)
    line = _stored(thread, None, ref, kind="system")
    assert _names(_page(other_user, thread)[str(line.pk)]) == {"first"}
    from stapel_cdn.models import File

    File.objects.filter(uploaded_by=first).update(original_filename="x.pdf")
    File.objects.filter(uploaded_by=first).delete()
    msg = _stored(thread, user, ref)
    assert _names(_page(other_user, thread)[str(msg.pk)]) == {user.username}


@requires_cdn
class TestNotTheSendersUpload:
    """Nobody is named: these get what the CDN describes to such a call."""

    def _described(self, reader, conv, msg):
        calls = _spy("cdn.describe_many")
        attachment = _page(reader, conv)[str(msg.pk)]["attachments"][0]
        return attachment, calls

    def test_a_file_somebody_here_shared(self, thread, user, other_user):
        ref = _upload(user)
        _stored(thread, user, ref)
        again = _stored(thread, other_user, ref)
        attachment, calls = self._described(user, thread, again)
        assert _names(attachment) == {user.username}
        assert calls == [
            {"refs": [ref], "consumer": "stapel-chat", "allow_private_urls": True}]

    def test_a_line_of_the_server_and_a_sender_who_was_erased(self, thread, first, user):
        ref = _upload(first)
        line = _stored(thread, None, ref, kind="system")
        gone = _stored(thread, None, ref)
        attachment, calls = self._described(user, thread, line)
        assert _names(attachment) == {"first"}
        assert _names(_page(user, thread)[str(gone.pk)]) == {"first"}
        assert all("owner_id" not in call for call in calls)

    def test_beside_the_uploads_of_one_sender(self, thread, first, user):
        """A page with a single sender names that person only where every file
        on it is theirs."""
        ref = _upload(first)
        _upload(user)
        line = _stored(thread, None, ref, kind="system")
        own = _stored(thread, user, _upload(user, seed=1))
        page = _page(user, thread)
        assert _names(page[str(line.pk)]) == {"first"}
        assert _names(page[str(own.pk)]) == {user.username}

    def test_a_private_file_nobody_here_uploaded(self, thread, first, user, other_user):
        msg = _stored(thread, other_user, _upload(first))
        attachment, calls = self._described(user, thread, msg)
        assert attachment["variants"] == [] and attachment["href"] is None
        assert attachment["meta_reason"] == "not_authorized" and calls == []

    def test_a_public_picture_of_somebody_else(self, thread, first, user, other_user):
        ref = _upload(first, "avatar")
        msg = _stored(thread, other_user, ref)
        attachment, calls = self._described(user, thread, msg)
        assert _names(attachment) == {"first"}
        assert calls == [{"refs": [ref], "consumer": "stapel-chat"}]

    def test_a_sender_who_left_is_still_the_uploader(self, thread, first, user, other_user):
        ref = _upload(first)
        _upload(other_user)
        msg = _stored(thread, other_user, ref)
        ConversationParticipant.objects.filter(user=other_user).delete()
        attachment, calls = self._described(user, thread, msg)
        assert calls[0]["owner_id"] == str(other_user.pk)
        assert _names(attachment) == {other_user.username if _names_owners() else "first"}


@requires_cdn
def test_no_answer_about_the_sender_is_not_kept(thread, first, user, other_user, cached):
    """A public picture is shown all the same, and asked about again."""
    ref = _upload(first, "avatar")
    _upload(other_user, "avatar")
    msg = _stored(thread, other_user, ref)
    real = function_registry._providers.pop("cdn.ownership")

    def silent(payload):
        if payload["owner_id"] is not None:
            raise ConnectionError("cdn down")
        return real(payload)

    function_registry.register("cdn.ownership", silent)
    assert _names(_page(user, thread)[str(msg.pk)]) == {"first"}
    function_registry._providers.pop("cdn.ownership")
    function_registry._providers["cdn.ownership"] = real
    assert _names(_page(user, thread)[str(msg.pk)]) == {
        other_user.username if _names_owners() else "first"}


@requires_cdn
@pytest.mark.parametrize("kind", PICTURES)
class TestAPublicPictureWhoseOldestCopyHasNoUploader:
    """The CDN names nobody as its uploader; the sender may have their own copy."""

    @pytest.fixture(autouse=True)
    def _kinds(self, real_cdn):  # noqa: F811
        real_cdn.STAPEL_CDN = {"ASSET_TYPES": PICTURES}
        real_cdn.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": 60}

    @pytest.fixture
    def ownerless(self, first):
        def _ownerless(kind, seed=0):
            from stapel_cdn.models import Image

            ref = _upload(first, kind, seed)
            assert Image.objects.filter(
                file_hash=ref.split("/")[1], uploaded_by=first).update(uploaded_by=None) == 1
            return ref

        return _ownerless

    def test_the_sender_has_a_copy(self, kind, ownerless, thread, user, other_user):
        ref = ownerless(kind)
        assert _upload(user, kind) == ref
        expected = {user.username if _names_owners() else "first"}
        sent = _send(user, thread, ref)
        assert sent.status_code == 201, sent.content
        assert _names(sent.json()) == expected
        cache.clear()
        asked, described = _spy("cdn.ownership"), _spy("cdn.describe_many")
        for _ in range(2):
            answer = _page(other_user, thread)[sent.json()["id"]]
            assert _names(answer) == expected
        href = _client(other_user).get(answer["attachments"][0]["href"])
        assert _names(href["Location"]) == expected
        assert asked == [{"refs": [ref], "owner_id": None},
                         {"refs": [ref], "owner_id": str(user.pk)}]
        assert [call.get("owner_id") for call in described] == [str(user.pk)]

    def test_the_sender_has_none(self, kind, ownerless, thread, user, other_user):
        ref = ownerless(kind)
        msg = _stored(thread, other_user, ref)
        asked, described = _spy("cdn.ownership"), _spy("cdn.describe_many")
        for _ in range(2):
            assert _names(_page(user, thread)[str(msg.pk)]) == {"first"}
        assert [call["owner_id"] for call in asked] == [None, str(other_user.pk)]
        assert described == [{"refs": [ref], "consumer": "stapel-chat"}]

    def test_nobody_is_asked_about_without_a_sender(self, kind, ownerless, thread, user):
        ref = ownerless(kind)
        rows = [_stored(thread, None, ref, kind="system"), _stored(thread, None, ref)]
        asked = _spy("cdn.ownership")
        page = _page(user, thread)
        assert [_names(page[str(row.pk)]) for row in rows] == [{"first"}] * 2
        assert [call["owner_id"] for call in asked] == [None]

    @pytest.mark.parametrize("answer", ["raises", None, {"items": []}, "incomplete"])
    def test_no_answer_about_the_sender(
        self, kind, answer, ownerless, thread, user, other_user
    ):
        """The picture keeps its link, and the next read asks again."""
        ref = ownerless(kind)
        _upload(other_user, kind)
        msg = _stored(thread, other_user, ref)
        real = function_registry._providers.pop("cdn.ownership")

        def silent(payload):
            if payload["owner_id"] is None:
                return real(payload)
            if answer == "raises":
                raise ConnectionError("cdn down")
            if answer == "incomplete":
                return {"items": [{"ref": ref, "exists": True}]}
            return answer

        function_registry._providers["cdn.ownership"] = silent
        shown = _page(user, thread)[str(msg.pk)]
        assert _names(shown) == {"first"} and shown["attachments"][0]["href"]
        function_registry._providers["cdn.ownership"] = real
        assert _names(_page(user, thread)[str(msg.pk)]) == {
            other_user.username if _names_owners() else "first"}

    def test_one_question_per_sender(self, kind, ownerless, thread, user, other_user):
        """However many messages; a sender whose own copy is the oldest is not
        asked about."""
        refs = [ownerless(kind, seed) for seed in range(3)]
        _upload(user, kind, 0)
        for ref in refs:
            _stored(thread, user, ref)
            _stored(thread, user, ref)
        own = _upload(other_user, kind, 3)
        _stored(thread, other_user, own)
        asked, described = _spy("cdn.ownership"), _spy("cdn.describe_many")
        _page(user, thread)
        assert [(call["owner_id"], set(call["refs"])) for call in asked] == [
            (None, {*refs, own}), (str(user.pk), set(refs))]
        named = [(call.get("owner_id"), set(call["refs"])) for call in described]
        assert sorted(named, key=str) == sorted([
            (str(user.pk), {refs[0]}), (None, set(refs[1:])), (str(other_user.pk), {own}),
        ], key=str)


@requires_cdn
class TestTheSend:
    def test_the_sender_is_named_for_their_uploads(self, thread, user):
        ref = _upload(user)
        calls = _spy("cdn.describe_many")
        assert _send(user, thread, ref).status_code == 201
        assert calls[0] == {
            "refs": [ref], "consumer": "stapel-chat", "allow_private_urls": True,
            "owner_id": str(user.pk),
        }

    def test_and_not_for_what_somebody_else_shared(self, thread, user, other_user, cached):
        ref = _upload(user)
        _stored(thread, user, ref)
        calls = _spy("cdn.describe_many")
        assert _send(other_user, thread, ref).status_code == 201
        assert calls == [
            {"refs": [ref], "consumer": "stapel-chat", "allow_private_urls": True}]

    def test_the_answer_to_a_send_reads_what_the_send_described(self, thread, user, cached):
        ref = _upload(user)
        calls = _spy("cdn.describe_many")
        assert _names(_send(user, thread, ref).json()) == {user.username}
        assert len(calls) == 1


@requires_cdn
class TestCalls:
    """What a cold page asks the CDN, by its size and its senders."""

    @pytest.fixture
    def count(self, user, first, db):
        from stapel_cdn.models import File, Image

        def _count(size, senders, *, others_first=False, ownerless=False, copies=True):
            people = [user] + [_user(f"p{size}-{senders}-{i}") for i in range(senders - 1)]
            conv = services.create_group(
                owner=user, participant_ids=[p.pk for p in people[1:50]])
            uploads, rows = [], []
            kind = "avatar" if ownerless else "file"
            for i in range(size):
                sender = people[i % senders]
                digest = f"{size:03x}{senders:03x}{i:03x}".rjust(64, "0")
                for owner in [None, sender][:1 + copies] if ownerless else []:
                    uploads.append(Image(
                        type=kind, file_hash=digest, uploaded_by=owner, original_size=9,
                        original=f"{kind}/{digest}/{owner.username if owner else 'x'}.png"))
                for owner in [] if ownerless else [first][:others_first] + [sender]:
                    uploads.append(File(
                        file_hash=digest, uploaded_by=owner, original_filename="a.pdf", original_size=9,
                        original=f"private/file/{digest}/{owner.username}.pdf"))
                rows.append(Message(
                    conversation=conv, sender=sender, seq=i + 1, rev_seq=i + 1,
                    attachments=[_item(f"{kind}/{digest}")]))
            (Image if ownerless else File).objects.bulk_create(uploads)
            Message.objects.bulk_create(rows)
            asked, described = _spy("cdn.ownership"), _spy("cdn.describe_many")
            page = _page(user, conv)
            assert len(page) == size
            assert all(m["attachments"][0]["variants"] for m in page.values())
            return len(asked), len(described)

        return _count

    @pytest.mark.parametrize("size", [1, 20, 100])
    @pytest.mark.parametrize("senders", [1, 2, 20])
    def test_own_uploads(self, count, size, senders):
        senders = min(size, senders)
        assert count(size, senders) == (1, math.ceil(size / 50))

    @pytest.mark.parametrize("size", [1, 20, 100])
    @pytest.mark.parametrize("senders", [1, 2, 20])
    def test_uploads_that_somebody_had_made_before(self, count, size, senders):
        """One question and one description per sender, however many messages."""
        senders = min(size, senders)
        per_sender = math.ceil(size / senders / 50)
        assert count(size, senders, others_first=True) == (1 + senders, senders * per_sender)

    @pytest.mark.parametrize("size", [1, 20, 100])
    @pytest.mark.parametrize("senders", [1, 2, 20, 100])
    def test_pictures_whose_oldest_copy_has_no_uploader(self, count, size, senders):
        """One question per sender; one description per sender with a copy."""
        senders = min(size, senders)
        per_sender = math.ceil(size / senders / 50)
        assert count(size, senders, ownerless=True) == (1 + senders, senders * per_sender)

    def test_and_the_senders_have_no_copies(self, count):
        assert count(100, 100, ownerless=True, copies=False) == (101, 2)
