"""An attachment sent before the CDN finished with it settles on a later read.

A voice note is usable the moment it is stored; its duration and waveform
arrive a second later from the CDN's worker. A client that sends right after
the upload gets a message whose attachment says ``not_generated`` — that is
the truth at send time. The defect this file guards: the pending answer was
then cached for ``ATTACHMENT_URL_CACHE_S`` and the stored ``meta_reason``
outlived the CDN's ``null``, so reads kept saying "not generated" after the
row was ready.

A pending snapshot is cached for ``min(ttl, PENDING_CACHE_S)`` (3 s): the
real-path tests shrink that window to a fraction of a second so they can
wait it out; :func:`test_the_pending_window_is_three_seconds` pins the
shipped value.

The real-path half runs against the real stapel-cdn: HTTP upload with the
worker held back, send, the worker runs, HTTP read. The worker's
ffprobe/ffmpeg/encoder are stubbed at the CDN's own probes seam (CI has no
ffmpeg); everything between the upload view and the chat read is real.
"""
from __future__ import annotations

import time

import pytest
from django.core.cache import cache

from stapel_chat import attachments, services
from stapel_chat.attachments import (
    PENDING_REASONS,
    _fetch_snapshots,
    is_pending,
    stored_attachments,
)

from .siblings import requires
from .test_cdn_seam import _client, _send_voice, real_cdn  # noqa: F401

requires_cdn = requires("stapel_cdn", "stapel-cdn")

pytestmark = pytest.mark.django_db

#: The shipped defaults, named so the test does not pass on a coincidence.
CACHE_S = 60
PENDING_S = 3
#: The pending window inside these tests, and how long to wait it out.
TEST_PENDING_S = 0.2
WAIT_S = 0.3
DURATION_MS = 2008
WAVEFORM = "data:image/webp;base64,UklGRg=="


@pytest.fixture
def short_pending(monkeypatch):
    monkeypatch.setattr(attachments, "PENDING_CACHE_S", TEST_PENDING_S)


def _after_the_pending_window():
    time.sleep(WAIT_S)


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


def _only_attachment(client, conv):
    r = client.get(f"/chat/api/v1/conversations/{conv.id}/messages")
    assert r.status_code == 200, r.content
    [message] = r.json()["items"]
    [attachment] = message["attachments"]
    return attachment


@requires_cdn
def test_a_voice_note_sent_before_its_worker_ran_settles_on_read(
    real_cdn, short_pending, held_worker, user, other_user  # noqa: F811
):
    real_cdn.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": CACHE_S}

    conv, sent = _send_voice(user, other_user)
    [at_send] = sent["attachments"]
    assert at_send["duration_ms"] is None
    assert at_send["meta_reason"] == "not_generated"
    before = _only_attachment(_client(other_user), conv)
    assert before["meta_reason"] == "not_generated"

    _run_worker(held_worker)
    _after_the_pending_window()

    for reader in (user, other_user):
        after = _only_attachment(_client(reader), conv)
        assert after["duration_ms"] == DURATION_MS
        assert after["preview_b64"] == WAVEFORM
        assert after["preview_kind"] == "waveform"
        assert after["meta_status"] == "ok"
        assert after["meta_reason"] is None
        assert any(v["tier"] == "original" and v["url"] for v in after["variants"])


@requires_cdn
def test_the_realtime_frame_settles_too(
    real_cdn, short_pending, held_worker, user, other_user  # noqa: F811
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
    _after_the_pending_window()

    [attachment] = message_payload(msg, conv, attachments=resolve_message(msg))["attachments"]
    assert attachment["duration_ms"] == DURATION_MS
    assert attachment["meta_reason"] is None


@requires_cdn
def test_readers_inside_the_pending_window_share_one_describe(
    real_cdn, short_pending, held_worker, describe_calls, user, other_user  # noqa: F811
):
    """The load stays bounded while the CDN works: a burst of reads of a
    pending voice note costs one describe per window, not one per read."""
    real_cdn.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": CACHE_S}
    conv, _sent = _send_voice(user, other_user)
    ref = _only_attachment(_client(user), conv)["key"]
    asked = [refs for refs in describe_calls if ref in refs]

    for _ in range(10):
        for reader in (user, other_user):
            assert _only_attachment(_client(reader), conv)["meta_reason"] == "not_generated"
    assert [refs for refs in describe_calls if ref in refs] == asked
    assert len(asked) == 1, "the send's describe primes the window"


@requires_cdn
def test_a_settled_snapshot_is_still_cached(
    real_cdn, short_pending, held_worker, describe_calls, user, other_user  # noqa: F811
):
    """Once the CDN is done, reads within the TTL make no describe call."""
    real_cdn.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": CACHE_S}
    conv, _sent = _send_voice(user, other_user)
    _run_worker(held_worker)
    _after_the_pending_window()

    _only_attachment(_client(user), conv)
    settled_at = len(describe_calls)
    _after_the_pending_window()
    _only_attachment(_client(other_user), conv)
    _only_attachment(_client(user), conv)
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


def test_a_pending_snapshot_is_cached_for_the_window_then_described_again(
    flipping_cdn, short_pending
):
    ref = "product/" + "a" * 64
    snapshots, _missing, _unanswered = _fetch_snapshots([ref])
    assert snapshots[ref]["meta_reason"] == "not_generated"
    _fetch_snapshots([ref])
    assert flipping_cdn.calls == 1, "inside the window the pending answer is reused"

    flipping_cdn.ready = True
    assert _fetch_snapshots([ref])[0][ref]["meta_reason"] == "not_generated"
    _after_the_pending_window()
    snapshots, _missing, _unanswered = _fetch_snapshots([ref])
    assert snapshots[ref]["meta_status"] == "ok"
    assert flipping_cdn.calls == 2

    _after_the_pending_window()
    _fetch_snapshots([ref])
    assert flipping_cdn.calls == 2, "a settled snapshot is served from the cache"


def test_the_pending_window_is_three_seconds(flipping_cdn, monkeypatch):
    """The shipped bound: ``min(ATTACHMENT_URL_CACHE_S, 3)``."""
    timeouts = []
    real = cache.set_many

    def spy(mapping, timeout=None, **kw):
        timeouts.append(timeout)
        return real(mapping, timeout, **kw)

    monkeypatch.setattr(cache, "set_many", spy)
    _fetch_snapshots(["product/" + "c" * 64])
    flipping_cdn.ready = True
    _fetch_snapshots(["product/" + "d" * 64])
    assert timeouts == [PENDING_S, CACHE_S]


def test_the_pending_window_never_exceeds_the_cache_ttl(flipping_cdn, settings, monkeypatch):
    settings.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": 1}
    timeouts = []
    monkeypatch.setattr(
        cache, "set_many", lambda mapping, timeout=None, **kw: timeouts.append(timeout)
    )
    _fetch_snapshots(["product/" + "e" * 64])
    assert timeouts == [1]


def test_an_image_sent_before_its_ladder_settles_on_read(
    flipping_cdn, short_pending, user, other_user
):
    """The image half of the same rule: the variant ladder and the blur
    preview arrive with the first read after the CDN's pass."""
    ref = "product/" + "b" * 64
    conv = services.create_direct(owner=user, other_user_id=other_user.id)
    services.post_message(
        conversation=conv, sender=user, body="",
        attachments=[{"key": ref, "type": "image"}],
    )
    first = _only_attachment(_client(other_user), conv)
    assert first["meta_reason"] == "not_generated" and first["variants"] == []

    flipping_cdn.ready = True
    _after_the_pending_window()
    after = _only_attachment(_client(other_user), conv)
    assert after["meta_status"] == "ok"
    assert after["meta_reason"] is None
    assert after["preview_b64"] == WAVEFORM
    assert [v["tier"] for v in after["variants"]] == ["thumb"]


# ── rows written before 0.15.4, read without a CDN call ──────────────────


def _legacy_row(user, other_user, reason):
    """A message as 0.15.3 stored it: the CDN's ``ok`` beside the
    placeholder reason the merge failed to clear."""
    from stapel_chat.models import Message

    conv = services.create_direct(owner=user, other_user_id=other_user.id)
    msg = services.post_message(conversation=conv, sender=user, body="hi")
    Message.objects.filter(pk=msg.pk).update(attachments=[{
        "key": "audio/" + "f" * 64, "type": "audio", "mime": "audio/ogg",
        "duration_ms": 4200, "meta_status": "ok", "meta_reason": reason,
    }])
    return conv, Message.objects.get(pk=msg.pk)


@pytest.mark.parametrize("reason", ["not_described", "not_generated"])
def test_the_bus_form_does_not_carry_a_reason_beside_ok(user, other_user, reason):
    _conv, msg = _legacy_row(user, other_user, reason)
    [item] = stored_attachments(msg)
    assert item["meta_status"] == "ok"
    assert "meta_reason" in item and item["meta_reason"] is None


def test_client_metadata_mode_does_not_serve_a_reason_beside_ok(settings, user, other_user):
    settings.STAPEL_CHAT = {"ATTACHMENT_METADATA": "client"}
    conv, _msg = _legacy_row(user, other_user, "not_described")
    item = _only_attachment(_client(other_user), conv)
    assert item["meta_status"] == "ok"
    assert item["meta_reason"] is None


def test_a_degraded_reason_is_kept():
    item = attachments.normalize_stored(
        {"key": "audio/x", "type": "audio", "meta_status": "partial",
         "meta_reason": "ffmpeg_missing"}
    )
    assert item["meta_reason"] == "ffmpeg_missing"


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
