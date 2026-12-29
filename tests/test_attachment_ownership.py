"""A sender may attach only files that are theirs to share, asked of the CDN.

Every read resolves an attachment's URLs for the conversation's readers, so
attaching a ref shares its bytes. ``cdn.ownership`` (stapel-cdn 0.31.0+)
answers whose a ref is; without a complete answer nothing is sent.
"""
from __future__ import annotations

import logging

import pytest
from django.core.checks import run_checks
from rest_framework.test import APIClient
from stapel_core.comm import function, function_registry

from stapel_chat import attachments, media_ownership, services
from stapel_chat.consumers import ERROR_ATTACHMENT_NOT_OWNED, ERROR_UNAVAILABLE, _do_send
from stapel_chat.models import Message

pytestmark = pytest.mark.django_db

MINE = "file/" + "a1" * 32
THEIRS = "file/" + "b2" * 32
VOICE_THEIRS = "audio/" + "c3" * 32
PHOTO = "avatar/" + "d4" * 32
GHOST = "file/" + "e5" * 32
NOT_OWNED = "error.403.chat_attachment_not_owned"


class FakeOwnership:
    """``cdn.ownership`` over a table ``{ref: (owner ids, visibility)}``: one
    id or several, the oldest upload first. ``shared`` lists the refs a CDN that
    knows the word calls everybody's; ``None`` is a CDN that does not."""

    def __init__(self, table, fail=False, drop=(), shared=None):
        self.table = table
        self.fail = fail
        self.drop = set(drop)
        self.shared = shared
        self.calls: list[dict] = []

    def install(self):
        function_registry._providers.pop("cdn.ownership", None)

        @function("cdn.ownership")
        def _ownership(payload):
            self.calls.append(payload)
            if self.fail:
                raise ConnectionError("cdn down")
            principal = payload.get("owner_id")
            items = []
            for ref in payload["refs"]:
                if ref in self.drop:
                    continue
                if ref not in self.table:
                    items.append({"ref": ref, "exists": False, "owner_id": None,
                                  "owned": False, "visibility": None})
                    continue
                owners, visibility = self.table[ref]
                owners = [owners] if isinstance(owners, (str, type(None))) else owners
                item = {
                    "ref": ref, "exists": True,
                    "owner_id": principal if principal in owners else owners[0],
                    "owned": None if principal is None else principal in owners,
                    "visibility": visibility,
                }
                if self.shared is not None:
                    item["shared"] = ref in self.shared
                items.append(item)
            return {"items": items}

        return self


@pytest.fixture
def ownership(user, other_user):
    return FakeOwnership({
        MINE: (str(user.pk), "private"),
        THEIRS: (str(other_user.pk), "private"),
        VOICE_THEIRS: (str(other_user.pk), "private"),
        PHOTO: (str(other_user.pk), "public"),
    }).install()


@pytest.fixture
def thread(user, other_user):
    return services.create_direct(owner=user, other_user_id=other_user.id)


def _client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _type(ref):
    prefix = ref.split("/")[0]
    return "image" if prefix == "avatar" else prefix


def _post(user, conv, *refs):
    return _client(user).post(
        f"/chat/api/v1/conversations/{conv.id}/messages",
        {"body": "", "attachments": [{"key": r, "type": _type(r)} for r in refs]},
        format="json",
    )


def _refused_at(response, index):
    assert response.status_code == 403, response.content
    body = response.json()
    assert body["localizable_error"] == NOT_OWNED
    assert body["params"] == {"index": index}


class TestRefusal:
    def test_my_own_private_file_sends(self, cdn, ownership, user, thread):
        assert _post(user, thread, MINE).status_code == 201
        assert ownership.calls[0] == {"refs": [MINE], "owner_id": str(user.pk)}

    def test_someone_elses_private_file_is_refused_by_index(self, cdn, ownership, user, thread):
        _refused_at(_post(user, thread, MINE, THEIRS), 1)
        assert not Message.objects.filter(conversation=thread).exists()

    def test_a_ref_that_does_not_exist_is_refused_the_same_way(
        self, cdn, ownership, user, thread
    ):
        _refused_at(_post(user, thread, GHOST), 0)

    def test_a_public_file_belongs_to_its_uploader_too(self, cdn, ownership, user, thread):
        _refused_at(_post(user, thread, PHOTO), 0)

    def test_a_foreign_file_and_an_unknown_one_answer_alike(
        self, cdn, ownership, user, thread
    ):
        answers = [_post(user, thread, ref) for ref in (THEIRS, PHOTO, GHOST)]
        assert {r.status_code for r in answers} == {403}
        assert len({r.content for r in answers}) == 1

    def test_the_same_bytes_uploaded_by_both_are_each_ones_own(
        self, cdn, user, other_user, thread
    ):
        FakeOwnership({MINE: ([str(other_user.pk), str(user.pk)], "private")}).install()
        r = _post(user, thread, MINE)
        assert r.status_code == 201
        assert r.json()["attachments"][0]["variants"][0]["url"]

    def test_a_file_the_cdn_provides_for_everybody(self, cdn, user, thread):
        FakeOwnership({PHOTO: (None, "public")}, shared={PHOTO}).install()
        assert _post(user, thread, PHOTO).status_code == 201

    @pytest.mark.parametrize("shared", [None, ()], ids=["not_said", "said_no"])
    def test_an_ownerless_file_the_cdn_does_not_call_shared(
        self, cdn, user, thread, shared
    ):
        FakeOwnership({PHOTO: (None, "public")}, shared=shared).install()
        _refused_at(_post(user, thread, PHOTO), 0)

    def test_one_question_per_send(self, cdn, ownership, user, thread):
        services.post_message(
            conversation=thread, sender=user, body="",
            attachments=[{"key": MINE, "type": "file"}, {"key": MINE, "type": "file"}],
        )
        assert ownership.calls == [{"refs": [MINE], "owner_id": str(user.pk)}]

    def test_more_refs_than_one_call_takes(self, cdn, user, thread, settings):
        settings.STAPEL_CHAT = {"MAX_ATTACHMENTS": 150, "ATTACHMENT_URL_CACHE_S": 0}
        refs = [f"file/{i:064x}" for i in range(150)]
        ownership = FakeOwnership({r: (str(user.pk), "private") for r in refs}).install()
        assert _post(user, thread, *refs).status_code == 201
        assert [len(c["refs"]) for c in ownership.calls[:2]] == [100, 50]

    def test_the_socket_refuses_with_its_own_code(self, cdn, ownership, user, thread):
        err = _do_send(
            thread.id, user.pk,
            {"body": "", "attachments": [{"key": VOICE_THEIRS, "type": "audio"}]},
        )
        assert err["code"] == ERROR_ATTACHMENT_NOT_OWNED
        assert "attachment 0" in err["message"]
        assert not Message.objects.filter(conversation=thread).exists()

    def test_a_system_line_is_not_checked(self, cdn, ownership, thread):
        services.post_message(conversation=thread, sender=None, kind="system", body="x")
        assert ownership.calls == []

    def test_client_metadata_mode_asks_nothing(self, ownership, user, thread, settings):
        settings.STAPEL_CHAT = {"ATTACHMENT_METADATA": "client"}
        assert _post(user, thread, THEIRS).status_code == 201
        assert ownership.calls == []


class TestAlreadyInTheThread:
    def test_a_participant_may_quote_a_file_already_shared_here(
        self, cdn, ownership, user, other_user, thread
    ):
        assert _post(other_user, thread, THEIRS).status_code == 201
        assert _post(user, thread, THEIRS).status_code == 201

    def test_a_deleted_message_shares_nothing(self, cdn, ownership, user, other_user, thread):
        assert _post(other_user, thread, THEIRS).status_code == 201
        msg = Message.objects.get(conversation=thread)
        services.delete_message(message=msg, actor=other_user)
        _refused_at(_post(user, thread, THEIRS), 0)

    def test_a_quote_of_a_photo(self, cdn, ownership, user, other_user, thread):
        assert _post(other_user, thread, PHOTO).status_code == 201
        assert _post(user, thread, PHOTO).status_code == 201

    def test_a_quote_carries_a_working_link(self, cdn, ownership, user, other_user, thread):
        _post(other_user, thread, THEIRS)
        sent = _post(user, thread, THEIRS).json()
        assert sent["attachments"][0]["variants"][0]["url"]
        r = _client(other_user).get(sent["attachments"][0]["href"])
        assert r.status_code == 302

    def test_a_retry_with_the_same_key_is_the_same_message(
        self, cdn, ownership, user, thread
    ):
        body = {"attachments": [{"key": MINE, "type": "file"}], "client_msg_id": "k1"}
        url = f"/chat/api/v1/conversations/{thread.id}/messages"
        first = _client(user).post(url, body, format="json")
        ownership.fail = True
        again = _client(user).post(url, body, format="json")
        assert (first.status_code, again.status_code) == (201, 201)
        assert first.json()["id"] == again.json()["id"]

    def test_editing_the_text_asks_nothing(self, cdn, ownership, user, thread):
        sent = _post(user, thread, MINE).json()
        ownership.fail = True
        r = _client(user).patch(
            f"/chat/api/v1/conversations/{thread.id}/messages/{sent['id']}",
            {"body": "read this"}, format="json",
        )
        assert r.status_code == 200
        assert [a["key"] for a in r.json()["attachments"]] == [MINE]

    def test_a_hidden_message_shares_nothing(self, cdn, ownership, user, other_user, thread):
        _post(other_user, thread, THEIRS)
        services.hide_message(
            message=Message.objects.get(conversation=thread), actor=other_user
        )
        _refused_at(_post(user, thread, THEIRS), 0)

    def test_a_message_the_sender_cleared_shares_nothing(
        self, cdn, ownership, user, other_user, thread
    ):
        _post(other_user, thread, THEIRS)
        services.clear_conversation(conversation=thread, user=user)
        _refused_at(_post(user, thread, THEIRS), 0)

    def test_only_its_uploader_shares_it(self, cdn, user, other_user, operator_user, thread):
        """Present on a message is not enough: that message's author has to be
        the uploader."""
        FakeOwnership({THEIRS: (str(operator_user.pk), "private")}).install()
        Message.objects.create(
            conversation=thread, sender=other_user, seq=90, rev_seq=90,
            attachments=[{"key": THEIRS, "type": "file"}],
        )
        _refused_at(_post(user, thread, THEIRS), 0)

    def test_a_file_on_a_server_line_may_be_quoted(self, cdn, user, thread):
        FakeOwnership({THEIRS: (None, "private")}).install()
        services.post_message(
            conversation=thread, sender=None, kind="system", body="report.ready",
            attachments=[{"key": THEIRS, "type": "file"}],
        )
        assert _post(user, thread, THEIRS).status_code == 201

    def test_another_thread_shares_nothing(self, cdn, ownership, user, other_user, thread):
        elsewhere = services.create_group(owner=other_user, participant_ids=[])
        services.post_message(
            conversation=elsewhere, sender=other_user, body="",
            attachments=[{"key": THEIRS, "type": "file"}],
        )
        _refused_at(_post(user, thread, THEIRS), 0)


class TestReadByVisibility:
    """A stored file that is neither its author's nor shared here."""

    @pytest.mark.parametrize("visibility, served", [
        ("public", True), ("protected", True), ("private", False), ("sealed", False),
    ])
    def test_what_is_not_private_is_described_without_consent(
        self, user, other_user, operator_user, thread, settings, visibility, served
    ):
        settings.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": 0}
        FakeOwnership({THEIRS: (str(operator_user.pk), visibility)}).install()
        asked = []
        function_registry._providers.pop("cdn.describe_many", None)

        def describe(payload):
            asked.append(payload)
            return {"items": {r: {"ref": r, "variants": [{"tier": 64, "url": "/m/x"}]}
                              for r in payload["refs"]}, "missing": []}

        function_registry.register("cdn.describe_many", describe)
        Message.objects.create(
            conversation=thread, sender=other_user, seq=90, rev_seq=90,
            attachments=[{"key": THEIRS, "type": "file"}],
        )
        try:
            r = _client(user).get(f"/chat/api/v1/conversations/{thread.id}/messages")
        finally:
            function_registry._providers.pop("cdn.describe_many", None)
        [attachment] = r.json()["items"][0]["attachments"]
        assert bool(attachment["variants"]) is served
        assert asked == ([{"refs": [THEIRS], "consumer": "stapel-chat"}] if served else [])


class TestSupport:
    def test_the_assigned_operator_forwards_the_customers_file(
        self, cdn, user, operator_user
    ):
        FakeOwnership({MINE: (str(user.pk), "private")}).install()
        conv = services.create_support(customer=user)
        assert _post(user, conv, MINE).status_code == 201
        services.assign_operator(conversation=conv, operator=operator_user)
        assert _post(operator_user, conv, MINE).status_code == 201

    def test_the_operator_cannot_attach_a_stranger_file(
        self, cdn, user, other_user, operator_user
    ):
        FakeOwnership({THEIRS: (str(other_user.pk), "private")}).install()
        conv = services.create_support(customer=user)
        services.assign_operator(conversation=conv, operator=operator_user)
        _refused_at(_post(operator_user, conv, THEIRS), 0)


class TestNoAnswer:
    """Without a complete answer nothing is sent."""

    def _refused(self, user, thread, *refs):
        before = attachments.ownership_unverified_total()
        r = _post(user, thread, *refs)
        assert r.status_code == 503, r.content
        assert r.json()["localizable_error"] == "error.503.chat_attachment_unavailable"
        assert not Message.objects.filter(conversation=thread, sender=user).exists()
        assert attachments.ownership_unverified_total() == before + 1

    def test_no_such_function(self, cdn, user, thread):
        function_registry._providers.pop("cdn.ownership")
        self._refused(user, thread, MINE)

    def test_a_failing_function(self, cdn, user, thread, caplog):
        FakeOwnership({}, fail=True).install()
        with caplog.at_level(logging.WARNING, logger="stapel_chat"):
            self._refused(user, thread, MINE)
        assert MINE not in caplog.text

    def test_an_answer_that_skips_a_ref(self, cdn, user, thread):
        table = {MINE: (str(user.pk), "private"), PHOTO: (str(user.pk), "public")}
        FakeOwnership(table, drop={PHOTO}).install()
        self._refused(user, thread, MINE, PHOTO)

    @pytest.mark.parametrize("answer", [
        None, {}, {"items": None}, {"items": [{"ref": MINE}]},
        {"items": [{"ref": MINE, "exists": True, "owned": True}]},
        {"items": [{"ref": MINE, "exists": True, "owned": None, "owner_id": None,
                    "visibility": "public"}]},
    ])
    def test_an_answer_that_says_too_little(self, cdn, user, thread, answer):
        function_registry._providers.pop("cdn.ownership")
        function_registry.register("cdn.ownership", lambda payload: answer)
        self._refused(user, thread, MINE)

    def test_no_answer_about_the_quoted_message(self, cdn, user, other_user, thread):
        table = {THEIRS: (str(other_user.pk), "private")}
        fake = FakeOwnership(table).install()
        _post(other_user, thread, THEIRS)
        answered = function_registry._providers.pop("cdn.ownership")

        def only_the_sender(payload):
            if payload.get("owner_id") != str(user.pk):
                raise ConnectionError("cdn down")
            return answered(payload)

        function_registry.register("cdn.ownership", only_the_sender)
        self._refused(user, thread, THEIRS)
        assert fake.calls

    def test_the_socket_says_try_again(self, cdn, user, thread):
        FakeOwnership({}, fail=True).install()
        err = _do_send(
            thread.id, user.pk,
            {"body": "", "attachments": [{"key": MINE, "type": "file"}]},
        )
        assert err["code"] == ERROR_UNAVAILABLE

    def test_a_message_without_media_is_sent(self, cdn, user, thread):
        FakeOwnership({}, fail=True).install()
        r = _client(user).post(
            f"/chat/api/v1/conversations/{thread.id}/messages", {"body": "hi"},
            format="json",
        )
        assert r.status_code == 201


CDN_FUNCTIONS = ("cdn.ownership", "cdn.describe", "cdn.describe_many")


@pytest.fixture
def no_cdn(settings):
    """A process that knows of no CDN: nothing registered, no route. Blocks are
    off, so that no other provider answers for the transports below."""
    settings.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": 0, "BLOCK_ENFORCEMENT": "off"}
    settings.STAPEL_COMM = {
        k: v for k, v in (getattr(settings, "STAPEL_COMM", None) or {}).items()
        if k not in ("FUNCTION_ROUTES", "FUNCTION_TRANSPORT")
    }
    saved = {n: function_registry._providers.pop(n, None) for n in CDN_FUNCTIONS}
    yield settings
    for name, provider in saved.items():
        function_registry._providers.pop(name, None)
        if provider is not None:
            function_registry._providers[name] = provider


def _comm(settings, **keys):
    settings.STAPEL_COMM = {**settings.STAPEL_COMM, **keys}


def _no_answer(response):
    assert response.status_code == 503, response.content
    assert response.json()["localizable_error"] == "error.503.chat_attachment_unavailable"


class TestWithoutACdn:
    """No CDN is a deployment of its own; one that is silent is an outage."""

    @pytest.mark.parametrize("transport", ["inprocess", "http"])
    def test_sends_work_and_there_is_no_link(
        self, no_cdn, user, other_user, thread, transport, caplog
    ):
        _comm(no_cdn, FUNCTION_TRANSPORT=transport,
              FUNCTION_ROUTES={"listings.": "http://listings"})
        before = attachments.ownership_unverified_total()
        with caplog.at_level(logging.WARNING, logger="stapel_chat"):
            sent = _client(user).post(
                f"/chat/api/v1/conversations/{thread.id}/messages",
                {"body": "", "attachments": [
                    {"key": MINE, "type": "file", "name": "a.pdf",
                     "variants": [{"tier": "original", "url": "https://x.example/a"}]},
                    {"key": PHOTO, "type": "image"},
                ]},
                format="json",
            )
            assert sent.status_code == 201, sent.content
            r = _client(other_user).get(f"/chat/api/v1/conversations/{thread.id}/messages")
        assert r.status_code == 200
        shown = r.json()["items"][0]["attachments"]
        assert [a["key"] for a in shown] == [MINE, PHOTO]
        assert shown[0]["name"] == "a.pdf"
        for attachment in shown:
            assert attachment["variants"] == [] and attachment["poster_url"] is None
            assert attachment["meta_reason"] == "cdn_unavailable"
            assert _client(other_user).get(attachment["href"]).status_code == 503
        assert "x.example" not in r.content.decode()
        assert attachments.ownership_unverified_total() == before
        assert [r for r in caplog.records if r.name.startswith("stapel_chat")] == []

    def test_the_socket_sends_too(self, no_cdn, user, thread):
        assert _do_send(
            thread.id, user.pk,
            {"body": "", "attachments": [{"key": MINE, "type": "file"}]},
        ) is None

    def test_what_was_stored_is_checked_once_there_is_one(
        self, no_cdn, user, other_user, thread
    ):
        assert _post(user, thread, THEIRS).status_code == 201
        FakeOwnership({THEIRS: ("77", "private")}).install()
        r = _client(other_user).get(f"/chat/api/v1/conversations/{thread.id}/messages")
        [attachment] = r.json()["items"][0]["attachments"]
        assert attachment["meta_reason"] == "not_authorized"
        assert attachment["href"] is None

    @pytest.mark.parametrize("name", CDN_FUNCTIONS)
    def test_a_registered_function_that_fails(self, no_cdn, user, thread, name):
        def down(payload):
            raise ConnectionError("cdn down")

        function_registry.register(name, down)
        _no_answer(_post(user, thread, MINE))

    def test_a_cdn_before_0_31(self, no_cdn, cdn, user, other_user, thread):
        """It describes and has no ``cdn.ownership``."""
        _no_answer(_post(user, thread, MINE))
        Message.objects.create(
            conversation=thread, sender=user, seq=90, rev_seq=90,
            attachments=[{"key": MINE, "type": "file"}],
        )
        r = _client(other_user).get(f"/chat/api/v1/conversations/{thread.id}/messages")
        [attachment] = r.json()["items"][0]["attachments"]
        assert attachment["variants"] == []
        assert attachment["meta_reason"] == "cdn_unavailable"

    @pytest.mark.parametrize("prefix", ["cdn.", "cdn.describe", ""])
    @pytest.mark.parametrize("transport", ["http", "inprocess"])
    def test_a_route_is_a_cdn(self, no_cdn, user, thread, monkeypatch, transport, prefix):
        _comm(no_cdn, FUNCTION_TRANSPORT=transport,
              FUNCTION_ROUTES={prefix: "http://127.0.0.1:9"})
        assert media_ownership.cdn_configured() is True
        _no_answer(_post(user, thread, MINE))

    @pytest.mark.parametrize("transport", ["nats", "tests.somewhere.transport", "typo"])
    def test_a_transport_that_cannot_tell(self, no_cdn, user, thread, transport, monkeypatch):
        import stapel_core.comm

        def down(name, payload=None, **kwargs):
            raise ConnectionError(name)

        _comm(no_cdn, FUNCTION_TRANSPORT=transport)
        monkeypatch.setattr(stapel_core.comm, "call", down)
        assert media_ownership.cdn_configured() is True
        _no_answer(_post(user, thread, MINE))


class TestBootCheck:
    def _ids(self):
        return {m.id for m in run_checks()}

    def _w006(self):
        [message] = [m for m in run_checks() if m.id == "stapel_chat.W006"]
        return message.msg

    def test_w006_tells_no_cdn_from_one_that_cannot_be_asked(self, no_cdn):
        assert "No stapel-cdn is configured" in self._w006()
        function_registry.register("cdn.describe_many", lambda payload: {})
        assert "refused with 503" in self._w006()

    def test_w006_when_the_function_is_absent(self):
        function_registry._providers.pop("cdn.ownership")
        assert "stapel_chat.W006" in self._ids()

    def test_silent_once_the_function_is_there(self, ownership):
        assert "stapel_chat.W006" not in self._ids()

    def test_silent_in_client_mode(self, settings):
        function_registry._providers.pop("cdn.ownership")
        settings.STAPEL_CHAT = {"ATTACHMENT_METADATA": "client"}
        assert "stapel_chat.W006" not in self._ids()
