"""DRF views for stapel-chat.

Thin views over :mod:`services`. Scope resolution/filtering goes through the
``SCOPE_PROVIDER`` seam so the host controls which conversations a request may
see and what ``scope_key`` a new conversation gets. History and conversation
lists are anchor-paginated (core ``AnchorPagination``): message history anchors
on ``seq`` — the canonical anchor case — and supports both directions.
"""
from django.core.exceptions import ValidationError
from django.db.models import DateTimeField
from django.http import HttpResponseRedirect
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import permissions, status
from rest_framework.exceptions import APIException
from rest_framework.views import APIView
from stapel_core.django.api.errors import StapelErrorResponse, StapelResponse
from stapel_core.django.api.pagination import (
    AnchorPagination,
    CreatedAtAnchorPagination,
    UpdatedAtAnchorPagination,
)

# The serializer seam is the core's since 0.37.0 — twenty-four copies of the
# same two attributes and two getters was a missing primitive, not a pattern.
# The local copy this module used to carry is gone; the name is re-exported so
# a host that subclassed `stapel_chat.views.SerializerSeamMixin` keeps working.
from stapel_core.django.api.views import SerializerSeamMixin

from . import cutoff, gate, replies, services, subjects
from .access import AccessUnavailable
from .activity import UnknownActivityState
from .attachments import (
    attachment_kind,
    AttachmentCheckUnavailable,
    REASON_CDN_UNAVAILABLE,
    AttachmentNotOwned,
    InvalidAttachment,
    UnknownAttachmentType,
    attachment_href,
    resolve_messages,
)
from .conf import chat_settings
from .dto import (
    ActivityStateInfo,
    AttachmentResponse,
    AttachmentTypeInfo,
    ChatCapabilitiesResponse,
    ConversationResponse,
    LastMessageResponse,
    MessageResponse,
    ParticipantResponse,
    ReplyPreviewResponse,
    SubjectResponse,
)
from .errors import (
    ERR_400_ATTACHMENTS_DISABLED,
    ERR_400_BODY_TOO_LONG,
    ERR_400_EMPTY_MESSAGE,
    ERR_400_INVALID_ATTACHMENT,
    ERR_403_ATTACHMENT_NOT_OWNED,
    ERR_400_INVALID_DIRECT,
    ERR_400_INVALID_MEMBERSHIP,
    ERR_403_ROOMS_FORBIDDEN,
    ERR_400_INCOMPLETE_SUBJECT,
    ERR_400_INVALID_KIND,
    ERR_400_INVALID_REPLY,
    ERR_400_KIND_DISABLED,
    ERR_400_MESSAGE_DELETED,
    ERR_400_NOT_EDITABLE,
    ERR_400_UNKNOWN_ACTIVITY_STATE,
    ERR_400_UNKNOWN_ATTACHMENT_TYPE,
    ERR_400_TOO_MANY_PARTICIPANTS,
    ERR_400_UNKNOWN_SUBJECT_TYPE,
    ERR_403_NOT_AUTHOR,
    ERR_403_NOT_OPERATOR,
    ERR_403_NOT_PARTICIPANT,
    ERR_404_CONVERSATION_NOT_FOUND,
    ERR_404_MESSAGE_NOT_FOUND,
    ERR_403_SEND_REFUSED,
    ERR_403_WORKSPACE_BOUNDARY,
    ERR_403_KIND_DISABLED,
    ERR_503_WORKSPACES_UNAVAILABLE,
    ERR_403_WRITE_FORBIDDEN,
    ERR_403_ROOM_CLOSED,
    ERR_400_NOT_A_ROOM,
    ERR_400_INVALID_ROOM_STATE,
    ERR_403_NOT_MODERATOR,
    ERR_403_MESSAGE_HIDDEN,
    ERR_400_MOVE_REFUSED,
    ERR_409_ALREADY_ASSIGNED,
    ERR_503_ACCESS_UNAVAILABLE,
    ERR_503_BLOCKS_UNAVAILABLE,
    ERR_404_ATTACHMENT_NOT_FOUND,
    ERR_503_ATTACHMENT_UNAVAILABLE,
)
from .models import (
    Conversation,
    ConversationKind,
    Membership,
    Message,
    MessageKind,
    ParticipantRole,
)
from .realtime import conversation_stream
from .scope import get_scope_provider
from .serializers import (
    ChatCapabilitiesResponseSerializer,
    ActivityRequestSerializer,
    ActivityResponseSerializer,
    ConversationResponseSerializer,
    CreateConversationRequestSerializer,
    EditMessageRequestSerializer,
    MarkReadRequestSerializer,
    MarkReadResponseSerializer,
    MessageResponseSerializer,
    SendMessageRequestSerializer,
    UpdateRoomRequestSerializer,
    HideMessageRequestSerializer,
    MoveMessageRequestSerializer,
)

_VALID_KINDS = {c.value for c in ConversationKind}

__all__ = [
    "SerializerSeamMixin",
    "ConversationListCreateView",
    "ConversationDetailView",
    "RejoinConversationView",
    "ClearConversationView",
    "MessageListCreateView",
    "MessageDetailView",
    "MarkReadView",
    "ActivityView",
    "SupportQueueView",
    "SupportAssignView",
    "SupportResolveView",
    "SupportReopenView",
    "CapabilitiesView",
]


# ── Path parameters ───────────────────────────────────────────────────────
# Declared once and attached at class level, so every method of a view
# documents the ids in its path the same way.

CONVERSATION_ID = OpenApiParameter(
    name="conversation_id",
    type=OpenApiTypes.UUID,
    location=OpenApiParameter.PATH,
    description=(
        "The conversation's `id`. Resolved inside the caller's scope and "
        "through the same read gate as the conversation itself: a "
        "conversation the caller may not read answers 404 "
        "`error.404.chat_conversation_not_found` or 403 "
        "`error.403.chat_not_participant`, never its content. A hidden or "
        "closed room stays readable by id for its readers."
    ),
)
MESSAGE_ID = OpenApiParameter(
    name="message_id",
    type=OpenApiTypes.UUID,
    location=OpenApiParameter.PATH,
    description=(
        "The message's `id`. Looked up inside `conversation_id` only, after "
        "that conversation's read gate; an id from another conversation "
        "answers 404 `error.404.chat_message_not_found`, and so does a "
        "message the caller cleared from their own history (the moderation "
        "routes excepted)."
    ),
)
SUPPORT_CONVERSATION_ID = OpenApiParameter(
    name="conversation_id",
    type=OpenApiTypes.UUID,
    location=OpenApiParameter.PATH,
    description=(
        "The support conversation's `id`, resolved inside the caller's scope. "
        "Only a support operator may act on it: anyone else gets 403 "
        "`error.403.chat_not_operator`."
    ),
)
ATTACHMENT_INDEX = OpenApiParameter(
    name="index",
    type=OpenApiTypes.INT,
    location=OpenApiParameter.PATH,
    description=(
        "Zero-based position of the attachment in the message's "
        "`attachments` list."
    ),
)


# ── Pagination ────────────────────────────────────────────────────────────


class MessageHistoryPagination(AnchorPagination):
    """History anchored on ``seq``, newest-first — the chat-natural default:
    open on the latest page and page ``direction=next`` to walk *older*
    messages (seq below the anchor), ``prev`` for newer, ``center`` around an
    anchor. seq is a total order, so an anchored window is unaffected by
    messages that arrive after it was taken."""

    anchor_field = "seq"
    ordering = "-seq"
    page_size = 50
    max_page_size = 200

    def get_schema_operation_parameters(self, auto_schema=None):
        params = super().get_schema_operation_parameters(auto_schema)
        for param in params:
            if param["name"] == self.anchor_param:
                param["description"] = (
                    "A message `seq` (exclusive for `next`/`prev`). To open "
                    "the history around one message, pass its `seq` with "
                    "`direction=center`: the page holds that message (when "
                    "this reader may see it) and up to `limit/2` on each "
                    "side. The `seq` of any message id comes from "
                    "`GET …/messages/{message_id}`, and a reply carries its "
                    "original's in `reply_preview.seq`."
                )
            elif param["name"] == self.direction_param:
                param["description"] = (
                    "`next` (default) walks older messages, `prev` newer, "
                    "`center` a window around `anchor`."
                )
        return params


class _InstantAnnotationAnchor:
    """Core converts an anchor by its model field and hands the raw string on
    for an annotation, where the database query then fails (500). The lists
    ordered by an annotated instant convert it here: 400, as elsewhere."""

    instant_annotations = ("viewer_left_at", "viewer_activity_at")

    def _to_python(self, queryset, path, raw):
        if path not in self.instant_annotations:
            return super()._to_python(queryset, path, raw)
        try:
            value = DateTimeField().to_python(raw)
        except (ValidationError, ValueError, TypeError, OverflowError):
            value = None
        if value is None:
            self._reject_anchor()
        return value


class ConversationListPagination(_InstantAnnotationAnchor, UpdatedAtAnchorPagination):
    page_size = 50
    max_page_size = 200


class LeftConversationListPagination(_InstantAnnotationAnchor, AnchorPagination):
    """``?left=true`` anchored on WHEN THE CALLER LEFT, newest departure first.

    A different anchor field from the default list, and deliberately so: the
    one thing a person scanning threads they walked out of is looking for is
    the one they walked out of last. ``viewer_left_at`` is the caller's own
    stamp, annotated per page by :func:`services.left_of`, never the joined
    participant column — see the note there.
    """

    anchor_field = "viewer_left_at"
    ordering = "-viewer_left_at"
    page_size = 50
    max_page_size = 200


class SupportQueuePagination(CreatedAtAnchorPagination):
    # Oldest-waiting first — a FIFO queue.
    ordering = "created_at"
    page_size = 50
    max_page_size = 200


# ── Mappers ────────────────────────────────────────────────────────────────


def attachment_to_dto(raw: dict) -> AttachmentResponse:
    """One stored descriptor -> the response DTO.

    Only the declared fields are lifted into the DTO; a key the CDN added and
    this release has never heard of is simply not surfaced by REST (it still
    rides the wire frame, which is raw JSON). That is the deliberate asymmetry
    between a typed contract and a live socket.
    """
    return AttachmentResponse.from_descriptor(raw)


def reply_preview_to_dto(preview: dict | None) -> ReplyPreviewResponse | None:
    """:func:`replies.reply_preview`'s dict -> the response DTO, unchanged."""
    if preview is None:
        return None
    thumbnail = preview.get("thumbnail")
    return ReplyPreviewResponse(
        **{
            **preview,
            "thumbnail": AttachmentResponse(**thumbnail) if thumbnail else None,
        }
    )


def message_to_dto(
    msg: Message,
    attachments=None,
    *,
    viewer=None,
    moderator: bool = False,
    cleared_at=None,
    cut_seq=None,
) -> MessageResponse:
    """A message, or its tombstone — the deleted row is returned, not hidden.

    Filtering tombstones out of history would defeat their only purpose: a
    client cache learns which id to purge by seeing that id come back
    stripped, and an id that stops arriving is an id nobody can purge.

    A HIDDEN message is redacted for ``viewer`` unless they wrote it or
    ``moderator`` (the scope provider's ``can_moderate``) is true; who hid it
    and why is shown to moderators only. No ``viewer`` = redacted.

    ``reply_preview`` is read from the original now (one query unless the
    caller loaded ``reply_to`` with ``select_related``); ``cleared_at`` and
    ``cut_seq`` are the viewer's own bounds (:func:`services.history_bounds`),
    which bound the quote as they bound the history.
    """
    deleted = msg.deleted_at is not None
    hidden = msg.hidden_at is not None
    reveal = not hidden or moderator or (
        viewer is not None and msg.sender_id is not None
        and str(msg.sender_id) == str(viewer.pk)
    )
    redacted = deleted or not reveal
    if attachments is None and not redacted:
        # URLs are never read from the row: they are resolved for this read.
        attachments = resolve_messages([msg])[str(msg.pk)]
    return MessageResponse(
        id=str(msg.id),
        conversation_id=str(msg.conversation_id),
        seq=msg.seq,
        rev_seq=msg.rev_seq,
        kind=msg.kind,
        body="" if redacted else msg.body,
        created_at=msg.created_at,
        sender_id=str(msg.sender_id) if msg.sender_id else None,
        reply_to=str(msg.reply_to_id) if msg.reply_to_id else None,
        reply_preview=(
            None if redacted
            else reply_preview_to_dto(
                replies.reply_preview(msg, cleared_at=cleared_at, cut_seq=cut_seq)
            )
        ),
        attachments=(
            [] if redacted else [attachment_to_dto(a) for a in (attachments or [])]
        ),
        client_msg_id=msg.client_msg_id or None,
        edited=msg.edited_at is not None,
        edited_at=msg.edited_at,
        deleted=msg.deleted_at is not None,
        deleted_at=msg.deleted_at,
        hidden=hidden,
        hidden_at=msg.hidden_at,
        hidden_by=str(msg.hidden_by_id) if (moderator and msg.hidden_by_id) else "",
        hide_reason=msg.hide_reason if moderator else "",
        moved_to=str(msg.moved_to_id) if msg.moved_to_id else None,
        moved_from=str(msg.moved_from_id) if msg.moved_from_id else None,
    )


def subject_to_dto(conv: Conversation, resolution=None) -> SubjectResponse | None:
    """The conversation's subject, with whatever card was resolved for it.

    ``resolution`` comes from the batched lookup; ``None`` means nobody asked
    for a card (a single-conversation read that chose not to), which is
    reported as a degraded card rather than as "no subject" — the thread does
    have one, and a header that silently vanishes is how the wrong card gets
    rendered instead of no card.
    """
    if not conv.subject_type or not conv.subject_key:
        return None
    resolution = resolution or {
        "card": None,
        "meta_status": subjects.META_PARTIAL,
        "meta_reason": subjects.REASON_UNREACHABLE,
    }
    return SubjectResponse(
        type=conv.subject_type,
        key=conv.subject_key,
        card=resolution.get("card"),
        meta_status=resolution.get("meta_status") or subjects.META_PARTIAL,
        meta_reason=resolution.get("meta_reason"),
    )


def last_message_to_dto(
    conv: Conversation, viewer_participant=None
) -> LastMessageResponse | None:
    """The line the row draws under the title — from the page's annotation.

    A list annotates the whole page with one query
    (:func:`services.with_page_rows`); a caller that hands over a
    conversation nobody annotated pays the one read it needs
    (:func:`services.last_message_of`), exactly as the unread count does. What
    is NOT allowed is a preview computed here from a rule of its own: the text
    a row draws is :func:`services.drawn_last_line`, the same rule
    ``?search=`` matches on, and a second copy of it would let the search find
    a row whose preview says something else.

    Both paths are bounded by the viewer's own cleared mark: the annotated one
    by the page's query (:func:`services.with_page_rows`) and the
    fallback by ``services.history_bounds``, read off the row the caller is
    already holding — so a row whose history this person cleared draws the same blank
    line a thread nobody has written in draws, whichever path produced it.
    """
    if hasattr(conv, "last_message_seq"):  # annotated: a page, or a detail read
        seq = conv.last_message_seq
        if seq is None:  # annotated and empty — a thread with no messages
            return None
        kind = conv.last_message_kind
        body = conv.last_message_body
        deleted_at = conv.last_message_deleted_at
        hidden = getattr(conv, "last_message_hidden_at", None) is not None
        sender_id = conv.last_message_sender_id
        created_at = conv.last_message_created_at
        attachments = conv.last_message_attachments
    else:
        msg = services.last_message_of(
            conv,
            **services.history_bounds(viewer_participant, conv),
        )
        if msg is None:
            return None
        seq, kind, body = msg.seq, msg.kind, msg.body
        hidden = msg.hidden_at is not None
        deleted_at, sender_id, created_at = (
            msg.deleted_at,
            msg.sender_id,
            msg.created_at,
        )
        attachments = msg.attachments
    # A hidden last line draws like a tombstone for every viewer: the list is
    # not where an author or a moderator reads a hidden message.
    deleted = deleted_at is not None or hidden
    attachment_types, attachment_count = services.last_line_attachments(
        attachments=attachments, deleted=deleted
    )
    return LastMessageResponse(
        seq=int(seq),
        kind=kind,
        sender_id=str(sender_id) if sender_id else None,
        created_at=created_at,
        body_preview=services.preview_of(
            services.drawn_last_line(kind=kind, body=body or "", deleted=deleted)
        ),
        preview_reason=services.last_line_reason(
            kind=kind,
            body=body or "",
            deleted=deleted,
            has_attachments=bool(attachments),
            hidden=hidden and deleted_at is None,
        ),
        attachment_types=list(attachment_types),
        attachment_count=attachment_count,
        attachment_kind=attachment_kind(attachment_types),
        # A system line's body is the event's code and argument, which the
        # client words itself. `deleted` covers a hidden line too.
        body=(body or "") if kind == MessageKind.SYSTEM and not deleted else "",
    )


def conversation_to_dto(
    conv: Conversation,
    viewer_participant=None,
    subject_resolution=None,
    presence=None,
    room_state=None,
) -> ConversationResponse:
    """``room_state`` is ``(access_mode, can_post)`` for the requesting user
    (:func:`services.room_states`); ``None`` is an explicit thread's answer.

    A viewer cut off from the conversation (:mod:`stapel_chat.cutoff`) gets it
    as it stood then: nothing here may count, date or show what came later."""
    access_mode, can_post = room_state if room_state is not None else ("", True)
    can_post = can_post and gate.kind_enabled(conv)
    cut_seq = cutoff.cut_of(viewer_participant, conv)
    last_seq = conv.last_seq
    if cut_seq is not None:
        last_seq, can_post, presence = min(last_seq, cut_seq), False, None
    # A page resolves presence once for every participant on it and passes the
    # map in; a caller that passes none simply ships the offline default,
    # which is the honest degradation (never a fabricated "online").
    presence = presence or {}

    def marker(participant, field: str) -> int:
        """A participant's marker, never past the thread's end. For a direct
        counterpart behind a block it is their own last message instead
        (``services.presence_for``), whatever they read since."""
        state = presence.get(str(participant.user_id)) or {}
        held = state.get("seen_through", {}).get(conv.pk)
        return min(getattr(participant, field), last_seq) if held is None else held

    # A list annotates the count for the whole page (services.with_page_rows)
    # — reading it per row was one query per conversation, which is the shape a
    # fifty-row inbox must never have. A single-conversation read is handed no
    # annotation and pays the one count it needs.
    annotated = getattr(conv, "viewer_unread", None)
    if annotated is not None:
        unread = int(annotated)
    else:
        unread = (
            services.unread_count(conversation=conv, participant=viewer_participant)
            if viewer_participant is not None
            else 0
        )
    last_message = last_message_to_dto(conv, viewer_participant)
    updated_at = conv.updated_at
    if cut_seq is not None:
        updated_at = last_message.created_at if last_message else conv.created_at
    return ConversationResponse(
        id=str(conv.id),
        kind=conv.kind,
        scope_key=conv.scope_key,
        support_status=conv.support_status,
        last_seq=last_seq,
        unread_count=unread,
        created_at=conv.created_at,
        updated_at=updated_at,
        # Every conversation ships the address of its own live path. A client
        # never has to construct one, and a client that ignores it is visibly
        # ignoring a field rather than quietly falling back to a timer.
        stream_key=conversation_stream(conv.id),
        socket_path=f"ws/chat/{conv.id}",
        assigned_operator_id=(
            str(conv.assigned_operator_id) if conv.assigned_operator_id else None
        ),
        subject=subject_to_dto(conv, subject_resolution),
        membership=conv.membership,
        title=conv.title,
        last_message=last_message,
        participants=[
            ParticipantResponse(
                user_id=str(p.user_id),
                role=p.role,
                last_read_seq=marker(p, "last_read_seq"),
                last_delivered_seq=marker(p, "last_delivered_seq"),
                online=bool(
                    (presence.get(str(p.user_id)) or {}).get("online", False)
                ),
                last_seen_at=(presence.get(str(p.user_id)) or {}).get(
                    "last_seen_at"
                ),
                online_until=(presence.get(str(p.user_id)) or {}).get(
                    "online_until"
                ),
                # When it was is not recorded against the cut, so a cut-off
                # viewer is told of nobody's departure but their own.
                left_at=p.left_at if cut_seq is None or p is viewer_participant else None,
            )
            for p in conv.participants.all()
        ],
        # The caller's own departure, lifted out of `participants` because it
        # is what the ROW is rendered from — read off the participant row, not
        # off `viewer_left_at`, so a detail read and every listing answer with
        # the same field rather than the `?left=true` page alone.
        left_at=viewer_participant.left_at if viewer_participant is not None else None,
        # The caller's own mark, and only ever the caller's — see the field's
        # docstring for why it is not on `participants` beside `left_at`.
        cleared_at=(
            viewer_participant.cleared_at if viewer_participant is not None else None
        ),
        access_mode=access_mode,
        can_post=can_post,
        description=conv.description,
        state=conv.state,
        hidden=conv.hidden_at is not None,
        pinned=bool(conv.pinned),
    )


# ── Helpers ──────────────────────────────────────────────────────────────


def _scoped(request):
    """All conversations in the request's scope (before participant scoping)."""
    return gate.scoped(request)


def _get_conversation(request, conversation_id):
    # Before the queries below are built: they are bounded by the mark.
    cutoff.lift_quietly(request.user.pk, conversation_id)
    # The last line rides along in the same SELECT here too: a single read
    # already knows its own seq, and annotating costs nothing where the
    # per-row fallback in `last_message_to_dto` would cost a query. Annotated
    # FOR the requesting user, so a thread they cleared draws a blank line
    # here exactly as it does on their list.
    return (
        services.with_last_message(_scoped(request), viewer=request.user)
        .prefetch_related("participants")
        .filter(id=conversation_id)
        .first()
    )


def _my_participant(conv, user):
    for p in conv.participants.all():
        if str(p.user_id) == str(user.id):
            return p
    return None


def _gate(conv, user):
    """``(participant, None)`` where the caller may read ``conv``, else
    ``(None, error response)``.

    The one gate every per-conversation view goes through. In a ROOM the row
    is created on first contact and the scope provider and the room's access
    policy are asked first, every time (a provider that cannot answer raises
    its own 503, an unresolvable policy raises ``AccessUnavailable``, 503);
    elsewhere the participant row is the membership. A room with an access
    policy answers a reader it leaves out with 404, the answer for a room
    that does not exist: the policy keeps the room's existence private too.
    """
    try:
        participant = gate.reader(conv, user, row=_my_participant(conv, user))
    except AccessUnavailable:
        return None, StapelErrorResponse(503, ERR_503_ACCESS_UNAVAILABLE)
    except services.NotScopeMember as exc:
        if exc.restricted:
            return None, StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        return None, StapelErrorResponse(403, ERR_403_NOT_PARTICIPANT)
    if participant is None:
        return None, StapelErrorResponse(403, ERR_403_NOT_PARTICIPANT)
    return participant, None


def _member(conv, user):
    """The caller's participant row where they may read ``conv``, else None
    (:func:`_gate` without the response)."""
    return _gate(conv, user)[0]


def _refusal(exc) -> StapelErrorResponse:
    """A :class:`services.SendRefused` as a response. The workspace boundary has
    its own key; a block, an authorizer's no and an unknown person share one
    that names none of them."""
    if isinstance(exc, services.BoundaryRefused):
        return StapelErrorResponse(403, ERR_403_WORKSPACE_BOUNDARY)
    if isinstance(exc, services.KindDisabled):
        return StapelErrorResponse(403, ERR_403_KIND_DISABLED)
    return StapelErrorResponse(403, ERR_403_SEND_REFUSED)


def _outage(exc) -> StapelErrorResponse:
    """A question nobody answered, as a retryable 503, never a 403 and never a
    delivered message."""
    if isinstance(exc, services.WorkspaceCheckUnavailable):
        return StapelErrorResponse(503, ERR_503_WORKSPACES_UNAVAILABLE)
    return StapelErrorResponse(503, ERR_503_BLOCKS_UNAVAILABLE)


#: Query-string spellings of "yes". A flag is on when it says so; anything else
#: (including "false", "0" and a typo) leaves the filter off, because a list
#: endpoint that 400s on a stray query parameter breaks every client that adds
#: one it knows nothing about.
_TRUTHY = {"true", "1", "yes", "on"}


def _flag(request, name: str) -> bool:
    """A boolean query parameter, read leniently — see :data:`_TRUTHY`."""
    return str(request.query_params.get(name, "")).strip().lower() in _TRUTHY


def _support_enabled() -> bool:
    return ConversationKind.SUPPORT in chat_settings.CHAT_KINDS


def _may_operate(request, conv=None) -> bool:
    """Operator authority, asked BEFORE the participant table is consulted.

    Every other support check reads ``ConversationParticipant`` — and assign
    writes that row, so a caller who reached assign had already answered its
    own question. This asks the seam instead. A provider that cannot find out
    raises (503); it never returns True on a failed lookup.
    """
    return get_scope_provider().can_operate(request, conv)


def _list_filters(qs, request):
    """The room-shaped filters of the conversation list, before paging.

    ``hidden``: a hidden room is off the default list; ``?hidden=true`` lists
    only hidden ones. ``pinned=true|false``, ``membership=scope|explicit``,
    ``subject=none|any`` and ``subject_type=<name>`` narrow; an unknown value
    of any of them is no filter (a list endpoint never 400s on a parameter
    a newer client sends).
    """
    params = request.query_params
    qs = qs.filter(hidden_at__isnull=not _flag(request, "hidden"))
    pinned = str(params.get("pinned", "")).strip().lower()
    if pinned in _TRUTHY:
        qs = qs.filter(pinned=True)
    elif pinned in {"false", "0", "no", "off"}:
        qs = qs.filter(pinned=False)
    membership = str(params.get("membership", "")).strip()
    if membership in Membership.values:
        qs = qs.filter(membership=membership)
    subject = str(params.get("subject", "")).strip().lower()
    if subject == "none":
        qs = qs.filter(subject_type="")
    elif subject == "any":
        qs = qs.exclude(subject_type="")
    subject_type = str(params.get("subject_type", "")).strip()
    if subject_type:
        qs = qs.filter(subject_type=subject_type)
    return qs


# ── Capabilities ───────────────────────────────────────────────────────────


def capabilities_to_dto() -> ChatCapabilitiesResponse:
    """This deployment's client-facing axes, read now (settings and the
    runtime registries), never from the committed ``docs/capabilities.json``."""
    from .activity import get_activity_states
    from .attachments import get_attachment_types
    from .moderation import moderation_installed
    from .notify import direct_message_push_enabled
    from .authorize import max_group_participants
    from .blocks import blocks_enforced
    from .boundary import boundary_on
    from .presence import viewing_lease_s
    from .subjects import subject_type_names

    return ChatCapabilitiesResponse(
        chat_kinds=[str(k) for k in chat_settings.CHAT_KINDS],
        attachments=bool(chat_settings.ATTACHMENTS),
        location_attachments=bool(chat_settings.LOCATION_ATTACHMENTS),
        attachment_types=[
            AttachmentTypeInfo(
                name=name,
                preview_kind=spec.get("preview_kind"),
                media=bool(spec.get("media")),
                point=bool(spec.get("point")),
                fields=[str(f) for f in spec.get("fields") or ()],
            )
            for name, spec in get_attachment_types().items()
        ],
        attachment_metadata=str(chat_settings.ATTACHMENT_METADATA),
        max_attachments=int(chat_settings.MAX_ATTACHMENTS),
        max_group_participants=max_group_participants(),
        blocks_enforced=blocks_enforced(),
        workspace_boundary=boundary_on(),
        disabled_kinds_readable=bool(chat_settings.DISABLED_KINDS_READABLE),
        max_preview_b64_bytes=int(chat_settings.MAX_PREVIEW_B64_BYTES),
        max_body_length=int(chat_settings.MAX_BODY_LENGTH),
        edit_window_s=int(chat_settings.EDIT_WINDOW_S),
        activity_states=[
            ActivityStateInfo(name=name, ttl_s=int(spec.get("ttl_s", 0)))
            for name, spec in get_activity_states().items()
        ],
        subject_types=list(subject_type_names()),
        moderation_target_type=(
            str(chat_settings.MODERATION_TARGET_TYPE or "")
            if moderation_installed() else ""
        ),
        direct_message_push=direct_message_push_enabled(),
        viewing_lease_s=viewing_lease_s(),
    )


@extend_schema(tags=["Chat"])
class CapabilitiesView(SerializerSeamMixin, APIView):
    """What this deployment's chat accepts — the runtime half of
    ``docs/capabilities.json``.

    Any signed-in user, no conversation needed: a chat UI only runs signed
    in, and an anonymous caller has no business learning subject-type names
    or the moderation target. Read at request time, so a host that registers
    a type at runtime is answered with it.
    """

    permission_classes = [permissions.IsAuthenticated]
    response_serializer_class = ChatCapabilitiesResponseSerializer

    @extend_schema(
        description=(
            "The client-facing axes of this deployment: conversation kinds, "
            "attachment switches, the attachment-type and activity-state "
            "registries, and the limits a composer enforces before sending."
        ),
        responses={200: ChatCapabilitiesResponseSerializer},
    )
    def get(self, request):  # noqa: R007
        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(capabilities_to_dto()))


# ── Conversation views ─────────────────────────────────────────────────────


@extend_schema(tags=["Chat"])
class ConversationListCreateView(SerializerSeamMixin, APIView):
    """List the requesting user's conversations, or create one."""

    permission_classes = [permissions.IsAuthenticated]
    request_serializer_class = CreateConversationRequestSerializer
    response_serializer_class = ConversationResponseSerializer
    pagination_class = ConversationListPagination

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="search",
                type=str,
                location=OpenApiParameter.QUERY,
                description=(
                    "Case-insensitive substring over the four things an inbox "
                    "row draws: the conversation's TITLE, the COUNTERPART'S "
                    "DISPLAY NAME (the user-model "
                    "fields STAPEL_CHAT['SEARCH_NAME_FIELDS'] names — username, "
                    "first name and last name out of the box), the SUBJECT "
                    "CARD'S TITLE where the thread carries a subject (the "
                    "fields that subject type's `search_fields` policy names, "
                    "`title` by default), and the LAST MESSAGE'S body — the "
                    "very text that row's `last_message.body_preview` ships, "
                    "one rule for both. A tombstone is never matched (it draws "
                    "as deleted), and neither is a system marker, unless this "
                    "deployment gave that marker words in "
                    "STAPEL_CHAT['SYSTEM_LINE_LABELS'] — then the row draws "
                    "the label and those words find it. Filters BEFORE paging: anchor, "
                    "direction and limit walk the filtered list and mean "
                    "exactly what they mean without a search. Blank or "
                    "whitespace-only is no search at all. Subject-card matching covers "
                    "the newest STAPEL_CHAT['SEARCH_SUBJECT_SCAN'] subject "
                    "threads (500 by default); older ones are still matched by "
                    "title, name and last line."
                ),
            ),
            OpenApiParameter(
                name="hidden", type=bool, location=OpenApiParameter.QUERY,
                description=(
                    "A hidden room (PATCH hidden=true) is off the default list. "
                    "`true` lists ONLY hidden rooms; any other value is the "
                    "default list. A hidden room is still readable by id."
                ),
            ),
            OpenApiParameter(
                name="pinned", type=bool, location=OpenApiParameter.QUERY,
                description="`true`: only pinned rooms; `false`: only unpinned. Anything else: no filter.",
            ),
            OpenApiParameter(
                name="membership", location=OpenApiParameter.QUERY,
                type={
                    "type": "string",
                    "enum": ["explicit", "scope"],
                    "description": "Which kind of membership a listed conversation has: `scope` (a room) or `explicit` (a participant thread).",
                },
                description="`scope`: only rooms; `explicit`: only participant threads. Anything else: no filter.",
            ),
            OpenApiParameter(
                name="subject", location=OpenApiParameter.QUERY,
                type={
                    "type": "string",
                    "enum": ["none", "any"],
                    "description": "Whether a listed conversation is about a subject: `any` (about one) or `none` (about nothing).",
                },
                description="`none`: only threads about no subject (general rooms); `any`: only threads about one.",
            ),
            OpenApiParameter(
                name="subject_type", type=str, location=OpenApiParameter.QUERY,
                description="Only threads about a subject of this registered type.",
            ),
            OpenApiParameter(
                name="unread",
                type=bool,
                location=OpenApiParameter.QUERY,
                description=(
                    "`true` returns only conversations whose `unread_count` is "
                    "above zero for the caller — the same rule that produces "
                    "the number on each row (messages past your read marker, "
                    "written by somebody else, tombstones and system lines "
                    "excluded). Any other value is no filter. Composes with "
                    "`search` (both narrow, then the page is taken)."
                ),
            ),
            OpenApiParameter(
                name="left",
                type=bool,
                location=OpenApiParameter.QUERY,
                description=(
                    "`true` returns ONLY the threads the caller has LEFT — the "
                    "exact complement of the default list, never a widening of "
                    "it, so a shown thread is on one of the two and never on "
                    "both; an empty direct conversation is on neither. "
                    "It exists because leaving destroys nothing: without a "
                    "listing that shows them, a thread left by mistake is "
                    "reachable only by a URL somebody kept. Ordered by WHEN "
                    "THE CALLER LEFT, newest departure first — so `anchor` is "
                    "that timestamp on this list, not `updated_at` — and every "
                    "row carries it as `left_at`. `search` and `unread` "
                    "compose exactly as they do on the default list. Any other "
                    "value is the default list, unchanged. `POST "
                    "/conversations/{id}/rejoin` is the way back."
                ),
            ),
        ],
        responses={200: ConversationResponseSerializer(many=True)},
    )
    def get(self, request):  # noqa: R007
        # Room filters (`hidden`, `pinned`, `membership`, `subject`,
        # `subject_type`) are applied by `_list_filters`, before paging.
        # Whose list this is — a party to the thread who has not left it. The
        # rule lives in the service (`services.inbox_of`) because the badge,
        # the `unread=true` chip and this list must never disagree about which
        # threads are on it. `?left=true` asks for its exact complement
        # (`services.left_of`), which is the only listing a left thread is on.
        left_only = _flag(request, "left")
        base = _scoped(request)
        # Before the queries below are built: they are bounded by the marks.
        cutoff.lift_quietly(request.user.pk)
        # Rooms of the caller's scope reach the inbox before they were ever
        # opened, and rooms of a scope the caller left drop off it.
        services._join_scope_rooms(
            base,
            viewer=request.user,
            scope_key=get_scope_provider().resolve(request),
        )
        qs = (
            services.left_of(base, viewer=request.user)
            if left_only
            else services.inbox_of(base, viewer=request.user)
        )
        qs = services._exclude_foreign_rooms(qs, viewer=request.user).prefetch_related(
            "participants"
        )
        qs = _list_filters(qs, request)
        # `unread=true` and `search` annotate what they filter on; what the
        # rows draw is read after paging (`services.with_page_rows`).
        qs, resolved_subjects = services.filter_inbox(
            qs,
            viewer=request.user,
            search=request.query_params.get("search") or "",
            unread_only=_flag(request, "unread"),
        )
        # Same paging primitive, a different anchor: a left list is walked by
        # the departure, an inbox by the thread's own last activity.
        paginator = (
            LeftConversationListPagination()
            if left_only
            else self.pagination_class()
        )
        if paginator.anchor_field == "updated_at":
            qs, field = services.with_viewer_activity(qs, viewer=request.user)
            paginator.anchor_field, paginator.ordering = field, f"-{field}"
        page = paginator.paginate_queryset(qs, request)
        # The unread count and the last line of every row of the page, in one
        # query. The count is `unread=true`'s own rule, so the filter and the
        # badge cannot disagree; the line saves a client one request per row.
        services.with_page_rows(page, viewer=request.user)
        # ONE card call per subject type for the whole page. Resolving per
        # conversation would make a fifty-row inbox fifty round trips, which
        # is why the provider contract is a batch in the first place. A search
        # that already resolved these cards hands them over rather than making
        # the same provider answer the same keys twice in one request.
        cards = services.subject_cards_for(
            page, resolved=resolved_subjects, viewer=request.user
        )
        # Same batching rule for presence: one query for every participant on
        # the page, never one per row.
        presence = services.presence_for(page, viewer=request.user)
        states = services.room_states(page, viewer=request.user)
        response_cls = self.get_response_serializer_class()
        items = [
            response_cls(
                conversation_to_dto(
                    c, _my_participant(c, request.user), cards.get(str(c.id)), presence,
                    states.get(c.pk),
                )
            ).data
            for c in page
        ]
        return paginator.get_paginated_response(items)

    @extend_schema(
        request=CreateConversationRequestSerializer,
        responses={201: ConversationResponseSerializer},
    )
    def post(self, request):  # noqa: R007
        ser = self.get_request_serializer_class()(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        kind = data.kind
        if kind not in _VALID_KINDS:
            return StapelErrorResponse(400, ERR_400_INVALID_KIND)
        if kind not in chat_settings.CHAT_KINDS:
            return StapelErrorResponse(400, ERR_400_KIND_DISABLED)
        scope_key = get_scope_provider().resolve(request)
        participant_ids = data.participant_ids or []

        subject_type = (data.subject_type or "").strip()
        subject_key = (data.subject_key or "").strip()
        membership = (data.membership or Membership.EXPLICIT).strip()
        if membership not in Membership.values or (
            membership == Membership.SCOPE and kind != ConversationKind.GROUP
        ):
            return StapelErrorResponse(400, ERR_400_INVALID_MEMBERSHIP)

        try:
            if kind == ConversationKind.DIRECT:
                others = [
                    pid for pid in participant_ids
                    if services._user_pk(pid) != request.user.pk
                ]
                if len(others) != 1:
                    return StapelErrorResponse(400, ERR_400_INVALID_DIRECT)
                conv = services.create_direct(
                    owner=request.user,
                    other_user_id=others[0],
                    scope_key=scope_key,
                    subject_type=subject_type,
                    subject_key=subject_key,
                )
            elif kind == ConversationKind.GROUP and membership == Membership.SCOPE:
                if participant_ids:
                    return StapelErrorResponse(400, ERR_400_INVALID_MEMBERSHIP)
                if not get_scope_provider().can_manage_rooms(request, scope_key):
                    return StapelErrorResponse(403, ERR_403_ROOMS_FORBIDDEN)
                conv = services.create_room(
                    scope_key=scope_key,
                    title=data.title or "",
                    creator=request.user,
                    subject_type=subject_type,
                    subject_key=subject_key,
                    description=data.description or "",
                )
                if not subject_type:
                    # A topic a manager opened; a subject's room is not news.
                    from .notify import schedule_topic_notifications

                    schedule_topic_notifications(conv, request.user)
            elif kind == ConversationKind.GROUP:
                conv = services.create_group(
                    owner=request.user,
                    participant_ids=participant_ids,
                    scope_key=scope_key,
                    subject_type=subject_type,
                    subject_key=subject_key,
                )
            else:  # support
                # A support thread is about the deployment, not about an
                # object in it; a subject here would be a field nobody reads.
                conv = services.create_support(
                    customer=request.user, scope_key=scope_key
                )
        except services.UnknownSubjectType:
            return StapelErrorResponse(400, ERR_400_UNKNOWN_SUBJECT_TYPE)
        except services.IncompleteSubject:
            return StapelErrorResponse(400, ERR_400_INCOMPLETE_SUBJECT)
        except services.TooManyParticipants as exc:
            return StapelErrorResponse(
                400, ERR_400_TOO_MANY_PARTICIPANTS, params={"max": exc.limit}
            )
        except services.SendRefused as exc:
            # A block stands between these two and there is no thread yet, or
            # the authorizer refuses one of the people named, or one of them
            # does not exist.
            # The SAME 403 and the same key a refused send answers with —
            # never a second one. A client that could tell "refused to open"
            # from "refused to send" could tell a block from a coincidence,
            # and a key that named the block would announce it to the person
            # it is against. Note this cannot be reached when the thread
            # already exists: that is a read of history, and a block does not
            # take history away.
            return _refusal(exc)
        except services.BlockCheckUnavailable as exc:
            # 503, never 403 and never a created thread. An outage is not
            # consent: opening the thread anyway would put a blocked party in
            # front of somebody who blocked them because a service blinked.
            return _outage(exc)

        conv = (
            Conversation.objects.prefetch_related("participants")
            .filter(id=conv.id)
            .first()
        )
        cards = services.subject_cards_for([conv], viewer=request.user)
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(
                conversation_to_dto(
                    conv,
                    _my_participant(conv, request.user),
                    cards.get(str(conv.id)),
                    services.presence_for([conv], viewer=request.user),
                    services.room_states([conv], viewer=request.user).get(conv.pk),
                )
            ),
            status=status.HTTP_201_CREATED,
        )


@extend_schema(tags=["Chat"], parameters=[CONVERSATION_ID])
class ConversationDetailView(SerializerSeamMixin, APIView):
    """Retrieve a single conversation, or LEAVE it (participant-only).

    ``DELETE`` is the caller leaving — never a hard delete of the thread. It
    answered ``405`` until 0.8.5, so a person had no way out of a
    conversation at all and a test fixture had no way to clean one up. What
    it does and does not touch is stated once, in
    :func:`stapel_chat.services.leave_conversation`; the short version is
    that it hides the thread from the caller and takes nothing away from
    anybody else. Since 0.8.6 it is undoable: the hidden thread is listed by
    ``GET /conversations?left=true`` and put back by
    :class:`RejoinConversationView`. Staff erasure is not on this surface:
    user data has one
    deletion path in this fleet (``user.deleted`` →
    :class:`~stapel_chat.gdpr.ChatGDPRProvider`), and a second door onto the
    same rows is a second door to get wrong.
    """

    permission_classes = [permissions.IsAuthenticated]
    response_serializer_class = ConversationResponseSerializer

    @extend_schema(responses={200: ConversationResponseSerializer})
    def get(self, request, conversation_id):  # noqa: R007
        conv = _get_conversation(request, conversation_id)
        if conv is None:
            return StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        participant, denied = _gate(conv, request.user)
        if denied is not None:
            return denied
        cards = services.subject_cards_for([conv], viewer=request.user)
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(
                conversation_to_dto(
                    conv,
                    participant,
                    cards.get(str(conv.id)),
                    services.presence_for([conv], viewer=request.user),
                    services.room_states([conv], viewer=request.user).get(conv.pk),
                )
            )
        )

    @extend_schema(
        request=UpdateRoomRequestSerializer,
        responses={200: ConversationResponseSerializer},
    )
    def patch(self, request, conversation_id):  # noqa: R007
        """Change a ROOM's card: rename, describe, close/reopen, hide, pin.

        Needs ``ScopeProvider.can_update_rooms`` (defaults to the room-creation
        authority) and read access to the room. Omitted fields are left
        alone; a PATCH that changes nothing answers ``200`` with the room and
        writes, emits and announces nothing. See
        :func:`services.update_room` for what each change does.
        """
        conv = _get_conversation(request, conversation_id)
        if conv is None:
            return StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        participant, denied = _gate(conv, request.user)
        if denied is not None:
            return denied
        if not services.is_room(conv):
            return StapelErrorResponse(400, ERR_400_NOT_A_ROOM)
        if not get_scope_provider().can_update_rooms(request, conv.scope_key):
            return StapelErrorResponse(403, ERR_403_ROOMS_FORBIDDEN)
        ser = UpdateRoomRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        try:
            services.update_room(
                conversation=conv,
                actor=request.user,
                changes={
                    name: getattr(data, name)
                    for name in services.ROOM_FIELDS
                    if getattr(data, name, None) is not None
                },
            )
        except ValueError:
            return StapelErrorResponse(400, ERR_400_INVALID_ROOM_STATE)
        conv = _get_conversation(request, conversation_id)
        participant = _my_participant(conv, request.user)
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(
                conversation_to_dto(
                    conv,
                    participant,
                    services.subject_cards_for([conv], viewer=request.user).get(
                        str(conv.id)
                    ),
                    services.presence_for([conv], viewer=request.user),
                    services.room_states([conv], viewer=request.user).get(conv.pk),
                )
            )
        )

    @extend_schema(request=None, responses={204: None})
    def delete(self, request, conversation_id):  # noqa: R007
        """Leave the conversation. ``204``, and ``204`` again on a retry.

        Idempotent on purpose: a client that lost the response and retried,
        and a client leaving a thread it already left, are the same request
        and get the same answer. A second call posts no second system line —
        the service returns False and writes nothing.

        A caller who is not a party gets ``403`` with the module's one
        membership key, the same answer ``GET`` on this exact URL gives them.
        """
        conv = _get_conversation(request, conversation_id)
        if conv is None:
            return StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        _, denied = _gate(conv, request.user)
        if denied is not None:
            return denied
        services.leave_conversation(conversation=conv, user=request.user)
        return StapelResponse(status=status.HTTP_204_NO_CONTENT)


@extend_schema(tags=["Chat"], parameters=[CONVERSATION_ID])
class RejoinConversationView(SerializerSeamMixin, APIView):
    """Take back a departure — ``POST /conversations/{id}/rejoin`` -> ``204``.

    The way back from ``DELETE`` on the same thread, and the reason
    ``?left=true`` exists at all: leaving destroys nothing, so a person who
    pressed it by mistake needs a listing that shows the thread and a control
    that undoes it, or the thread is reachable only by a URL they kept.

    A verb beside ``read`` rather than a ``PATCH`` on the conversation: this
    module spells its state transitions as named POSTs (``read``,
    ``activity``, ``assign``, ``resolve``, ``reopen``), and a ``PATCH`` with a
    ``left_at: null`` body would invite a caller to send some other instant —
    a field whose only legal value is the one the server writes is not a field.

    ``204``, and ``204`` again on a retry: a client that lost the response and
    a client rejoining a thread it is already in are the same request. The
    thread comes back with the badge it had and where the departure left it —
    :func:`services.rejoin_conversation` touches the read markers and the
    conversation's ``updated_at`` not at all. A caller who is not a party gets
    ``403`` with the module's one membership key: this is an undo, never a way
    into a conversation nobody put you in.
    """

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(request=None, responses={204: None})
    def post(self, request, conversation_id):  # noqa: R007
        conv = _get_conversation(request, conversation_id)
        if conv is None:
            return StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        _, denied = _gate(conv, request.user)
        if denied is not None:
            return denied
        services.rejoin_conversation(conversation=conv, user=request.user)
        return StapelResponse(status=status.HTTP_204_NO_CONTENT)


@extend_schema(tags=["Chat"], parameters=[CONVERSATION_ID])
class ClearConversationView(SerializerSeamMixin, APIView):
    """Clear your own history of a thread — ``POST /conversations/{id}/clear``
    -> ``204``.

    The standard messenger affordance, and standard in what it does NOT do.
    The caller's participant row is stamped ``cleared_at`` and **no message is
    deleted, edited or touched in any way**: everything created at or before
    that instant simply stops being served to this caller — it leaves their
    message list, their ``unread_count``, their ``last_message`` preview and
    their ``?search=``. The other participant's thread does not change by a
    field. This is why it exists as a mark rather than a delete: a thread is
    the record of a deal between two people, a participant may erase only the
    words they wrote themselves (``error.403.chat_not_author``), and nobody at
    all may erase the system lines — a "clear history" that removed rows would
    hand either party exactly the power the rest of this module refuses them.

    The thread stays on the list, live and writable. The mark is a floor on
    ``created_at``, never a state on a message, so the next line either side
    writes is after it and is listed, counted and previewed normally — which
    is the difference between this and leaving (``DELETE`` on the same URL,
    which takes the thread off the list and leaves the history alone: the
    exact opposite half).

    **Not idempotent, on purpose.** Clearing again moves the mark to now, and
    a client that lost the response and retried has cleared a thread it had
    just cleared — which changes nothing it can see unless something arrived
    in between, in which case moving the mark is what the person asked for.
    ``204`` every time, because there is nothing to say: the new mark is on
    the conversation (``cleared_at``) and on the caller's own inbox stream
    (``chat.conversation.cleared``), which is where a second tab learns of it.

    A caller who is not a party gets ``403`` with the module's one membership
    key, the same answer ``GET`` on this conversation gives them.
    """

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(request=None, responses={204: None})
    def post(self, request, conversation_id):  # noqa: R007
        conv = _get_conversation(request, conversation_id)
        if conv is None:
            return StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        _, denied = _gate(conv, request.user)
        if denied is not None:
            return denied
        services.clear_conversation(conversation=conv, user=request.user)
        return StapelResponse(status=status.HTTP_204_NO_CONTENT)


@extend_schema(tags=["Chat"], parameters=[CONVERSATION_ID])
class MessageListCreateView(SerializerSeamMixin, APIView):
    """History (anchor by seq, both directions) or send a message."""

    permission_classes = [permissions.IsAuthenticated]
    request_serializer_class = SendMessageRequestSerializer
    response_serializer_class = MessageResponseSerializer
    pagination_class = MessageHistoryPagination

    @extend_schema(responses={200: MessageResponseSerializer(many=True)})
    def get(self, request, conversation_id):  # noqa: R007
        conv = _get_conversation(request, conversation_id)
        if conv is None:
            return StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        participant, denied = _gate(conv, request.user)
        if denied is not None:
            return denied
        # History starts where this reader's own `cleared_at` says it does —
        # the one rule (`services.visible_messages`) the single-message read
        # and the socket's replay go through too, so a message that is off
        # this person's thread cannot come back through another door.
        bounds = services.history_bounds(participant, conv)
        qs = services.visible_messages(
            Message.objects.filter(conversation=conv), **bounds
        ).select_related("sender", "reply_to")
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(qs, request)
        response_cls = self.get_response_serializer_class()
        # Every attachment URL on the page in one batched describe, granted
        # only after the participant check above.
        resolved = resolve_messages(page)
        moderator = services.can_moderate(request.user, conv.scope_key)
        items = [
            response_cls(
                message_to_dto(
                    m, resolved[str(m.pk)], viewer=request.user, moderator=moderator,
                    **bounds,
                )
            ).data
            for m in page
        ]
        return paginator.get_paginated_response(items)

    @extend_schema(
        request=SendMessageRequestSerializer,
        responses={201: MessageResponseSerializer},
    )
    def post(self, request, conversation_id):  # noqa: R007
        conv = _get_conversation(request, conversation_id)
        if conv is None:
            return StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        participant, denied = _gate(conv, request.user)
        if denied is not None:
            return denied
        ser = self.get_request_serializer_class()(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        body = data.body or ""
        attachments = data.attachments or []
        if not body.strip() and not attachments:
            return StapelErrorResponse(400, ERR_400_EMPTY_MESSAGE)
        if attachments and not chat_settings.ATTACHMENTS:
            return StapelErrorResponse(400, ERR_400_ATTACHMENTS_DISABLED)
        if len(body) > chat_settings.MAX_BODY_LENGTH:
            return StapelErrorResponse(400, ERR_400_BODY_TOO_LONG)
        reply_to = None
        if data.reply_to:
            reply_to = Message.objects.filter(
                pk=data.reply_to, conversation=conv
            ).first()
            if reply_to is None:
                return StapelErrorResponse(400, ERR_400_INVALID_REPLY)
        try:
            msg = services.post_message(
                conversation=conv,
                sender=request.user,
                body=body,
                attachments=list(attachments),
                reply_to=reply_to,
                client_msg_id=data.client_msg_id or "",
                mention_ids=list(data.mention_ids or [])[:50],
            )
        except services.InvalidReply:
            return StapelErrorResponse(400, ERR_400_INVALID_REPLY)
        except services.NotScopeMember as exc:
            return StapelErrorResponse(
                *((404, ERR_404_CONVERSATION_NOT_FOUND) if exc.restricted
                  else (403, ERR_403_NOT_PARTICIPANT))
            )
        except services.WriteForbidden:
            return StapelErrorResponse(403, ERR_403_WRITE_FORBIDDEN)
        except services.RoomClosed:
            return StapelErrorResponse(403, ERR_403_ROOM_CLOSED)
        except AccessUnavailable:
            return StapelErrorResponse(503, ERR_503_ACCESS_UNAVAILABLE)
        except services.SendRefused as exc:
            # 403 with a key that names no block. The blocked party is told
            # the message did not send, and nothing else — not who blocked
            # whom, not that a block exists. Anything more turns a quiet
            # boundary into a notification.
            return _refusal(exc)
        except services.BlockCheckUnavailable as exc:
            # 503, never 403 and never a delivered message. An outage is not
            # consent, and a 403 here would tell a sender they are blocked
            # when in fact the block store is down.
            return _outage(exc)
        except UnknownAttachmentType:
            return StapelErrorResponse(400, ERR_400_UNKNOWN_ATTACHMENT_TYPE)
        except InvalidAttachment:
            return StapelErrorResponse(400, ERR_400_INVALID_ATTACHMENT)
        except AttachmentCheckUnavailable:
            return StapelErrorResponse(503, ERR_503_ATTACHMENT_UNAVAILABLE)
        except AttachmentNotOwned as exc:
            return StapelErrorResponse(
                403, ERR_403_ATTACHMENT_NOT_OWNED, {"index": exc.index}
            )
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(
                message_to_dto(
                    msg, viewer=request.user, cleared_at=participant.cleared_at
                )
            ),
            status=status.HTTP_201_CREATED
        )


@extend_schema(tags=["Chat"], parameters=[CONVERSATION_ID, MESSAGE_ID])
class MessageDetailView(SerializerSeamMixin, APIView):
    """Read one message by id; edit or delete it (author only).

    ``GET`` answers exactly what the history would list for this message, to
    exactly the callers the history admits: the conversation's read gate
    (participant; scope membership and the access policy for a room; hidden
    and closed rooms stay readable), the caller's own ``cleared_at`` (a
    cleared message is ``404``, as the history does not list it), a hidden
    message whole only for its author and the scope's moderators, a tombstone
    as a tombstone. An id from another conversation is ``404
    chat_message_not_found``, the answer for one that does not exist. Its
    ``seq`` opens the history around it:
    ``GET …/messages?anchor=<seq>&direction=center``.

    ``PATCH`` / ``DELETE`` are the HTTP twin of the socket's ``edit`` / ``delete`` frames — same service
    calls, same emits, same fan-out. It exists so a client that has just
    rehydrated over REST is not obliged to open a socket to correct a typo,
    not because REST is the intended path: the socket is.

    ``DELETE`` leaves a **tombstone** and answers ``200`` with the stripped
    message, not ``204``. The body is the point — the caller (and every other
    subscriber, over the socket) is handed the exact row shape that says "this
    id is now empty", which is what a local cache purges against.
    """

    permission_classes = [permissions.IsAuthenticated]
    request_serializer_class = EditMessageRequestSerializer
    response_serializer_class = MessageResponseSerializer

    def _load(self, request, conversation_id, message_id):
        conv = _get_conversation(request, conversation_id)
        if conv is None:
            return None, None, StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        participant, denied = _gate(conv, request.user)
        if denied is not None:
            return None, None, denied
        # A message this caller cleared is not in their thread, so it is not
        # found by its id either: 404, the same answer the history gives by
        # simply not listing it. Anything else would leave the one door open
        # through which a cleared message can still be read back.
        msg = (
            services.visible_messages(
                Message.objects.filter(pk=message_id, conversation=conv),
                **services.history_bounds(participant, conv),
            )
            .select_related("conversation", "reply_to")
            .first()
        )
        if msg is None:
            return None, None, StapelErrorResponse(404, ERR_404_MESSAGE_NOT_FOUND)
        return participant, msg, None

    @extend_schema(request=None, responses={200: MessageResponseSerializer})
    def get(self, request, conversation_id, message_id):  # noqa: R007
        participant, msg, err = self._load(request, conversation_id, message_id)
        if err is not None:
            return err
        # The scope provider is asked only where its answer changes the
        # payload: a hidden message's body and who hid it.
        moderator = msg.hidden_at is not None and services.can_moderate(
            request.user, msg.conversation.scope_key
        )
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(
                message_to_dto(
                    msg, viewer=request.user, moderator=moderator,
                    **services.history_bounds(participant, msg.conversation),
                )
            )
        )

    @extend_schema(
        request=EditMessageRequestSerializer,
        responses={200: MessageResponseSerializer},
    )
    def patch(self, request, conversation_id, message_id):  # noqa: R007
        participant, msg, err = self._load(request, conversation_id, message_id)
        if err is not None:
            return err
        ser = self.get_request_serializer_class()(data=request.data)
        ser.is_valid(raise_exception=True)
        body = (ser.validated_data.body or "").strip()
        if not body:
            return StapelErrorResponse(400, ERR_400_EMPTY_MESSAGE)
        if len(body) > chat_settings.MAX_BODY_LENGTH:
            return StapelErrorResponse(400, ERR_400_BODY_TOO_LONG)
        try:
            msg = services.edit_message(message=msg, editor=request.user, body=body)
        except services.NotAuthor:
            return StapelErrorResponse(403, ERR_403_NOT_AUTHOR)
        except services.WriteForbidden:
            return StapelErrorResponse(403, ERR_403_WRITE_FORBIDDEN)
        except services.RoomClosed:
            return StapelErrorResponse(403, ERR_403_ROOM_CLOSED)
        except services.MessageHidden:
            return StapelErrorResponse(403, ERR_403_MESSAGE_HIDDEN)
        except services.MessageGone:
            return StapelErrorResponse(400, ERR_400_MESSAGE_DELETED)
        except services.NotEditable:
            return StapelErrorResponse(400, ERR_400_NOT_EDITABLE)
        except services.SendRefused as exc:
            return _refusal(exc)
        except services.BlockCheckUnavailable as exc:
            return _outage(exc)
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(
                message_to_dto(
                    msg, viewer=request.user, cleared_at=participant.cleared_at
                )
            )
        )

    @extend_schema(request=None, responses={200: MessageResponseSerializer})
    def delete(self, request, conversation_id, message_id):  # noqa: R007
        _, msg, err = self._load(request, conversation_id, message_id)
        if err is not None:
            return err
        try:
            msg = services.delete_message(message=msg, actor=request.user)
        except services.NotAuthor:
            return StapelErrorResponse(403, ERR_403_NOT_AUTHOR)
        except services.SendRefused as exc:
            return _refusal(exc)
        except services.BlockCheckUnavailable as exc:
            return _outage(exc)
        except services.RoomClosed:
            return StapelErrorResponse(403, ERR_403_ROOM_CLOSED)
        response_cls = self.get_response_serializer_class()
        return StapelResponse(response_cls(message_to_dto(msg, viewer=request.user)))


class _ModerationView(SerializerSeamMixin, APIView):
    """Shared loading for the moderator's message actions."""

    permission_classes = [permissions.IsAuthenticated]
    response_serializer_class = MessageResponseSerializer

    def _load(self, request, conversation_id, message_id):
        conv = _get_conversation(request, conversation_id)
        if conv is None:
            return None, StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        participant, denied = _gate(conv, request.user)
        if denied is not None:
            return None, denied
        if not services.can_moderate(request.user, conv.scope_key):
            return None, StapelErrorResponse(403, ERR_403_NOT_MODERATOR)
        # A message the moderator cleared from their own history is still
        # moderated; one from after they were cut off does not exist for them.
        msg = services.visible_messages(
            Message.objects.filter(pk=message_id, conversation=conv),
            cleared_at=None, cut_seq=cutoff.cut_of(participant, conv),
        ).first()
        if msg is None:
            return None, StapelErrorResponse(404, ERR_404_MESSAGE_NOT_FOUND)
        return msg, None

    def _answer(self, request, msg):
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(message_to_dto(msg, viewer=request.user, moderator=True))
        )


@extend_schema(tags=["Chat"], parameters=[CONVERSATION_ID, MESSAGE_ID])
class HideMessageView(_ModerationView):
    """Hide a message, keeping its content (``ScopeProvider.can_moderate``).

    Every shared surface then carries it as a tombstone (``hidden: true``,
    empty body): socket frames and replay, the inbox line, search, unread.
    Its author and moderators still read it here. Idempotent."""

    request_serializer_class = HideMessageRequestSerializer

    @extend_schema(
        request=HideMessageRequestSerializer,
        responses={200: MessageResponseSerializer},
    )
    def post(self, request, conversation_id, message_id):  # noqa: R007
        msg, err = self._load(request, conversation_id, message_id)
        if err is not None:
            return err
        ser = HideMessageRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            msg = services.hide_message(
                message=msg, actor=request.user, reason=ser.validated_data.reason or ""
            )
        except services.SendRefused as exc:
            return _refusal(exc)
        except services.BlockCheckUnavailable as exc:
            return _outage(exc)
        return self._answer(request, msg)


@extend_schema(tags=["Chat"], parameters=[CONVERSATION_ID, MESSAGE_ID])
class UnhideMessageView(_ModerationView):
    """Lift a hide (moderators): re-delivered whole to every reader."""

    @extend_schema(request=None, responses={200: MessageResponseSerializer})
    def post(self, request, conversation_id, message_id):  # noqa: R007
        msg, err = self._load(request, conversation_id, message_id)
        if err is not None:
            return err
        try:
            msg = services.unhide_message(message=msg, actor=request.user)
        except services.SendRefused as exc:
            return _refusal(exc)
        except services.BlockCheckUnavailable as exc:
            return _outage(exc)
        return self._answer(request, msg)


@extend_schema(tags=["Chat"], parameters=[CONVERSATION_ID, MESSAGE_ID])
class MoveMessageView(_ModerationView):
    """Move a message to another room of the same scope (moderators of that
    scope who read both rooms). Answers ``201`` with the COPY; the original
    becomes a tombstone whose ``moved_to`` names it. See
    ``services.move_message`` for what moves and what does not."""

    request_serializer_class = MoveMessageRequestSerializer

    @extend_schema(
        request=MoveMessageRequestSerializer,
        responses={201: MessageResponseSerializer},
    )
    def post(self, request, conversation_id, message_id):  # noqa: R007
        msg, err = self._load(request, conversation_id, message_id)
        if err is not None:
            return err
        ser = MoveMessageRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            target = _get_conversation(request, ser.validated_data.conversation_id)
        except (ValidationError, ValueError):
            target = None
        if target is None:
            return StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        _p, denied = _gate(target, request.user)
        if denied is not None:
            return denied
        try:
            copy = services.move_message(message=msg, target=target, actor=request.user)
        except services.MoveRefused:
            return StapelErrorResponse(400, ERR_400_MOVE_REFUSED)
        except services.WriteForbidden:
            return StapelErrorResponse(403, ERR_403_WRITE_FORBIDDEN)
        except services.NotScopeMember as exc:
            return StapelErrorResponse(
                *((404, ERR_404_CONVERSATION_NOT_FOUND) if exc.restricted
                  else (403, ERR_403_NOT_PARTICIPANT))
            )
        except AccessUnavailable:
            return StapelErrorResponse(503, ERR_503_ACCESS_UNAVAILABLE)
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(message_to_dto(copy, viewer=request.user, moderator=True)),
            status=status.HTTP_201_CREATED,
        )


def _open_url(attachment: dict):
    """The URL an attachment opens at: the original rung, else the largest
    rung, else a poster. ``None`` when the read resolved none."""
    rungs = [
        v for v in (attachment.get("variants") or [])
        if isinstance(v, dict) and v.get("url")
    ]
    for rung in rungs:
        if rung.get("tier") == "original":
            return rung["url"]
    sized = [r for r in rungs if isinstance(r.get("tier"), int)]
    if sized:
        return max(sized, key=lambda r: r["tier"])["url"]
    if rungs:
        return rungs[0]["url"]
    return attachment.get("poster_url") or None


@extend_schema(tags=["Chat"], parameters=[CONVERSATION_ID, MESSAGE_ID, ATTACHMENT_INDEX])
class MessageAttachmentView(SerializerSeamMixin, APIView):
    """Open one attachment: a redirect to a URL resolved for this request.

    The link that does not expire. A private CDN object is served by a signed
    URL that lives minutes, so anything kept longer than a page view — a
    download button, an e-mail, a push notification, a bus event — carries
    this route instead (``href`` on every attachment). Each request repeats
    the history's own checks (participant, the caller's cleared mark, not a
    tombstone) before anything is resolved, and answers ``302`` to the fresh
    URL with ``Cache-Control: private, no-store``.

    The conversation is found by id, not through the request's scope: a
    browser opens this link without the active-scope header, so a reader of a
    conversation in any scope they belong to is admitted by the same read
    gate as everywhere else. Outside the request's scope an explicit thread
    also requires the caller to still be a member of its scope (the scope
    provider's ``is_scope_member``), and every refusal there, a provider that
    could not answer included, is ``404``, as for a conversation that does not
    exist.
    """

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=None,
        responses={302: OpenApiResponse(description="Redirect to a freshly resolved URL")},
    )
    def get(self, request, conversation_id, message_id, index):  # noqa: R007
        # Looked up by id alone: a browser opens this link from <img>/<audio>/
        # <a>, which sends the session but never the active-scope header, so
        # the request's scope is not the conversation's. `_gate` is the access.
        cutoff.lift_quietly(request.user.pk, conversation_id)
        conv = (
            Conversation.objects.prefetch_related("participants")
            .filter(id=conversation_id)
            .first()
        )
        if conv is None:
            return StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)

        def in_scope():
            return _scoped(request).filter(pk=conv.pk).exists()

        # Outside the caller's scope every refusal, including a provider that
        # could not answer, reads as a conversation that does not exist.
        not_found = StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        try:
            participant, denied = _gate(conv, request.user)
        except APIException:
            if not in_scope():
                return not_found
            raise
        if denied is not None:
            return denied if in_scope() else not_found
        if not services.is_room(conv) and not in_scope():
            # An explicit thread's row outlives the scope: the socket's
            # question for a request that names none.
            try:
                member = gate.in_scope(conv, request)
            except APIException:
                member = False
            if not member:
                return not_found
        msg = services.visible_messages(
            Message.objects.filter(pk=message_id, conversation=conv),
            **services.history_bounds(participant, conv),
        ).first()
        if msg is None:
            return StapelErrorResponse(404, ERR_404_MESSAGE_NOT_FOUND)
        if msg.deleted_at is not None or index >= len(msg.attachments or []):
            return StapelErrorResponse(404, ERR_404_ATTACHMENT_NOT_FOUND)
        if msg.hidden_at is not None and not services.may_read_hidden(
            msg, request.user
        ):
            return StapelErrorResponse(404, ERR_404_ATTACHMENT_NOT_FOUND)
        href = attachment_href(conv.id, msg.pk, index)
        attachment = next(
            (a for a in resolve_messages([msg])[str(msg.pk)] if a.get("href") == href),
            None,
        )
        url = _open_url(attachment) if attachment else None
        if url is None:
            if attachment and attachment.get("meta_reason") == REASON_CDN_UNAVAILABLE:
                return StapelErrorResponse(503, ERR_503_ATTACHMENT_UNAVAILABLE)
            return StapelErrorResponse(404, ERR_404_ATTACHMENT_NOT_FOUND)
        response = HttpResponseRedirect(url)
        response["Cache-Control"] = "private, no-store"
        return response


@extend_schema(tags=["Chat"], parameters=[CONVERSATION_ID])
class MarkReadView(SerializerSeamMixin, APIView):
    """Advance the requesting user's read and delivery markers.

    Both markers are durable rows and both fan out a live receipt when they
    move — ``chat.read`` / ``chat.delivered`` on the conversation stream. The
    receipt is a Signal, not an event: the truth is on the participant row and
    comes back with the conversation, so nobody who was offline is owed a
    replay of a tick mark.
    """

    permission_classes = [permissions.IsAuthenticated]
    request_serializer_class = MarkReadRequestSerializer

    @extend_schema(request=MarkReadRequestSerializer, responses={200: MarkReadResponseSerializer})
    def post(self, request, conversation_id):  # noqa: R007
        conv = _get_conversation(request, conversation_id)
        if conv is None:
            return StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        _, denied = _gate(conv, request.user)
        if denied is not None:
            return denied
        ser = self.get_request_serializer_class()(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        moved = services.mark_read(
            conversation=conv, user=request.user, upto_seq=data.upto_seq
        )
        delivered = False
        # A read implies delivery — you cannot read what you do not hold — so
        # the delivery marker never lags behind the read one.
        delivered_upto = max(int(data.delivered_upto_seq or 0), int(data.upto_seq or 0))
        if delivered_upto:
            delivered = services.mark_delivered(
                conversation=conv, user=request.user, upto_seq=delivered_upto
            )
        return StapelResponse({"updated": moved, "delivered": delivered})  # noqa: R006


@extend_schema(tags=["Chat"], parameters=[CONVERSATION_ID])
class ActivityView(SerializerSeamMixin, APIView):
    """Announce "typing…" (or any registered activity) to the conversation.

    Nothing is stored and nothing is returned but the resolved TTL. The
    endpoint exists for parity — a client whose socket is momentarily down can
    still say it is typing — and it is explicitly *not* the intended path:
    an activity state is worth less than the round trip that carries it, which
    is why the socket's ``activity`` frame is the one a UI should use.
    """

    permission_classes = [permissions.IsAuthenticated]
    request_serializer_class = ActivityRequestSerializer

    @extend_schema(request=ActivityRequestSerializer, responses={200: ActivityResponseSerializer})
    def post(self, request, conversation_id):  # noqa: R007
        conv = _get_conversation(request, conversation_id)
        if conv is None:
            return StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        _, denied = _gate(conv, request.user)
        if denied is not None:
            return denied
        ser = self.get_request_serializer_class()(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            resolved = services.announce_activity(
                conversation=conv, user=request.user, state=ser.validated_data.state
            )
        except UnknownActivityState:
            return StapelErrorResponse(400, ERR_400_UNKNOWN_ACTIVITY_STATE)
        return StapelResponse(resolved)  # noqa: R006


# ── Support views ──────────────────────────────────────────────────────────


@extend_schema(tags=["Chat support"])
class SupportQueueView(SerializerSeamMixin, APIView):
    """The queue of unassigned, still-active support conversations."""

    permission_classes = [permissions.IsAuthenticated]
    response_serializer_class = ConversationResponseSerializer
    pagination_class = SupportQueuePagination

    @extend_schema(responses={200: ConversationResponseSerializer(many=True)})
    def get(self, request):  # noqa: R007
        if not _support_enabled():
            return StapelErrorResponse(400, ERR_400_KIND_DISABLED)
        # The rows carry scope_key and every participant's user_id: the queue
        # is an operator surface, not a listing.
        if not _may_operate(request):
            return StapelErrorResponse(403, ERR_403_NOT_OPERATOR)
        qs = services.support_queue(qs=_scoped(request)).prefetch_related(
            "participants"
        )
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(qs, request)
        # ONE card call per subject type for the whole page. Resolving per
        # conversation would make a fifty-row inbox fifty round trips, which
        # is why the provider contract is a batch in the first place.
        cards = services.subject_cards_for(page, viewer=request.user)
        # Same batching rule for presence: one query for every participant on
        # the page, never one per row.
        presence = services.presence_for(page, viewer=request.user)
        response_cls = self.get_response_serializer_class()
        items = [
            response_cls(
                conversation_to_dto(
                    c, _my_participant(c, request.user), cards.get(str(c.id)), presence
                )
            ).data
            for c in page
        ]
        return paginator.get_paginated_response(items)


@extend_schema(tags=["Chat support"], parameters=[SUPPORT_CONVERSATION_ID])
class SupportAssignView(SerializerSeamMixin, APIView):
    """Assign the requesting user (as operator) to a support conversation."""

    permission_classes = [permissions.IsAuthenticated]
    response_serializer_class = ConversationResponseSerializer

    @extend_schema(request=None, responses={200: ConversationResponseSerializer})
    def post(self, request, conversation_id):  # noqa: R007
        if not _support_enabled():
            return StapelErrorResponse(400, ERR_400_KIND_DISABLED)
        conv = _get_conversation(request, conversation_id)
        if conv is None or conv.kind != ConversationKind.SUPPORT:
            return StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        # Before the write, not after: assigning MINTS the operator-role
        # participant row that every later check on this thread trusts.
        if not _may_operate(request, conv):
            return StapelErrorResponse(403, ERR_403_NOT_OPERATOR)
        try:
            conv = services.assign_operator(conversation=conv, operator=request.user)
        except services.AlreadyAssigned:
            return StapelErrorResponse(409, ERR_409_ALREADY_ASSIGNED)
        return self._reload(conv, request)

    def _reload(self, conv, request):
        conv = (
            Conversation.objects.prefetch_related("participants")
            .filter(id=conv.id)
            .first()
        )
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(
                conversation_to_dto(
                    conv,
                    _my_participant(conv, request.user),
                    presence=services.presence_for([conv], viewer=request.user),
                )
            )
        )


class _SupportTransitionView(SerializerSeamMixin, APIView):
    """Shared base for resolve/reopen (operator-only)."""

    permission_classes = [permissions.IsAuthenticated]
    response_serializer_class = ConversationResponseSerializer

    def _transition(self, conv):  # pragma: no cover - overridden
        raise NotImplementedError

    def post(self, request, conversation_id):
        if not _support_enabled():
            return StapelErrorResponse(400, ERR_400_KIND_DISABLED)
        conv = _get_conversation(request, conversation_id)
        if conv is None or conv.kind != ConversationKind.SUPPORT:
            return StapelErrorResponse(404, ERR_404_CONVERSATION_NOT_FOUND)
        participant = _my_participant(conv, request.user)
        if participant is None or participant.role != ParticipantRole.OPERATOR:
            return StapelErrorResponse(403, ERR_403_NOT_OPERATOR)
        # The participant row above is necessary, never sufficient: it is
        # writable by the very endpoint this pair follows.
        if not _may_operate(request, conv):
            return StapelErrorResponse(403, ERR_403_NOT_OPERATOR)
        conv = self._transition(conv)
        conv = (
            Conversation.objects.prefetch_related("participants")
            .filter(id=conv.id)
            .first()
        )
        response_cls = self.get_response_serializer_class()
        return StapelResponse(
            response_cls(
                conversation_to_dto(
                    conv,
                    _my_participant(conv, request.user),
                    presence=services.presence_for([conv], viewer=request.user),
                )
            )
        )


@extend_schema(
    tags=["Chat support"], parameters=[SUPPORT_CONVERSATION_ID],
    request=None, responses={200: ConversationResponseSerializer},
)
class SupportResolveView(_SupportTransitionView):
    """Mark a support conversation resolved."""

    def _transition(self, conv):
        return services.resolve_support(conversation=conv)


@extend_schema(
    tags=["Chat support"], parameters=[SUPPORT_CONVERSATION_ID],
    request=None, responses={200: ConversationResponseSerializer},
)
class SupportReopenView(_SupportTransitionView):
    """Reopen a resolved support conversation."""

    def _transition(self, conv):
        return services.reopen_support(conversation=conv)
