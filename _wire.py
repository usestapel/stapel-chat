"""stapel-chat socket wire contract emitter — ``docs/wire.json``.

The REST contract (``schema.json``) cannot describe the two WebSocket
consumers, and the socket is where this module's messages travel. This
renders the socket's contract from the code that serves it:

* payload shapes from :mod:`stapel_chat.wire` — the declarations every
  realtime builder builds through (:meth:`~stapel_chat.wire.Payload.build`
  refuses an undeclared key);
* signal types and their stream from :data:`stapel_chat.realtime.SIGNALS`;
* sockets, paths and consumers from ``routing.websocket_urlpatterns``;
* accepted client frames from each consumer's ``frame_handlers()``, the
  fields each one reads and the error codes each one can answer from the
  handlers' own source (checked against the declarations; a mismatch aborts
  emission);
* the envelope, protocol frames, close codes and handshake auth channels by
  reference to stapel-realtime and stapel-core, which own them.

Usage:
    python -m stapel_chat._wire --out docs        # part of `make contract`
"""
from __future__ import annotations

import argparse
import ast
import dataclasses
import inspect
import json
import sys
import textwrap
from pathlib import Path

ENVELOPE_FILE = "schemas/wire/envelope.v1.json"

#: This artifact's ``$id``, the base its ``#/$defs/...`` references resolve on.
WIRE_ID = "https://schemas.usestapel.dev/chat/wire.json"

#: Socket message field -> REST MessageResponse field, where they differ.
REST_RENAMES = {"message_id": "id"}

#: Protocol frames only a resumable stream sends.
JOURNAL_ONLY = frozenset({"replay", "replay_done", "live", "resync"})


class WireDrift(SystemExit):
    """The code and the declarations in stapel_chat.wire disagree."""


def _envelope_schema() -> dict:
    from importlib.resources import files

    return json.loads(
        files("stapel_realtime").joinpath(ENVELOPE_FILE).read_text(encoding="utf-8")
    )


def _env_ref(envelope_id: str, name: str) -> dict:
    return {"$ref": f"{envelope_id}#/$defs/{name}"}


# ── reading the handlers ────────────────────────────────────────────────


def _module_functions(module) -> dict[str, ast.FunctionDef]:
    tree = ast.parse(inspect.getsource(module))
    return {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}


def _keys_read(fn: ast.FunctionDef, param: str, funcs: dict, key_arg=None) -> set[str]:
    """Payload keys ``fn`` reads from its ``param`` dict, following module
    helpers that are handed the same dict."""
    keys: set[str] = set()
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "get"
            and isinstance(func.value, ast.Name)
            and func.value.id == param
            and node.args
        ):
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                keys.add(arg.value)
            elif isinstance(arg, ast.Name) and key_arg is not None and arg.id in key_arg:
                keys.add(key_arg[arg.id])
        elif isinstance(func, ast.Name) and func.id in funcs and node.args:
            first = node.args[0]
            if not (isinstance(first, ast.Name) and first.id == param):
                continue
            helper = funcs[func.id]
            helper_params = [a.arg for a in helper.args.args]
            bound = {
                helper_params[i]: a.value
                for i, a in enumerate(node.args)
                if i > 0 and i < len(helper_params)
                and isinstance(a, ast.Constant) and isinstance(a.value, str)
            }
            keys |= _keys_read(helper, helper_params[0], funcs, bound)
    return keys


def _raises_bad_field(fn: ast.FunctionDef, funcs: dict, seen=None) -> bool:
    seen = seen or set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Raise) and node.exc is not None:
            exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
            if isinstance(exc, ast.Name) and exc.id == "BadField":
                return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            if name in funcs and name not in seen:
                seen.add(name)
                if _raises_bad_field(funcs[name], funcs, seen):
                    return True
    return False


def _error_codes(fn: ast.FunctionDef, consumers, rt) -> set[str]:
    codes: set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and node.id.startswith("ERROR_"):
            codes.add(getattr(consumers, node.id))
        elif isinstance(node, ast.Attribute) and node.attr.startswith("ERROR_"):
            codes.add(getattr(rt, node.attr))
    return codes


def _handler_workers(method, funcs: dict) -> list[ast.FunctionDef]:
    """The module-level ``_do_*`` functions a frame handler runs."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
    names = {
        n.id for n in ast.walk(tree)
        if isinstance(n, ast.Name) and n.id.startswith("_do_")
    }
    return [funcs[n] for n in sorted(names)]


# ── the document ────────────────────────────────────────────────────────


def build() -> dict:
    from stapel_core.django.jwt import channels as jwt_channels
    from stapel_realtime import close_codes as cc
    from stapel_realtime import envelope as rt
    from stapel_realtime.consumers import ResumableStreamConsumer

    from stapel_chat import consumers, dto, realtime, routing, wire

    envelope = _envelope_schema()
    env_id = envelope["$id"]
    if envelope["properties"]["v"]["const"] != rt.WIRE_VERSION:
        raise WireDrift("stapel-realtime's envelope schema and envelope.py disagree on v")
    funcs = _module_functions(consumers)

    # ── sockets ──────────────────────────────────────────────────────────
    sockets: dict[str, dict] = {}
    client_frames: dict[str, dict] = {}
    server_on: dict[str, list[str]] = {}
    for pattern in routing.websocket_urlpatterns:
        cls = pattern.callback.consumer_class
        name = cls.stream_family
        resumable = issubclass(cls, ResumableStreamConsumer)
        handlers = cls().frame_handlers()
        if name == realtime.CONVERSATION:
            stream = realtime.conversation_stream("X")[:-1] + "<conversation_id>"
        else:
            stream = realtime.user_stream("X")[:-1] + "<user_id>"
        protocol = set(rt.SERVER_FRAME_TYPES)
        if not resumable:
            # Nothing revokes an inbox stream (revoke_participant targets the
            # conversation stream only), so an inbox socket is never kicked.
            protocol -= JOURNAL_ONLY | {rt.KICK}
        signals = sorted(t for t, (fam, _) in realtime.SIGNALS.items() if fam == name)
        server_types = sorted(protocol) + signals
        for t in server_types:
            server_on.setdefault(t, []).append(name)
        sockets[name] = {
            "path": str(pattern.pattern),
            "consumer": f"{cls.__module__}.{cls.__qualname__}",
            "stream": stream,
            "kind": "resumable" if resumable else "ephemeral",
            "client_frames": sorted(handlers),
            "server_frames": server_types,
        }
        for frame_type in sorted(handlers):
            entry = client_frames.setdefault(
                frame_type, {"sockets": [], "reauthorized": {}, "errors": set()}
            )
            entry["sockets"].append(name)
            reauth = frame_type == rt.HELLO or frame_type in cls.reauthorize_frames
            entry["reauthorized"][name] = reauth
            if reauth:
                entry["errors"].add(rt.ERROR_UNAUTHORIZED)
            if frame_type == rt.HELLO and resumable:
                entry["errors"].add(rt.ERROR_BAD_ENVELOPE)  # a non-integer last_seq
            if frame_type in rt.CLIENT_FRAME_TYPES:
                continue
            if frame_type not in wire.CLIENT_PAYLOADS:
                raise WireDrift(
                    f"{cls.__qualname__} accepts {frame_type!r}, which "
                    "stapel_chat.wire.CLIENT_PAYLOADS does not declare"
                )
            read: set[str] = set()
            for worker in _handler_workers(handlers[frame_type], funcs):
                read |= _keys_read(worker, _first_param_named(worker, "payload"), funcs)
                entry["errors"] |= _error_codes(worker, consumers, rt)
                if _raises_bad_field(worker, funcs):
                    entry["errors"].add(rt.ERROR_BAD_ENVELOPE)
            declared = set(wire.CLIENT_PAYLOADS[frame_type].names)
            if read != declared:
                raise WireDrift(
                    f"{frame_type!r}: the handler reads {sorted(read)}, "
                    f"stapel_chat.wire declares {sorted(declared)}"
                )
    undeclared = set(wire.CLIENT_PAYLOADS) - set(client_frames)
    if undeclared:
        raise WireDrift(f"declared client frames no consumer accepts: {sorted(undeclared)}")

    # ── $defs: every payload this module owns ────────────────────────────
    defs: dict[str, dict] = {
        "message": wire.MESSAGE.json_schema(),
        "reply_preview": wire.REPLY_PREVIEW.json_schema(),
    }
    for t, (_fam, payload) in sorted(realtime.SIGNALS.items()):
        if payload.name != t:
            raise WireDrift(f"signal {t!r} is built from the {payload.name!r} payload")
        defs[t] = payload.json_schema()
    for t, payload in sorted(wire.CLIENT_PAYLOADS.items()):
        defs[f"client.{t}"] = payload.json_schema()
    defs["error.send"] = wire.SEND_ERROR.json_schema()

    # ── client frames ────────────────────────────────────────────────────
    client_out: dict[str, dict] = {}
    for t in sorted(client_frames):
        entry = client_frames[t]
        if t == rt.HELLO:
            payload = _env_ref(env_id, "hello")
        elif t in rt.CLIENT_FRAME_TYPES:
            payload = {"type": "object", "description": "Empty."}
        else:
            payload = {"$ref": f"#/$defs/client.{t}"}
        client_out[t] = {
            "origin": "stapel-realtime" if t in rt.CLIENT_FRAME_TYPES else "chat",
            "sockets": entry["sockets"],
            "reauthorized": entry["reauthorized"],
            "payload": payload,
            "errors": sorted(entry["errors"]),
        }
    client_out[rt.PING]["description"] = "Client-initiated heartbeat; answered by pong."
    client_out[rt.PONG]["description"] = (
        "Answer to the server's ping; also renews the sender's presence lease."
    )
    client_out[rt.HELLO]["description"] = (
        "Subscribe. On the conversation socket last_seq is the highest "
        "ENVELOPE seq held (0 = full replay); the inbox ignores it."
    )

    # ── server frames ────────────────────────────────────────────────────
    server_out: dict[str, dict] = {}
    for t in sorted(server_on):
        if t in realtime.SIGNALS:
            family, _ = realtime.SIGNALS[t]
            server_out[t] = {
                "kind": "signal",
                "durable": False,
                "seq": False,
                "sockets": server_on[t],
                "payload": {"$ref": f"#/$defs/{t}"},
                "description": defs[t]["description"],
            }
            continue
        frame = {
            "kind": "journal" if t in (rt.REPLAY, rt.LIVE) else "protocol",
            "durable": t in (rt.REPLAY, rt.LIVE),
            "seq": t in (rt.REPLAY, rt.LIVE),
            "sockets": server_on[t],
            "origin": "stapel-realtime",
        }
        if t in (rt.REPLAY, rt.LIVE):
            frame["payload"] = {"$ref": "#/$defs/message"}
            frame["description"] = (
                "A message created, edited or deleted. Envelope seq = the "
                "message's rev_seq. "
                + ("Catch-up after hello." if t == rt.REPLAY else "Pushed after commit.")
            )
        elif t == rt.WELCOME:
            frame["payload"] = _env_ref(env_id, "welcome")
            frame["description"] = (
                "Answer to hello: {server_seq} on the conversation socket "
                "(the highest revision persisted), {ephemeral: true} on the inbox."
            )
        elif t == rt.KICK:
            frame["payload"] = _env_ref(env_id, "kick")
            frame["reasons"] = list(realtime.KICK_REASONS)
            frame["description"] = "Membership ended while connected; close 4410 follows."
        elif t == rt.ERROR:
            frame["payload"] = {
                "anyOf": [{"$ref": "#/$defs/error"}, {"$ref": "#/$defs/error.send"}]
            }
            frame["description"] = (
                "A refusal; the socket stays open unless a close follows. The "
                "envelope schema's error definition enumerates only the "
                "substrate's three codes, so this socket's error payload is "
                "defined here with every code it can carry. An error "
                "answering send carries client_msg_id."
            )
        elif t in (rt.PING, rt.PONG):
            frame["payload"] = {"type": "object", "description": "Empty."}
            frame["description"] = (
                "Heartbeat; answer with pong." if t == rt.PING else "Answer to the client's ping."
            )
        else:
            frame["payload"] = _env_ref(env_id, t)
        server_out[t] = frame

    # ── errors ───────────────────────────────────────────────────────────
    errors: dict[str, dict] = {}
    substrate = {rt.ERROR_BAD_ENVELOPE, rt.ERROR_BAD_TYPE, rt.ERROR_UNAUTHORIZED}
    chat_codes = {
        getattr(consumers, n) for n in dir(consumers) if n.startswith("ERROR_")
    }
    for code in sorted(substrate | chat_codes):
        errors[code] = {
            "origin": "stapel-realtime" if code in substrate else "chat",
            "answers": sorted(t for t, e in client_frames.items() if code in e["errors"]),
        }
    errors[rt.ERROR_BAD_ENVELOPE]["note"] = (
        "Also any frame that is not a v1 envelope; repeated, it closes 4400."
    )
    errors[rt.ERROR_BAD_TYPE]["answers"] = ["*"]
    errors[rt.ERROR_BAD_TYPE]["note"] = "A frame type this socket does not accept."
    unused = sorted(c for c in chat_codes if not errors[c]["answers"])
    if unused:
        raise WireDrift(f"error codes no handler can answer: {unused}")
    defs["error"] = {
        "title": "error",
        "description": "Any refusal on a chat socket; the substrate's shape with chat's codes added.",
        "type": "object",
        "properties": {
            "code": {"type": "string", "enum": sorted(errors), "description": "Machine code; see errors."},
            "message": {"type": "string", "description": "Log half; never shown to a person."},
        },
        "required": ["code", "message"],
        "additionalProperties": False,
    }
    defs["error.send"]["properties"]["code"]["enum"] = client_out["send"]["errors"]

    # ── close codes ──────────────────────────────────────────────────────
    codes = {**{code: name for name, code in wire.NEWER_CLOSE_CODES.items()}, **cc.CLOSE_CODE_NAMES}
    names = set(codes.values())
    if names != set(wire.CLOSE_MEANINGS):
        raise WireDrift(
            "stapel_realtime close codes and stapel_chat.wire.CLOSE_MEANINGS "
            f"disagree: {sorted(names ^ set(wire.CLOSE_MEANINGS))}"
        )
    close = {
        str(code): {
            "name": name,
            "terminal": code in cc.TERMINAL_CLOSE_CODES,
            "meaning": wire.CLOSE_MEANINGS[name],
        }
        for code, name in sorted(codes.items())
    }
    close["1011"] = {
        "name": "internal_error",
        "terminal": False,
        "meaning": "The membership check raised on an open socket; reconnect.",
    }

    # ── handshake auth ───────────────────────────────────────────────────
    forms = {
        jwt_channels.SOURCE_HEADER: "Authorization: Bearer <jwt> (non-browser clients).",
        jwt_channels.SOURCE_SUBPROTOCOL: (
            "Sec-WebSocket-Protocol: '<scheme>.<jwt>', or the pair "
            "['<scheme>', '<jwt>'] (browsers)."
        ),
        jwt_channels.SOURCE_QUERY: (
            f"?token=<jwt>. Deprecated; off wherever STAPEL_POSTURE is "
            f"declared unless {jwt_channels.QUERY_TOKEN_SETTING} turns it on."
        ),
        jwt_channels.SOURCE_COOKIE: (
            "The JWT cookie HTTP sets. Admitted only when Origin is on the "
            "allowlist; otherwise close 4403."
        ),
    }
    auth = {
        "owner": "stapel_core.django.jwt.channels",
        "order": "Tried in this order; an explicit credential wins over the cookie.",
        "channels": [
            {
                "source": source,
                "form": form,
                "origin_checked": source in jwt_channels.AMBIENT_SOURCES,
                **(
                    {"schemes": sorted(jwt_channels._SUBPROTOCOL_SCHEMES)}
                    if source == jwt_channels.SOURCE_SUBPROTOCOL else {}
                ),
            }
            for source, form in forms.items()
        ],
        "failure_close_code": jwt_channels.CLOSE_CODE_UNAUTHORIZED,
    }

    # ── where the socket message differs from REST ───────────────────────
    rest = [f.name for f in dataclasses.fields(dto.MessageResponse)]
    socket = list(wire.MESSAGE.names)
    mapped = {REST_RENAMES.get(n, n) for n in socket}
    rest_diff = {
        "rest_component": "MessageResponse",
        "renamed": dict(REST_RENAMES),
        "only_on_socket": sorted(n for n in socket if REST_RENAMES.get(n, n) not in set(rest)),
        "only_in_rest": sorted(set(rest) - mapped),
        "note": (
            "Socket timestamps are ISO 8601 strings like REST's. Every key is "
            "always present on the socket, null where nullable; REST omits "
            "nothing either."
        ),
    }

    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": WIRE_ID,
        "title": "stapel-chat socket wire",
        "description": (
            "Every frame on stapel-chat's two WebSocket consumers. Generated "
            "by `python -m stapel_chat._wire` from the code that builds and "
            "parses them; drift-gated by `make contract-check`. The envelope "
            "{v, type, stream, payload, seq} and the protocol frames are "
            "stapel-realtime's and referenced, not restated."
        ),
        "module": "chat",
        "version": _version(),
        "envelope": {
            "$ref": env_id,
            "package": "stapel-realtime",
            "file": ENVELOPE_FILE,
            "v": rt.WIRE_VERSION,
        },
        "sequences": dict(wire.SEQUENCES),
        "auth": auth,
        "sockets": sockets,
        "client_frames": client_out,
        "server_frames": server_out,
        "errors": errors,
        "close_codes": close,
        "rest_differences": rest_diff,
        "$defs": defs,
    }


def _first_param_named(fn: ast.FunctionDef, name: str) -> str:
    params = [a.arg for a in fn.args.args]
    if name not in params:
        raise WireDrift(f"{fn.name} takes no {name!r} parameter")
    return name


def _version() -> str:
    import tomllib

    pyproject = Path(__file__).resolve().parent / "pyproject.toml"
    return tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]


def render() -> str:
    return json.dumps(build(), indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="stapel-chat-wire",
        description="Emit docs/wire.json, the socket wire contract.",
    )
    parser.add_argument("--out", default="docs", help="Output directory (default: docs).")
    args = parser.parse_args(argv)

    from stapel_chat._codegen import _configure

    _configure()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    doc = render()
    (out / "wire.json").write_text(doc, encoding="utf-8")
    data = json.loads(doc)
    print(
        f"stapel-chat wire: {len(data['client_frames'])} client frames, "
        f"{len(data['server_frames'])} server frames, {len(data['errors'])} "
        f"error codes → {out}/wire.json",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
