"""Byte sizes in the public contract are declared ``format: int64``.

An ``integer`` without a format is 32-bit to a typed client generator, and an
attachment over 2 GiB then fails the whole list of messages it is in. Fields are
found by a rule on their names, so a new byte size is checked without anyone
remembering this file.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OPENAPI = ("docs/schema.json", "docs/schema.v2.json")
#: The socket's wire contract declares none today; it is walked so that one added
#: there is found.
WIRE = "docs/wire.json"

_PAYLOADS = [
    "AttachmentResponse.bytes",
    "ChatCapabilitiesResponse.max_preview_b64_bytes",
]
EXPECTED = sorted(
    [f"{doc}:{field}" for doc in OPENAPI for field in _PAYLOADS]
    + [
        f"schemas/emits/{event}.json:{event}.attachments.bytes"
        for event in ("chat.message", "chat.message.edited")
    ]
)


def _is_byte_size(name):
    """``*_bytes``, ``bytes_*``, ``bytes``, ``size`` and ``*_size``."""
    return "bytes" in name.split("_") or name == "size" or name.endswith("_size")


def _is_integer(schema):
    kind = schema.get("type")
    return "integer" in (kind if isinstance(kind, list) else [kind])


def _integer_fields(node, owner):
    """``(owner.name, schema)`` for every integer property or parameter."""
    if isinstance(node, list):
        for item in node:
            yield from _integer_fields(item, owner)
        return
    if not isinstance(node, dict):
        return
    for name, schema in (node.get("properties") or {}).items():
        if _is_integer(schema):
            yield f"{owner}.{name}", schema
        yield from _integer_fields(schema, f"{owner}.{name}")
    if "in" in node and _is_integer(node.get("schema") or {}):
        yield f"{owner}.{node['name']}", node["schema"]
    for key, child in node.items():
        if key != "properties":
            yield from _integer_fields(child, owner)


def _roots():
    for doc in OPENAPI:
        spec = json.loads((ROOT / doc).read_text())
        for owner, node in [*spec["components"]["schemas"].items(), *spec["paths"].items()]:
            yield doc, owner, node
    for owner, node in json.loads((ROOT / WIRE).read_text()).items():
        yield WIRE, owner, node
    for path in sorted((ROOT / "schemas").rglob("*.json")):
        yield path.relative_to(ROOT).as_posix(), path.stem, json.loads(path.read_text())


def _contract_byte_sizes():
    found = {}
    for doc, owner, node in _roots():
        for field, schema in _integer_fields(node, owner):
            if _is_byte_size(field.rsplit(".", 1)[-1]):
                found[f"{doc}:{field}"] = schema
    return found


def test_every_byte_size_in_the_contract_is_int64():
    found = _contract_byte_sizes()
    assert found, "the name rule matched nothing: the walk is blind"
    assert sorted(found) == EXPECTED
    assert [k for k, v in found.items() if v.get("format") != "int64"] == []


def test_the_walk_reaches_the_wire_contract():
    assert any(
        field
        for doc, owner, node in _roots()
        if doc == WIRE
        for field in _integer_fields(node, owner)
    )
