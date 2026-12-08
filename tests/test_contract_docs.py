"""Every element of the profile-2 contract says what it is, in a whole sentence.

A native client generator turns ``docs/schema.v2.json`` into typed models and
calls, and turns each description into the doc comment on what it emits. It
counts what it cannot document, by these rules, and holds a ratchet on them:

* ``W-DOC-PARAM`` — an operation parameter (path, query, header) with no
  ``description``.
* ``W-DOC-PROPERTY`` — a property of an object component with no
  ``description``.
* ``W-DOC-TYPE`` — a component with no description (an enum's generated
  ``* `value` - Label`` lines do not count), plus each distinct inline enum of
  an operation parameter whose own schema carries none.

The counts here are the measured ones and only go down. The remaining
elements are stapel-core's anchor pagination: the ``direction`` enum and the
two page envelopes with their ``items``.

The other half is the description's TEXT. stapel-core's DTO docstring parser
keeps only the first physical line of an ``Attributes:`` entry, so an entry
that wraps reaches the schema cut off mid-sentence. Until that parser joins
continuation lines, the first line of a wrapped entry is a complete statement
on its own, and continuation lines only elaborate.
"""
import copy
import dataclasses
import json
import re
from itertools import product
from pathlib import Path

import pytest

DOCS = Path(__file__).resolve().parent.parent / "docs"

#: Measured on this release; lower it when a fix lands, never raise it.
RATCHET = {"W-DOC-PARAM": 0, "W-DOC-PROPERTY": 2, "W-DOC-TYPE": 3}

_ENUM_LINE = re.compile(r"^\* `([^`]*)` - (.*)$")
# stapel-core's Attributes parser (stapel_core.django.api.serializers).
_SECTION = re.compile(r"^\s{0,4}(Attributes|Members)\s*:")
_ATTR = re.compile(r"^\s{4,8}(\w+)\s*(?:\(.*?\))?\s*:\s*(.+)$")
# A description that stops on one of these stopped mid-sentence.
_DANGLING = re.compile(
    r"(,|—|-|\(|:|\b(a|an|the|or|and|of|to|for|with|when|while|than|is|are|"
    r"be|by|in|on|at|as|from|that|its|their|not|no|every))$"
)


def _doc(name):
    return json.loads((DOCS / name).read_text())


def _documented(text):
    if not text:
        return False
    prose = [ln for ln in text.splitlines() if not _ENUM_LINE.match(ln.strip())]
    return bool("\n".join(prose).strip())


def doc_diagnostics(schema) -> dict:
    """``{code: [where, …]}`` for the three documentation codes."""
    out = {code: [] for code in RATCHET}
    query_enums = {}
    for path, item in schema["paths"].items():
        for method, op in item.items():
            if not isinstance(op, dict):
                continue
            for param in op.get("parameters", []):
                where = f"{method.upper()} {path} {param['in']}:{param['name']}"
                if not (param.get("description") or "").strip():
                    out["W-DOC-PARAM"].append(where)
                ps = param.get("schema") or {}
                if "enum" in ps:
                    key = (param["name"], tuple(map(str, ps["enum"])))
                    query_enums.setdefault(key, []).append(_documented(ps.get("description")))
    for (name, _values), documented in sorted(query_enums.items()):
        if not any(documented):
            out["W-DOC-TYPE"].append(f"parameter enum {name}")
    for name, comp in schema["components"]["schemas"].items():
        if not _documented(comp.get("description")):
            out["W-DOC-TYPE"].append(name)
        for prop, spec in (comp.get("properties") or {}).items():
            if not (spec.get("description") or "").strip():
                out["W-DOC-PROPERTY"].append(f"{name}.{prop}")
    return out


def _descriptions(node, where="$"):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "description" and isinstance(value, str):
                yield where, value
            else:
                yield from _descriptions(value, f"{where}/{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _descriptions(value, f"{where}/{i}")


# ── the ratchet ─────────────────────────────────────────────────────────────


def test_undocumented_elements_hold_the_ratchet():
    found = doc_diagnostics(_doc("schema.v2.json"))
    counts = {code: len(items) for code, items in found.items()}
    assert counts == RATCHET, (
        "documentation ratchet moved — above it: document the element at its "
        "source (help text, OpenApiParameter description, DTO docstring); "
        "below it: lower RATCHET to the new count.\n"
        + json.dumps(found, indent=1)
    )


def test_inversion_one_removed_description_is_counted():
    schema = _doc("schema.v2.json")
    baseline = {c: len(v) for c, v in doc_diagnostics(schema).items()}

    broken = copy.deepcopy(schema)
    param = next(
        p for item in broken["paths"].values() for op in item.values()
        if isinstance(op, dict) for p in op.get("parameters", []) if p["in"] == "path"
    )
    del param["description"]
    assert len(doc_diagnostics(broken)["W-DOC-PARAM"]) == baseline["W-DOC-PARAM"] + 1

    broken = copy.deepcopy(schema)
    del broken["components"]["schemas"]["HideMessageRequest"]["properties"]["reason"]["description"]
    assert len(doc_diagnostics(broken)["W-DOC-PROPERTY"]) == baseline["W-DOC-PROPERTY"] + 1

    broken = copy.deepcopy(schema)
    for item in broken["paths"].values():
        for op in item.values():
            for p in op.get("parameters", []) if isinstance(op, dict) else ():
                if p["name"] == "membership":
                    del p["schema"]["description"]
    assert len(doc_diagnostics(broken)["W-DOC-TYPE"]) == baseline["W-DOC-TYPE"] + 1


# ── whole sentences ───────────────────────────────────────────────────────


def _dto_classes():
    from stapel_chat import dto

    return [
        obj for obj in vars(dto).values()
        if isinstance(obj, type) and dataclasses.is_dataclass(obj)
        and obj.__module__ == dto.__name__
    ]


def wrapped_entries_cut_mid_sentence(classes) -> list:
    """Wrapped ``Attributes:`` entries whose first line is not a whole sentence."""
    bad = []
    for cls in classes:
        lines = (cls.__doc__ or "").expandtabs(4).splitlines()
        in_section, current, first, wrapped = False, None, {}, set()
        for line in lines:
            if _SECTION.match(line):
                in_section = True
                continue
            if not in_section:
                continue
            m = _ATTR.match(line)
            if m:
                current = m.group(1)
                first[current] = m.group(2).rstrip()
            elif current and line.strip():
                wrapped.add(current)
        bad += [
            f"{cls.__name__}.{name}: …{first[name][-50:]}"
            for name in sorted(wrapped) if not first[name].endswith((".", "!", "?"))
        ]
    return bad


def test_wrapped_dto_attributes_start_with_a_whole_sentence():
    assert wrapped_entries_cut_mid_sentence(_dto_classes()) == []


def test_inversion_a_wrapped_entry_cut_mid_sentence_is_caught():
    @dataclasses.dataclass
    class Probe:
        state: str = "open"

    # Indented as a module-level class's docstring is, which is what the
    # parser reads.
    Probe.__doc__ = (
        "Probe.\n\n"
        "    Attributes:\n"
        "        state: ``open`` or ``closed`` (read-only for everyone). Always\n"
        "            ``open`` on an explicit thread.\n"
    )
    assert wrapped_entries_cut_mid_sentence([Probe]) == [
        "Probe.state: …n`` or ``closed`` (read-only for everyone). Always"
    ]


#: Cut by the same parser in stapel-core's own error envelope DTO, which this
#: module mounts but does not own. Listed exactly, so the day core's fix lands
#: this test fails and the list goes.
CORE_OWNED_CUT = {
    "schema.json": [],
    "schema.v2.json": [
        "$/components/schemas/StapelError/properties/error",
        "$/components/schemas/StapelError/properties/error_language",
    ],
}


@pytest.mark.parametrize("artifact", ["schema.json", "schema.v2.json"])
def test_no_description_stops_mid_sentence(artifact):
    bad = [
        where for where, text in _descriptions(_doc(artifact))
        if _DANGLING.search(text.rstrip())
    ]
    assert bad == CORE_OWNED_CUT[artifact]


def test_inversion_a_dangling_description_is_caught():
    schema = {"a": {"description": "Whether the user may post here now. False when a"}}
    assert [w for w, t in _descriptions(schema) if _DANGLING.search(t)] == ["$/a"]


# ── closed sets ───────────────────────────────────────────────────────────


def _enum_of(schema, component, prop):
    spec = schema["components"]["schemas"][component]["properties"][prop]
    (inner,) = spec["allOf"]
    return inner["enum"]


def test_preview_reason_declares_every_value_the_code_produces():
    from stapel_chat.models import MessageKind
    from stapel_chat.services import PREVIEW_REASONS, last_line_reason

    produced = {
        last_line_reason(kind=kind, body=body, deleted=deleted,
                         has_attachments=attached, hidden=hidden)
        for kind, body, deleted, attached, hidden in product(
            [MessageKind.TEXT, MessageKind.SYSTEM],
            ["", "words", "chat.room.closed:1"],
            [False, True], [False, True], [False, True],
        )
    }
    assert produced == set(PREVIEW_REASONS) | {None}
    for artifact in ("schema.json", "schema.v2.json"):
        assert _enum_of(_doc(artifact), "LastMessageResponse", "preview_reason") == [
            *PREVIEW_REASONS, None
        ]


def test_room_fields_declare_their_closed_sets():
    from stapel_chat.access import MODES
    from stapel_chat.models import RoomState

    for artifact in ("schema.json", "schema.v2.json"):
        schema = _doc(artifact)
        assert _enum_of(schema, "ConversationResponse", "access_mode") == ["", *MODES]
        assert _enum_of(schema, "ConversationResponse", "state") == list(RoomState.values)
        assert _enum_of(schema, "PatchedUpdateRoomRequest", "state") == [
            *RoomState.values, None
        ]
