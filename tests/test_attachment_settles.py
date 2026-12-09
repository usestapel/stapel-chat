"""An attachment sent before the CDN finished with it settles on the next read.

A voice note is usable the moment it is stored; its duration and waveform
arrive a second later from the CDN's worker. A client that sends right after
the upload gets a message whose attachment says ``not_generated`` — that is
the truth at send time. The defect this file guards: the pending answer was
then cached for ``ATTACHMENT_URL_CACHE_S`` and the stored ``meta_reason``
outlived the CDN's ``null``, so reads kept saying "not generated" after the
row was ready.

The first half walks the real path against the real stapel-cdn: HTTP upload
with the worker held back, send, the worker runs, HTTP read. The worker's
ffprobe/ffmpeg/encoder are stubbed at the CDN's own probes seam (CI has no
ffmpeg); everything between the upload view and the chat read is real.
"""
from __future__ import annotations

import pytest
from django.core.cache import cache

from stapel_chat import services
from stapel_chat.attachments import (
    PENDING_REASONS,
    _fetch_snapshots,
    is_pending,
)

from .siblings import requires
from .test_cdn_seam import _client, _send_voice, real_cdn  # noqa: F401

requires_cdn = requires("stapel_cdn", "stapel-cdn")

pytestmark = pytest.mark.django_db

#: The shipped default, named so the test does not pass on a coincidence.
CACHE_S = 60
DURATION_MS = 2008
WAVEFORM = "data:image/webp;base64,UklGRg=="


@pytest.fixture
def held_worker(monkeypatch):
    """The audio pass queued, not run: the upload answers before the worker
    starts, as on a deployment with a broker. Returns the queued row ids."""
    from stapel_cdn import metadata, probes, tasks

    queued: list[int] = []
    monkeypatch.setattr(tasks.process_audio_async, "delay", queued.append)
    monkeypatch.setattr(
        probes, "probe_media",
        lambda path: {"width": None, "height": None, "duration_ms": DURATION_MS},
    )
    monkeypatch.setattr(
        probes, "render_waveform_png", lambda path, w, h, color="": b"png"
    )
    monkeypatch.setattr(
        metadata, "encode_preview", lambda raw=None, **kw: (WAVEFORM, "")
    )
    return queued


@pytest.fixture
def describe_calls(monkeypatch):
    """Refs the CDN's describe body was asked about, per call."""
    from stapel_cdn import services as cdn_services

    calls: list[list[str]] = []
    real = cdn_services.describe_refs

    def spy(refs, viewer=None):
        calls.append(list(refs))
        return real(refs, viewer=viewer)

    monkeypatch.setattr(cdn_services, "describe_refs", spy)
    return calls


def _run_worker(queued):
    from stapel_cdn import tasks

    assert queued, "the upload queued no audio pass"
    for audio_id in queued:
        tasks.process_audio_async(audio_id)


def _voice(client, conv):
    r = client.get(f"/chat/api/v1/conversations/{conv.id}/messages")
    assert r.status_code == 200, r.content
    [message] = r.json()["items"]
    [attachment] = message["attachments"]
    return attachment


@requires_cdn
def test_a_voice_note_sent_before_its_worker_ran_settles_on_read(
    real_cdn, held_worker, user, other_user  # noqa: F811
):
    real_cdn.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": CACHE_S}

    conv, sent = _send_voice(user, other_user)
    [at_send] = sent["attachments"]
    assert at_send["duration_ms"] is None
    assert at_send["meta_reason"] == "not_generated"
    before = _voice(_client(other_user), conv)
    assert before["meta_reason"] == "not_generated"

    _run_worker(held_worker)

    for reader in (user, other_user):
        after = _voice(_client(reader), conv)
        assert after["duration_ms"] == DURATION_MS
        assert after["preview_b64"] == WAVEFORM
        assert after["preview_kind"] == "waveform"
        assert after["meta_status"] == "ok"
        assert after["meta_reason"] is None
        assert any(v["tier"] == "original" and v["url"] for v in after["variants"])


@requires_cdn
def test_the_realtime_frame_settles_too(
    real_cdn, held_worker, user, other_user  # noqa: F811
):
    """The journal frame and the socket replay resolve through
    ``resolve_message``; a frame built after the worker carries the result."""
    from stapel_chat.attachments import resolve_message
    from stapel_chat.models import Message
    from stapel_chat.realtime import message_payload

    real_cdn.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": CACHE_S}
    conv, sent = _send_voice(user, other_user)
    msg = Message.objects.get(pk=sent["id"])
    [pending] = message_payload(msg, conv, attachments=resolve_message(msg))["attachments"]
    assert pending["meta_reason"] == "not_generated"

    _run_worker(held_worker)

    [attachment] = message_payload(msg, conv, attachments=resolve_message(msg))["attachments"]
    assert attachment["duration_ms"] == DURATION_MS
    assert attachment["meta_reason"] is None


@requires_cdn
def test_a_settled_snapshot_is_still_cached(
    real_cdn, held_worker, describe_calls, user, other_user  # noqa: F811
):
    """Only the pending answer skips the cache; once the CDN is done, reads
    within the TTL make no describe call."""
    real_cdn.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": CACHE_S}
    conv, _sent = _send_voice(user, other_user)
    _run_worker(held_worker)

    _voice(_client(user), conv)
    settled_at = len(describe_calls)
    _voice(_client(other_user), conv)
    _voice(_client(user), conv)
    assert len(describe_calls) == settled_at


# ── the cache rule, against a CDN whose answer changes ───────────────────


class FlippingCdn:
    """``cdn.describe_many`` that answers "not generated" until ``ready``."""

    def __init__(self):
        self.ready = False
        self.calls = 0

    def install(self):
        from stapel_core.comm import function, function_registry

        function_registry._providers.pop("cdn.describe_many", None)

        @function("cdn.describe_many")
        def _describe_many(payload):
            self.calls += 1
            return {
                "items": {ref: self.snapshot(ref) for ref in payload["refs"]},
                "missing": [],
            }

        return self

    def snapshot(self, ref):
        kind = ref.split("/")[0]
        if not self.ready:
            return {
                "ref": ref, "kind": kind, "mime": "image/webp", "bytes": 10,
                "width": 640, "height": 480, "preview_b64": None,
                "meta_status": "partial", "meta_reason": "not_generated",
                "variants": [],
            }
        return {
            "ref": ref, "kind": kind, "mime": "image/webp", "bytes": 10,
            "width": 640, "height": 480, "preview_b64": WAVEFORM,
            "meta_status": "ok", "meta_reason": None,
            "variants": [
                {"tier": "thumb", "branch": None, "url": f"/media/{ref}/t.webp",
                 "width": 160, "height": 120},
            ],
        }


@pytest.fixture
def flipping_cdn(settings):
    from stapel_core.comm import function_registry

    settings.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": CACHE_S}
    fake = FlippingCdn().install()
    yield fake
    function_registry._providers.pop("cdn.describe_many", None)


def test_a_pending_snapshot_is_not_cached(flipping_cdn):
    ref = "product/" + "a" * 64
    snapshots, _missing, _unanswered = _fetch_snapshots([ref])
    assert snapshots[ref]["meta_reason"] == "not_generated"
    assert cache.get("stapel_chat:attachment-snapshot:" + ref) is None

    flipping_cdn.ready = True
    snapshots, _missing, _unanswered = _fetch_snapshots([ref])
    assert snapshots[ref]["meta_status"] == "ok"
    assert flipping_cdn.calls == 2

    _fetch_snapshots([ref])
    assert flipping_cdn.calls == 2, "a settled snapshot is served from the cache"


def test_an_image_sent_before_its_ladder_settles_on_read(flipping_cdn, user, other_user):
    """The image half of the same rule: the variant ladder and the blur
    preview arrive with the next read after the CDN's pass."""
    ref = "product/" + "b" * 64
    conv = services.create_direct(owner=user, other_user_id=other_user.id)
    services.post_message(
        conversation=conv, sender=user, body="",
        attachments=[{"key": ref, "type": "image"}],
    )
    first = _voice(_client(other_user), conv)
    assert first["meta_reason"] == "not_generated" and first["variants"] == []

    flipping_cdn.ready = True
    after = _voice(_client(other_user), conv)
    assert after["meta_status"] == "ok"
    assert after["meta_reason"] is None
    assert after["preview_b64"] == WAVEFORM
    assert [v["tier"] for v in after["variants"]] == ["thumb"]


def test_is_pending_reads_only_the_reason():
    assert is_pending({"meta_status": "missing", "meta_reason": "not_generated"})
    assert not is_pending({"meta_status": "partial", "meta_reason": "ffmpeg_missing"})
    assert not is_pending({"meta_status": "ok", "meta_reason": None})
    assert not is_pending(None)


@requires_cdn
def test_pending_reasons_are_the_cdns_own_names():
    """Mirrored by string (cross-module is comm), so asserted by test."""
    from stapel_cdn import metadata

    assert PENDING_REASONS <= set(metadata.REASONS)
    assert metadata.REASON_NOT_GENERATED in PENDING_REASONS
