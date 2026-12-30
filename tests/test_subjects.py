"""What a conversation is about — and the identity change that hangs off it.

The load-bearing test in this file is the first one. Through 0.5.x a direct
thread was keyed by the participant PAIR alone and uniquely constrained, so one
buyer and one seller could hold exactly ONE thread however many things they
discussed. stapel-classified could not refuse the second listing — refusing it
would have rendered the wrong card — so it made its own binding append-only,
several subjects per conversation, and marked that table for deletion the day
this shipped. Everything else here exists to make that deletion safe.
"""
import pytest

from stapel_chat import services
from stapel_chat.conftest import _listed_direct
from stapel_chat.models import Conversation, ConversationKind, _direct_key
from stapel_chat.subjects import (
    InvalidSubjectPolicy,
    META_MISSING,
    META_OK,
    META_PARTIAL,
    REASON_CARD_MISSING,
    REASON_FAILED,
    REASON_UNREACHABLE,
    REASON_UNREGISTERED,
    get_subject_types,
    register_subject_type,
    reset_subject_types,
    resolve_cards,
    subject_type_names,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean_subject_registry():
    from stapel_core.comm import function_registry

    reset_subject_types()
    yield
    reset_subject_types()
    # A function name has exactly one provider, process-wide. Leave the
    # registry as we found it or the next test inherits this one's stand-in.
    function_registry._providers.pop("classified.subject_cards", None)
    function_registry._providers.pop("posts.subject_cards", None)
    function_registry._schemas.pop("posts.subject_cards", None)


@pytest.fixture
def listing_type():
    register_subject_type("listing", {"card_function": "classified.subject_cards"})
    return "listing"


# ── The identity change ──────────────────────────────────────────────────


class TestDirectKeyCarriesTheSubject:
    def test_one_pair_two_listings_two_threads(self, user, other_user, listing_type):
        """THE test. Before 0.6.0 these two calls returned the same row, and
        the second listing's conversation rendered the first listing's card."""
        first = services.create_direct(
            owner=user, other_user_id=other_user.id,
            subject_type="listing", subject_key="listing-1",
        )
        second = services.create_direct(
            owner=user, other_user_id=other_user.id,
            subject_type="listing", subject_key="listing-2",
        )

        assert first.id != second.id
        assert first.subject_key == "listing-1"
        assert second.subject_key == "listing-2"

    def test_the_same_pair_and_the_same_subject_is_still_one_thread(
        self, user, other_user, listing_type
    ):
        """Idempotency did not go away — it got a third dimension."""
        first = services.create_direct(
            owner=user, other_user_id=other_user.id,
            subject_type="listing", subject_key="listing-1",
        )
        again = services.create_direct(
            owner=user, other_user_id=other_user.id,
            subject_type="listing", subject_key="listing-1",
        )
        assert first.id == again.id

    def test_who_asked_first_still_does_not_matter(
        self, user, other_user, listing_type
    ):
        """Order-independence over the pair survives the subject."""
        mine = services.create_direct(
            owner=user, other_user_id=other_user.id,
            subject_type="listing", subject_key="listing-1",
        )
        theirs = services.create_direct(
            owner=other_user, other_user_id=user.id,
            subject_type="listing", subject_key="listing-1",
        )
        assert mine.id == theirs.id

    def test_a_subjectless_key_is_byte_identical_to_the_old_one(self):
        """The compatibility hinge, asserted rather than trusted.

        Every conversation that existed before this release has a key computed
        by the OLD function. If the new one spelled a subject-less key even
        slightly differently, `create_direct` would stop finding those rows
        and quietly open a second thread beside every live one. The subject
        segments are appended only when there is a subject, and this is what
        says so.
        """
        assert _direct_key("", "a", "b") == "\x1fa\x1fb"
        assert _direct_key("ws", "a", "b") == "ws\x1fa\x1fb"
        # Unchanged from 0.5.x for the no-subject case, and only then.
        assert _direct_key("ws", "a", "b", "listing", "1") != _direct_key("ws", "a", "b")

    def test_an_existing_threadless_pair_keeps_its_thread(self, user, other_user):
        """A pair who already talk keep the thread they have: it is simply
        the thread about nothing in particular, and an unchanged call still
        returns it."""
        before = services.create_direct(owner=user, other_user_id=other_user.id)
        after = services.create_direct(owner=user, other_user_id=other_user.id)
        assert before.id == after.id
        assert before.subject_type == ""

    def test_a_subject_thread_is_not_the_pairs_old_thread(
        self, user, other_user, listing_type
    ):
        """And the first subject-bearing contact after the upgrade opens a NEW
        thread rather than adopting the old one. That is the migration story
        the CHANGELOG has to be loud about — it is a deliberate consequence,
        not an accident."""
        plain = services.create_direct(owner=user, other_user_id=other_user.id)
        about = services.create_direct(
            owner=user, other_user_id=other_user.id,
            subject_type="listing", subject_key="listing-1",
        )
        assert plain.id != about.id

    def test_the_unique_constraint_still_holds_per_subject(
        self, user, other_user, listing_type
    ):
        key = _direct_key("", user.pk, other_user.id, "listing", "listing-1")
        services.create_direct(
            owner=user, other_user_id=other_user.id,
            subject_type="listing", subject_key="listing-1",
        )
        assert (
            Conversation.objects.filter(
                kind=ConversationKind.DIRECT, direct_key=key
            ).count()
            == 1
        )


# ── The registry ─────────────────────────────────────────────────────────


class TestTheRegistry:
    def test_it_ships_empty(self):
        """A messaging engine has no subject types of its own, and `listing`
        belongs to whoever owns listings."""
        assert subject_type_names() == ()

    def test_settings_then_runtime_wins(self, settings, listing_type):
        settings.STAPEL_CHAT = {
            "SUBJECT_TYPES": {"listing": {"card_function": "from.settings"}}
        }
        register_subject_type("listing", {"card_function": "from.runtime"})
        assert get_subject_types()["listing"]["card_function"] == "from.runtime"

    def test_none_removes_a_type(self, settings):
        settings.STAPEL_CHAT = {
            "SUBJECT_TYPES": {"listing": {"card_function": "x.y"}}
        }
        assert "listing" in get_subject_types()
        register_subject_type("listing", None)
        assert "listing" not in get_subject_types()

    def test_a_policy_is_completed_from_the_defaults(self, listing_type):
        policy = get_subject_types()["listing"]
        assert policy["request_field"] == "keys"
        assert policy["response_field"] == "cards"

    def test_a_policy_without_a_card_function_is_refused(self):
        """A subject nothing can render is a string in a database."""
        with pytest.raises(InvalidSubjectPolicy):
            register_subject_type("listing", {"label": "chat.subject.listing"})

    def test_an_unregistered_type_cannot_be_stored(self, user, other_user):
        """Refused at the door, not discovered when somebody opens the thread."""
        with pytest.raises(services.UnknownSubjectType):
            services.create_direct(
                owner=user, other_user_id=other_user.id,
                subject_type="listing", subject_key="listing-1",
            )

    def test_half_a_subject_is_refused(self, user, other_user, listing_type):
        with pytest.raises(services.IncompleteSubject):
            services.create_direct(
                owner=user, other_user_id=other_user.id, subject_type="listing"
            )
        with pytest.raises(services.IncompleteSubject):
            services.create_direct(
                owner=user, other_user_id=other_user.id, subject_key="listing-1"
            )


# ── Card resolution ──────────────────────────────────────────────────────


class TestCards:
    def test_one_call_per_type_for_a_whole_page(self, listing_type):
        """The reason the provider contract is a batch: fifty conversations
        about fifty listings cost one round trip, not fifty."""
        from stapel_core.comm import function

        calls = []

        @function("classified.subject_cards")
        def _cards(payload):
            calls.append(sorted(payload["keys"]))
            return {"cards": {k: {"title": k} for k in payload["keys"]}}

        out = resolve_cards(
            [("listing", "a"), ("listing", "b"), ("listing", "c")]
        )
        assert len(calls) == 1
        assert calls[0] == ["a", "b", "c"]
        assert out[("listing", "a")]["card"] == {"title": "a"}
        assert out[("listing", "a")]["meta_status"] == META_OK

    def test_a_gone_card_is_a_card(self, listing_type):
        """classified answers a deleted listing with a `gone` card rather than
        omitting the key. Chat passes it straight through — it does not know
        what `gone` means and must not learn."""
        from stapel_core.comm import function

        @function("classified.subject_cards")
        def _cards(payload):
            return {"cards": {k: {"state": "gone"} for k in payload["keys"]}}

        out = resolve_cards([("listing", "dead")])
        assert out[("listing", "dead")]["card"] == {"state": "gone"}
        assert out[("listing", "dead")]["meta_status"] == META_OK

    def test_an_omitted_key_is_a_provider_defect_not_an_absent_subject(
        self, listing_type
    ):
        """The provider's contract says it answers for every key. A key it
        drops is reported as degraded, because rendering it as "no subject"
        would hide a broken provider behind a plausible-looking header."""
        from stapel_core.comm import function

        @function("classified.subject_cards")
        def _cards(payload):
            return {"cards": {}}

        out = resolve_cards([("listing", "x")])
        assert out[("listing", "x")]["card"] is None
        assert out[("listing", "x")]["meta_reason"] == REASON_CARD_MISSING

    def test_a_failing_provider_degrades_the_header_not_the_thread(
        self, listing_type
    ):
        """A conversation never fails to open because a catalogue blinked."""
        from stapel_core.comm import function

        @function("classified.subject_cards")
        def _cards(payload):
            raise RuntimeError("catalogue down")

        out = resolve_cards([("listing", "x")])
        assert out[("listing", "x")]["meta_status"] == META_PARTIAL
        assert out[("listing", "x")]["meta_reason"] == REASON_FAILED

    def test_an_unregistered_function_is_named_as_unreachable(self, listing_type):
        out = resolve_cards([("listing", "x")])
        assert out[("listing", "x")]["meta_reason"] == REASON_UNREACHABLE

    def test_a_type_no_registry_provides_says_so(self):
        out = resolve_cards([("ghost", "x")])
        assert out[("ghost", "x")]["meta_status"] == META_MISSING
        assert out[("ghost", "x")]["meta_reason"] == REASON_UNREGISTERED

    def test_a_subjectless_conversation_asks_nobody_anything(
        self, user, other_user
    ):
        conv = services.create_direct(owner=user, other_user_id=other_user.id)
        assert services.subject_cards_for([conv]) == {}


# ── Scoped cards (card_scoped opt-in) ────────────────────────────────────


def _strict_provider(name, calls):
    """A provider whose request schema is ``{keys}`` and nothing else — the
    shape of every card provider before stapel-posts 0.2.3."""
    from stapel_core.comm import function

    @function(
        name,
        schema={
            "type": "object",
            "required": ["keys"],
            "properties": {"keys": {"type": "array", "items": {"type": "string"}}},
            "additionalProperties": False,
        },
    )
    def _cards(payload):
        calls.append(dict(payload))
        if set(payload) != {"keys"}:
            raise ValueError(f"unexpected fields {sorted(set(payload) - {'keys'})}")
        return {"cards": {k: {"title": k} for k in payload["keys"]}}


def _narrowing_provider(calls):
    """posts.subject_cards as 0.2.3 serves it: optional scope_key and
    viewer_id narrow the answer to `gone` only when sent."""
    from stapel_core.comm import function

    home = {"p1": "s-a", "p2": "s-b"}

    @function("posts.subject_cards")
    def _cards(payload):
        calls.append(dict(payload))
        scope = payload.get("scope_key")
        viewer = payload.get("viewer_id")
        out = {}
        for k in payload["keys"]:
            visible = (scope is None or home.get(k) == scope) and viewer != "blocked"
            out[k] = {"id": k, "gone": not visible}
        return {"cards": out}


class TestScopedCards:
    def test_by_default_the_call_is_keys_alone_whatever_the_caller_knows(self):
        """Byte-identical to 0.15.1 for a host that does not opt in: one call
        per type across scopes, `{keys}` only, even with a viewer at hand."""
        calls = []
        _strict_provider("classified.subject_cards", calls)
        register_subject_type("listing", {"card_function": "classified.subject_cards"})

        out = resolve_cards(
            [("listing", "a", "s-a"), ("listing", "b", "s-b"), ("listing", "a", "s-b")],
            viewer_id="42",
        )

        assert calls == [{"keys": ["a", "b"]}]
        assert out[("listing", "a", "s-a")]["card"] == {"title": "a"}
        assert out[("listing", "a", "s-b")]["card"] == {"title": "a"}
        assert get_subject_types()["listing"]["card_scoped"] is False

    def test_an_opted_in_type_is_asked_once_per_scope_with_scope_and_viewer(self):
        calls = []
        _narrowing_provider(calls)
        register_subject_type(
            "post", {"card_function": "posts.subject_cards", "card_scoped": True}
        )

        out = resolve_cards(
            [("post", "p1", "s-a"), ("post", "p2", "s-a"), ("post", "p1", "s-b")],
            viewer_id="42",
        )

        assert sorted(calls, key=lambda c: c["scope_key"]) == [
            {"keys": ["p1", "p2"], "scope_key": "s-a", "viewer_id": "42"},
            {"keys": ["p1"], "scope_key": "s-b", "viewer_id": "42"},
        ]
        # The same key in two rooms is two answers: p1 lives in s-a.
        assert out[("post", "p1", "s-a")]["card"]["gone"] is False
        assert out[("post", "p1", "s-b")]["card"]["gone"] is True
        assert out[("post", "p2", "s-a")]["card"]["gone"] is True

    def test_no_reader_means_no_viewer_id_not_a_null_one(self):
        calls = []
        _narrowing_provider(calls)
        register_subject_type(
            "post", {"card_function": "posts.subject_cards", "card_scoped": True}
        )
        resolve_cards([("post", "p1", "s-a")])
        assert calls == [{"keys": ["p1"], "scope_key": "s-a"}]

    def test_inversion_opting_a_strict_provider_in_fails_closed(self):
        """The reason the flag is opt-in: a provider that forbids extra
        fields refuses the narrowing call. The header degrades to
        `card_function_failed` with no card — never to an unnarrowed one."""
        calls = []
        _strict_provider("classified.subject_cards", calls)
        register_subject_type(
            "listing",
            {"card_function": "classified.subject_cards", "card_scoped": True},
        )

        out = resolve_cards([("listing", "a", "s-a")], viewer_id="42")

        assert out[("listing", "a", "s-a")] == {
            "card": None,
            "meta_status": META_PARTIAL,
            "meta_reason": REASON_FAILED,
        }

    def test_a_failed_scope_does_not_borrow_another_scopes_answer(self):
        from stapel_core.comm import function

        @function("posts.subject_cards")
        def _cards(payload):
            if payload["scope_key"] == "s-b":
                raise RuntimeError("down")
            return {"cards": {k: {"id": k, "gone": False} for k in payload["keys"]}}

        register_subject_type(
            "post", {"card_function": "posts.subject_cards", "card_scoped": True}
        )
        out = resolve_cards([("post", "p1", "s-a"), ("post", "p1", "s-b")], viewer_id="1")
        assert out[("post", "p1", "s-a")]["meta_status"] == META_OK
        assert out[("post", "p1", "s-b")]["card"] is None
        assert out[("post", "p1", "s-b")]["meta_reason"] == REASON_FAILED

    def test_the_conversation_endpoint_sends_its_scope_and_its_reader(
        self, auth_client, user, other_user
    ):
        calls = []
        _narrowing_provider(calls)
        register_subject_type(
            "post", {"card_function": "posts.subject_cards", "card_scoped": True}
        )
        conv = services.create_direct(
            owner=user, other_user_id=other_user.id,
            subject_type="post", subject_key="p1",
        )

        resp = auth_client.get(f"/chat/api/v1/conversations/{conv.id}")

        assert resp.status_code == 200, resp.content
        assert calls == [
            {"keys": ["p1"], "scope_key": conv.scope_key, "viewer_id": str(user.pk)}
        ]

    def test_inversion_the_same_endpoint_without_the_flag_sends_keys_alone(
        self, auth_client, user, other_user
    ):
        calls = []
        _narrowing_provider(calls)
        register_subject_type("post", {"card_function": "posts.subject_cards"})
        conv = services.create_direct(
            owner=user, other_user_id=other_user.id,
            subject_type="post", subject_key="p1",
        )

        resp = auth_client.get(f"/chat/api/v1/conversations/{conv.id}")

        assert resp.status_code == 200, resp.content
        assert calls == [{"keys": ["p1"]}]
        assert resp.json()["subject"]["card"] == {"id": "p1", "gone": False}

    # Every HTTP path that renders a card must pass the reader. Each test
    # below fails if its view drops `viewer=request.user`: the call then
    # carries no viewer_id.

    def _scoped_post(self, calls):
        _narrowing_provider(calls)
        register_subject_type(
            "post", {"card_function": "posts.subject_cards", "card_scoped": True}
        )

    def test_the_inbox_page_without_search_sends_its_reader(
        self, auth_client, user, other_user
    ):
        calls = []
        self._scoped_post(calls)
        conv = _listed_direct(
            owner=user, other_user_id=other_user.id,
            subject_type="post", subject_key="p1",
        )

        resp = auth_client.get("/chat/api/v1/conversations")

        assert resp.status_code == 200, resp.content
        assert calls == [
            {"keys": ["p1"], "scope_key": conv.scope_key, "viewer_id": str(user.pk)}
        ]

    def test_creating_a_thread_sends_its_reader(self, auth_client, user, other_user):
        calls = []
        self._scoped_post(calls)

        resp = auth_client.post(
            "/chat/api/v1/conversations",
            {
                "kind": "direct",
                "participant_ids": [str(other_user.id)],
                "subject_type": "post",
                "subject_key": "p1",
            },
            format="json",
        )

        assert resp.status_code == 201, resp.content
        assert len(calls) == 1
        assert calls[0]["viewer_id"] == str(user.pk)
        assert calls[0]["keys"] == ["p1"]

    def test_the_support_queue_sends_its_reader(
        self, api_client, user, operator_user
    ):
        calls = []
        self._scoped_post(calls)
        conv = services.create_support(customer=user)
        Conversation.objects.filter(pk=conv.pk).update(
            subject_type="post", subject_key="p1"
        )
        api_client.force_authenticate(user=operator_user)

        resp = api_client.get("/chat/api/v1/support/queue")

        assert resp.status_code == 200, resp.content
        assert calls == [
            {
                "keys": ["p1"],
                "scope_key": conv.scope_key,
                "viewer_id": str(operator_user.pk),
            }
        ]

    def test_an_inbox_search_reads_the_narrowed_title(
        self, auth_client, user, other_user
    ):
        """The search matches card titles; a scoped type is matched on the
        card this reader may see, and that answer is reused for the page."""
        calls = []
        from stapel_core.comm import function

        @function("posts.subject_cards")
        def _cards(payload):
            calls.append(dict(payload))
            return {"cards": {k: {"title": "Bicycle"} for k in payload["keys"]}}

        register_subject_type(
            "post", {"card_function": "posts.subject_cards", "card_scoped": True}
        )
        _listed_direct(
            owner=user, other_user_id=other_user.id,
            subject_type="post", subject_key="p9",
        )

        resp = auth_client.get("/chat/api/v1/conversations", {"search": "bicycle"})

        assert resp.status_code == 200, resp.content
        assert len(calls) == 1
        assert calls[0]["viewer_id"] == str(user.pk)
        assert "scope_key" in calls[0]
