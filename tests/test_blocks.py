"""Block enforcement at send — built against a provider by NAME.

stapel-profiles owns blocks and is being finished in parallel with this
release; `profiles.relationships` may or may not exist in a given deployment
on the day chat ships. That is exactly why nothing here imports it. The tests
stand up a stand-in under the CONFIGURED NAME, which is the whole contract:
`{"pairs": [[a, b], ...]}` in, `{"blocked": [[a, b], ...]}` out, blocked in
either direction.

The three rules that must never bend, each with a test:

1. A refusal discloses nothing — not the direction, not that a block exists.
2. A provider that is present and FAILING answers 503, never "allowed".
   An outage is not consent.
3. A provider that is ABSENT is not the same as one that is failing, and the
   difference is a deployment's declared enforcement mode, announced at boot.
"""
import pytest
from stapel_core.comm import function, function_registry

from stapel_chat import presence, services
from stapel_chat.consumers import ERROR_SEND_REFUSED
from stapel_chat.blocks import (
    BlockCheckUnavailable,
    blocked_pairs,
    enforcement_mode,
    is_blocked,
)
from stapel_chat.conftest import _make_user

pytestmark = pytest.mark.django_db

BLOCK_FUNCTION = "profiles.relationships"


@pytest.fixture(autouse=True)
def _clean_provider():
    yield
    function_registry._providers.pop(BLOCK_FUNCTION, None)


@pytest.fixture
def blocking(request):
    """Register a stand-in for `profiles.relationships` that blocks the pairs
    the test names. Registered under the CONFIGURED name — the same string a
    real stapel-profiles will claim — so this proves the wiring, not a mock."""
    def _install(blocked=(), fail=False):
        calls = []

        @function(BLOCK_FUNCTION)
        def _relationships(payload):
            calls.append(payload)
            if fail:
                raise RuntimeError("profiles is down")
            pairs = {frozenset(map(str, p)) for p in blocked}
            return {
                "blocked": [
                    p for p in payload["pairs"] if frozenset(map(str, p)) in pairs
                ]
            }

        return calls
    return _install


def _direct(user, other):
    return services.create_direct(owner=user, other_user_id=other.id)


@pytest.fixture
def third_user(db):
    return _make_user("carol", "carol@example.com")


@pytest.fixture
def activity(monkeypatch):
    out = []
    monkeypatch.setattr(
        "stapel_chat.realtime.broadcast_activity", lambda *a, **kw: out.append(a)
    )
    return out


@pytest.fixture
def flips(monkeypatch):
    out = []
    monkeypatch.setattr(
        "stapel_chat.realtime.broadcast_presence",
        lambda conversation_id, *a, **kw: out.append(str(conversation_id)),
    )
    return out


@pytest.fixture
def receipts(monkeypatch):
    out = []
    for name in ("read", "delivered"):
        monkeypatch.setattr(
            f"stapel_chat.realtime.broadcast_{name}",
            lambda conv, user_id, seq, name=name: out.append((name, str(conv.pk), seq)),
        )
    return out


# ── The refusal ──────────────────────────────────────────────────────────


def test_a_blocked_party_cannot_send_into_an_existing_thread(
    user, other_user, blocking
):
    """The gap this closes. Elsewhere in the fleet a block stops a NEW
    conversation; nothing stopped the next message in one that already
    existed, which is half a block."""
    conv = _direct(user, other_user)
    blocking(blocked=[(user.pk, other_user.pk)])

    with pytest.raises(services.SendRefused):
        services.post_message(conversation=conv, sender=user, body="hello?")


def test_the_block_holds_in_either_direction(user, other_user, blocking):
    """Whoever set it, neither may send. `blocked_pairs` answers in frozensets
    precisely so no caller has to remember which way round it asked — and so
    direction is unreportable by construction rather than by discipline."""
    conv = _direct(user, other_user)
    blocking(blocked=[(other_user.pk, user.pk)])

    with pytest.raises(services.SendRefused):
        services.post_message(conversation=conv, sender=user, body="still here")
    with pytest.raises(services.SendRefused):
        services.post_message(conversation=conv, sender=other_user, body="and me")


def test_the_refusal_tells_the_sender_nothing(user, other_user, blocking):
    """Rule 1, asserted on the exception itself. A refusal that carried a
    reason would eventually carry it into a response body, and telling the
    blocked party 'they blocked you' turns a quiet boundary into a
    notification."""
    conv = _direct(user, other_user)
    blocking(blocked=[(user.pk, other_user.pk)])

    with pytest.raises(services.SendRefused) as caught:
        services.post_message(conversation=conv, sender=user, body="hi")

    assert str(caught.value) == ""
    assert not getattr(caught.value, "args", ())
    # And nothing on it names the other party or the direction.
    assert not [a for a in dir(caught.value) if a in ("reason", "blocker", "direction")]


def test_an_unblocked_send_still_works(user, other_user, blocking):
    conv = _direct(user, other_user)
    blocking(blocked=[])
    msg = services.post_message(conversation=conv, sender=user, body="hello")
    assert msg.body == "hello"


# ── Rule 2: an outage is not consent ─────────────────────────────────────


def test_a_failing_provider_is_a_server_error_never_an_allowed_message(
    user, other_user, blocking
):
    """The precedent is stapel-classified's BlockCheckUnavailable -> 503, kept
    identical so the two modules cannot disagree about what an unreachable
    block store means. Failing OPEN here would deliver a message to somebody
    who blocked the sender, and they would never know why."""
    conv = _direct(user, other_user)
    blocking(fail=True)

    with pytest.raises(BlockCheckUnavailable):
        services.post_message(conversation=conv, sender=user, body="hello")


def test_unavailable_is_not_a_refusal(user, other_user, blocking):
    """A 503 must not be catchable as a 403. Answering 'refused' for an outage
    tells a sender they are blocked when in fact a service is down."""
    conv = _direct(user, other_user)
    blocking(fail=True)

    with pytest.raises(BlockCheckUnavailable):
        services.post_message(conversation=conv, sender=user, body="hello")
    assert not issubclass(BlockCheckUnavailable, services.ChatError)
    assert not issubclass(BlockCheckUnavailable, services.SendRefused)


def test_required_enforcement_refuses_to_run_without_a_provider(
    user, other_user, settings
):
    """A deployment that HAS blocks and declares it will not proceed without
    one. No provider is registered here at all.

    The thread is opened BEFORE the mode is declared, because since 0.6.1
    `required` refuses to open one it cannot check either — which is that
    door's own test, in TestAvailabilityAtCreation."""
    conv = _direct(user, other_user)
    settings.STAPEL_CHAT = {"BLOCK_ENFORCEMENT": "required"}

    with pytest.raises(BlockCheckUnavailable):
        services.post_message(conversation=conv, sender=user, body="hello")


# ── Rule 3: absent is not failing ────────────────────────────────────────


def test_auto_with_no_provider_at_all_delivers(user, other_user):
    """The fleet today: stapel-profiles may not be mounted, and chat must
    still be deployable ahead of it. Announced at every boot by W003 — this is
    never the first time anybody hears it."""
    conv = _direct(user, other_user)
    msg = services.post_message(conversation=conv, sender=user, body="hello")
    assert msg.body == "hello"


def test_off_asks_nobody_anything(user, other_user, settings, blocking):
    settings.STAPEL_CHAT = {"BLOCK_ENFORCEMENT": "off"}
    conv = _direct(user, other_user)
    calls = blocking(blocked=[(user.pk, other_user.pk)])

    services.post_message(conversation=conv, sender=user, body="hello")
    assert calls == []


def test_an_unknown_mode_reads_as_auto(settings):
    settings.STAPEL_CHAT = {"BLOCK_ENFORCEMENT": "sure-why-not"}
    assert enforcement_mode() == "auto"


# ── Which threads ────────────────────────────────────────────────────────


def test_a_group_room_is_not_checked(user, other_user, blocking):
    """A block is a fact between two people; a group room is somebody else's
    convening, and silently dropping one member's messages out of it is a
    different product with a UI obligation this module cannot meet."""
    conv = services.create_group(owner=user, participant_ids=[other_user.id])
    calls = blocking(blocked=[(user.pk, other_user.pk)])

    services.post_message(conversation=conv, sender=user, body="hello all")
    assert calls == []


def test_support_is_never_checked(user, blocking):
    """An operator is not a peer. A customer who blocked an agent would
    otherwise have muted the help desk."""
    conv = services.create_support(customer=user)
    calls = blocking(blocked=[])

    services.post_message(conversation=conv, sender=user, body="help")
    assert calls == []


def test_a_system_line_has_no_sender_to_block(user, other_user, blocking):
    conv = _direct(user, other_user)
    calls = blocking(blocked=[(user.pk, other_user.pk)])

    services.post_message(conversation=conv, sender=None, kind="system", body="joined")
    assert calls == []


# ── The wire contract, by name ───────────────────────────────────────────


def test_the_provider_is_asked_in_the_shape_profiles_serves(
    user, other_user, blocking
):
    """`{"pairs": [[a, b], ...]}` in. Asserted here because chat must build
    against the name and the shape without importing stapel-profiles — the
    two modules stay independently deployable, and this is the only place the
    agreement is written down on chat's side."""
    conv = _direct(user, other_user)
    calls = blocking(blocked=[])

    services.post_message(conversation=conv, sender=user, body="hello")

    assert len(calls) == 1
    assert set(calls[0]) == {"pairs"}
    assert calls[0]["pairs"] == [[str(user.pk), str(other_user.pk)]]


def test_blocked_pairs_answers_in_direction_free_sets(user, other_user, blocking):
    blocking(blocked=[(user.pk, other_user.pk)])
    hits = blocked_pairs([(user.pk, other_user.pk)])
    assert hits == {frozenset((str(user.pk), str(other_user.pk)))}
    assert is_blocked(other_user.pk, user.pk) is True


def test_a_pair_with_itself_is_never_asked_about(user, blocking):
    calls = blocking(blocked=[])
    assert blocked_pairs([(user.pk, user.pk)]) == set()
    assert calls == []


# ── The creation door (0.6.1) ────────────────────────────────────────────
#
# 0.6.0 enforced a block at SEND only, so a blocked buyer opened the thread,
# typed a message and hit the wall on Enter. Every composite that wanted the
# door shut earlier kept a pre-creation check of its own; stapel-classified's
# is deleted by this release.
#
# The distinction these tests pin is the whole of it: creating a thread that
# does not exist is refused, and returning one that does is NOT. A block
# never deletes history — both parties keep reading what was already said,
# and the send path (above) is what stops either of them adding to it.


class TestCreatingANewThread:
    def test_a_blocked_pair_cannot_open_a_new_thread(
        self, user, other_user, blocking
    ):
        """The ask, in one line. Fails on 0.6.0: the thread was created and
        the block was not discovered until the first send."""
        blocking(blocked=[(user.pk, other_user.pk)])

        with pytest.raises(services.SendRefused):
            services.create_direct(owner=user, other_user_id=other_user.id)

        from stapel_chat.models import Conversation
        assert Conversation.objects.count() == 0

    def test_the_creation_door_holds_in_either_direction(
        self, user, other_user, blocking
    ):
        """Whoever set it. Neither may open a thread with the other."""
        blocking(blocked=[(other_user.pk, user.pk)])

        with pytest.raises(services.SendRefused):
            services.create_direct(owner=user, other_user_id=other_user.id)
        with pytest.raises(services.SendRefused):
            services.create_direct(owner=other_user, other_user_id=user.id)

    def test_a_blocked_pair_cannot_open_a_SECOND_thread_either(
        self, user, other_user, blocking
    ):
        """A thread ABOUT something else is a new thread, and 0.6.0 made the
        subject part of a direct thread's identity. Holding an old thread with
        somebody does not entitle you to open a fresh one about a listing."""
        from stapel_chat.subjects import register_subject_type, reset_subject_types

        existing = _direct(user, other_user)
        register_subject_type(
            "listing", {"card_function": "classified.subject_cards"}
        )
        try:
            blocking(blocked=[(user.pk, other_user.pk)])
            with pytest.raises(services.SendRefused):
                services.create_direct(
                    owner=user, other_user_id=other_user.id,
                    subject_type="listing", subject_key="listing-1",
                )
        finally:
            reset_subject_types()

        from stapel_chat.models import Conversation
        assert [c.id for c in Conversation.objects.all()] == [existing.id]

    def test_an_unblocked_pair_still_opens_a_thread(
        self, user, other_user, blocking
    ):
        blocking(blocked=[])
        conv = services.create_direct(owner=user, other_user_id=other_user.id)
        assert conv.pk is not None

    def test_a_group_is_not_checked_at_creation_either(
        self, user, other_user, blocking
    ):
        """Same exclusion as the send path: a group room is somebody else's
        convening, and a block is a fact between two people."""
        calls = blocking(blocked=[(user.pk, other_user.pk)])
        conv = services.create_group(owner=user, participant_ids=[other_user.id])
        assert conv.pk is not None
        assert calls == []

    def test_creating_asks_the_provider_in_the_shape_profiles_serves(
        self, user, other_user, blocking
    ):
        calls = blocking(blocked=[])
        services.create_direct(owner=user, other_user_id=other_user.id)
        assert len(calls) == 1
        assert set(calls[0]) == {"pairs"}
        assert calls[0]["pairs"] == [[str(user.pk), str(other_user.pk)]]


class TestReturningAnExistingThread:
    """A block never deletes history. Get this wrong in the other direction
    and the release takes a conversation away from two people as a side
    effect of one of them tapping "block"."""

    def test_a_blocked_pair_still_gets_their_existing_thread_back(
        self, user, other_user, blocking
    ):
        """Fails a refuse-always implementation. `create_direct` is idempotent
        and its idempotent branch is a READ."""
        conv = _direct(user, other_user)
        services.post_message(conversation=conv, sender=user, body="before")
        blocking(blocked=[(user.pk, other_user.pk)])

        again = services.create_direct(owner=user, other_user_id=other_user.id)
        assert again.id == conv.id
        # And from the other side too — the blocker keeps it as well.
        theirs = services.create_direct(owner=other_user, other_user_id=user.id)
        assert theirs.id == conv.id

    def test_returning_an_existing_thread_asks_the_provider_nothing(
        self, user, other_user, blocking
    ):
        """Not an optimization — a property. Since the read never calls the
        block store, no outage of it can stand between somebody and their own
        correspondence."""
        conv = _direct(user, other_user)
        calls = blocking(blocked=[(user.pk, other_user.pk)])

        assert services.create_direct(
            owner=user, other_user_id=other_user.id
        ).id == conv.id
        assert calls == []

    def test_a_failing_provider_still_returns_an_existing_thread(
        self, user, other_user, blocking
    ):
        """The availability posture cuts only one way: an outage must never
        OPEN a thread, and must never close an open one."""
        conv = _direct(user, other_user)
        blocking(fail=True)
        assert services.create_direct(
            owner=user, other_user_id=other_user.id
        ).id == conv.id

    def test_the_thread_comes_back_and_still_cannot_be_written_to(
        self, user, other_user, blocking
    ):
        """Both halves of the rule in one test: history is readable, and the
        conversation is over. This is the shape a client must be able to
        render — an open thread with no composer."""
        conv = _direct(user, other_user)
        services.post_message(conversation=conv, sender=user, body="before")
        blocking(blocked=[(user.pk, other_user.pk)])

        again = services.create_direct(owner=user, other_user_id=other_user.id)
        assert again.id == conv.id
        assert again.messages.count() == 1
        with pytest.raises(services.SendRefused):
            services.post_message(conversation=again, sender=user, body="after")


class TestTheCreationRefusalDisclosesNothing:
    def test_it_is_the_send_refusal_itself_not_a_second_one(
        self, user, other_user, blocking
    ):
        """Rule 1 at the new door. One refusal vocabulary, not two: a client
        that could tell "refused to open" from "refused to send" could tell a
        block from a coincidence."""
        blocking(blocked=[(user.pk, other_user.pk)])

        with pytest.raises(services.SendRefused) as caught:
            services.create_direct(owner=user, other_user_id=other_user.id)

        assert type(caught.value) is services.SendRefused
        assert str(caught.value) == ""
        assert not getattr(caught.value, "args", ())
        assert not [
            a for a in dir(caught.value)
            if a in ("reason", "blocker", "direction")
        ]

    def test_over_http_it_is_a_403_whose_key_names_no_block(
        self, auth_client, user, other_user, blocking
    ):
        blocking(blocked=[(user.pk, other_user.pk)])

        r = auth_client.post(
            "/chat/api/v1/conversations",
            {"kind": "direct", "participant_ids": [str(other_user.id)]},
            format="json",
        )

        assert r.status_code == 403
        key = r.json()["localizable_error"]
        # The same key a refused send answers with, and it names no block.
        assert key == "error.403.chat_send_refused"
        assert "block" not in key
        body = r.content.decode().lower()
        assert "block" not in body
        assert str(other_user.id) not in body

    def test_over_http_an_existing_thread_is_still_201_with_its_id(
        self, auth_client, user, other_user, blocking
    ):
        conv = _direct(user, other_user)
        blocking(blocked=[(user.pk, other_user.pk)])

        r = auth_client.post(
            "/chat/api/v1/conversations",
            {"kind": "direct", "participant_ids": [str(other_user.id)]},
            format="json",
        )
        assert r.status_code == 201
        assert r.json()["id"] == str(conv.id)


class TestAvailabilityAtCreation:
    def test_a_failing_provider_refuses_to_create_rather_than_creating(
        self, user, other_user, blocking
    ):
        """Rule 2 at the new door. Failing OPEN here would put a blocked party
        in front of somebody who blocked them because a service blinked."""
        blocking(fail=True)

        with pytest.raises(BlockCheckUnavailable):
            services.create_direct(owner=user, other_user_id=other_user.id)

        from stapel_chat.models import Conversation
        assert Conversation.objects.count() == 0

    def test_unavailable_at_creation_is_not_catchable_as_a_refusal(
        self, user, other_user, blocking
    ):
        """A 503 must never be catchable as a 403 — the property 0.6.0 built
        into the type and this release must not lose."""
        blocking(fail=True)
        with pytest.raises(BlockCheckUnavailable):
            services.create_direct(owner=user, other_user_id=other_user.id)
        assert not issubclass(BlockCheckUnavailable, services.ChatError)
        assert not issubclass(BlockCheckUnavailable, services.SendRefused)

    def test_over_http_a_failing_provider_is_503_not_403(
        self, auth_client, user, other_user, blocking
    ):
        blocking(fail=True)
        r = auth_client.post(
            "/chat/api/v1/conversations",
            {"kind": "direct", "participant_ids": [str(other_user.id)]},
            format="json",
        )
        assert r.status_code == 503
        assert r.json()["localizable_error"] == "error.503.chat_blocks_unavailable"

    def test_required_without_a_provider_refuses_to_create(
        self, user, other_user, settings
    ):
        """A deployment that HAS blocks and declares it does not open threads
        it cannot check. No provider is registered here at all."""
        settings.STAPEL_CHAT = {"BLOCK_ENFORCEMENT": "required"}
        with pytest.raises(BlockCheckUnavailable):
            services.create_direct(owner=user, other_user_id=other_user.id)

    def test_auto_with_no_provider_still_opens_threads(self, user, other_user):
        """Rule 5 of the verdict, and the reason the default is not
        `required`: a generic messaging library deployed without
        stapel-profiles must not 503 on every conversation."""
        conv = services.create_direct(owner=user, other_user_id=other_user.id)
        assert conv.pk is not None

    def test_off_asks_nobody_at_creation_either(
        self, user, other_user, settings, blocking
    ):
        settings.STAPEL_CHAT = {"BLOCK_ENFORCEMENT": "off"}
        calls = blocking(blocked=[(user.pk, other_user.pk)])
        conv = services.create_direct(owner=user, other_user_id=other_user.id)
        assert conv.pk is not None
        assert calls == []


# ── An existing thread after the block: edits, typing, presence ──────────


class TestAnExistingThreadAfterTheBlock:
    """A block leaves the history in place and closes every way of reaching
    the other party through the thread."""

    def test_a_blocked_party_cannot_edit_new_text_into_it(
        self, user, other_user, blocking
    ):
        conv = _direct(user, other_user)
        msg = services.post_message(conversation=conv, sender=user, body="hello")
        blocking(blocked=[(user.pk, other_user.pk)])

        with pytest.raises(services.SendRefused):
            services.edit_message(message=msg, editor=user, body="read this")
        msg.refresh_from_db()
        assert msg.body == "hello"

    def test_over_http_the_edit_is_the_send_refusal(
        self, user, other_user, blocking, api_client
    ):
        conv = _direct(user, other_user)
        msg = services.post_message(conversation=conv, sender=user, body="hello")
        api_client.force_authenticate(user=user)
        url = f"/chat/api/v1/conversations/{conv.pk}/messages/{msg.pk}"

        blocking(blocked=[(user.pk, other_user.pk)])
        assert api_client.patch(url, {"body": "x"}, format="json").status_code == 403

        function_registry._providers.pop(BLOCK_FUNCTION, None)
        blocking(fail=True)
        assert api_client.patch(url, {"body": "x"}, format="json").status_code == 503

    def test_over_the_socket_the_edit_is_refused(self, user, other_user, blocking):
        from stapel_chat.consumers import _do_edit

        conv = _direct(user, other_user)
        msg = services.post_message(conversation=conv, sender=user, body="hello")
        blocking(blocked=[(user.pk, other_user.pk)])

        err = _do_edit(str(conv.pk), user.pk, {"message_id": str(msg.pk), "body": "x"})
        assert err["code"] == ERROR_SEND_REFUSED

    def test_neither_side_s_typing_is_broadcast(
        self, user, other_user, blocking, activity
    ):
        conv = _direct(user, other_user)
        blocking(blocked=[(user.pk, other_user.pk)])

        for person in (user, other_user):
            services.announce_activity(conversation=conv, user=person, state="typing")
        assert activity == []

    def test_typing_is_withheld_when_the_block_store_cannot_answer(
        self, user, other_user, blocking, activity
    ):
        conv = _direct(user, other_user)
        blocking(fail=True)

        services.announce_activity(conversation=conv, user=user, state="typing")
        assert activity == []

    def test_typing_flows_between_unblocked_people(
        self, user, other_user, blocking, activity
    ):
        conv = _direct(user, other_user)
        blocking(blocked=[])

        services.announce_activity(conversation=conv, user=user, state="typing")
        assert len(activity) == 1

    def test_no_presence_flip_reaches_the_blocked_pair_s_thread(
        self, user, other_user, third_user, blocking, flips
    ):
        blocked_conv = _direct(user, other_user)
        open_conv = _direct(user, third_user)
        blocking(blocked=[(user.pk, other_user.pk)])

        presence.on_connect(user.pk)

        assert flips == [str(open_conv.pk)]
        assert str(blocked_conv.pk) not in flips

    @pytest.mark.parametrize("fail", [False, True])
    def test_rest_presence_of_a_blocked_counterpart_reads_offline(
        self, user, other_user, blocking, api_client, fail
    ):
        conv = _direct(user, other_user)
        services.post_message(conversation=conv, sender=user, body="hi")
        presence.on_connect(other_user.pk)
        blocking(blocked=[(user.pk, other_user.pk)], fail=fail)
        api_client.force_authenticate(user=user)

        for url in (
            "/chat/api/v1/conversations",
            f"/chat/api/v1/conversations/{conv.pk}",
        ):
            response = api_client.get(url)
            assert response.status_code == 200, response.content
            body = response.json()
            rows = body["items"] if "items" in body else [body]
            seen = {
                p["user_id"]: (p["online"], p["last_seen_at"])
                for row in rows for p in row["participants"]
            }
            assert seen[str(other_user.pk)] == (False, None)

    @pytest.mark.parametrize("fail", [False, True])
    def test_no_receipt_crosses_the_block_and_the_marker_still_moves(
        self, user, other_user, blocking, receipts, fail
    ):
        from stapel_chat.models import ConversationParticipant

        conv = _direct(user, other_user)
        msg = services.post_message(conversation=conv, sender=user, body="x")
        blocking(blocked=[(user.pk, other_user.pk)], fail=fail)

        for seq in (msg.seq, msg.seq + 5, 2**31 - 1):
            services.mark_read(conversation=conv, user=other_user, upto_seq=seq)
            services.mark_delivered(conversation=conv, user=other_user, upto_seq=seq)

        assert receipts == []
        row = ConversationParticipant.objects.get(conversation=conv, user=other_user)
        assert (row.last_read_seq, row.last_delivered_seq) == (msg.seq, msg.seq)

    def test_receipts_flow_between_unblocked_people_and_in_a_shared_group(
        self, user, other_user, blocking, receipts
    ):
        conv = _direct(user, other_user)
        group = services.create_group(owner=user, participant_ids=[other_user.pk])
        for thread in (conv, group):
            services.post_message(conversation=thread, sender=user, body="x")
        blocking(blocked=[])
        services.mark_read(conversation=conv, user=other_user, upto_seq=1)
        function_registry._providers.pop(BLOCK_FUNCTION, None)
        blocking(blocked=[(user.pk, other_user.pk)])
        services.mark_read(conversation=group, user=other_user, upto_seq=1)
        assert receipts == [("read", str(conv.pk), 1), ("read", str(group.pk), 1)]

    @staticmethod
    def _markers(api_client, url, person):
        """``{conversation id: (read, delivered)}`` of ``person`` over REST."""
        body = api_client.get(url).json()
        return {
            row["id"]: (p["last_read_seq"], p["last_delivered_seq"])
            for row in (body["items"] if "items" in body else [body])
            for p in row["participants"] if p["user_id"] == str(person.pk)
        }

    def test_a_blocked_counterpart_s_markers_stop_at_their_last_message(
        self, user, other_user, blocking, api_client
    ):
        """What they wrote after, they had seen; what they read since is
        theirs."""
        conv = _direct(user, other_user)
        group = services.create_group(owner=user, participant_ids=[other_user.pk])
        for thread in (conv, group):
            for sender in (user, other_user, user):  # seq 1, 2, 3
                services.post_message(conversation=thread, sender=sender, body="x")
            for person in (user, other_user):
                services.mark_read(conversation=thread, user=person, upto_seq=2)
                services.mark_delivered(conversation=thread, user=person, upto_seq=2)
        api_client.force_authenticate(user=user)
        listing = "/chat/api/v1/conversations"
        detail = f"{listing}/{conv.pk}"
        before = self._markers(api_client, detail, other_user)
        calls = blocking(blocked=[(user.pk, other_user.pk)])
        assert self._markers(api_client, detail, other_user) == before

        for thread in (conv, group):
            services.mark_read(conversation=thread, user=other_user, upto_seq=3)
            services.mark_delivered(conversation=thread, user=other_user, upto_seq=3)
        calls.clear()
        assert self._markers(api_client, listing, other_user) == {
            str(conv.pk): (2, 2), str(group.pk): (3, 3),
        }
        assert len(calls) == 1  # one question for the whole page
        assert self._markers(api_client, listing, user)[str(conv.pk)] == (2, 2)

    @pytest.mark.parametrize("lines, before, frozen", [
        # who writes, in order; what `other` had read; what a block shows
        ("uou", 1, 2),
        ("uou", 3, 2),
        ("o", 0, 1),  # they wrote without ever sending a receipt
        ("u", 1, 0),
    ])
    def test_the_marker_does_not_move_while_the_block_stands(
        self, user, other_user, blocking, api_client, lines, before, frozen
    ):
        conv = _direct(user, other_user)
        for who in lines:
            services.post_message(
                conversation=conv, sender=user if who == "u" else other_user, body="x"
            )
        services.mark_read(conversation=conv, user=other_user, upto_seq=before)
        services.mark_delivered(conversation=conv, user=other_user, upto_seq=before)
        blocking(blocked=[(user.pk, other_user.pk)])
        api_client.force_authenticate(user=user)
        url = f"/chat/api/v1/conversations/{conv.pk}"
        for seq in (before, len(lines)):
            services.mark_read(conversation=conv, user=other_user, upto_seq=seq)
            services.mark_delivered(conversation=conv, user=other_user, upto_seq=seq)
            assert self._markers(api_client, url, other_user) == {
                str(conv.pk): (frozen, frozen)
            }

    def test_a_block_store_outage_leaves_the_rest_markers_alone(
        self, user, other_user, blocking, receipts, api_client
    ):
        conv = _direct(user, other_user)
        services.post_message(conversation=conv, sender=user, body="x")
        services.mark_read(conversation=conv, user=other_user, upto_seq=1)
        services.mark_delivered(conversation=conv, user=other_user, upto_seq=1)
        services.post_message(conversation=conv, sender=user, body="y")
        receipts.clear()
        blocking(fail=True)
        services.mark_read(conversation=conv, user=other_user, upto_seq=2)
        api_client.force_authenticate(user=user)
        for url in ("", f"/{conv.pk}"):
            assert self._markers(
                api_client, f"/chat/api/v1/conversations{url}", other_user
            ) == {str(conv.pk): (2, 1)}
        assert receipts == []  # the live frame stays withheld

    def test_a_guest_learns_no_marker_through_the_block_either(
        self, user, other_user, blocking
    ):
        user.is_anonymous = True
        user.save()
        conv = _direct(user, other_user)
        blocking(blocked=[(user.pk, other_user.pk)])
        answer = services.presence_for([conv], viewer=user)
        assert answer[str(other_user.pk)]["seen_through"] == {conv.pk: 0}
        assert answer[str(other_user.pk)]["online"] is False

    def test_group_presence_and_mentions_are_not_filtered(
        self, user, other_user, blocking, flips
    ):
        """Blocks are scoped to the direct thread."""
        group = services.create_group(owner=user, participant_ids=[other_user.pk])
        blocking(blocked=[(user.pk, other_user.pk)])
        presence.on_connect(other_user.pk)
        assert flips == [str(group.pk)]
        assert services.presence_for([group], viewer=user)[str(other_user.pk)]["online"]


@pytest.mark.django_db
@pytest.mark.parametrize("answer", [
    None, {}, [], "no", {"blocked": None}, {"blocked": "none"}, {"blocked": {"a": "b"}},
    {"blocked": [["only-one"]]}, {"blocked": [["a", None]]}, {"blocked": ["ab"]},
])
def test_an_answer_that_is_not_one_is_an_outage_and_never_nobody_blocked(
    user, other_user, receipts, answer
):
    from stapel_chat.blocks import BlockCheckUnavailable, blocked_pairs

    conv = _direct(user, other_user)
    services.post_message(conversation=conv, sender=user, body="x")
    function_registry._providers.pop(BLOCK_FUNCTION, None)
    function_registry.register(BLOCK_FUNCTION, lambda payload: answer)
    try:
        with pytest.raises(BlockCheckUnavailable):
            blocked_pairs([(user.pk, other_user.pk)])
        with pytest.raises(BlockCheckUnavailable):
            services.post_message(conversation=conv, sender=user, body="x")
        services.mark_read(conversation=conv, user=other_user, upto_seq=1)
        assert receipts == []
    finally:
        function_registry._providers.pop(BLOCK_FUNCTION, None)


@pytest.mark.parametrize("fail", [False, True])
def test_group_conversations_do_not_consult_blocks(
    user, other_user, blocking, api_client, fail
):
    calls = blocking(blocked=[(user.pk, other_user.pk)], fail=fail)
    api_client.force_authenticate(user=user)
    base = "/chat/api/v1/conversations"
    made = api_client.post(
        base, {"kind": "group", "participant_ids": [str(other_user.pk)]}, format="json"
    )
    assert made.status_code == 201
    said = api_client.post(
        f"{base}/{made.json()['id']}/messages",
        {"body": "hey", "mention_ids": [str(other_user.pk)]}, format="json",
    )
    assert said.status_code == 201
    assert calls == []


@pytest.mark.django_db(transaction=True)
def test_what_an_outage_stops_and_what_it_leaves(
    user, other_user, blocking, api_client, flips, activity, receipts, settings,
    monkeypatch,
):
    """The outage table of MODULE.md."""
    sent = []
    monkeypatch.setattr(
        "stapel_core.notifications.publish.request_notification",
        lambda *a, **kw: sent.append(a) or True,
    )
    settings.STAPEL_CHAT = {
        "DIRECT_MESSAGE_PUSH": True,
        "NOTIFICATION_TYPES": {"direct_message": "chat_direct_message"},
    }
    conv = _direct(user, other_user)
    msg = services.post_message(conversation=conv, sender=user, body="x")
    stranger = _make_user("zoe", "zoe@example.com")
    sent.clear()
    blocking(fail=True)
    api_client.force_authenticate(user=user)
    base = "/chat/api/v1/conversations"
    one = f"{base}/{conv.pk}"
    assert [
        api_client.post(
            base, {"kind": "direct", "participant_ids": [str(stranger.pk)]}, format="json"
        ).status_code,
        api_client.post(f"{one}/messages", {"body": "y"}, format="json").status_code,
        api_client.patch(
            f"{one}/messages/{msg.pk}", {"body": "y"}, format="json"
        ).status_code,
    ] == [503, 503, 503]
    assert [api_client.get(url).status_code for url in (base, one)] == [200, 200]
    services.announce_activity(conversation=conv, user=user, state="typing")
    services.mark_read(conversation=conv, user=other_user, upto_seq=1)
    presence.on_connect(user.pk)
    assert (activity, receipts, flips, sent) == ([], [], [], [])


@pytest.fixture
def in_parts(monkeypatch):
    """Three pairs a call, and a provider that records and may fail one."""
    monkeypatch.setattr("stapel_chat.blocks.PAIRS_PER_CALL", 3)
    state = {"sizes": [], "fail_on": None}

    def _provider(payload):
        state["sizes"].append(len(payload["pairs"]))
        if len(state["sizes"]) == state["fail_on"]:
            raise RuntimeError("down")
        return {"blocked": [p for p in payload["pairs"] if "x" in p[1]]}

    function_registry._providers.pop(BLOCK_FUNCTION, None)
    function_registry.register(BLOCK_FUNCTION, _provider)
    return state


def test_a_large_question_is_asked_in_parts_and_each_pair_once(in_parts):
    pairs = [("a", "b1"), ("a", "b2"), ("b2", "a"), ("a", "b3"), ("a", "x4")]
    assert blocked_pairs(pairs) == {frozenset(("a", "x4"))}
    assert in_parts["sizes"] == [3, 1]


@pytest.mark.parametrize("fail_on", [1, 2])
def test_one_failed_part_is_an_outage_for_the_whole_question(in_parts, fail_on):
    in_parts["fail_on"] = fail_on
    with pytest.raises(BlockCheckUnavailable):
        blocked_pairs([("a", f"b{n}") for n in range(5)])


def test_all_parts_share_one_timeout(in_parts, settings, monkeypatch):
    import itertools

    settings.STAPEL_CHAT = {"BLOCK_TIMEOUT_S": 2.0}
    clock = itertools.count(0, 1.5)
    monkeypatch.setattr("stapel_chat.blocks._now", lambda: next(clock))
    with pytest.raises(BlockCheckUnavailable):
        blocked_pairs([("a", f"b{n}") for n in range(9)])
    assert len(in_parts["sizes"]) < 3


def test_presence_past_the_provider_s_limit_still_reaches_the_unblocked(
    user, in_parts, flips, settings
):
    settings.STAPEL_CHAT = {"PRESENCE_FANOUT_LIMIT": 1000}
    for n in range(4):
        _direct(user, _make_user(f"p{n}", f"p{n}@example.com"))
    in_parts["sizes"].clear()
    presence.on_connect(user.pk)
    assert len(flips) == 4
    assert in_parts["sizes"] == [3, 1]
