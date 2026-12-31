"""Whose file an attachment names, asked of stapel-cdn over comm.

Two questions, one source (``cdn.ownership``, stapel-cdn 0.31.0+):

* on a send, may this sender attach this ref (:func:`refused_ref`): their own
  upload, a public file the CDN provides for everybody, or a file whose owner
  shared it in this conversation;
* on a read, may a link to this ref be asked for on behalf of the message's
  readers (:func:`read_verdicts`). The caller has checked the reader first.

No answer is never a yes: a send raises :class:`OwnershipUnavailable`, a read
gets :data:`UNKNOWN` for that ref. A deployment that has no CDN at all
(:func:`cdn_configured`) has nobody to ask and nobody to sign a link: its sends
are not checked and its reads carry no links.
"""
from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

#: Refs per ``cdn.ownership`` call (the CDN's limit; cross-module is comm by
#: string name, so it is mirrored and not imported).
OWNERSHIP_BATCH_LIMIT = 100

#: Refs per lookup among a conversation's messages.
_SCAN_LIMIT = 50

#: Objects whose describe carries no signed link. Anything else, a visibility
#: this version does not know included, is private here.
_OPEN_VISIBILITIES = frozenset({"public", "protected"})

# What a read may do with one ref of one message. Several people may have
# uploaded the same bytes; the CDN describes the oldest copy unless the call
# names whose is meant (``owner_id``).
#: The message's author uploaded it, and theirs is the copy the CDN describes.
OWN = "own"
#: The author uploaded it after somebody else: theirs has to be named.
OWN_COPY = "own_copy"
#: Shared in the conversation by whoever uploaded it, or by the server.
GRANTED = "granted"
#: Not a private file and not known as the author's: described without consent.
OPEN = "open"
#: A private file nobody in the conversation is known to have shared.
WITHHELD = "withheld"
#: The CDN has no such file.
MISSING = "missing"
#: The CDN gave no answer.
UNKNOWN = "unknown"

#: Verdicts worth keeping for ``ATTACHMENT_URL_CACHE_S``.
_CACHED = frozenset({OWN, OWN_COPY, GRANTED, OPEN, WITHHELD})
_CACHE_PREFIX = "stapel_chat:attachment-verdict:v2:"

_NO_ANSWER = {"total": 0}


class OwnershipUnavailable(Exception):
    """``cdn.ownership`` gave no answer, or not a complete one."""


@dataclass(frozen=True)
class Holding:
    """The CDN's answer about one ref."""

    exists: bool
    owner_id: Optional[str]
    owned: bool
    shared: bool
    visibility: Optional[str]


def no_answer_total() -> int:
    """Sends refused because the CDN did not answer, since process start."""
    return _NO_ANSWER["total"]


#: The Functions by which a CDN would be known to this process.
_CDN_FUNCTIONS = ("cdn.ownership", "cdn.describe", "cdn.describe_many")

#: Transports whose wiring is on record here: the registry and FUNCTION_ROUTES.
_KNOWN_TRANSPORTS = frozenset({"inprocess", "http"})


def cdn_configured() -> bool:
    """Whether this deployment has a CDN, as far as its settings tell.

    ``False`` only when that is certain: none of the CDN's Functions is
    registered here or matched by ``FUNCTION_ROUTES``, and the transport is one
    that needs either. A bus or a custom transport does its own addressing, so
    there the answer is always ``True``. Nothing is called.
    """
    from stapel_core.comm import comm_setting, function_registry

    if str(comm_setting("FUNCTION_TRANSPORT", "inprocess") or "") not in _KNOWN_TRANSPORTS:
        return True
    routes = tuple(comm_setting("FUNCTION_ROUTES", {}) or {})
    registered = function_registry.names()
    return any(name in registered or name.startswith(routes) for name in _CDN_FUNCTIONS)


def _holding(item, *, named: bool) -> Optional[Holding]:
    """``item`` as a :class:`Holding`; ``None`` when it does not say enough."""
    if not isinstance(item, dict) or not isinstance(item.get("exists"), bool):
        return None
    if item["exists"]:
        if not isinstance(item.get("visibility"), str) or "owner_id" not in item:
            return None
        if named and not isinstance(item.get("owned"), bool):
            return None
    owner = item.get("owner_id")
    return Holding(
        exists=item["exists"],
        owner_id=None if owner is None else str(owner),
        owned=item.get("owned") is True,
        shared=item.get("shared") is True,
        visibility=item.get("visibility"),
    )


def ask(refs: Iterable[str], owner_id=None) -> dict[str, Holding]:
    """``{ref: Holding}``. A ref without a usable answer is left out."""
    refs = list(dict.fromkeys(refs))
    out: dict[str, Holding] = {}
    if not refs or not cdn_configured():
        return out
    from stapel_core.comm import call

    owner = None if owner_id is None else str(owner_id)
    for start in range(0, len(refs), OWNERSHIP_BATCH_LIMIT):
        page = refs[start:start + OWNERSHIP_BATCH_LIMIT]
        try:
            answer = call("cdn.ownership", {"refs": page, "owner_id": owner})
            items = {
                item.get("ref"): item for item in answer["items"] if isinstance(item, dict)
            }
        except Exception as exc:  # noqa: BLE001 - whatever failed, there is no answer
            logger.warning(
                "chat: cdn.ownership did not answer for %d ref(s) (%s)",
                len(page), type(exc).__name__,
            )
            continue
        for ref in page:
            holding = _holding(items.get(ref), named=owner is not None)
            if holding is not None:
                out[ref] = holding
    return out


def _ask_all(refs: Iterable[str], owner_id) -> dict[str, Holding]:
    refs = set(refs)
    answers = ask(refs, owner_id)
    if refs - answers.keys():
        raise OwnershipUnavailable(f"no answer for {len(refs - answers.keys())} ref(s)")
    return answers


# ── who shared a ref in a conversation ───────────────────────────────────


def is_server_line(sender_id, kind) -> bool:
    """A line the server wrote on nobody's behalf. No request can make one, so
    what it carries is the host's own decision."""
    from .models import MessageKind

    return sender_id is None and kind == MessageKind.SYSTEM


def _sharers(rows, refs: Iterable[str]) -> dict[str, tuple[set, bool]]:
    """``{ref: (sender ids, whether a server line carries it)}`` over the
    messages in ``rows``. The database narrows by text; the list decides."""
    from django.db.models import Q, TextField
    from django.db.models.functions import Cast

    refs = list(dict.fromkeys(refs))
    found: dict[str, tuple[set, bool]] = {ref: (set(), False) for ref in refs}
    for start in range(0, len(refs), _SCAN_LIMIT):
        page = set(refs[start:start + _SCAN_LIMIT])
        named = Q()
        for ref in page:
            named |= Q(attachments_text__contains=ref)
        carrying = (
            rows.annotate(attachments_text=Cast("attachments", TextField()))
            .filter(named)
            .order_by()
            .values_list("sender_id", "kind", "attachments")
        )
        for sender_id, kind, items in carrying.iterator(chunk_size=500):
            keys = {i.get("key") if isinstance(i, dict) else i for i in items or []
                    if isinstance(i, (dict, str))}
            for ref in page & keys:
                senders, server = found[ref]
                if sender_id is not None:
                    senders.add(str(sender_id))
                found[ref] = (senders, server or is_server_line(sender_id, kind))
    return found


# ── the send ─────────────────────────────────────────────────────────────


def _readable_rows(conversation, sender):
    """The live messages of ``conversation`` that ``sender`` can read now."""
    from . import services
    from .models import ConversationParticipant, Message

    participant = ConversationParticipant.objects.filter(
        conversation_id=conversation.pk, user_id=sender.pk
    ).first()
    if participant is None and not services.is_room(conversation):
        return Message.objects.none()
    return services.visible_messages(
        Message.objects.filter(
            conversation_id=conversation.pk,
            deleted_at__isnull=True, hidden_at__isnull=True,
        ),
        **services.history_bounds(participant, conversation),
    )


def refused_ref(refs: Iterable[str], *, sender, conversation=None) -> Optional[str]:
    """The first of ``refs`` that ``sender`` may not attach, or ``None``.

    Raises :class:`OwnershipUnavailable` when any of them has no answer.
    """
    return check_send(refs, sender=sender, conversation=conversation)[0]


def check_send(
    refs: Iterable[str], *, sender, conversation=None
) -> tuple[Optional[str], frozenset]:
    """``(refused, uploaded)``: :func:`refused_ref`, and which of ``refs``
    ``sender`` uploaded."""
    refs = list(dict.fromkeys(refs))
    try:
        answers = _ask_all(refs, sender.pk)
        foreign = [
            ref for ref, held in answers.items()
            if not (held.exists and (held.owned or held.shared))
        ]
        # Already here, from whoever uploaded it: a quote.
        here = [ref for ref in foreign if answers[ref].exists]
        if here and conversation is not None:
            sharers = _sharers(_readable_rows(conversation, sender), here)
            quoted = {ref for ref, (_, server) in sharers.items() if server}
            for owner, named in _by_sender(sharers, skip=quoted).items():
                held = _ask_all(named, owner)
                quoted |= {ref for ref in named if held[ref].owned}
            foreign = [ref for ref in foreign if ref not in quoted]
    except OwnershipUnavailable:
        _NO_ANSWER["total"] += 1
        raise
    refused = set(foreign)
    return (
        next((ref for ref in refs if ref in refused), None),
        frozenset(ref for ref, held in answers.items() if held.owned),
    )


def _by_sender(sharers, *, skip) -> dict[str, set]:
    out: dict[str, set] = defaultdict(set)
    for ref, (senders, _server) in sharers.items():
        if ref not in skip:
            for sender_id in senders:
                out[sender_id].add(ref)
    return out


# ── the read ─────────────────────────────────────────────────────────────


def read_verdicts(messages, refs_of) -> dict[tuple[str, str], str]:
    """``{(message id, ref): verdict}`` for a page of messages.

    ``refs_of`` maps ``str(message.pk)`` to the refs it carries. Costs one
    ``cdn.ownership`` call for a page whose authors attached their own uploads.
    An author is asked about by name where the CDN named another uploader or
    none: one call more per such author and 100 refs. Who shared a ref here is
    looked for only for private refs that leaves open. Verdicts are kept as long
    as the links are (``ATTACHMENT_URL_CACHE_S``).
    """
    out: dict[tuple[str, str], str] = {}
    open_keys: dict[tuple[str, str], object] = {}
    for message in messages:
        for ref in dict.fromkeys(refs_of.get(str(message.pk)) or ()):
            key = (str(message.pk), ref)
            if is_server_line(message.sender_id, message.kind):
                out[key] = GRANTED
            else:
                open_keys[key] = message
    kept = _cached(open_keys)
    out.update(kept)
    open_keys = {k: m for k, m in open_keys.items() if k not in kept}
    if not open_keys:
        return out

    answers = ask(ref for _, ref in open_keys)
    unproven: dict[tuple[str, str], object] = {}
    fresh: dict[tuple[str, str], str] = {}
    for key, message in open_keys.items():
        held = answers.get(key[1])
        if held is None:
            fresh[key] = UNKNOWN
        elif not held.exists:
            fresh[key] = MISSING
        elif message.sender_id is not None and held.owner_id == str(message.sender_id):
            fresh[key] = OWN
        elif held.visibility in _OPEN_VISIBILITIES and message.sender_id is None:
            fresh[key] = OPEN
        else:
            unproven[key] = message

    # Several people may have uploaded the same bytes and the answer names the
    # first of them, or nobody when that copy has no uploader (any more), so the
    # author is asked about by name.
    by_author: dict[str, set] = defaultdict(set)
    for (_, ref), message in unproven.items():
        if message.sender_id is not None:
            by_author[str(message.sender_id)].add(ref)
    own = {author: ask(refs, author) for author, refs in by_author.items()}
    unasked: dict[tuple[str, str], str] = {}
    for key, message in list(unproven.items()):
        held = own.get(str(message.sender_id), {}).get(key[1])
        if held is not None and held.owned:
            fresh[key] = OWN_COPY
        elif answers[key[1]].visibility in _OPEN_VISIBILITIES:
            # Without an answer about the author it is good for this read only.
            (unasked if held is None else fresh)[key] = OPEN
        elif held is None and message.sender_id is not None:
            fresh[key] = UNKNOWN
        else:
            continue
        del unproven[key]

    if unproven:
        fresh.update(_shared_verdicts(unproven))
    _keep(fresh, open_keys)
    out.update(fresh)
    out.update(unasked)
    return out


def _shared_verdicts(unproven) -> dict[tuple[str, str], str]:
    """Whether the uploader shared each ref in the message's conversation.

    A message a moderator moved counts in the room it came from and in the one
    it is in now, for itself and for the messages that quote it.
    """
    from django.db.models import Q

    from .models import Message

    origin = dict(
        Message.objects.filter(
            pk__in={m.moved_from_id for m in unproven.values() if m.moved_from_id}
        ).values_list("pk", "conversation_id")
    )
    refs_in: dict[object, set] = defaultdict(set)
    places: dict[tuple[str, str], set] = {}
    for key, message in unproven.items():
        places[key] = {message.conversation_id} | (
            {origin[message.moved_from_id]} if message.moved_from_id in origin else set()
        )
        for place in places[key]:
            refs_in[place].add(key[1])

    shared: set[tuple[object, str]] = set()
    unanswered: set[tuple[object, str]] = set()
    asked: dict[str, dict[str, Holding]] = {}
    for place, refs in refs_in.items():
        sharers = _sharers(
            Message.objects.filter(
                Q(conversation_id=place) | Q(moved_from__conversation_id=place),
                deleted_at__isnull=True,
            ),
            refs,
        )
        shared |= {(place, ref) for ref, (_, server) in sharers.items() if server}
        for owner, named in _by_sender(sharers, skip=()).items():
            known = asked.setdefault(owner, {})
            known.update(ask(named - known.keys(), owner))
            for ref in named:
                if ref not in known:
                    unanswered.add((place, ref))
                elif known[ref].owned:
                    shared.add((place, ref))
    out = {}
    for key, where in places.items():
        spots = {(place, key[1]) for place in where}
        if spots & shared:
            out[key] = GRANTED
        else:
            out[key] = UNKNOWN if spots & unanswered else WITHHELD
    return out


def _cache_key(message, ref: str) -> str:
    said = f"{message.conversation_id}|{message.sender_id}|{message.moved_from_id}|{ref}"
    return _CACHE_PREFIX + hashlib.sha256(said.encode("utf-8", "replace")).hexdigest()


def _cached(keys) -> dict[tuple[str, str], str]:
    from django.core.cache import cache

    from .attachments import _cache_seconds

    if not keys or not _cache_seconds():
        return {}
    names = {key: _cache_key(message, key[1]) for key, message in keys.items()}
    try:
        hits = cache.get_many(list(set(names.values())))
    except Exception:  # noqa: BLE001 - no cache, no hits
        return {}
    return {key: hits[n] for key, n in names.items() if hits.get(n) in _CACHED}


def _keep(verdicts, keys) -> None:
    from django.core.cache import cache

    from .attachments import _cache_seconds

    ttl = _cache_seconds()
    kept = {
        _cache_key(keys[key], key[1]): verdict
        for key, verdict in verdicts.items() if verdict in _CACHED
    }
    if not ttl or not kept:
        return
    try:
        cache.set_many(kept, ttl)
    except Exception:  # noqa: BLE001 - the next read asks again
        logger.debug("chat: attachment verdict cache unavailable", exc_info=True)


__all__ = [
    "GRANTED",
    "Holding",
    "MISSING",
    "OPEN",
    "OWN",
    "OWN_COPY",
    "OWNERSHIP_BATCH_LIMIT",
    "OwnershipUnavailable",
    "UNKNOWN",
    "WITHHELD",
    "ask",
    "cdn_configured",
    "check_send",
    "no_answer_total",
    "read_verdicts",
    "refused_ref",
]
