"""A shared location: a map point carried as an attachment.

``type: "location"`` is the one builtin attachment that is not a CDN object.
It has no ``key`` and no ``href``; the point is ``lat`` / ``lon`` (stapel-geo's
names) with an optional ``accuracy_radius_m`` and ``title``. It exists only
when ``LOCATION_ATTACHMENTS`` is on, and every surface (REST, the socket, the
``chat.message_for_user``, the inbox row) carries the same keys.
"""
import json
import math
from pathlib import Path

import pytest
from channels.db import database_sync_to_async
from channels.testing.websocket import WebsocketCommunicator
from django.test import override_settings
from jsonschema import Draft202012Validator
from stapel_realtime import envelope as rt
from stapel_realtime.testing import StreamClient

from stapel_chat import services
from stapel_chat.attachments import (
    LOCATION_TYPE,
    InvalidAttachment,
    UnknownAttachmentType,
    attachment_type_names,
    normalize_attachment,
    reset_attachment_types,
)
from stapel_chat.consumers import ChatConsumer

pytestmark = pytest.mark.django_db

REPO = Path(__file__).resolve().parent.parent
ON = {"LOCATION_ATTACHMENTS": True}
POINT = {
    "type": "location",
    "lat": 52.520008,
    "lon": 13.404954,
    "accuracy_radius_m": 12.5,
    "title": "Alexanderplatz",
}
POINT_KEYS = ("lat", "lon", "accuracy_radius_m", "title")


@pytest.fixture(autouse=True)
def _clean_registry():
    reset_attachment_types()
    yield
    reset_attachment_types()


@pytest.fixture
def on(settings):
    settings.STAPEL_CHAT = dict(ON)


def _messages(client, conv):
    r = client.get(f"/chat/api/v1/conversations/{conv.id}/messages")
    assert r.status_code == 200, r.content
    return r.json()["items"]


# ── the axis ─────────────────────────────────────────────────────────────


class TestTheAxis:
    def test_off_by_default(self, settings):
        settings.STAPEL_CHAT = {}
        assert LOCATION_TYPE not in attachment_type_names()
        with pytest.raises(UnknownAttachmentType):
            normalize_attachment(dict(POINT))

    def test_on_adds_the_builtin(self, on):
        assert LOCATION_TYPE in attachment_type_names()

    def test_attachment_types_none_still_removes_it(self, settings):
        settings.STAPEL_CHAT = {**ON, "ATTACHMENT_TYPES": {"location": None}}
        assert LOCATION_TYPE not in attachment_type_names()

    def test_off_is_a_400_unknown_type_over_rest(self, settings, auth_client, user, other_user):
        settings.STAPEL_CHAT = {}
        conv = services.create_direct(owner=user, other_user_id=other_user.id)
        r = auth_client.post(
            f"/chat/api/v1/conversations/{conv.id}/messages",
            {"body": "", "attachments": [POINT]},
            format="json",
        )
        assert r.status_code == 400
        assert r.json()["localizable_error"] == "error.400.chat_unknown_attachment_type"

    def test_capabilities_carry_the_axis_and_no_false_claim(self):
        caps = json.loads((REPO / "docs" / "capabilities.json").read_text(encoding="utf-8"))
        text = json.dumps(caps)
        assert "LOCATION_ATTACHMENTS" in text
        assert "stickers, locations or contact cards adds them in configuration" not in text
        axis = _find_axis(caps, "LOCATION_ATTACHMENTS")
        assert axis is not None, "LOCATION_ATTACHMENTS is not an axis in capabilities.json"
        assert axis.get("default") is False


def _find_axis(node, name):
    if isinstance(node, dict):
        if node.get("key") == name or node.get("name") == name:
            return node
        for value in node.values():
            found = _find_axis(value, name)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_axis(value, name)
            if found is not None:
                return found
    return None


# ── normalization ────────────────────────────────────────────────────────


class TestNormalize:
    def test_a_point_is_accepted_with_every_base_field(self, on):
        out = normalize_attachment(dict(POINT))
        assert out["type"] == "location"
        assert out["key"] is None
        assert (out["lat"], out["lon"]) == (52.520008, 13.404954)
        assert out["accuracy_radius_m"] == 12.5
        assert out["title"] == "Alexanderplatz"
        assert out["meta_status"] == "ok" and out["meta_reason"] is None
        assert out["preview_kind"] is None and out["variants"] == []
        for field in ("mime", "bytes", "name", "ext", "width", "height", "duration_ms"):
            assert out[field] is None

    def test_only_lat_and_lon_are_required(self, on):
        out = normalize_attachment({"type": "location", "lat": 0, "lon": -180})
        assert (out["lat"], out["lon"]) == (0.0, -180.0)
        assert isinstance(out["lat"], float)
        assert out["accuracy_radius_m"] is None and out["title"] is None

    def test_the_edges_are_inclusive(self, on):
        for lat, lon in ((90, 180), (-90, -180)):
            out = normalize_attachment({"type": "location", "lat": lat, "lon": lon})
            assert (out["lat"], out["lon"]) == (float(lat), float(lon))

    def test_a_blank_title_is_null_and_a_title_is_trimmed(self, on):
        assert normalize_attachment({**POINT, "title": "   "})["title"] is None
        assert normalize_attachment({**POINT, "title": "  Cafe  "})["title"] == "Cafe"

    def test_sender_extras_are_dropped(self, on):
        out = normalize_attachment(
            {**POINT, "href": "https://evil.example/x", "poster_url": "https://x",
             "meta_status": "partial", "preview_kind": "blur", "extra": 1}
        )
        assert out.get("href") is None
        assert "extra" not in out
        assert out["poster_url"] is None
        assert out["meta_status"] == "ok"
        assert out["preview_kind"] is None

    @pytest.mark.parametrize(
        "patch",
        [
            {"lat": 90.0001},
            {"lat": -90.5},
            {"lon": 180.1},
            {"lon": -181},
            {"lat": math.nan},
            {"lon": math.inf},
            {"lat": -math.inf},
            {"lat": "52.5"},
            {"lat": None},
            {"lon": True},
            {"accuracy_radius_m": -1},
            {"accuracy_radius_m": math.nan},
            {"accuracy_radius_m": "10"},
            {"title": 7},
            {"title": "x" * 201},
            {"key": "file/abc"},
        ],
        ids=lambda p: next(iter(p)) + "=" + repr(next(iter(p.values())))[:12],
    )
    def test_out_of_range_non_finite_and_malformed_are_refused(self, on, patch):
        with pytest.raises(InvalidAttachment):
            normalize_attachment({**POINT, **patch})

    def test_a_non_string_type_is_refused_not_a_500(self, on):
        with pytest.raises(InvalidAttachment):
            normalize_attachment({"type": ["location"], "lat": 1, "lon": 2})

    def test_a_missing_coordinate_is_refused(self, on):
        with pytest.raises(InvalidAttachment):
            normalize_attachment({"type": "location", "lat": 1})

    def test_a_200_character_title_is_the_limit(self, on):
        assert len(normalize_attachment({**POINT, "title": "x" * 200})["title"]) == 200

    def test_a_host_point_type_gets_the_same_validation(self, settings):
        settings.STAPEL_CHAT = {
            "ATTACHMENT_TYPES": {"venue": {"fields": ("lat", "lon"), "point": True}}
        }
        assert normalize_attachment({"type": "venue", "lat": 1, "lon": 2})["key"] is None
        with pytest.raises(InvalidAttachment):
            normalize_attachment({"type": "venue", "lat": 91, "lon": 2})

    def test_out_of_range_is_the_standard_400_over_rest(self, on, auth_client, user, other_user):
        conv = services.create_direct(owner=user, other_user_id=other_user.id)
        r = auth_client.post(
            f"/chat/api/v1/conversations/{conv.id}/messages",
            {"body": "", "attachments": [{**POINT, "lat": 123}]},
            format="json",
        )
        assert r.status_code == 400
        assert r.json()["localizable_error"] == "error.400.chat_invalid_attachment"


# ── every surface carries the same keys ──────────────────────────────────


class TestSurfaces:
    def test_rest_send_and_history_carry_the_point(self, on, auth_client, user, other_user):
        conv = services.create_direct(owner=user, other_user_id=other_user.id)
        r = auth_client.post(
            f"/chat/api/v1/conversations/{conv.id}/messages",
            {"body": "", "attachments": [POINT]},
            format="json",
        )
        assert r.status_code == 201, r.content
        sent = r.json()["attachments"][0]
        listed = _messages(auth_client, conv)[-1]["attachments"][0]
        for item in (sent, listed):
            assert item["type"] == "location"
            assert item["key"] is None
            assert item["href"] is None
            assert {k: item[k] for k in POINT_KEYS} == {k: POINT[k] for k in POINT_KEYS}
        assert sent == listed

    def test_a_media_attachment_carries_null_point_fields_over_rest(
        self, on, auth_client, user, other_user
    ):
        conv = services.create_direct(owner=user, other_user_id=other_user.id)
        services.post_message(
            conversation=conv, sender=user, body="",
            attachments=[{"key": "file/abc", "type": "file"}],
        )
        item = _messages(auth_client, conv)[-1]["attachments"][0]
        assert item["key"] == "file/abc"
        assert all(item[k] is None for k in POINT_KEYS)

    def test_the_read_by_id_carries_the_point_and_the_action_does_not(
        self, on, user, other_user, captured_events
    ):
        conv = services.create_direct(owner=user, other_user_id=other_user.id)
        services.post_message(conversation=conv, sender=user, body="", attachments=[POINT])
        events = [e for e in captured_events if e.event_type == "chat.message"]
        assert events, "chat.message was not emitted"
        payload = events[-1].payload
        assert payload["attachment_count"] == 1
        assert not {"lat", "lon", "attachments"} & set(payload)
        read = services.message_for_user(payload["message_id"], other_user.id)
        item = read["message"]["attachments"][0]
        assert item["key"] is None and item["href"] is None
        assert {k: item[k] for k in POINT_KEYS} == {k: POINT[k] for k in POINT_KEYS}
        schema = json.loads(
            (REPO / "schemas" / "emits" / "chat.message.json").read_text(encoding="utf-8")
        )
        Draft202012Validator(schema).validate(payload)

    def test_the_point_is_not_a_moderation_media_ref(self, on, user, other_user):
        from stapel_chat.services import moderation_content

        conv = services.create_direct(owner=user, other_user_id=other_user.id)
        msg = services.post_message(
            conversation=conv, sender=user, body="",
            attachments=[POINT, {"key": "file/abc", "type": "file"}],
        )
        content = moderation_content(str(msg.id))
        assert content["media"] == ["file/abc"]

    def test_the_inbox_row_names_the_type(self, on, auth_client, user, other_user):
        conv = services.create_direct(owner=user, other_user_id=other_user.id)
        services.post_message(conversation=conv, sender=other_user, body="", attachments=[POINT])
        rows = auth_client.get("/chat/api/v1/conversations").json()["items"]
        last = next(r for r in rows if r["id"] == str(conv.id))["last_message"]
        assert last["attachment_types"] == ["location"]
        assert last["attachment_count"] == 1
        assert last["preview_reason"] == "attachment"


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_the_socket_carries_what_rest_carries():
    """A location sent over the socket arrives in the live frame with exactly
    the keys REST returns for the same attachment, and the frame validates
    against docs/wire.json's attachment item."""
    from django.contrib.auth import get_user_model
    from rest_framework.test import APIClient

    def _setup():
        User = get_user_model()
        a = User.objects.create_user(username="la", email="la@x.com", password="x")
        b = User.objects.create_user(username="lb", email="lb@x.com", password="x")
        return a, b, services.create_direct(owner=a, other_user_id=b.id)

    with override_settings(STAPEL_CHAT=dict(ON)):
        a, b, conv = await database_sync_to_async(_setup)()
        comm = WebsocketCommunicator(ChatConsumer.as_asgi(), f"/ws/chat/{conv.id}")
        comm.scope["url_route"] = {"kwargs": {"conversation_id": str(conv.id)}}
        comm.scope["user"] = a
        connected, code = await comm.connect()
        assert connected, code
        sock = StreamClient(comm)
        try:
            await sock.send(rt.HELLO, {"last_seq": 0})
            while (await sock.receive_raw(timeout=3)).type != rt.WELCOME:
                pass
            await sock.send("send", {"body": "", "attachments": [POINT], "client_msg_id": "loc-1"})
            while True:
                frame = await sock.receive_raw(timeout=3)
                if frame.type == rt.LIVE:
                    break
            live = frame.payload["attachments"][0]

            await sock.send(
                "send",
                {"body": "", "attachments": [{**POINT, "lon": 999}], "client_msg_id": "loc-2"},
            )
            while True:
                err = await sock.receive_raw(timeout=3)
                if err.type == rt.ERROR:
                    break
            assert err.payload["code"] == "invalid_attachment"
        finally:
            await comm.disconnect()

        def _rest():
            client = APIClient()
            client.force_authenticate(user=a)
            return _messages(client, conv)[-1]["attachments"][0]

        rest = await database_sync_to_async(_rest)()

    assert live == rest
    artifact = json.loads((REPO / "docs" / "wire.json").read_text(encoding="utf-8"))
    item_schema = _attachment_item(artifact)
    assert item_schema is not None
    Draft202012Validator(item_schema).validate(live)
    assert live["key"] is None and live["href"] is None


def _attachment_item(artifact):
    return artifact["$defs"]["message"]["properties"]["attachments"]["items"]


# ── the published REQUEST contract admits what the server accepts ────────


def _request_item_schemas():
    """The attachment item of REST SendMessageRequest (both OpenAPI files)
    and of the socket's client `send` payload (docs/wire.json)."""
    out = {}
    for name in ("schema.json", "schema.v2.json"):
        doc = json.loads((REPO / "docs" / name).read_text(encoding="utf-8"))
        props = doc["components"]["schemas"]["SendMessageRequest"]["properties"]
        out[name] = props["attachments"]["items"]
    wire_doc = json.loads((REPO / "docs" / "wire.json").read_text(encoding="utf-8"))
    out["wire.json"] = wire_doc["$defs"]["client.send"]["properties"]["attachments"]["items"]
    return out


def _variant_matches(schema, body):
    """Indexes of the oneOf variants ``body`` validates against."""
    return [
        i for i, variant in enumerate(schema["oneOf"])
        if Draft202012Validator(variant).is_valid(body)
    ]


class TestRequestContract:
    def test_every_request_schema_has_a_location_variant(self):
        for name, schema in _request_item_schemas().items():
            titles = [v.get("title") for v in schema["oneOf"]]
            assert "LocationAttachmentInput" in titles, name
            loc = schema["oneOf"][titles.index("LocationAttachmentInput")]
            assert loc["required"] == ["type", "lat", "lon"], name
            assert loc["properties"]["type"]["enum"] == ["location"], name
            assert "key" not in loc["properties"], name
            assert loc["additionalProperties"] is False, name

    @pytest.mark.parametrize(
        "body",
        [
            dict(POINT),
            {"type": "location", "lat": -90, "lon": 180},
            {"key": "file/abc", "type": "file", "name": "a.pdf"},
            {"key": "image/abc", "type": "image", "aspect": 1.5},
            "product/abc",
        ],
        ids=["location-full", "location-min", "keyed-file", "keyed-image", "bare-ref"],
    )
    def test_a_real_send_body_is_exactly_one_variant(self, body):
        for name, schema in _request_item_schemas().items():
            assert len(_variant_matches(schema, body)) == 1, (name, body)

    @pytest.mark.parametrize(
        "body",
        [
            {**POINT, "key": "file/abc"},
            {"type": "location", "lat": 91, "lon": 0},
            {"type": "location", "lon": 0},
            {**POINT, "title": "x" * 201},
            {"type": "image"},
        ],
        ids=["location-with-key", "lat-out-of-range", "no-lat", "long-title", "keyed-without-key"],
    )
    def test_a_body_the_server_refuses_matches_no_variant(self, body):
        for name, schema in _request_item_schemas().items():
            assert _variant_matches(schema, body) == [], (name, body)

    def test_the_socket_schema_takes_null_optionals(self):
        schema = _request_item_schemas()["wire.json"]
        body = {**POINT, "accuracy_radius_m": None, "title": None}
        assert len(_variant_matches(schema, body)) == 1

    def test_a_body_valid_against_the_schema_is_accepted_over_rest(
        self, on, auth_client, user, other_user
    ):
        conv = services.create_direct(owner=user, other_user_id=other_user.id)
        body = {"body": "", "attachments": [dict(POINT)]}
        schema = _request_item_schemas()["schema.json"]
        assert len(_variant_matches(schema, body["attachments"][0])) == 1
        r = auth_client.post(
            f"/chat/api/v1/conversations/{conv.id}/messages", body, format="json"
        )
        assert r.status_code == 201, r.content
