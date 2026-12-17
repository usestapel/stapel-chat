"""Chat media is claimed, so the CDN's unclaimed-upload sweep never reaps it.

Every test drives the module's own public path (HTTP, the GDPR provider, the
move service) against the real CDN sweep a TTL plus an hour ahead
(``stapel_cdn.testing.sweep_survival``). Since 0.18.0 the claim belongs to
the field type (``Message.attachments`` is a ``CdnRefListField``); before it,
seven hand-written call sites published it, and any write path that missed
one put the media on the sweeper's 48-hour clock.
"""
from __future__ import annotations

import json
from io import StringIO

import pytest
from django.core.management import call_command
from rest_framework.test import APIClient

from stapel_chat import services
from stapel_chat.models import Conversation, Message

from .siblings import requires

pytestmark = pytest.mark.django_db

requires_cdn = requires("stapel_cdn", "stapel-cdn")

URL = "/chat/api/v1/conversations"


@pytest.fixture(autouse=True)
def _cdn(settings, tmp_path):
    """The real CDN: media in a scratch root, no image decoder required (the
    proofs need the claim path, not libvips on the runner)."""
    settings.MEDIA_ROOT = str(tmp_path)
    settings.STAPEL_CDN = {"REQUIRE_DECODER": False}
    settings.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": 0}


@requires_cdn
def test_the_image_stack_is_installed(user):
    """stapel-cdn >= 0.34 re-encodes every upload with libvips in a child
    process; without pyvips + libvips each upload answers 503
    image_decoder_unavailable (0.34.0: 400 image_not_sanitizable) and the
    proofs below fail for a reason that has nothing to do with claims. Say so
    by name first."""
    try:
        import pyvips  # noqa: F401
    except (ImportError, OSError) as exc:
        pytest.fail(f"pyvips/libvips not loadable ({exc}): install stapel-cdn[images] and the libvips "
                    "system package (CI: apt libvips-dev; macOS: brew install vips)")
    from stapel_cdn.testing import sweep_survival

    with sweep_survival() as media:
        ref = media.upload_image(user, kind="avatar")
    assert ref


def _client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _send(user, conv, *refs):
    r = _client(user).post(
        f"{URL}/{conv.id}/messages",
        {"body": "look", "attachments": [{"key": ref, "type": "image"} for ref in refs]},
        format="json",
    )
    assert r.status_code == 201, r.content
    return r.json()["id"]


def _holders(ref):
    from stapel_cdn.models import Image

    return sorted(Image.objects.get(file_hash=ref.split("/")[1]).refs)


def test_the_claim_key_is_frozen():
    """Fleets already hold claims under `chat/message/<uuid>` (written by the
    hand-rolled sync before 0.18.0); renaming it would orphan every one."""
    from stapel_core.django.cdn.claims import claim_key, claim_refs

    ref = f"image/{'a' * 64}"
    msg = Message(attachments=[{"key": ref, "type": "image"}, "not-a-ref", {"type": "location"}])
    assert claim_key(msg) == ("chat", "message", str(msg.pk))
    assert claim_refs(msg) == {ref}
    msg.attachments = [ref]  # a legacy bare-string item
    assert claim_refs(msg) == {ref}


@requires_cdn
def test_a_photo_sent_in_a_message_survives_the_sweep(user, other_user):
    from stapel_cdn.testing import sweep_survival

    conv = services.create_direct(owner=user, other_user_id=other_user.id)
    with sweep_survival() as media:
        ref = media.upload_image(user)
        message_id = _send(user, conv, ref)
        media.assert_survives(ref)
        assert _holders(ref) == [f"chat/message/{message_id}"]

        # the other party clearing their view is a cursor, not a delete
        r = _client(other_user).post(f"{URL}/{conv.id}/clear", {}, format="json")
        assert r.status_code in (200, 204), r.content
        media.assert_survives(ref)

        # the author's delete tombstones the row and releases the media
        r = _client(user).delete(f"{URL}/{conv.id}/messages/{message_id}")
        assert r.status_code in (200, 204), r.content
        media.assert_reaped(ref)


@requires_cdn
def test_gdpr_erasure_releases_the_erased_author_s_media_only(user, other_user):
    from stapel_cdn.testing import sweep_survival

    from stapel_chat.gdpr import ChatGDPRProvider

    # A group survives the erasure (a dead direct thread is deleted whole).
    conv = services.create_group(owner=user, participant_ids=[other_user.id])
    with sweep_survival() as media:
        mine, theirs = media.upload_image(user), media.upload_image(other_user)
        _send(user, conv, mine)
        _send(other_user, conv, theirs)
        media.assert_survives(mine)
        ChatGDPRProvider().delete(user.id)
        media.assert_reaped(mine)
        media.assert_survives(theirs)


@requires_cdn
def test_a_dead_direct_thread_releases_what_its_cascade_takes(user, other_user):
    """The GDPR provider deletes a direct thread left with one participant;
    the cascade takes the counterparty's messages, and the field releases
    their media on commit (no special case in the module any more)."""
    from stapel_cdn.testing import sweep_survival

    from stapel_chat.gdpr import ChatGDPRProvider

    conv = services.create_direct(owner=user, other_user_id=other_user.id)
    with sweep_survival() as media:
        theirs = media.upload_image(other_user)
        _send(other_user, conv, theirs)
        media.assert_survives(theirs)
        ChatGDPRProvider().delete(user.id)
        assert not Conversation.objects.filter(pk=conv.pk).exists()
        media.assert_reaped(theirs)


@requires_cdn
def test_cdn_claims_sync_restores_a_lost_claim_and_is_idempotent(user, other_user, monkeypatch):
    """The upgrade procedure: a message whose claim never reached the CDN is
    re-asserted by `cdn_claims_sync`; a second run reports `added: 0`."""
    import stapel_core.django.cdn.ref_sync as ref_sync
    from stapel_cdn.testing import sweep_survival

    conv = services.create_direct(owner=user, other_user_id=other_user.id)
    with sweep_survival() as media:
        ref = media.upload_image(user)
        with monkeypatch.context() as lost:
            lost.setattr(ref_sync, "sync_cdn_refs",
                         lambda *a, **k: ref_sync.RefSyncResult(ok=False, errors=["lost"]))
            message_id = _send(user, conv, ref)
            media.flush_commit_hooks()
        assert _holders(ref) == []

        def sync():
            out = StringIO()
            call_command("cdn_claims_sync", "--model", "chat.Message", "--json", stdout=out)
            return json.loads(out.getvalue())["totals"]

        first = sync()
        assert first["added"] == 1, first
        assert sync()["added"] == 0
        media.assert_survives(ref)
        assert _holders(ref) == [f"chat/message/{message_id}"]


def test_the_migration_changes_no_column():
    """0013 only re-types the column as a ref field; the DB type is the same
    (`sqlmigrate chat 0013` prints `-- (no-op)` on PostgreSQL)."""
    from importlib import import_module

    ops = import_module("stapel_chat.migrations.0013_cdn_ref_fields").Migration.operations
    assert [(type(o).__name__, o.name) for o in ops] == [("AlterField", "attachments")]
