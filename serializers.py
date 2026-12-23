"""Serializers for the stapel-chat API (dataclass-DTO backed).

Every view exposes request/response serializer seams (SerializerSeamMixin);
these are the defaults.
"""
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from stapel_core.django.api.serializers import StapelDataclassSerializer

from .access import MODES as ACCESS_MODES
from .dto import (
    ActivityRequest,
    ActivityStateInfo,
    AttachmentResponse,
    AttachmentTypeInfo,
    ChatCapabilitiesResponse,
    ConversationResponse,
    CreateConversationRequest,
    EditMessageRequest,
    LastMessageResponse,
    MarkReadRequest,
    MessageResponse,
    ParticipantResponse,
    ReplyPreviewResponse,
    SendMessageRequest,
    SubjectResponse,
    UpdateRoomRequest,
    HideMessageRequest,
    MoveMessageRequest,
)
from .models import (
    ConversationKind,
    Membership,
    MessageKind,
    ParticipantRole,
    ReplyState,
    RoomState,
)
from .services import PREVIEW_REASONS
from .wire import attachment_input_schema


@extend_schema_field(attachment_input_schema(openapi=True))
class _AttachmentInputField(serializers.Field):
    """One inbound attachment: a descriptor object, or a bare CDN ref string.

    Deliberately untyped at this boundary — see the note in
    ``SendMessageRequestSerializer.get_fields``. Everything that decides what
    an attachment *means* lives in :mod:`stapel_chat.attachments`, behind the
    open registry.
    """

    def to_internal_value(self, data):
        if isinstance(data, (dict, str)):
            return data
        raise serializers.ValidationError(
            "an attachment must be an object or a CDN ref string"
        )

    def to_representation(self, value):
        return value


def closed_set(field, values):
    """Declare ``field``'s closed value set in the schema, and nothing else.

    The field keeps its class, so what it accepts and emits is unchanged: a
    request field still answers an unknown value with the view's own error
    code, not a serializer one. The schema gains ``enum`` (``null`` too where
    the field is nullable).

    The enum sits inline under a one-part ``allOf`` and carries the field's
    own description. A bare inline ``enum`` would be hoisted by
    drf-spectacular into a shared ``<Name>Enum`` component that can carry
    only a list of values, never a sentence — an undocumented type to every
    client generator that reads the schema.
    """
    enum = {"type": "string", "enum": list(values)}
    if field.allow_null:
        enum["enum"].append(None)
        enum["nullable"] = True
    if field.help_text:
        enum["description"] = str(field.help_text)
    return extend_schema_field({"allOf": [enum]})(field)


class ParticipantResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = ParticipantResponse

    def get_fields(self):
        fields = super().get_fields()
        closed_set(fields["role"], ParticipantRole.values)
        return fields


class SubjectResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = SubjectResponse

    def get_fields(self):
        # The card belongs to whoever rendered it. A typed serializer here
        # would be this module's second, staler answer to what a listing looks
        # like — and it would drop every field the provider added since.
        fields = super().get_fields()
        fields["card"] = serializers.JSONField(required=False, allow_null=True)
        return fields


class AttachmentResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = AttachmentResponse


class ReplyPreviewResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = ReplyPreviewResponse

    def get_fields(self):
        fields = super().get_fields()
        closed_set(fields["state"], ReplyState.values)
        closed_set(fields["kind"], MessageKind.values)
        return fields


class MessageResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = MessageResponse

    def get_fields(self):
        fields = super().get_fields()
        closed_set(fields["kind"], MessageKind.values)
        fields["reply_preview"] = ReplyPreviewResponseSerializer(
            required=False, allow_null=True,
            help_text=fields["reply_preview"].help_text,
        )
        return fields


class LastMessageResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = LastMessageResponse

    def get_fields(self):
        fields = super().get_fields()
        closed_set(fields["kind"], MessageKind.values)
        closed_set(fields["preview_reason"], PREVIEW_REASONS)
        return fields


class ConversationResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = ConversationResponse

    def get_fields(self):
        fields = super().get_fields()
        # Blank on an explicit thread, and on a room whose policy did not
        # resolve (that room is never served, so blank is all it can say).
        closed_set(fields["access_mode"], ("",) + ACCESS_MODES)
        closed_set(fields["state"], RoomState.values)
        closed_set(fields["kind"], ConversationKind.values)
        closed_set(fields["membership"], Membership.values)
        # Nested shapes are built by this module's own serializers, so the
        # closed sets they declare reach the schema here too.
        fields["participants"] = ParticipantResponseSerializer(
            many=True, required=False,
            help_text=fields["participants"].help_text,
        )
        fields["last_message"] = LastMessageResponseSerializer(
            required=False, allow_null=True,
            help_text=fields["last_message"].help_text,
        )
        return fields


class AttachmentTypeInfoSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = AttachmentTypeInfo


class ActivityStateInfoSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = ActivityStateInfo


class ChatCapabilitiesResponseSerializer(StapelDataclassSerializer):
    attachment_types = AttachmentTypeInfoSerializer(many=True)
    activity_states = ActivityStateInfoSerializer(many=True)

    class Meta:
        dataclass = ChatCapabilitiesResponse

    def get_fields(self):
        fields = super().get_fields()
        closed_set(fields["attachment_metadata"], ("cdn", "client"))
        # A list: the closed set sits on its items.
        kinds = fields["chat_kinds"]
        extend_schema_field({
            "type": "array",
            "items": {"allOf": [{
                "type": "string", "enum": list(ConversationKind.values),
                "description": "A conversation kind",
            }]},
            "description": str(kinds.help_text),
        })(kinds)
        return fields


class CreateConversationRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = CreateConversationRequest

    def get_fields(self):
        # Both subject fields are optional and may be blank: a thread about
        # nothing in particular is the normal case, and "both or neither" is a
        # domain rule the view answers with the localized error envelope.
        fields = super().get_fields()
        for name in ("subject_type", "subject_key", "title", "description"):
            fields[name].required = False
            fields[name].allow_blank = True
        fields["title"].max_length = 200
        fields["description"].max_length = 2000
        fields["membership"].required = False
        closed_set(fields["membership"], Membership.values)
        closed_set(fields["kind"], ConversationKind.values)
        return fields


class UpdateRoomRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = UpdateRoomRequest

    def get_fields(self):
        fields = super().get_fields()
        for name in ("title", "description"):
            fields[name].required = False
            fields[name].allow_blank = True
            fields[name].allow_null = True
        fields["title"].max_length = 200
        fields["description"].max_length = 2000
        for name in ("state", "hidden", "pinned"):
            fields[name].required = False
            fields[name].allow_null = True
        # Declared, not enforced here: any other value still answers
        # `error.400.chat_invalid_room_state` from the view.
        closed_set(fields["state"], RoomState.values)
        return fields


class SendMessageRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = SendMessageRequest

    def get_fields(self):
        # A message may be attachment-only, so the body is optional and may be
        # blank at the serializer boundary (the "empty message" rule — body OR
        # an attachment — is enforced in the view, which returns the localized
        # error envelope). The dataclass default maps to a CharField that
        # rejects "" by default; relax it here.
        fields = super().get_fields()
        fields["body"].required = False
        fields["body"].allow_blank = True
        fields["client_msg_id"].required = False
        fields["client_msg_id"].allow_blank = True
        # An attachment is an OPEN shape: the registry decides which types
        # exist and the CDN may add fields this release has never heard of, so
        # the boundary accepts opaque JSON and the meaning is applied by
        # `stapel_chat.attachments`, which owns the registry. A closed
        # per-field serializer here would be a second, staler answer to what an
        # attachment is — and it would reject a sticker the host registered.
        # Bare ref strings (the pre-0.3 form) pass through for the same reason.
        # Both replacements keep the help text the DTO docstring gave the
        # field they replace.
        fields["attachments"] = serializers.ListField(
            child=_AttachmentInputField(), required=False, allow_empty=True,
            help_text=fields["attachments"].help_text,
        )
        fields["mention_ids"] = serializers.ListField(
            child=serializers.CharField(max_length=64), required=False,
            allow_empty=True, max_length=50,
            help_text=fields["mention_ids"].help_text,
        )
        return fields


class HideMessageRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = HideMessageRequest

    def get_fields(self):
        fields = super().get_fields()
        fields["reason"].required = False
        fields["reason"].allow_blank = True
        fields["reason"].max_length = 500
        return fields


class MoveMessageRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = MoveMessageRequest


class EditMessageRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = EditMessageRequest

    def get_fields(self):
        # "an edit may not empty a message" is a domain rule, not a field
        # constraint — it belongs in the view, which answers with the
        # localized error envelope instead of DRF's raw field-error shape.
        fields = super().get_fields()
        fields["body"].allow_blank = True
        return fields


class MarkReadRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = MarkReadRequest


class ActivityRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = ActivityRequest


class MarkReadResponseSerializer(serializers.Serializer):
    """Whether each marker moved (a number below the stored one does not)."""

    updated = serializers.BooleanField(help_text="The read marker moved.")
    delivered = serializers.BooleanField(help_text="The delivery marker moved.")


class ActivityResponseSerializer(serializers.Serializer):
    """The announced activity and how long a client shows it."""

    state = serializers.CharField(help_text="A registered activity state, e.g. typing.")
    ttl_s = serializers.IntegerField(help_text="Seconds the state stays shown without a refresh.")
