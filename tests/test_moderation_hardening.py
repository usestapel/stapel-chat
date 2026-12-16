"""Second-look cases for 0.15: stale instances against concurrent state
changes, the list under a provider that cannot answer, moves (target write
access, CDN claims), verdict redelivery, and mention ids that name nobody.
"""
import pytest
from stapel_core.django.api.permissions import MandateUnavailable

from stapel_chat import services
from stapel_chat.models import Conversation, Message

from . import test_room_access as _access
from .siblings import requires
from .test_room_access import SCOPE, URL, WRITE_CAP, READ_CAP, _client, _listed

actors = _access.actors
access_scope = _access.access_scope

FILE_REF = f"file/{'cd' * 32}"


class HardScope(_access.AccessScope):
    moderators: set = set()
    caps_fail = False

    def can_moderate(self, user, scope_key):
        return scope_key == SCOPE and str(user.pk) in self.moderators

    def can_manage_rooms(self, request, scope_key):
        return True

    def holds_capability(self, user, scope_key, capability):
        if self.caps_fail:
            raise MandateUnavailable()
        return super().holds_capability(user, scope_key, capability)


@pytest.fixture(autouse=True)
def hard_scope(settings, actors, access_scope):
    settings.STAPEL_CHAT = {"SCOPE_PROVIDER": "tests.test_moderation_hardening.HardScope"}
    HardScope.members = {str(actors[n].pk) for n in ("author", "staff", "member")}
    HardScope.caps = {(str(actors["staff"].pk), READ_CAP)}
    HardScope.moderators = {str(actors["staff"].pk)}
    HardScope.caps_fail = False
    yield
    HardScope.caps_fail = False


def _room(actors, title="General"):
    return services.create_room(scope_key=SCOPE, title=title, creator=actors["staff"])


# ── stale instances: the decision is taken on the row under the lock ─────


@pytest.mark.django_db
def test_an_edit_holding_a_stale_instance_cannot_undo_a_hide(actors):
    room = _room(actors)
    msg = services.post_message(conversation=room, sender=actors["author"], body="v1")
    stale = Message.objects.get(pk=msg.pk)
    services.hide_message(message=msg, actor=actors["staff"])
    with pytest.raises(services.MessageHidden):
        services.edit_message(message=stale, editor=actors["author"], body="v2")
    msg.refresh_from_db()
    assert msg.body == "v1" and msg.hidden_at is not None


@pytest.mark.django_db
def test_a_send_holding_a_stale_room_cannot_land_after_the_close(actors):
    room = _room(actors)
    stale = Conversation.objects.get(pk=room.pk)
    services.update_room(conversation=room, actor=actors["staff"], changes={"state": "closed"})
    with pytest.raises(services.RoomClosed):
        services.post_message(conversation=stale, sender=actors["member"], body="late")
    assert not Message.objects.filter(conversation=room, body="late").exists()


@pytest.mark.django_db
def test_a_delete_holding_a_stale_room_cannot_land_after_the_close(actors):
    room = _room(actors)
    msg = services.post_message(conversation=room, sender=actors["author"], body="x")
    stale = Message.objects.select_related("conversation").get(pk=msg.pk)
    services.update_room(conversation=room, actor=actors["staff"], changes={"state": "closed"})
    with pytest.raises(services.RoomClosed):
        services.delete_message(message=stale, actor=actors["author"])
    msg.refresh_from_db()
    assert msg.deleted_at is None


# ── the list under a capability question nobody can answer ──────────────


@pytest.mark.django_db
def test_an_unanswerable_capability_hides_that_room_and_keeps_the_list(actors):
    restricted = _access._restricted_room(actors)
    general = _room(actors)
    HardScope.caps_fail = True
    listed = _listed(actors["member"])
    assert str(general.pk) in listed
    assert str(restricted.pk) not in listed


# ── move ─────────────────────────────────────────────────────────────────


@pytest.mark.django_db
def test_move_needs_write_access_to_the_target(actors):
    source = _room(actors)
    target = _access._restricted_room(actors, write_capability=WRITE_CAP)
    msg = services.post_message(conversation=source, sender=actors["author"], body="x")
    r = _client(actors["staff"]).post(
        f"{URL}/{source.pk}/messages/{msg.pk}/move",
        {"conversation_id": str(target.pk)}, format="json",
    )
    assert r.status_code == 403, r.content
    assert r.json()["localizable_error"] == "error.403.chat_write_forbidden"
    msg.refresh_from_db()
    assert msg.deleted_at is None


@pytest.mark.django_db
def test_move_hands_the_cdn_claim_to_the_copy(actors, monkeypatch, django_capture_on_commit_callbacks):
    import stapel_core.django.cdn.ref_sync as ref_sync

    calls = []

    def fake_sync(service, entity_type, entity_id, old, new):
        assert (service, entity_type) == ("chat", "message")
        calls.append((str(entity_id), set(old), set(new)))
        return ref_sync.RefSyncResult(ok=True)

    monkeypatch.setattr(ref_sync, "sync_cdn_refs", fake_sync)
    source, target = _room(actors, "A"), _room(actors, "B")
    msg = services.post_message(
        conversation=source, sender=actors["author"], body="pic",
        attachments=[{"key": FILE_REF, "type": "file"}],
    )
    calls.clear()
    with django_capture_on_commit_callbacks(execute=True):
        copy = services.move_message(message=msg, target=target, actor=actors["staff"])
    assert (str(copy.pk), set(), {FILE_REF}) in calls
    assert (str(msg.pk), {FILE_REF}, set()) in calls
    # Claim before release: the media is never unclaimed in between.
    assert calls.index((str(copy.pk), set(), {FILE_REF})) < calls.index(
        (str(msg.pk), {FILE_REF}, set())
    )


@requires("stapel_cdn", "stapel-cdn")
@pytest.mark.django_db
def test_a_moved_message_s_media_survives_the_sweep(actors, settings, tmp_path):
    """The claim follows the media to the copy, against the real CDN sweep."""
    from stapel_cdn.models import Image
    from stapel_cdn.testing import sweep_survival

    settings.MEDIA_ROOT = str(tmp_path)
    settings.STAPEL_CDN = {"REQUIRE_DECODER": False}
    source, target = _room(actors, "A"), _room(actors, "B")
    with sweep_survival() as media:
        ref = media.upload_image(actors["author"])
        msg = services.post_message(
            conversation=source, sender=actors["author"], body="pic",
            attachments=[{"key": ref, "type": "image"}],
        )
        media.assert_survives(ref)
        copy = services.move_message(message=msg, target=target, actor=actors["staff"])
        media.assert_survives(ref)
        assert Image.objects.get(file_hash=ref.split("/")[1]).refs == [f"chat/message/{copy.pk}"]


# ── verdicts ─────────────────────────────────────────────────────────────


@pytest.mark.django_db
def test_a_redelivered_verdict_does_not_undo_a_later_lift(actors):
    room = _room(actors)
    msg = services.post_message(conversation=room, sender=actors["author"], body="hm")
    decided = "2026-01-01T10:00:00+00:00"
    assert services.apply_verdict(
        target_key=str(msg.pk), decision="rejected", reason_code="spam", decided_at=decided
    ) == "hidden"
    services.unhide_message(message=msg, actor=actors["staff"])
    # At-least-once delivery: the same verdict arrives again.
    assert services.apply_verdict(
        target_key=str(msg.pk), decision="rejected", reason_code="spam", decided_at=decided
    ) == "noop"
    msg.refresh_from_db()
    assert msg.hidden_at is None
    # A verdict decided after the lift is a new decision and applies.
    assert services.apply_verdict(
        target_key=str(msg.pk), decision="rejected", reason_code="spam",
        decided_at="2999-01-01T00:00:00+00:00",
    ) == "hidden"


@pytest.mark.django_db
def test_a_verdict_naming_another_scope_is_ignored(actors):
    from types import SimpleNamespace

    from stapel_chat.actions import handle_moderation_completed

    room = _room(actors)
    msg = services.post_message(conversation=room, sender=actors["author"], body="x")
    handle_moderation_completed(SimpleNamespace(payload={
        "target_type": "chat_message", "target_key": str(msg.pk),
        "decision": "rejected", "scope_key": "ws-other",
    }))
    msg.refresh_from_db()
    assert msg.hidden_at is None


# ── mentions ─────────────────────────────────────────────────────────────


@pytest.mark.django_db(transaction=True)
def test_a_mention_id_that_names_nobody_never_fails_the_send(actors, settings, monkeypatch):
    settings.STAPEL_CHAT = {
        **settings.STAPEL_CHAT,
        "NOTIFICATION_TYPES": {"mention": "chat_mention", "reply": "", "new_topic": ""},
    }
    sent = []
    monkeypatch.setattr(
        "stapel_core.notifications.publish.request_notification",
        lambda t, user_id=None, **kw: sent.append((t, user_id)) or True,
    )
    direct = services.create_direct(
        owner=actors["author"], other_user_id=actors["member"].pk, scope_key=SCOPE
    )
    room = _room(actors)
    for conv in (direct, room):
        sent.clear()
        r = _client(actors["author"]).post(
            f"{URL}/{conv.pk}/messages",
            {"body": "hey", "mention_ids": ["not-an-id", str(actors["member"].pk)]},
            format="json",
        )
        assert r.status_code == 201, (conv.kind, r.status_code)
        assert sent == [("chat_mention", str(actors["member"].pk))], conv.kind
