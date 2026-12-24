"""``GET /chat/api/v1/capabilities`` — the client-facing axes, at runtime.

The committed ``docs/capabilities.json`` names every axis and its default;
this endpoint answers a deployment's actual values for the ones a client
shapes its UI by. Every axis is either served here or named server-only
below, so a new axis cannot be added without deciding which it is.
"""
import json
from pathlib import Path

import pytest

from stapel_chat import attachments
from stapel_chat.activity import DEFAULT_TTL_S
from stapel_chat.conf import chat_settings

URL = "/chat/api/v1/capabilities"
REPO = Path(__file__).resolve().parent.parent

#: Axis -> the response field that serves it.
SERVED = {
    "CHAT_KINDS": "chat_kinds",
    "ATTACHMENTS": "attachments",
    "LOCATION_ATTACHMENTS": "location_attachments",
    "ATTACHMENT_TYPES": "attachment_types",
    "ATTACHMENT_METADATA": "attachment_metadata",
    "MAX_ATTACHMENTS": "max_attachments",
    "MAX_GROUP_PARTICIPANTS": "max_group_participants",
    "BLOCK_ENFORCEMENT": "blocks_enforced",
    "MAX_PREVIEW_B64_BYTES": "max_preview_b64_bytes",
    "MAX_BODY_LENGTH": "max_body_length",
    "EDIT_WINDOW_S": "edit_window_s",
    "ACTIVITY_STATES": "activity_states",
    "SUBJECT_TYPES": "subject_types",
    "MODERATION_TARGET_TYPE": "moderation_target_type",
    "DIRECT_MESSAGE_PUSH": "direct_message_push",
    "VIEWING_LEASE_S": "viewing_lease_s",
    "WORKSPACE_BOUNDARY": "workspace_boundary",
    "DISABLED_KINDS_READABLE": "disabled_kinds_readable",
}

#: Axes a client has no use for: providers, function names and timeouts.
SERVER_ONLY = {
    "SUBJECT_CARD_TIMEOUT_S": "how long the server waits for a card",
    "BLOCK_FUNCTION": "a server-side comm function name",
    "BLOCK_TIMEOUT_S": "how long the server waits for the block store",
    "DIRECT_MESSAGE_AUTHORIZER": "a server-side dotted path; a refusal is the same 403",
    "WORKSPACE_TIMEOUT_S": "how long the server waits for a membership answer",
    "EVENTS_CARRY_CONTENT": "what subscribers on the bus get; no client reads it",
    "SUPPORT_WORKSPACE_ID": "whose members operate support; an id, not for customers",
}


@pytest.fixture
def signed_in(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


def _get(client, **extra):
    r = client.get(URL, **extra)
    assert r.status_code == 200, r.content
    return r.json()


def test_every_axis_is_served_or_named_server_only():
    caps = json.loads((REPO / "docs" / "capabilities.json").read_text(encoding="utf-8"))
    axes = {a["key"] for a in caps["axes"]}
    assert axes == set(SERVED) | set(SERVER_ONLY)
    assert not set(SERVED) & set(SERVER_ONLY)


@pytest.mark.django_db
def test_anonymous_gets_the_modules_unauthenticated_answer(api_client):
    """The same answer every other chat route gives a caller with no
    credential (JWTCookieAuthentication declares no WWW-Authenticate, so DRF
    answers it as 403 ``not_authenticated``), and no capability in it."""
    r = api_client.get(URL)
    baseline = api_client.get("/chat/api/v1/conversations")
    assert r.status_code == baseline.status_code == 403
    assert r.json() == baseline.json()
    assert "chat_kinds" not in r.content.decode()


@pytest.mark.django_db
def test_a_bogus_credential_is_refused(api_client):
    r = api_client.get(URL, HTTP_AUTHORIZATION="Bearer not-a-token")
    assert r.status_code in (401, 403)


@pytest.mark.django_db
def test_any_signed_in_user_reads_the_defaults(signed_in):
    body = _get(signed_in)
    assert set(body) == set(SERVED.values())
    assert body["chat_kinds"] == ["direct", "group", "support"]
    assert body["attachments"] is True and body["location_attachments"] is False
    assert [t["name"] for t in body["attachment_types"]] == list(
        attachments.BUILTIN_ATTACHMENT_TYPES
    )
    image = body["attachment_types"][0]
    assert image == {
        "name": "image", "preview_kind": "blur", "media": True, "point": False,
        "fields": list(attachments.BUILTIN_ATTACHMENT_TYPES["image"]["fields"]),
    }
    assert body["attachment_metadata"] == "cdn"
    assert (body["max_attachments"], body["max_body_length"], body["edit_window_s"]) == (
        10, 4000, 0,
    )
    assert body["max_preview_b64_bytes"] == chat_settings.MAX_PREVIEW_B64_BYTES
    states = {s["name"]: s["ttl_s"] for s in body["activity_states"]}
    assert states["typing"] == DEFAULT_TTL_S and states["idle"] == 0
    assert body["subject_types"] == []


@pytest.mark.django_db
def test_it_answers_this_deployments_values(signed_in, settings):
    settings.STAPEL_CHAT = {
        "CHAT_KINDS": ["direct"],
        "LOCATION_ATTACHMENTS": True,
        "ATTACHMENT_TYPES": {
            "gif": None,
            "sticker": {"fields": ("mime", "pack_id"), "preview_kind": "blur", "media": True},
        },
        "ATTACHMENT_METADATA": "client",
        "MAX_ATTACHMENTS": 3,
        "MAX_BODY_LENGTH": 500,
        "EDIT_WINDOW_S": 900,
        "ACTIVITY_STATES": {"drawing": {"ttl_s": 12}, "idle": None},
        "SUBJECT_TYPES": {"listing": {"card_function": "classified.subject_cards"}},
        "MODERATION_TARGET_TYPE": "",
    }
    body = _get(signed_in)
    assert body["chat_kinds"] == ["direct"]
    assert body["location_attachments"] is True
    by_name = {t["name"]: t for t in body["attachment_types"]}
    assert "gif" not in by_name
    assert by_name["location"]["point"] is True and by_name["location"]["media"] is False
    assert by_name["sticker"]["fields"] == ["mime", "pack_id"]
    assert body["attachment_metadata"] == "client"
    assert (body["max_attachments"], body["max_body_length"], body["edit_window_s"]) == (
        3, 500, 900,
    )
    states = {s["name"]: s["ttl_s"] for s in body["activity_states"]}
    assert states["drawing"] == 12 and "idle" not in states
    assert body["subject_types"] == ["listing"]
    assert body["moderation_target_type"] == ""
    assert "classified.subject_cards" not in json.dumps(body)


@pytest.mark.django_db
def test_a_type_registered_at_runtime_is_served(signed_in):
    attachments.register_attachment_type(
        "sticker", {"fields": ("mime",), "preview_kind": "blur", "media": True}
    )
    try:
        names = [t["name"] for t in _get(signed_in)["attachment_types"]]
    finally:
        attachments.reset_attachment_types()
    assert "sticker" in names
