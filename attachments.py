"""The attachment type registry, and the render metadata a UI needs up front.

**stapel-cdn owns this metadata; this module consumes it.** Since stapel-cdn
0.16.0 the whole snapshot — aspect, byte size, the 16px WebP preview, the video
poster, the voice waveform, and a *named reason* whenever one of them is
absent — arrives from one comm call. Nothing here re-derives any of it:
transcoding a preview or measuring a duration is the CDN's job, and a second
implementation would be a second answer to "how big is this picture".

One vocabulary, not two
-----------------------
The attachment ``type`` names are **the CDN's ``kind`` names**: ``image``,
``gif``, ``video``, ``audio``, ``file``, plus whatever a host registers in
both. They were briefly allowed to drift (chat said ``voice`` where the CDN
said ``audio``) and that is precisely the seam defect this fleet keeps paying
for — two names for one thing, agreeing by comment. They agree by construction
now, and a test asserts it.

**The registry is OPEN**, merge-over-builtins: builtins <- ``STAPEL_CHAT
["ATTACHMENT_TYPES"]`` <- :func:`register_attachment_type`, later wins, a value
of ``None`` REMOVES a type. The CDN's ``MEDIA_KINDS`` is the same shape, so a
host adds stickers to both with two dict literals and no fork.

The preview pair
----------------
``preview_b64`` is the bytes; ``preview_kind`` is what they depict — ``blur``
(a 16px LQIP), ``poster`` (a video frame), ``waveform`` (an amplitude strip) or
``null`` (a document: there is nothing to show but an icon). They are **two
fields on purpose**. ``preview_kind`` is known from the type alone, so a client
knows what shape of placeholder to reserve *before* the preview exists —
which is the entire point of not jumping the layout. Collapsing them into one
nullable field throws that away.

Degradation is data, never an exception
---------------------------------------
``meta_status`` (``ok`` / ``partial`` / ``missing``) and ``meta_reason`` travel
with every attachment, so a client can tell "still generating" from "this
deployment has no ffmpeg" and draw the right placeholder for each. In the same
spirit, a ref the CDN cannot resolve comes back in ``missing`` rather than
raising: a message with one dead attachment still renders the other nine.
``duration_ms`` is ``null`` when unmeasured and never ``0`` — a zero-length
voice message and an unmeasured one are different facts.

The bytes never travel through this module (models.py: no file storage). An
attachment is an opaque CDN ref plus the snapshot the CDN computed for it.

A shared location is the one builtin that is not a CDN object
(``LOCATION_ATTACHMENTS``, off by default): ``type: "location"``, ``key``
null, and the point itself in ``lat`` / ``lon`` (stapel-geo's names), with
optional ``accuracy_radius_m`` and ``title``.
"""
from __future__ import annotations

import logging
import math
import mimetypes
import os
from typing import Optional

logger = logging.getLogger(__name__)

#: Every normalized attachment carries these keys, ``None`` where unknown, so
#: a client never has to test for their presence. Type-specific keys beyond
#: this set are declared by the registry entry's ``fields``.
BASE_FIELDS = (
    "key",
    "type",
    "mime",
    "bytes",
    "name",
    "ext",
    "width",
    "height",
    "aspect",
    "square",
    "animated",
    "duration_ms",
    "preview_b64",
    "preview_kind",
    "poster_url",
    "meta_status",
    "meta_reason",
    "variants",
)

#: Builtin attachment types — **the same names as stapel-cdn's builtin media
#: kinds** (``stapel_cdn.kinds.BUILTIN_MEDIA_KINDS``), because they name the
#: same thing and two names for one thing is how seams rot.
#:
#: ``fields`` is what a UI may *expect* populated for this type — a rendering
#: contract, not a validation rule: the CDN generates previews asynchronously,
#: so an image whose ``preview_b64`` is not ready yet must still be sendable
#: (it arrives with ``meta_status: "partial"`` and a named reason).
#: ``preview_kind`` is what this type's ``preview_b64`` will depict, known
#: from the type alone so a client can reserve the right placeholder before
#: any preview exists. ``media`` marks the types whose ref resolves to a CDN
#: asset worth describing.
BUILTIN_ATTACHMENT_TYPES: dict[str, Optional[dict]] = {
    "image": {
        "fields": (
            "mime", "bytes", "width", "height", "aspect", "square",
            "preview_b64", "variants",
        ),
        "preview_kind": "blur",
        "media": True,
    },
    # A GIF is an image on the wire and an animation on the screen; it gets
    # its own type so a client can offer a play affordance without sniffing
    # mime. `animated` is true for it in the CDN's registry too.
    "gif": {
        "fields": (
            "mime", "bytes", "width", "height", "aspect", "animated",
            "preview_b64", "variants",
        ),
        "preview_kind": "blur",
        "media": True,
    },
    "video": {
        "fields": (
            "mime", "bytes", "width", "height", "aspect", "duration_ms",
            "preview_b64", "poster_url", "variants",
        ),
        "preview_kind": "poster",
        "media": True,
    },
    # A voice message. Its `preview_b64` is a rendered waveform IMAGE — the
    # client paints one <img>, not a canvas loop over a float array. Named
    # `audio` and not `voice`: that is the CDN's kind for it, and the two
    # registries are one vocabulary.
    "audio": {
        "fields": ("mime", "bytes", "duration_ms", "preview_b64"),
        "preview_kind": "waveform",
        "media": True,
    },
    # A document. Extension and mime are the whole render: an icon and a name.
    # There is nothing to preview, so `preview_kind` is None.
    "file": {
        "fields": ("mime", "bytes", "name", "ext"),
        "preview_kind": None,
        "media": True,
    },
}

#: The builtin type for a shared map point, present only when
#: ``STAPEL_CHAT["LOCATION_ATTACHMENTS"]`` is on. It is not a CDN kind and
#: has no ``key``: the coordinates are the whole attachment.
LOCATION_TYPE = "location"

#: The fields a point carries. ``lat``/``lon`` are stapel-geo's names for the
#: same two numbers (one vocabulary across libraries); ``accuracy_radius_m``
#: follows its ``accuracy_radius_km`` in the unit a device reports.
POINT_FIELDS = ("lat", "lon", "accuracy_radius_m", "title")

#: Longest ``title`` a point may carry, in characters (the room title's bound).
MAX_POINT_TITLE_LENGTH = 200

#: ``point: True`` makes :func:`normalize_attachment` validate the coordinates
#: and refuse a ``key``. A host may register its own point type the same way.
LOCATION_SPEC: dict = {
    "fields": POINT_FIELDS,
    "preview_kind": None,
    "media": False,
    "point": True,
}

#: Runtime overrides, kept out of the settings layer so a test resets without
#: touching Django settings.
_runtime_types: dict[str, Optional[dict]] = {}


class UnknownAttachmentType(Exception):
    """An attachment declares a type no layer of the registry provides."""


class InvalidAttachment(Exception):
    """An attachment is malformed (no key, oversized preview, wrong shape)."""


class AttachmentCheckUnavailable(Exception):
    """The CDN did not say whose files these are. The same send may succeed
    later; nothing was stored."""


class AttachmentNotOwned(Exception):
    """An attached file is not the sender's to share.

    ``index`` is the attachment's position in the message as sent. A ref
    that does not exist is refused the same way, so the answer never tells
    a sender whether somebody else's object exists.
    """

    def __init__(self, index: int):
        self.index = index
        super().__init__(f"attachment {index} is not the sender's to share")


def register_attachment_type(name: str, spec: Optional[dict]) -> None:
    """Register/override an attachment type at runtime.

    ``spec=None`` removes a type a lower layer provided — the way a
    deployment that must not accept voice messages says so.
    """
    _runtime_types[name] = spec


def reset_attachment_types() -> None:
    """Tests only: drop runtime attachment-type overrides."""
    _runtime_types.clear()


def get_attachment_types() -> dict[str, dict]:
    """Effective registry: builtins <- settings <- runtime, ``None`` removes.

    ``location`` joins the builtins when ``LOCATION_ATTACHMENTS`` is on.
    """
    from .conf import chat_settings

    merged: dict[str, Optional[dict]] = dict(BUILTIN_ATTACHMENT_TYPES)
    if chat_settings.LOCATION_ATTACHMENTS:
        merged[LOCATION_TYPE] = LOCATION_SPEC
    for source in (chat_settings.ATTACHMENT_TYPES or {}, _runtime_types):
        for name, spec in source.items():
            merged[name] = spec
    return {name: spec for name, spec in merged.items() if spec is not None}


def attachment_type_names() -> tuple[str, ...]:
    """Sorted names of every live attachment type (the contract artifact's view)."""
    return tuple(sorted(get_attachment_types()))


# ── normalization ────────────────────────────────────────────────────────


def _guess_ext(name: str | None, mime: str | None) -> str | None:
    if name:
        ext = os.path.splitext(name)[1].lstrip(".").lower()
        if ext:
            return ext
    if mime:
        guessed = mimetypes.guess_extension(mime)
        if guessed:
            return guessed.lstrip(".").lower()
    return None


def _check_data_uri(value, field: str, limit: int):
    """A base64 preview is untrusted bytes on their way to other people's
    screens. Bound the size and pin the shape; anything else is refused."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidAttachment(f"{field} must be a data: URI string")
    if not value.startswith("data:image/"):
        raise InvalidAttachment(f"{field} must be a data:image/... URI")
    if len(value.encode("utf-8")) > limit:
        raise InvalidAttachment(f"{field} exceeds {limit} bytes")
    return value


def _finite_number(value, field: str, *, bound: float | None = None) -> float:
    # bool is an int in Python and never a coordinate.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidAttachment(f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise InvalidAttachment(f"{field} must be finite")
    if bound is not None and not -bound <= number <= bound:
        raise InvalidAttachment(f"{field} must be within -{bound:g}..{bound:g}")
    return number


def _normalize_point(raw: dict, kind: str) -> dict:
    """A point attachment: validated coordinates and nothing the sender added.

    Only :data:`POINT_FIELDS` are taken from the sender; every other key is
    dropped, so a shared location cannot carry a URL or a client-asserted
    status. There is no CDN object behind it, hence no ``key`` and no
    ``href``, and nothing to describe later: ``meta_status`` is ``ok``.
    """
    if raw.get("key") not in (None, ""):
        raise InvalidAttachment(f"a {kind!r} attachment has no 'key'")
    lat = _finite_number(raw.get("lat"), "lat", bound=90)
    lon = _finite_number(raw.get("lon"), "lon", bound=180)
    accuracy = raw.get("accuracy_radius_m")
    if accuracy is not None:
        accuracy = _finite_number(accuracy, "accuracy_radius_m")
        if accuracy < 0:
            raise InvalidAttachment("accuracy_radius_m must not be negative")
    title = raw.get("title")
    if title is not None:
        if not isinstance(title, str):
            raise InvalidAttachment("title must be a string")
        title = title.strip() or None
        if title is not None and len(title) > MAX_POINT_TITLE_LENGTH:
            raise InvalidAttachment(
                f"title exceeds {MAX_POINT_TITLE_LENGTH} characters"
            )
    out: dict = {field: None for field in BASE_FIELDS}
    out.update(
        type=kind,
        meta_status="ok",
        variants=[],
        lat=lat,
        lon=lon,
        accuracy_radius_m=accuracy,
        title=title,
    )
    return out


def normalize_attachment(raw) -> dict:
    """One inbound attachment -> the canonical dict every response carries.

    Accepts the pre-0.3 bare-string form (``"product/<hash>"``) and treats it
    as ``{"key": ..., "type": "file"}``: an old client keeps sending, it just
    does not get a typed render.

    A type whose spec says ``point: True`` (the builtin ``location``) has no
    ``key``; its coordinates are validated instead (:func:`_normalize_point`).
    """
    from .conf import chat_settings

    if isinstance(raw, str):
        raw = {"key": raw, "type": "file"}
    if not isinstance(raw, dict):
        raise InvalidAttachment("an attachment must be an object or a ref string")

    kind = raw.get("type") or "file"
    if not isinstance(kind, str):
        raise InvalidAttachment("an attachment's 'type' must be a string")
    types = get_attachment_types()
    if kind not in types:
        raise UnknownAttachmentType(kind)
    spec = types[kind] or {}
    if spec.get("point"):
        return _normalize_point(raw, kind)

    key = raw.get("key")
    if not isinstance(key, str) or not key.strip():
        raise InvalidAttachment("an attachment needs a non-empty 'key'")

    limit = int(chat_settings.MAX_PREVIEW_B64_BYTES)
    out = dict(raw)
    out["key"] = key.strip()
    out["type"] = kind
    out["preview_b64"] = _check_data_uri(raw.get("preview_b64"), "preview_b64", limit)
    for field in BASE_FIELDS:
        out.setdefault(field, None)
    # preview_kind follows from the TYPE, so it is known before any preview
    # exists — that is what lets a client reserve a waveform-shaped box for a
    # voice note whose waveform the CDN is still rendering. The client does not
    # get to assert it; the registry decides.
    out["preview_kind"] = spec.get("preview_kind")
    if out.get("ext") is None:
        out["ext"] = _guess_ext(out.get("name"), out.get("mime"))
    # Nothing has been asked of the CDN yet, so nothing is confirmed. A named
    # status from the start means no consumer ever meets an unexplained null.
    if out.get("meta_status") is None:
        out["meta_status"] = "missing"
        out["meta_reason"] = out.get("meta_reason") or "not_described"
    return out


# ── CDN enrichment (comm, never an import) ───────────────────────────────

#: Snapshot keys this module denormalizes onto an attachment. The CDN owns
#: every one of them. Anything else it returns is carried through untouched,
#: which is what lets a new CDN field reach a client with no release here.
_DESCRIBE_FIELDS = (
    "mime", "ext", "bytes", "width", "height", "aspect", "square", "animated",
    "duration_ms", "preview_b64", "preview_kind", "poster_url",
    "meta_status", "meta_reason", "variants",
)

#: Keys whose ``None`` from the CDN is a FACT, not an absence, and must
#: overwrite whatever the client claimed.
#:
#: ``duration_ms`` is the one that matters: the CDN returns ``null`` for
#: unmeasured and never ``0``, because a zero-length voice message and an
#: unmeasured one are different things a UI draws differently. If a sender's
#: optimistic guess survived a CDN ``null``, that distinction would be lost at
#: exactly the moment the authority said it did not know.
#:
#: ``meta_reason: null`` is the CDN saying nothing is wrong any more; the
#: reason stored at send time (``not_generated``) must not outlive it.
_AUTHORITATIVE_NULLS = (
    "duration_ms", "preview_b64", "preview_kind", "poster_url", "meta_reason",
)

#: ``meta_reason`` values that mean the CDN has not finished with the object
#: yet (stapel-cdn ``metadata.REASON_NOT_GENERATED``: the duration, waveform,
#: preview or variant pass is still queued). A snapshot in this state is
#: cached for :data:`PENDING_CACHE_S` at most, so the first read after that
#: window, once the CDN's worker has finished, sees the result.
PENDING_REASONS = frozenset({"not_generated"})

#: Ceiling, in seconds, on how long a pending snapshot is reused (never longer
#: than ``ATTACHMENT_URL_CACHE_S``). Short enough that a voice note settles a
#: few seconds after the worker; long enough that a burst of readers in a
#: busy thread costs one describe per ref per window, not one per read.
PENDING_CACHE_S = 3


def is_pending(snapshot) -> bool:
    """Whether a CDN snapshot describes an object still being processed."""
    return isinstance(snapshot, dict) and snapshot.get("meta_reason") in PENDING_REASONS

#: ``cdn.describe_many`` refuses more than this per call, because each snapshot
#: may inline a preview and so the batch size IS the response size. Mirrored
#: rather than imported — cross-module is comm by string name.
DESCRIBE_BATCH_LIMIT = 50


def _apply_snapshot(attachment: dict, snapshot: dict) -> dict:
    """Merge one CDN snapshot over one normalized attachment."""
    if not isinstance(snapshot, dict):
        return attachment
    out = dict(attachment)
    for field, value in snapshot.items():
        if value is None and field not in _AUTHORITATIVE_NULLS:
            continue
        if field in _DESCRIBE_FIELDS or field not in BASE_FIELDS:
            out[field] = value
    if out.get("ext") is None:
        out["ext"] = _guess_ext(out.get("name"), out.get("mime"))
    return out


def _unresolved(attachment: dict) -> dict:
    """Mark an attachment the CDN could not resolve — as data, never as an
    exception. A message with one dead attachment still renders the rest."""
    out = dict(attachment)
    out["meta_status"] = "missing"
    out["meta_reason"] = "unknown_ref"
    return out


def attachment_kind(types) -> str:
    """The one word for all of a message's attachments: ``photo`` for images
    alone, their common type, ``mixed`` for several types, ``""`` for none.

    ``types`` are the distinct types. A conversation row and a notification
    (stapel-notifications' ``{message_label}``) both read it here.
    """
    if len(types) > 1:
        return "mixed"
    # A row written past the send path may store a list or a dict as a type.
    if types and isinstance(types[0], (list, dict)):
        return "file"
    return {"image": "photo"}.get(types[0], types[0]) if types else ""


def describe_attachments(
    attachments: list[dict], *, allow_private_urls: bool = False,
    owner_id=None, uploaded=frozenset(),
) -> list[dict]:
    """Merge the CDN's render snapshots over a whole list, in ONE comm call.

    ``cdn.describe_many`` resolves a page of refs with one query per model, so
    a message's attachments cost one round trip rather than N — the per-ref
    call was the only thing left making it N.

    Best-effort by design. An unreachable CDN, an unwired comm transport, a
    provider that is simply not installed: all leave the client-supplied
    fields in place and log. A chat message must not fail to send because a
    metadata provider blinked; the worst case is a bubble that renders from
    the sender's own numbers. A ref the CDN *can* answer about but does not
    know is a different case, and it comes back as ``meta_status: "missing"``
    on that one attachment.

    ``allow_private_urls`` says that the caller has decided about every ref
    in the list; without it a private object may come back without URLs.
    ``uploaded`` are the refs that ``owner_id`` is known to have uploaded:
    they are described as that person's copy.
    """
    describable = [
        a for a in attachments
        if (get_attachment_types().get(a.get("type")) or {}).get("media")
    ]
    if not describable:
        return attachments

    owner = None if owner_id is None else str(owner_id)
    copies = [
        (owner if ref in uploaded else None, ref)
        for ref in dict.fromkeys(a["key"] for a in describable)
    ]
    found, missing, _unanswered = _fetch_snapshots(
        copies, allow_private_urls=allow_private_urls,
        owner_id=owner if any(name for name, _ in copies) else None,
    )
    snapshots = {ref: snapshot for (_, ref), snapshot in found.items()}

    out = []
    for attachment in attachments:
        key = attachment.get("key")
        if key in snapshots:
            out.append(_apply_snapshot(attachment, snapshots[key]))
        elif key in missing:
            out.append(_unresolved(attachment))
        else:
            out.append(attachment)
    return out


def describe_attachment(attachment: dict) -> dict:
    """:func:`describe_attachments` for a single attachment."""
    return describe_attachments([attachment])[0]


def prepare_attachments(raws, *, sender=None, conversation=None) -> list[dict]:
    """Normalize, then enrich, a whole inbound attachment list.

    What comes back is the STORED form: with CDN metadata on, every media
    attachment is reduced to :func:`reference_form` — the ref and the facts
    that do not expire. The URLs in the snapshot are not kept (see
    :func:`resolve_messages`).

    With a ``sender``, every attached file must be the sender's to share
    (:func:`verify_ownership`) before anything is described or stored. Without
    one the message is the host's own.
    """
    from .conf import chat_settings

    items = list(raws or [])
    if len(items) > int(chat_settings.MAX_ATTACHMENTS):
        raise InvalidAttachment(
            f"at most {chat_settings.MAX_ATTACHMENTS} attachments per message"
        )
    normalized = [normalize_attachment(item) for item in items]
    if not _cdn_metadata():
        return normalized
    uploaded = frozenset()
    if sender is not None:
        uploaded = verify_ownership(normalized, sender=sender, conversation=conversation)
    return [
        reference_form(a)
        for a in describe_attachments(
            normalized, allow_private_urls=True,
            owner_id=getattr(sender, "pk", None), uploaded=uploaded,
        )
    ]


# ── who may attach what ──────────────────────────────────────────────────
#
# Every read resolves an attachment's URLs for whoever may read the message,
# so attaching a ref is sharing its bytes with the thread. A file is the
# sender's to share when the sender uploaded it, when the CDN provides it for
# everybody, or when its uploader shared it in this very conversation. The CDN
# answers that (``cdn.ownership``, stapel-cdn 0.31.0+); when a configured CDN
# does not, nothing is sent. The questions are in :mod:`stapel_chat.media_ownership`.


def ownership_unverified_total() -> int:
    """Sends refused because the CDN did not answer, since process start.
    Every increment also logs a WARNING."""
    from .media_ownership import no_answer_total

    return no_answer_total()


def verify_ownership(
    attachments: list[dict], *, sender, conversation=None
) -> frozenset[str]:
    """Refuse a send that shares a file which is not the sender's to share;
    answers with the refs the sender uploaded.

    Raises :class:`AttachmentNotOwned` naming the first offending index, for
    any kind of media and for a ref that does not exist alike, and
    :class:`AttachmentCheckUnavailable` when the CDN gave no answer about one
    of them. Without any CDN there is nothing to ask and no link to give, and
    the send proceeds (:func:`stapel_chat.media_ownership.cdn_configured`).
    """
    from .media_ownership import OwnershipUnavailable, cdn_configured, check_send

    indexed = [
        (i, a["key"]) for i, a in enumerate(attachments)
        if _is_media(a) and isinstance(a.get("key"), str)
    ]
    if not indexed or sender is None or not cdn_configured():
        return frozenset()
    try:
        refused, uploaded = check_send(
            [ref for _, ref in indexed], sender=sender, conversation=conversation
        )
    except OwnershipUnavailable as exc:
        logger.warning("chat: a send with attachments was refused: %s", exc)
        raise AttachmentCheckUnavailable() from exc
    if refused is not None:
        raise AttachmentNotOwned(next(i for i, ref in indexed if ref == refused))
    return uploaded


# ── references at rest, URLs at read ─────────────────────────────────────
#
# A CDN URL is not a fact about an attachment; it is a short-lived grant. A
# private object (a voice note, a document) is served by a signed link that
# expires after the CDN's SIGNED_MEDIA_TTL_SECONDS, so a URL written into a
# message row is dead minutes after the send. The row therefore keeps the ref
# and the non-expiring metadata, and every read resolves URLs afresh, after
# the reader's access to the message has been decided by the caller. The CDN
# signs a private object's link only for a caller that vouches for its readers
# (``allow_private_urls``). Chat does so for a ref whose uploader shared it in
# the conversation, and every caller of resolve_messages checks the reader
# first.

#: Fields that hold a URL, or a structure of them, on a media attachment.
#: ``variants`` entries carry one ``url`` each; ``href`` is this module's own
#: stable link, derived per read and never stored.
URL_FIELDS = frozenset({"url", "poster_url", "clean_url", "variants", "href"})

#: ``meta_reason`` of a media attachment whose ref the CDN did not answer
#: about on this read (unreachable, timed out, not installed). The stored
#: metadata still renders; only the URLs are absent.
REASON_CDN_UNAVAILABLE = "cdn_unavailable"

#: ``meta_reason`` of a private file that nobody in the conversation is known
#: to have shared: drawn from its stored facts, without a link (the CDN's own
#: word for a URL it withholds).
REASON_NOT_AUTHORIZED = "not_authorized"

#: Snapshots asked for with consent, and without, are never each other's hit.
_CACHE_PREFIX = "stapel_chat:attachment-snapshot:v2:"
_CACHE_PREFIX_OPEN = "stapel_chat:attachment-snapshot:open:"

#: One copy of a ref: ``(who uploaded it, ref)``; ``None`` for whichever copy
#: the CDN describes to a call that names nobody.
Copy = tuple[Optional[str], str]

#: How chat names itself in a describe (the CDN's log line).
_CONSUMER = "stapel-chat"


def _cdn_metadata() -> bool:
    from .conf import chat_settings

    return str(chat_settings.ATTACHMENT_METADATA) == "cdn"


def _is_media(attachment: dict) -> bool:
    return bool(
        (get_attachment_types().get(attachment.get("type")) or {}).get("media")
    )


def _is_url_field(name: str) -> bool:
    return name in URL_FIELDS or name.endswith("_url")


def reference_form(attachment) -> dict:
    """The stored shape of one attachment: everything but its URLs.

    A media attachment loses every URL-bearing field; a host-registered
    non-media type (``media: False``) is not a CDN object and is kept as it
    came. The pre-0.3 bare-string form is read as a ``file`` ref.
    """
    if isinstance(attachment, str):
        attachment = {"key": attachment, "type": "file"}
    if not isinstance(attachment, dict):
        return {}
    if not _is_media(attachment):
        return _without_ok_reason(dict(attachment))
    return _without_ok_reason(
        {k: v for k, v in attachment.items() if not _is_url_field(k)}
    )


def _without_ok_reason(attachment: dict) -> dict:
    """``meta_reason`` is ``None`` whenever ``meta_status`` is ``ok``.

    Rows written before 0.15.4 stored the placeholder reason next to the
    CDN's ``ok`` (``not_described``, ``not_generated``); readers that make no
    CDN call (:func:`stored_attachments`, ``ATTACHMENT_METADATA = "client"``)
    would serve it as is.
    """
    if attachment.get("meta_status") == "ok" and attachment.get("meta_reason") is not None:
        attachment["meta_reason"] = None
    return attachment


def _cache_seconds() -> int:
    from .conf import chat_settings

    try:
        return max(0, int(chat_settings.ATTACHMENT_URL_CACHE_S or 0))
    except (TypeError, ValueError):
        return 0


def _fetch_snapshots(
    copies: list[Copy], *, allow_private_urls: bool = False, owner_id=None
) -> tuple[dict[Copy, dict], set, set]:
    """``({copy: snapshot}, missing refs, unanswered refs)`` for ``copies``.

    ``allow_private_urls`` tells the CDN that chat has decided who gets the
    links, ``owner_id`` whose copy to describe where several people uploaded
    the same bytes (a CDN before 0.37 ignores both). The caller answers for
    every copy in the list being the one such a call describes. A snapshot is
    cached per copy, so one person's is never the hit for another's.

    Cached snapshots are served first; the rest go to ``cdn.describe_many`` in
    pages of :data:`DESCRIBE_BATCH_LIMIT`. A page whose call fails leaves its
    refs in ``unanswered`` and does not stop the other pages. A pending
    snapshot (:func:`is_pending`) is cached for ``min(ttl, PENDING_CACHE_S)``
    only: a voice note sent a second after its upload is described again a
    few seconds later instead of answering "not generated" for the whole
    cache TTL, and readers inside that window share one describe.
    """
    from django.core.cache import cache

    snapshots: dict[Copy, dict] = {}
    missing: set[str] = set()
    unanswered: set[str] = set()
    ttl = _cache_seconds()
    prefix = _CACHE_PREFIX if allow_private_urls else _CACHE_PREFIX_OPEN
    name_of = {
        (owner, ref): prefix + (ref if owner is None else f"of:{owner}:{ref}")
        for owner, ref in copies
    }
    wanted = list(name_of)
    if ttl and wanted:
        try:
            hits = cache.get_many(list(name_of.values()))
        except Exception:
            hits = {}
        for copy in wanted:
            snapshot = hits.get(name_of[copy])
            if isinstance(snapshot, dict):
                snapshots[copy] = snapshot
        wanted = [c for c in wanted if c not in snapshots]
    pending = list(dict.fromkeys(ref for _, ref in wanted))
    if not pending:
        return snapshots, missing, unanswered

    try:
        from stapel_core.comm import call
    except Exception:  # pragma: no cover - stapel-core is a hard dependency
        return snapshots, missing, set(pending)

    said: dict = {"consumer": _CONSUMER}
    if allow_private_urls:
        said["allow_private_urls"] = True
    if owner_id is not None:
        said["owner_id"] = str(owner_id)
    answered: dict[str, dict] = {}
    for start in range(0, len(pending), DESCRIBE_BATCH_LIMIT):
        page = pending[start:start + DESCRIBE_BATCH_LIMIT]
        try:
            answer = call("cdn.describe_many", {"refs": page, **said}) or {}
        except Exception:
            logger.info(
                "chat: cdn.describe_many unavailable for %d ref(s); "
                "attachments render without URLs", len(page), exc_info=True,
            )
            unanswered.update(page)
            continue
        items = answer.get("items") or {}
        page_missing = set(answer.get("missing") or [])
        for ref in page:
            if isinstance(items.get(ref), dict):
                answered[ref] = items[ref]
            elif ref in page_missing:
                missing.add(ref)
            else:
                unanswered.add(ref)
    fresh = {copy: answered[copy[1]] for copy in wanted if copy[1] in answered}
    snapshots.update(fresh)
    if ttl and fresh:
        settled = {name_of[c]: s for c, s in fresh.items() if not is_pending(s)}
        waiting = {name_of[c]: s for c, s in fresh.items() if is_pending(s)}
        try:
            if settled:
                cache.set_many(settled, ttl)
            if waiting:
                cache.set_many(waiting, min(ttl, PENDING_CACHE_S))
        except Exception:
            logger.debug("chat: attachment snapshot cache unavailable", exc_info=True)
    return snapshots, missing, unanswered


def _describe_page(
    verdicts: dict[tuple[str, str], str], sender_of: dict[str, Optional[str]]
) -> dict[tuple[str, str], tuple[Optional[dict], bool]]:
    """``{(message id, ref): (snapshot or None, whether the CDN has no such
    file)}`` for the refs that may be described.

    A message's own upload is described as its sender's copy. One call can
    name one person, so naming is kept to where the CDN would describe
    somebody else's copy, and to a page with a single sender, where it costs
    nothing: every other ref on the page shares one call per consent.
    """
    from .media_ownership import GRANTED, OPEN, OWN, OWN_COPY

    def copy_of(key) -> Copy:
        own = verdicts[key] in (OWN, OWN_COPY)
        return (sender_of[key[0]] if own else None, key[1])

    # {(consent, whom the call names): [(message id, ref)]}
    calls: dict[tuple[bool, Optional[str]], list] = {}
    for key, verdict in verdicts.items():
        if verdict in (OWN, OWN_COPY, GRANTED, OPEN):
            named = sender_of[key[0]] if verdict == OWN_COPY else None
            calls.setdefault((verdict != OPEN, named), []).append(key)
    people = {copy_of(key)[0] for key in calls.get((True, None), ())}
    if len(people) == 1 and None not in people:
        calls.setdefault((True, people.pop()), []).extend(calls.pop((True, None)))

    out: dict[tuple[str, str], tuple[Optional[dict], bool]] = {}
    for (consent, owner), keys in calls.items():
        snapshots, missing, _unanswered = _fetch_snapshots(
            [copy_of(key) for key in keys], allow_private_urls=consent, owner_id=owner
        )
        for key in keys:
            out[key] = (snapshots.get(copy_of(key)), key[1] in missing)
    return out


def _unavailable(attachment: dict) -> dict:
    out = dict(attachment)
    out["meta_status"] = "partial" if out.get("meta_status") == "ok" else (
        out.get("meta_status") or "missing"
    )
    out["meta_reason"] = REASON_CDN_UNAVAILABLE
    return out


def _withheld(attachment: dict) -> dict:
    out = dict(attachment)
    if out.get("meta_status") in (None, "ok"):
        out["meta_status"] = "partial"
    out["meta_reason"] = REASON_NOT_AUTHORIZED
    out["href"] = None
    return out


def _with_url_defaults(attachment: dict) -> dict:
    out = dict(attachment)
    out.setdefault("poster_url", None)
    out.setdefault("variants", [])
    return out


def attachment_href(conversation_id, message_id, index: int):
    """This module's stable link to one attachment, or ``None`` unmounted.

    It does not expire: each request checks the caller's access to the
    message and redirects to a URL resolved at that moment
    (:class:`~stapel_chat.views.MessageAttachmentView`).
    """
    from django.urls import NoReverseMatch, reverse

    try:
        return reverse(
            "chat-message-attachment",
            args=[str(conversation_id), str(message_id), int(index)],
        )
    except NoReverseMatch:
        return None


def stored_attachments(message) -> list[dict]:
    """A message's attachments in reference form, each with its ``href``.

    For readers that keep what they are given past a signed link's lifetime
    (``chat.message_for_user``). No CDN call is made.
    """
    if getattr(message, "deleted_at", None) is not None:
        return []
    out = []
    for index, raw in enumerate(message.attachments or []):
        item = reference_form(raw)
        if not item:
            continue
        item["href"] = (
            attachment_href(message.conversation_id, message.pk, index)
            if _is_media(item) and _cdn_metadata() else None
        )
        out.append(item)
    return out


def resolve_messages(messages) -> dict[str, list[dict]]:
    """Fresh attachments for a page of messages: ``{str(message.pk): [...]}``.

    The caller has already decided that the reader may see every message
    passed in; this function grants URLs to exactly those. Every media ref on
    the page is resolved in one batched describe (paged at the CDN's ceiling,
    so a page costs ``ceil(refs / 50)`` calls, never one per attachment; each
    sender whose copy is not the oldest of the same bytes adds their own) and
    merged over the stored reference form, so a row written before URLs
    stopped being stored — one that still carries a snapshot's URLs — is read
    exactly like a new one: its stored URLs are dropped, not served.

    A private file gets its link when the message's author uploaded it or its
    uploader shared it in the same conversation
    (:func:`stapel_chat.media_ownership.read_verdicts`). Otherwise the message
    is served with that attachment drawn from its stored facts, without a link
    (``meta_reason: "not_authorized"``, ``href: null``).

    Where ``cdn.ownership`` says that the message's sender uploaded the file, it
    is described as the sender's copy (:func:`_describe_page`; stapel-cdn 0.37.0
    or later). Everything else gets the oldest copy of the same bytes, whoever
    uploaded it: a file the sender quotes, forwards or was allowed to attach
    without having uploaded it, a system line, a message whose sender was
    erased, a public file while there is no answer about its sender, and every
    attachment with an earlier stapel-cdn.

    A ref the CDN reports missing is ``meta_status: "missing"`` /
    ``unknown_ref``; one it did not answer about is
    ``meta_reason: "cdn_unavailable"`` with no URLs. Neither fails the read.
    A tombstone has no attachments.
    """
    messages = list(messages)
    stored: dict[str, list[dict]] = {}
    for message in messages:
        if getattr(message, "deleted_at", None) is not None:
            stored[str(message.pk)] = []
            continue
        items = []
        for index, raw in enumerate(message.attachments or []):
            if not isinstance(raw, (dict, str)):
                continue
            item = normalize_stored(raw)
            if _is_media(item) and _cdn_metadata():
                item = reference_form(item)
                item["href"] = attachment_href(
                    message.conversation_id, message.pk, index
                )
            else:
                # href is this module's own link, never a stored value.
                item["href"] = None
            items.append(item)
        stored[str(message.pk)] = items

    if not _cdn_metadata():
        return stored

    refs_of = {
        message_id: [a["key"] for a in items if _is_media(a) and _has_ref(a)]
        for message_id, items in stored.items()
    }
    if not any(refs_of.values()):
        return stored
    from . import media_ownership

    verdicts = media_ownership.read_verdicts(messages, refs_of)
    described = _describe_page(verdicts, {
        str(m.pk): None if m.sender_id is None else str(m.sender_id) for m in messages
    })

    def _resolved(message_id: str, item: dict) -> dict:
        if not _is_media(item):
            return item
        key = item["key"] if _has_ref(item) else None
        verdict = verdicts.get((message_id, key), media_ownership.UNKNOWN)
        snapshot, missing = described.get((message_id, key), (None, False))
        if snapshot is not None:
            out = _apply_snapshot(item, snapshot)
        elif verdict == media_ownership.MISSING or missing:
            out = _unresolved(item)
        elif verdict == media_ownership.WITHHELD:
            out = _withheld(item)
        else:
            out = _unavailable(item)
        return _with_url_defaults(out)

    return {
        message_id: [_resolved(message_id, item) for item in items]
        for message_id, items in stored.items()
    }


def _has_ref(attachment: dict) -> bool:
    return isinstance(attachment.get("key"), str) and bool(attachment["key"])


def resolve_message(message) -> list[dict]:
    """:func:`resolve_messages` for one message."""
    return resolve_messages([message])[str(message.pk)]


def normalize_stored(raw) -> dict:
    """A stored attachment as a dict, tolerating the pre-0.3 bare string."""
    if isinstance(raw, str):
        return {"key": raw, "type": "file"}
    return _without_ok_reason(dict(raw))


__all__ = [
    "AttachmentCheckUnavailable",
    "AttachmentNotOwned",
    "BASE_FIELDS",
    "BUILTIN_ATTACHMENT_TYPES",
    "InvalidAttachment",
    "LOCATION_SPEC",
    "LOCATION_TYPE",
    "MAX_POINT_TITLE_LENGTH",
    "POINT_FIELDS",
    "UnknownAttachmentType",
    "DESCRIBE_BATCH_LIMIT",
    "PENDING_CACHE_S",
    "PENDING_REASONS",
    "REASON_CDN_UNAVAILABLE",
    "REASON_NOT_AUTHORIZED",
    "URL_FIELDS",
    "attachment_href",
    "attachment_type_names",
    "describe_attachment",
    "describe_attachments",
    "get_attachment_types",
    "is_pending",
    "normalize_attachment",
    "normalize_stored",
    "prepare_attachments",
    "reference_form",
    "register_attachment_type",
    "reset_attachment_types",
    "resolve_message",
    "resolve_messages",
    "stored_attachments",
]
