"""stapel-chat capabilities.json emitter — thin shim over stapel_tools.capabilities."""
from pathlib import Path

from stapel_tools.capabilities import axis_group_rules, run_capabilities_cli


def main(argv=None):
    from stapel_chat._codegen import _configure

    _configure()
    from stapel_chat.conf import DEFAULTS
    from stapel_chat.urls import GATE_REGISTRY

    # CTO-facing config axes (capability-config.md §16), all behavioral (they
    # widen/narrow what endpoints accept, they do not unmount any URL):
    #   CHAT_KINDS            (list) — which conversation kinds are offered
    #   ATTACHMENTS           (bool) — whether messages may carry attachments
    #   MAX_BODY_LENGTH       (int)  — hard cap on a text body
    #   ATTACHMENT_TYPES      (open registry) — image/gif/video/audio/file +
    #                                 whatever the host adds (stickers)
    #   LOCATION_ATTACHMENTS  (bool) — whether the builtin `location` type
    #                                 (a map point, no CDN key) exists
    #   ACTIVITY_STATES       (open registry) — typing/recording/uploading + …
    #   ATTACHMENT_METADATA   (enum) — cdn.describe, or trust the client
    #   MAX_ATTACHMENTS / MAX_PREVIEW_B64_BYTES / EDIT_WINDOW_S (int limits)
    #   MODERATION_TARGET_TYPE (enum) — whether a message is reportable, and
    #                                 under which stapel-moderation target
    #   SUBJECT_TYPES         (open registry) — what a conversation may be
    #                                 ABOUT. Ships EMPTY; each policy names
    #                                 the card_function that renders one.
    #   SUBJECT_CARD_TIMEOUT_S (int) — how long a header card may take
    #   BLOCK_ENFORCEMENT     (enum) — whether a blocked user may still send
    #   BLOCK_FUNCTION        (str)  — who is asked, by name
    #   BLOCK_TIMEOUT_S       (int)  — how long to wait for that answer
    #   DIRECT_MESSAGE_PUSH   (bool) — whether a direct message notifies
    #   VIEWING_LEASE_S       (int)  — how long "on screen" holds it back
    #   MAX_GROUP_PARTICIPANTS (int) — people one request may put into a group
    #   DIRECT_MESSAGE_AUTHORIZER (dotted path) — who may write to whom;
    #                                 also an extension seam
    #   DISABLED_KINDS_READABLE (bool) — whether threads of a kind that is off
    #                                 stay readable
    #   WORKSPACE_BOUNDARY    (enum) — whether the default rule asks for a
    #                                 shared active workspace
    #   WORKSPACE_TIMEOUT_S   (int)  — how long that question may take
    #   SUPPORT_WORKSPACE_ID  (str)  — whose active members operate support
    #   EVENTS_CARRY_CONTENT  (bool) — whether bus events repeat message text
    #
    # There is deliberately NO realtime axis: the socket is the path, and a
    # deployment that cannot serve one fails manage.py check rather than
    # degrading into a polling product. SCOPE_PROVIDER is an extension
    # seam (curated in docs/capabilities.meta.json), not an axis.
    axes = {
        "CHAT_KINDS",
        "ATTACHMENTS",
        "MAX_BODY_LENGTH",
        "ATTACHMENT_TYPES",
        "LOCATION_ATTACHMENTS",
        "ACTIVITY_STATES",
        "ATTACHMENT_METADATA",
        "MAX_ATTACHMENTS",
        "MAX_GROUP_PARTICIPANTS",
        "MAX_PREVIEW_B64_BYTES",
        "EDIT_WINDOW_S",
        "MODERATION_TARGET_TYPE",
        "SUBJECT_TYPES",
        "SUBJECT_CARD_TIMEOUT_S",
        "BLOCK_ENFORCEMENT",
        "BLOCK_FUNCTION",
        "BLOCK_TIMEOUT_S",
        "DIRECT_MESSAGE_PUSH",
        "VIEWING_LEASE_S",
        "DIRECT_MESSAGE_AUTHORIZER",
        "DISABLED_KINDS_READABLE",
        "WORKSPACE_BOUNDARY",
        "WORKSPACE_TIMEOUT_S",
        "SUPPORT_WORKSPACE_ID",
        "EVENTS_CARRY_CONTENT",
    }
    return run_capabilities_cli(
        argv,
        repo=Path(__file__).resolve().parent,
        canonical_prefix="/chat/api/v1",
        defaults=DEFAULTS,
        registry=GATE_REGISTRY,
        is_axis=lambda k: k in axes,
        axis_group=axis_group_rules(
            exact={
                "CHAT_KINDS": "chat.kinds",
                "ATTACHMENTS": "chat.attachments",
                "ATTACHMENT_TYPES": "chat.attachments",
                "LOCATION_ATTACHMENTS": "chat.attachments",
                "ATTACHMENT_METADATA": "chat.attachments",
                "MAX_ATTACHMENTS": "chat.attachments",
                "MAX_GROUP_PARTICIPANTS": "chat.conversations",
                "ACTIVITY_STATES": "chat.realtime",
                "MAX_BODY_LENGTH": "chat.limits",
                "MAX_PREVIEW_B64_BYTES": "chat.limits",
                "EDIT_WINDOW_S": "chat.limits",
                "MODERATION_TARGET_TYPE": "chat.moderation",
                "SUBJECT_TYPES": "chat.subjects",
                "SUBJECT_CARD_TIMEOUT_S": "chat.subjects",
                "BLOCK_ENFORCEMENT": "chat.blocks",
                "BLOCK_FUNCTION": "chat.blocks",
                "BLOCK_TIMEOUT_S": "chat.blocks",
                "DIRECT_MESSAGE_PUSH": "chat.notifications",
                "VIEWING_LEASE_S": "chat.notifications",
                "DIRECT_MESSAGE_AUTHORIZER": "chat.direct",
                "DISABLED_KINDS_READABLE": "chat.kinds",
                "WORKSPACE_BOUNDARY": "chat.direct",
                "WORKSPACE_TIMEOUT_S": "chat.direct",
                "SUPPORT_WORKSPACE_ID": "chat.support",
                "EVENTS_CARRY_CONTENT": "chat.events",
            }
        ),
        prog="stapel-chat-capabilities",
    )


if __name__ == "__main__":
    raise SystemExit(main())
