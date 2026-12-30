"""``docs/wire.json`` against the sockets themselves, both directions.

``tests/test_contract.py`` proves the committed artifact equals a fresh
emission. That says nothing about whether the emission is TRUE — both sides
come from the same declarations. This file is the half that can disagree:

* statically, the frame types each consumer accepts, the signals and error
  codes the code can produce and the kick reasons it passes are compared with
  the artifact, exactly;
* at runtime, both consumers are driven through every client frame chat adds
  and every server frame either socket can send, and every frame that reaches
  a client is checked against the artifact: its type is listed for that
  socket, its envelope is stapel-realtime's, ``seq`` is present exactly on the
  frames the artifact says are durable, its payload validates against the
  declared schema (strict payloads: exactly the declared keys), and every
  listed server frame was seen. Every client payload key a handler reads is a
  declared field, and every declared field is read.
* every nullable field is seen both null and non-null, or is named in
  ``NULL_NOT_DRIVEN`` with the reason it cannot be, asserted exactly current.

Reads the COMMITTED artifact and never emits, so it runs on every interpreter.
"""
from __future__ import annotations

import ast
import json
import re
from collections import defaultdict
from importlib.resources import files
from pathlib import Path

import pytest
from channels.db import database_sync_to_async
from channels.testing.websocket import WebsocketCommunicator
from django.test import override_settings
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from stapel_realtime import envelope as rt
from stapel_realtime.testing import StreamClient

from stapel_chat import consumers, realtime, services, wire
from stapel_chat.consumers import ChatConsumer, ChatInboxConsumer

REPO = Path(__file__).resolve().parent.parent
ARTIFACT = json.loads((REPO / "docs" / "wire.json").read_text(encoding="utf-8"))
ENVELOPE = json.loads(
    files("stapel_realtime").joinpath(ARTIFACT["envelope"]["file"]).read_text(encoding="utf-8")
)
REGISTRY = Registry().with_resources(
    [
        (ENVELOPE["$id"], Resource.from_contents(ENVELOPE)),
        (ARTIFACT["$id"], Resource.from_contents(ARTIFACT)),
    ]
)
CONSUMERS = {cls.stream_family: cls for cls in (ChatConsumer, ChatInboxConsumer)}

#: Nullable fields no path in this module produces as null, and why.
NULL_NOT_DRIVEN = {
    ("chat.presence.changed", "last_seen_at"): (
        "the socket lifecycle always passes a time; null is presence.announce()'s "
        "default for a direct caller"
    ),
    ("chat.presence.changed", "online_until"): "same as last_seen_at",
    ("chat.conversation.cleared", "cleared_at"): (
        "clear_conversation always stamps now; the builder tolerates None"
    ),
}


def _validator(pointer: str) -> Draft202012Validator:
    return Draft202012Validator({"$ref": f"{ARTIFACT['$id']}#{pointer}"}, registry=REGISTRY)


def _envelope_validator() -> Draft202012Validator:
    return Draft202012Validator({"$ref": ENVELOPE["$id"]}, registry=REGISTRY)


# ── static: the artifact names exactly what the code can do ─────────────


def test_each_socket_lists_exactly_the_frames_its_consumer_accepts():
    for name, cls in CONSUMERS.items():
        accepted = set(cls().frame_handlers())
        assert set(ARTIFACT["sockets"][name]["client_frames"]) == accepted, name
    declared = {t for t, f in ARTIFACT["client_frames"].items() if f["origin"] == "chat"}
    assert declared == set(wire.CLIENT_PAYLOADS)


def test_every_signal_constant_is_a_declared_signal_and_listed():
    constants = {
        getattr(realtime, n) for n in dir(realtime) if n.startswith("SIGNAL_")
    }
    assert constants == set(realtime.SIGNALS)
    listed = {t for t, f in ARTIFACT["server_frames"].items() if f["kind"] == "signal"}
    assert listed == set(realtime.SIGNALS)


def _package_sources():
    for path in sorted(REPO.glob("*.py")):
        if path.name.startswith("_wire") or path.name == "conftest.py":
            continue
        yield path, ast.parse(path.read_text(encoding="utf-8"))


def test_nothing_reaches_a_socket_around_the_declarations():
    """Only realtime.py talks to the transport, and inside it only ``_emit``
    sends a signal and only ``broadcast_message`` a journal frame — so no
    payload can be built anywhere the declarations do not see."""
    senders = {"signal": set(), "_signal": set(), "deliver_frame": set(), "_deliver_frame": set()}
    for path, tree in _package_sources():
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    if node.func.id in senders:
                        senders[node.func.id].add(f"{path.name}:{fn.name}")
    assert senders == {
        "signal": {"realtime.py:_signal"},
        "_signal": {"realtime.py:_emit"},
        "deliver_frame": {"realtime.py:_deliver_frame"},
        "_deliver_frame": {"realtime.py:broadcast_message"},
    }


def test_error_codes_are_exactly_the_ones_the_code_can_send():
    chat = {getattr(consumers, n) for n in dir(consumers) if n.startswith("ERROR_")}
    substrate = {rt.ERROR_BAD_ENVELOPE, rt.ERROR_BAD_TYPE, rt.ERROR_UNAUTHORIZED}
    assert set(ARTIFACT["errors"]) == chat | substrate


def test_kick_reasons_are_the_constants_every_revoke_passes():
    assert ARTIFACT["server_frames"]["kick"]["reasons"] == list(realtime.KICK_REASONS)
    for path, tree in _package_sources():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            callee = getattr(node.func, "attr", getattr(node.func, "id", None))
            if callee != "revoke_participant":
                continue
            for kw in node.keywords:
                if kw.arg == "reason":
                    value = kw.value
                    assert isinstance(value, ast.Attribute) and value.attr.startswith("KICK_"), (
                        f"{path.name}:{node.lineno} passes a kick reason that "
                        "is not a realtime.KICK_* constant"
                    )


def test_close_codes_are_the_substrates():
    from stapel_realtime.close_codes import CLOSE_CODE_NAMES, TERMINAL_CLOSE_CODES

    listed = {int(c): v for c, v in ARTIFACT["close_codes"].items() if c != "1011"}
    newer = {code: name for name, code in wire.NEWER_CLOSE_CODES.items()}
    assert {c: v["name"] for c, v in listed.items()} == {**newer, **CLOSE_CODE_NAMES}
    assert {c for c, v in listed.items() if v["terminal"]} == set(TERMINAL_CLOSE_CODES)


def test_the_socket_message_differs_from_rest_only_by_the_named_rename():
    diff = ARTIFACT["rest_differences"]
    assert diff["only_on_socket"] == [] and diff["only_in_rest"] == [], diff


# ── runtime: drive both sockets, check every frame ──────────────────────


class _Reads(dict):
    """A frame payload that remembers which keys the handler read."""

    def __init__(self, *args, sink: set, **kwargs):
        super().__init__(*args, **kwargs)
        self._sink = sink

    def get(self, key, default=None):
        self._sink.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self._sink.add(key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self._sink.add(key)
        return super().__contains__(key)


@pytest.fixture
def tap(monkeypatch):
    sent: list[tuple[str, dict]] = []
    reads: dict[str, set] = defaultdict(set)
    for cls in CONSUMERS.values():
        original_send = cls.send_json
        original_receive = cls.receive_json

        async def send_json(self, content, close=False, _orig=original_send):
            sent.append((self.stream_family, json.loads(json.dumps(content))))
            return await _orig(self, content, close=close)

        async def receive_json(self, content, _orig=original_receive, **kwargs):
            if isinstance(content, dict) and isinstance(content.get("payload"), dict):
                content = dict(content)
                content["payload"] = _Reads(
                    content["payload"], sink=reads[str(content.get("type"))]
                )
            return await _orig(self, content, **kwargs)

        monkeypatch.setattr(cls, "send_json", send_json)
        monkeypatch.setattr(cls, "receive_json", receive_json)
    return sent, reads


def _users():
    from django.contrib.auth import get_user_model

    User = get_user_model()
    a = User.objects.create_user(username="wa", email="wa@x.com", password="x")
    b = User.objects.create_user(username="wb", email="wb@x.com", password="x")
    conv = services.create_direct(owner=a, other_user_id=b.id)
    return a, b, conv


async def _open(cls, user, conv_id=None):
    path = f"/ws/chat/{conv_id}" if conv_id else "/ws/chat/inbox"
    comm = WebsocketCommunicator(cls.as_asgi(), path)
    comm.scope["url_route"] = {"kwargs": {"conversation_id": str(conv_id)} if conv_id else {}}
    comm.scope["user"] = user
    connected, code = await comm.connect()
    assert connected, code
    return StreamClient(comm)


async def _until(sock, frame_type, timeout=3):
    while True:
        frame = await sock.receive_raw(timeout=timeout)
        if frame.type == frame_type:
            return frame


async def _hello(sock, last_seq=None):
    await sock.send(rt.HELLO, {} if last_seq is None else {"last_seq": last_seq})
    return await _until(sock, rt.WELCOME)


async def _drive():
    """Every client frame chat adds, and every server frame both sockets send."""
    a, b, conv = await database_sync_to_async(_users)()
    a_conv = await _open(ChatConsumer, a, conv.id)
    await _hello(a_conv, 0)
    a_inbox = await _open(ChatInboxConsumer, a)
    await _hello(a_inbox)
    await a_inbox.send(rt.PING, {})
    await _until(a_inbox, rt.PONG)
    await a_inbox.send("send", {"body": "the inbox is read-only"})
    assert (await _until(a_inbox, rt.ERROR)).payload["code"] == rt.ERROR_BAD_TYPE
    b_conv = await _open(ChatConsumer, b, conv.id)  # presence: b online
    await _hello(b_conv, 0)

    await a_conv.send("send", {"body": "hi", "client_msg_id": "c-1"})
    first = await _until(a_conv, rt.LIVE)
    await a_conv.send("send", {"body": "re", "reply_to": first.payload["message_id"]})
    await _until(a_conv, rt.LIVE)
    await a_conv.send("send", {"body": "", "client_msg_id": "c-empty"})
    refused = await _until(a_conv, rt.ERROR)
    assert refused.payload == {
        "code": "empty",
        "message": refused.payload["message"],
        "client_msg_id": "c-empty",
    }
    await a_conv.send("send", {"body": "x", "reply_to": 7})
    malformed = await _until(a_conv, rt.ERROR)
    assert malformed.payload["code"] == rt.ERROR_BAD_ENVELOPE
    assert malformed.payload["client_msg_id"] is None
    await a_conv.send("edit", {"message_id": first.payload["message_id"], "body": "hi!"})
    await _until(a_conv, rt.LIVE)
    await a_conv.send("delete", {"message_id": first.payload["message_id"]})
    await _until(a_conv, rt.LIVE)
    await a_conv.send("read", {"upto_seq": 2})
    await _until(a_conv, realtime.SIGNAL_READ)
    await a_conv.send("delivered", {"upto_seq": 2})
    await _until(a_conv, realtime.SIGNAL_DELIVERED)
    await a_conv.send("viewing", {"active": True})
    await a_conv.send("viewing", {"active": False})
    await a_conv.send("activity", {"state": "typing"})
    await _until(a_conv, realtime.SIGNAL_ACTIVITY)
    await a_conv.send("activity", {"state": "levitating"})
    assert (await _until(a_conv, rt.ERROR)).payload["code"] == "unknown_activity"
    await a_conv.send(rt.PING, {})
    await _until(a_conv, rt.PONG)
    await a_conv.send("hologram", {})
    assert (await _until(a_conv, rt.ERROR)).payload["code"] == rt.ERROR_BAD_TYPE

    # A message nobody keyed, with an attachment, from the other side.
    await database_sync_to_async(services.post_message)(
        conversation=conv, sender=b, body="", attachments=[{"key": "file/x", "type": "file"}]
    )
    await _until(a_conv, rt.LIVE)

    # Quotes: of a picture (a thumbnail) and of a system line (no author).
    picture = await database_sync_to_async(services.post_message)(
        conversation=conv, sender=b, body="",
        attachments=[{"key": f"image/{'ab' * 32}", "type": "image", "aspect": 1.5}],
    )
    await _until(a_conv, rt.LIVE)
    await a_conv.send("send", {"body": "nice", "reply_to": str(picture.pk)})
    await _until(a_conv, rt.LIVE)
    line = await database_sync_to_async(services.post_system_message)(conv.pk, "chat.marker")
    await _until(a_conv, rt.LIVE)
    await a_conv.send("send", {"body": "noted", "reply_to": str(line.pk)})
    await _until(a_conv, rt.LIVE)
    await database_sync_to_async(services.clear_conversation)(conversation=conv, user=a)
    await _until(a_inbox, realtime.SIGNAL_CLEARED)

    # Catch-up, and a gap too wide to replay.
    replayer = await _open(ChatConsumer, a, conv.id)
    await _hello(replayer, 0)
    await _until(replayer, rt.REPLAY_DONE)
    await replayer.close()
    with override_settings(STAPEL_REALTIME={"MAX_REPLAY": 1, "ALLOWED_ORIGINS": []}):
        gap = await _open(ChatConsumer, a, conv.id)
        await _hello(gap, 0)
        await _until(gap, rt.RESYNC)
        await gap.close()

    # The server's heartbeat, answered.
    with override_settings(
        STAPEL_REALTIME={"HEARTBEAT_S": 0.05, "HEARTBEAT_TIMEOUT_S": 5, "ALLOWED_ORIGINS": []}
    ):
        for beat in (await _open(ChatInboxConsumer, a), await _open(ChatConsumer, a, conv.id)):
            await _until(beat, rt.PING)
            await beat.send(rt.PONG, {})
            await beat.close()

    # A room closed by its manager: the card on both sockets, and a send
    # into it refused.
    room = await database_sync_to_async(services.create_room)(
        scope_key="", title="Roads", creator=a
    )
    a_room = await _open(ChatConsumer, a, room.id)
    await _hello(a_room, 0)
    await database_sync_to_async(services.update_room)(
        conversation=room, actor=a, changes={"state": "closed"}
    )
    await _until(a_room, realtime.SIGNAL_ROOM_UPDATED)
    await _until(a_inbox, realtime.SIGNAL_INBOX_ROOM_UPDATED)
    await a_room.send("send", {"body": "too late", "client_msg_id": "c-closed"})
    assert (await _until(a_room, rt.ERROR)).payload["code"] == "room_closed"

    # A message moved out of the conversation the socket watches: the
    # tombstone it leaves names its copy; then a hidden one, and its author's
    # refused edit.
    other_room = await database_sync_to_async(services.create_room)(
        scope_key="", title="Elsewhere", creator=a
    )
    line = await database_sync_to_async(services.post_message)(
        conversation=conv, sender=a, body="wrong thread"
    )
    await _until(a_conv, rt.LIVE)
    conv_room = await database_sync_to_async(services.create_room)(
        scope_key="", title="Source", creator=a
    )
    src = await _open(ChatConsumer, a, conv_room.id)
    await _hello(src, 0)
    moved = await database_sync_to_async(services.post_message)(
        conversation=conv_room, sender=a, body="move me"
    )
    await _until(src, rt.LIVE)
    await database_sync_to_async(services.move_message)(
        message=moved, target=other_room, actor=a
    )
    tomb = await _until(src, rt.LIVE)
    assert tomb.payload["moved_to"]
    await database_sync_to_async(services.hide_message)(message=line, actor=a)
    hidden = await _until(a_conv, rt.LIVE)
    assert hidden.payload["hidden"] is True and hidden.payload["body"] == ""
    await a_conv.send("edit", {"message_id": str(line.pk), "body": "clean"})
    assert (await _until(a_conv, rt.ERROR)).payload["code"] == "hidden"
    await src.drain(timeout=0.3)
    await src.close()
    await a_room.drain(timeout=0.3)
    await a_room.close()

    # b goes away (presence offline), comes back, then leaves: a system line
    # (sender null), and a kick followed by close 4410 for b.
    await b_conv.close()
    offline = await _until(a_conv, realtime.SIGNAL_PRESENCE)
    while offline.payload["online"]:
        offline = await _until(a_conv, realtime.SIGNAL_PRESENCE)
    b_conv = await _open(ChatConsumer, b, conv.id)
    await _hello(b_conv, 0)
    await database_sync_to_async(services.leave_conversation)(conversation=conv, user=b)
    kick = await _until(b_conv, rt.KICK)
    assert kick.payload["reason"] == realtime.KICK_LEFT
    assert await b_conv.wait_closed() == 4410
    for sock in (a_conv, a_inbox):
        await sock.drain(timeout=0.3)
        await sock.close()


def _stream_pattern(socket: str) -> re.Pattern:
    template = ARTIFACT["sockets"][socket]["stream"]
    return re.compile("^" + re.sub(r"<[^>]+>", "[^:]+", template) + "$")


def _payload_def(frame_type: str, payload: dict) -> list[tuple[str, dict]]:
    """(def name, payload) pairs a frame carries, nested message included."""
    def message(p):
        out = [("message", p)]
        if p.get("reply_preview") is not None:
            out.append(("reply_preview", p["reply_preview"]))
        return out

    if frame_type in (rt.LIVE, rt.REPLAY):
        return message(payload)
    if frame_type in realtime.SIGNALS:
        out = [(frame_type, payload)]
        if frame_type == realtime.SIGNAL_INBOX:
            out.extend(message(payload["message"]))
        return out
    if frame_type == rt.ERROR:
        return [("error.send" if "client_msg_id" in payload else "error", payload)]
    return []


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_every_frame_on_both_sockets_is_the_artifacts(tap):
    sent, reads = tap
    await _drive()

    envelope = _envelope_validator()
    seen_types: dict[str, set] = defaultdict(set)
    nulls: dict[tuple[str, str], set] = defaultdict(set)
    problems: list[str] = []
    for socket, frame in sent:
        t = frame["type"]
        seen_types[socket].add(t)
        for err in envelope.iter_errors(frame):
            problems.append(f"{socket} {t}: envelope: {err.message}")
        if t not in ARTIFACT["sockets"][socket]["server_frames"]:
            problems.append(f"{socket} sent {t!r}, which the artifact does not list for it")
            continue
        spec = ARTIFACT["server_frames"][t]
        if ("seq" in frame) != spec["seq"]:
            problems.append(f"{t}: seq present={'seq' in frame}, artifact says {spec['seq']}")
        if not _stream_pattern(socket).match(frame.get("stream", "")):
            problems.append(f"{t}: stream {frame.get('stream')!r} is not {socket}'s")
        for err in _validator(f"/server_frames/{t}/payload").iter_errors(frame["payload"]):
            problems.append(f"{socket} {t}: {err.json_path}: {err.message}")
        for name, payload in _payload_def(t, frame["payload"]):
            for key, value in payload.items():
                nulls[(name, key)].add(value is None)
    assert not problems, "\n".join(problems)

    # The reverse: every frame the artifact lists for a socket was sent on it.
    for socket, spec in ARTIFACT["sockets"].items():
        missing = set(spec["server_frames"]) - seen_types[socket]
        assert not missing, f"{socket}: listed but never sent: {sorted(missing)}"

    # Every declared client field is read, and nothing undeclared is.
    for t, payload in wire.CLIENT_PAYLOADS.items():
        assert reads[t] == set(payload.names), (t, sorted(reads[t]))

    # Nullability: each nullable field seen both ways, or excused by name.
    unexplained, stale = [], []
    for name, schema in ARTIFACT["$defs"].items():
        if name.startswith("client."):
            continue
        for key, prop in schema["properties"].items():
            types = prop.get("type")
            nullable = (isinstance(types, list) and "null" in types) or "anyOf" in prop
            seen = nulls.get((name, key), set())
            if not seen:
                unexplained.append(f"{name}.{key}: never observed")
                continue
            if nullable and True not in seen and (name, key) not in NULL_NOT_DRIVEN:
                unexplained.append(f"{name}.{key}: nullable, never observed null")
            if nullable and False not in seen:
                unexplained.append(f"{name}.{key}: nullable, never observed with a value")
            if (name, key) in NULL_NOT_DRIVEN and True in seen:
                stale.append(f"{name}.{key}: excused in NULL_NOT_DRIVEN but observed null")
    assert not unexplained, "\n".join(unexplained)
    assert not stale, "\n".join(stale)
