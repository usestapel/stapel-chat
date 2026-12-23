"""The default ``BLOCK_FUNCTION`` against its real provider, stapel-profiles.

Every other block test answers with a stand-in under the same name. These ask
the real one, so the strict shape chat insists on is the shape it gives.
"""
import uuid

import pytest
from stapel_core.comm import function_registry

from stapel_chat import services
from stapel_chat.checks import check_block_enforcement, check_block_user_ids
from stapel_chat.blocks import PAIRS_PER_CALL, BlockCheckUnavailable, blocked_pairs
from stapel_chat.models import Conversation

from .siblings import requires
from .test_direct_message_push import _direct, pair  # noqa: F401

requires_profiles = requires("stapel_profiles", "stapel-profiles")
pytestmark = pytest.mark.django_db

NAME = "profiles.relationships"


@pytest.fixture
def profiles():
    from stapel_profiles.functions import relationships

    function_registry._providers.pop(NAME, None)
    function_registry.register(NAME, relationships)
    return relationships


def _block(blocker, blocked):
    from stapel_profiles.relationships import block

    block(blocker.pk, blocked.pk)


@requires_profiles
def test_the_default_provider_always_answers_in_the_strict_shape(pair, profiles):  # noqa: F811
    from stapel_chat.blocks import _read_answer

    ann, ben = (str(user.pk) for user in pair)
    stranger = str(uuid.uuid4())
    for pairs in ([], [[ann, ben]], [[ann, stranger]], [[ann, ann]]):
        answer = profiles({"pairs": pairs})
        assert answer == {"blocked": []}
        assert _read_answer(NAME, answer) == set()
        assert blocked_pairs(pairs) == set()
    _block(*pair)
    for asked in ([ann, ben], [ben, ann]):
        assert profiles({"pairs": [asked]}) == {"blocked": [asked]}
        assert blocked_pairs([asked, [ann, stranger]]) == {frozenset((ann, ben))}


@requires_profiles
def test_a_real_block_reaches_both_doors(pair, profiles):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    services.post_message(conversation=conv, sender=ann, body="before")
    _block(ben, ann)
    for sender in pair:
        with pytest.raises(services.SendRefused):
            services.post_message(conversation=conv, sender=sender, body="after")
    with pytest.raises(services.SendRefused):
        services.create_direct(owner=ann, other_user_id=ben.pk, scope_key="new")


@requires_profiles
def test_what_the_default_provider_cannot_answer_is_an_outage(
    pair, profiles, monkeypatch  # noqa: F811
):
    from django.db import DatabaseError

    ann, ben = pair
    with pytest.raises(BlockCheckUnavailable):
        blocked_pairs([(ann.pk, "7")])

    def _down(pairs):
        raise DatabaseError("gone")

    monkeypatch.setattr("stapel_profiles.relationships.blocked_pairs", _down)
    with pytest.raises(BlockCheckUnavailable):
        blocked_pairs([(ann.pk, ben.pk)])


@requires_profiles
def test_more_pairs_than_the_provider_takes_are_asked_in_parts(pair, profiles):  # noqa: F811
    from stapel_profiles.conf import DEFAULTS
    from stapel_profiles.relationships import TooManyPairs

    assert PAIRS_PER_CALL <= DEFAULTS["PROFILES_PAIRS_MAX"]
    ann, ben = pair
    _block(ben, ann)
    asked = [(str(ann.pk), str(uuid.uuid4())) for _ in range(DEFAULTS["PROFILES_PAIRS_MAX"])]
    asked.append((str(ann.pk), str(ben.pk)))
    with pytest.raises(TooManyPairs):
        profiles({"pairs": asked})
    assert blocked_pairs(asked) == {frozenset((str(ann.pk), str(ben.pk)))}


@requires_profiles
def test_no_default_setting_needs_a_second_part():
    """One question covers a REST page or one presence fan-out."""
    from rest_framework.pagination import BasePagination

    from stapel_chat import views
    from stapel_chat.conf import DEFAULTS

    pages = [
        cls.max_page_size
        for cls in vars(views).values()
        if isinstance(cls, type) and issubclass(cls, BasePagination)
        and cls.__module__ == views.__name__
    ]
    assert pages
    assert max(*pages, DEFAULTS["PRESENCE_FANOUT_LIMIT"]) <= PAIRS_PER_CALL


# ── three hosts at default settings, after an upgrade ────────────────────


URL = "/chat/api/v1/conversations"


def _open_and_send(client, ann, ben):
    """``(open, send into a thread that exists)`` over REST."""
    there = Conversation.objects.create(kind="direct", direct_key="was")
    for user in (ann, ben):
        there.participants.create(user=user)
    client.force_authenticate(user=ann)
    opened = client.post(
        URL, {"kind": "direct", "participant_ids": [str(ben.pk)]}, format="json"
    )
    sent = client.post(f"{URL}/{there.pk}/messages", {"body": "hi"}, format="json")
    return opened.status_code, sent.status_code


def _boot():
    return [
        i.id for i in check_block_enforcement(None) + check_block_user_ids(None)
    ]


def test_host_without_profiles_works_and_is_told_blocks_are_off(pair, api_client):  # noqa: F811
    assert _open_and_send(api_client, *pair) == (201, 201)
    assert _boot() == ["stapel_chat.W003"]


@requires_profiles
def test_host_with_profiles_and_uuid_ids_works_in_silence(pair, profiles, api_client):  # noqa: F811
    assert _open_and_send(api_client, *pair) == (201, 201)
    assert _boot() == []


@requires_profiles
def test_host_with_profiles_and_integer_ids_fails_at_boot(
    pair, profiles, api_client, monkeypatch  # noqa: F811
):
    """The suite's user model has UUIDs, so the ids are turned into integers
    where chat asks and the model's key is described as one."""
    from django.db.models import BigAutoField

    from stapel_chat import blocks

    monkeypatch.setattr(blocks, "_user_pk_field", lambda: BigAutoField())
    real = blocks.blocked_pairs
    monkeypatch.setattr(
        services, "blocked_pairs",
        lambda pairs: real([(uuid.UUID(a).int, uuid.UUID(b).int) for a, b in pairs]),
    )
    assert _open_and_send(api_client, *pair) == (503, 503)
    assert _boot() == ["stapel_chat.E026"]


@requires_profiles
@pytest.mark.parametrize("transport, config, ids", [
    ("http", {}, ["stapel_chat.W012"]),  # the default name, served elsewhere
    ("nats", {"BLOCK_ENFORCEMENT": "required"}, ["stapel_chat.W012"]),
    ("inprocess", {}, ["stapel_chat.E026"]),
    ("inprocess", {"BLOCK_ENFORCEMENT": "off"}, []),
    ("inprocess", {"CHAT_KINDS": ["group"]}, []),
    ("http", {"BLOCK_FUNCTION": "acme.blocks"}, []),
])
def test_integer_ids_are_reported_as_surely_as_they_are_known(
    profiles, settings, monkeypatch, transport, config, ids
):
    from django.db.models import AutoField

    monkeypatch.setattr("stapel_chat.blocks._user_pk_field", lambda: AutoField())
    settings.STAPEL_COMM = {
        "FUNCTION_TRANSPORT": transport, "FUNCTION_ROUTES": {"profiles.": "http://fn", "acme.": "http://fn"},
    }
    settings.STAPEL_CHAT = config
    assert [i.id for i in check_block_user_ids(None)] == ids


def test_a_provider_of_the_host_s_own_may_take_any_id(monkeypatch):
    from django.db.models import AutoField

    monkeypatch.setattr("stapel_chat.blocks._user_pk_field", lambda: AutoField())
    function_registry._providers.pop(NAME, None)
    function_registry.register(NAME, lambda payload: {"blocked": []})
    assert check_block_user_ids(None) == []


def test_no_provider_at_all_has_nothing_to_choke_on(monkeypatch):
    from django.db.models import AutoField

    monkeypatch.setattr("stapel_chat.blocks._user_pk_field", lambda: AutoField())
    assert check_block_user_ids(None) == []
