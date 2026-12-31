# stapel-chat — MODULE.md

> Agent-facing map of this module: what it provides, where to extend it without
> forking, and what not to do. Kept in the same PR as any change to a seam. See
> also README.md and CHANGELOG.md.

## What this module provides

**Realtime is the module, not a mode of it.** A message is sent and received
over a WebSocket; REST serves history, hydration and the operations a socket
should not own. A deployment that cannot serve the socket fails `manage.py
check` (`stapel_chat.E010`–`E014`) rather than degrading into a product that
refreshes on a timer — see *Why there is no realtime switch* below.

- **Conversation / Participant / Message** — the generic messaging core. One
  `Conversation` model, three `kind`s: `direct` (1:1), `group`, `support`.
- **Rooms** (0.13.0) — a `group` with `membership=scope`: every member of
  its `scope_key` (as `ScopeProvider.is_scope_member` answers) reads and
  writes; optional `title`. Participant rows are created on first contact
  and hold only markers. **A room's row is not access**: every REST gate
  (`views._member`) and the socket ask the provider each time, so a person
  removed from the scope is refused at once and the room leaves their
  inbox. The inbox seeds rows for unopened rooms of the caller's scope.
  `open_subject_room` gives ONE room per `(scope, subject)` (`room_key`,
  partial unique) — a discussion under a post, found again by asking.
  `ConversationParticipant` holds a `role` (`member` / `operator`) and two
  markers, `last_read_seq` and `last_delivered_seq`. `Message` carries two
  sequences (below), a `kind` (`text` / `system`), a `body`, an optional
  `reply_to`, a `client_msg_id`, `edited_at` / `deleted_at`, and a list of
  attachment descriptors. There is **no FK to Organization/Workspace** (scope is
  the opaque `scope_key`) and **no file storage** (a message stores an opaque
  CDN key plus render metadata; the bytes live in the host's CDN).
- **Two sequences, and confusing them is the classic bug.**
  - `seq` — the message's **position in the thread**. Allocated once under a row
    lock from `Conversation.last_seq`, never touched again. Total and strictly
    increasing, but **not gapless**: edits and deletes take their `rev_seq` from
    the same counter, so the next message's `seq` skips those positions. It is
    the history anchor and the client's sort key — never a "did I miss one?"
    check. Only the stream of `rev_seq` values a socket receives is contiguous
    (replay anchors on it).
  - `rev_seq` — its position in the conversation's **revision journal**. Starts
    equal to `seq`, re-allocated from the same counter on every edit and delete.
    Realtime replay is anchored on `rev_seq`, which is the only reason an edit
    made while a client was offline can ever reach it: anchored on `seq` the row
    sits behind a cursor the client already acknowledged.

  **A client upserts by `message_id`, orders by the payload's `seq`, and treats
  the envelope's `seq` purely as a resume cursor.**
- **Deletion is a tombstone.** `deleted_at` is stamped, `body` and `attachments`
  are emptied, and the row keeps being delivered under a fresh `rev_seq` —
  precisely so every client cache and offline database learns *which id to
  purge*. An id that stops arriving is an id nobody can purge. **Retention:
  permanent.** Unlike core's JWT tombstone there is no bounded credential
  lifetime to expire against — an offline chat cache can be months stale, so no
  TTL is safe — and what survives is an id, a sequence and two timestamps. It
  also keeps every `seq` in place and `reply_to` resolvable. Erasure is the one path
  that removes content, and it tombstones too.
- **Idempotent send** — `client_msg_id` is unique per conversation; a retry after
  a dropped socket returns the first row instead of posting a second. There is
  **no draft concept** anywhere in the contract, deliberately: a compose box is
  client state, and a save round trip between the Enter key and the message is
  the thing that must not exist.
- **Attachments that render on first paint** — an opaque CDN `key` plus the
  metadata a bubble needs without a second round trip and without reflow:
  `aspect` / `bytes` / `preview_b64` (a ~16px webp data URI) for images and
  GIFs; those plus `duration_ms` and a poster for video; `duration_ms` and a
  waveform **image** for audio; `mime` / `ext` / `name` for documents. Plus
  `preview_kind`, so the placeholder's shape is known before the preview
  exists, and `meta_status` / `meta_reason`, so a degraded attachment stays
  renderable and says why. The type set is an **open registry** sharing one
  vocabulary with stapel-cdn (below), and the metadata comes from it by comm,
  one call per message — never re-derived here.
- **Direct idempotency** — a direct thread is keyed by an order-independent
  `direct_key` over the participant pair (namespaced by scope), uniquely
  constrained among direct threads. Get-or-create; the create race is resolved
  by the constraint (loser returns the winner's row).
- **An empty direct conversation is shown to nobody** (`listing.py`, 0.21.4).
  A `direct` thread with no message and no call is on no list (`?left=true`
  included), search, unread filter or inbox stream, its creator's too; the first
  message or call puts it on both and signals both inboxes; for a person who has left it
  the rules of leaving hold. By id everything
  answers. One rule, `listing.listed(queryset)`, used by `inbox_of` and
  `left_of`: a scalar subquery over the thread's messages, so no column and no
  query per conversation (not `EXISTS`: under an `OR` PostgreSQL may answer it
  by reading the whole message table). A message is any row the thread has (tombstones
  included) except a line this library writes by itself
  (`LIBRARY_LINE_MARKERS`: left, room closed or reopened, support assigned,
  resolved or reopened). A system line a host or a sibling service posts counts,
  so a call shows the thread once its line is posted. A row removed from the
  table by a host or the admin no longer counts. Groups, rooms and support are
  always listed; a `direct` thread with a subject is direct, whatever a host
  uses it for. `chat.conversation.created` still fires on creation.
- **Read + delivery markers** — a mark below the stored one is ignored, but what the server shows is not guaranteed to be monotonic (a block, a repaired marker, an erased last message): clients MUST keep the highest value they have seen (§9). `unread_count` is
  messages newer than the read marker authored by someone else; system lines and
  tombstones never raise a badge. Both markers ride back with the conversation,
  which is what lets the live receipt be an ephemeral Signal rather than an
  event anyone is owed.
- **Presence, and it is about the OTHER person** (`presence.py`, 0.7.0). Every
  participant on the wire carries `online` and `last_seen_at`, derived from
  **that user's own** sockets — never from the reader's. The header this
  replaced said "На связи" whenever the reader's own socket was up, which is a
  statement about the reader's network wearing somebody else's name. Online is
  the **AND** of a live connection count and a lease (`online_until`): the
  counter makes the last tab closing visible at once, the lease is what a
  worker killed mid-socket cannot leave behind, and whichever fact is wrong the
  answer degrades to *offline* — a false "online" is the defect, so that is the
  direction it must fail in. `last_seen_at` moves on connect, disconnect and
  every inbound frame, throttled to one write per `PRESENCE_WRITE_THROTTLE_S`
  (a heartbeat is evidence of life, not a reason to write every twenty
  seconds). Transitions — and only transitions — ride
  `chat.presence.changed` on the conversation streams the user takes part in,
  bounded by `PRESENCE_FANOUT_LIMIT`; the client's own transport health stays a
  separate indicator that says *reconnecting* about itself.
- **History & lists** — anchor-paginated (core `AnchorPagination`). Message
  history anchors on `seq`, newest-first, both directions plus `center` (a
  window around a message, §14), tombstones included;
  the conversation list anchors on `updated_at` and reports `unread_count`.
  Every conversation carries its own `stream_key` and `socket_path`.
- **Support layer** — the unassigned queue (`support_queue`), first-come
  `assign_operator` (adds the operator participant, emits
  `chat.support.assigned`, posts a system line), and `open` / `pending` /
  `resolved` with `reopen` — all on the same model (`kind=support`).
- **Two sockets** (`consumers.py`, both built on `stapel-realtime`):
  - `ChatConsumer` → `chat:conv:<id>`, **resumable**. `hello{last_seq}` replays
    `rev_seq > last_seq` then goes live, seq-deduplicated, with a bounded window
    and a `resync` verdict beyond it. Writes (`send` / `edit` / `delete` /
    `read` / `delivered` / `activity`) go through the same service layer the REST
    views call.
  - `ChatInboxConsumer` → `chat:user:<id>`, **ephemeral**. It exists because a
    conversation list with no socket refreshes on a timer forever, however live
    the open thread is. Its stream key comes from the authenticated scope, so
    the route carries no user segment to tamper with.

  **Correctness never depends on delivery** — every durable fact is replayable
  by `rev_seq`; every ephemeral one (typing, receipts, the inbox nudge) is
  recoverable by a REST refetch. That is the substrate's own condition for a
  fact being allowed to travel as a Signal.

## Why there is no realtime switch

A live product's chat was opened and Enter did not send; the panel said
"updates every few seconds". Sockets had been built, mounted, proxied and
smoke-tested, and the product polled anyway.

The cause was a **credential-channel mismatch**. A browser cannot set an
`Authorization` header on `new WebSocket()`. The deployment authenticated HTTP
with an httpOnly JWT cookie; the Channels middleware read only the Authorization
header, the `Sec-WebSocket-Protocol` subprotocol and `?token=`. Every browser
handshake closed 4401, the client treated 4401 as a permanent refusal, and the
seam fell through to its polling half — permanently, silently, and looking
exactly like a product decision.

A polling fallback a product can end up in silently is itself the defect: it is
what made "websockets are done" a false claim. So there is no `REALTIME =
False`. A knob would reproduce the defect, because the deployment that shipped
"updates every few seconds" never chose it either.

## Extension points (fork-free)

### 1. Message hook — `chat.message` (comm emit)

Every appended message emits `chat.message` (transactionally, via the outbox).
A search indexer or a notifier subscribes without any coupling in the engine.
The event names the message and does not repeat it; the subscriber reads it by
id (*Events*, below). Schema: `schemas/emits/chat.message.json`.

### 2. Support-assignment hook — `chat.support.assigned` (comm emit)

Emitted when an operator claims a support thread. Routing / operator-notification
layers subscribe. Schema: `schemas/emits/chat.support.assigned.json`.

### 3. scope_key provider — `SCOPE_PROVIDER` (dotted path, replace)

A `ScopeProvider` (`resolve(request) -> scope_key`, `filter(qs, request)`,
`can_operate(request, conversation=None) -> bool`) resolves the opaque scope
from the request, filters querysets, and answers whether the caller may act as
a support **operator** — read the queue, claim a thread, resolve/reopen it.

The shipped `DefaultScopeProvider` is a single global scope for
resolve/filter, but `can_operate` is not a no-op: it answers with the third
principal state (`stapel_core.django.scope`), so a registered account holding
no mandate in any workspace is not an operator. The customer half is
deliberately untouched — a person opening a support ticket typically holds no
mandate at all. A lookup that cannot be answered raises 503, never a 403.
With `SUPPORT_WORKSPACE_ID` set, or the workspace boundary on (§9b), an
operator is instead an active member of that workspace.

**`filter` decides on both transports** (`gate.py`). The conversation socket
passes its handshake (path, headers, cookies, query, the authenticated `user`)
as the request, on connect, at the periodic re-check and before every write
frame. A browser cannot send an active-scope header with a socket: where
`filter` leaves the conversation out and `resolve` does not name the
conversation's scope, `is_scope_member(user, scope_key)` decides, as it does
for the attachment link; a support customer needs neither. A provider whose
scope travels in a header must therefore implement `is_scope_member`, and closes
a kind with `CHAT_KINDS`: its `filter` cannot be heard without the header. A 5xx
from the provider closes the socket retryable (1011).

The inbox frames and pushes of a direct thread or a group are decided the same
way, per recipient, without a header. **So where the scope travels in a header
and `is_scope_member` is missing, everybody in the scope loses three things: the
conversation socket, the inbox frames and the pushes** (`stapel_chat.W019`).

**A conversation with an empty `scope_key`** is in no scope anybody can leave.
Where a request without a header makes `resolve` answer `""` and `filter` let
that through, its participants keep the socket, the frames and the pushes, also
after leaving the scope they came from. Where the provider refuses such a request
or `filter` answers nothing, they get none of them. Give old conversations their
scope with `manage.py chat_set_scope_key --to KEY --all [--apply]`, or by
`--conversation ID [ID ...]` where there are several scopes; new ones by passing
`scope_key` to `create_direct` and `create_group`. A direct thread or a room the
scope already has is listed and left alone, never merged.

Two room questions (0.13.0), both closed (`False`) on the base class so a
provider written before rooms admits nobody: `is_scope_member(user,
scope_key)` — takes a user, not a request, because the socket asks it too —
and `can_manage_rooms(request, scope_key)` for `POST conversations` with
`membership=scope`. The default provider answers "every active account" and
the mandate respectively.

Room access policies (0.15.0, §10) add `holds_capability(user, scope_key,
capability)` — closed (`False`) on the base class, the mandate on the default
provider — and two batch forms asked by a room's inbox fan-out:
`scope_members(user_ids, scope_key) -> set` and `capability_holders(user_ids,
scope_key, capability) -> set`. The base implementations loop over the single
questions; a provider whose memberships and roles live in tables should
override them with one query each, or every message into a large room costs
one provider question per participant row.

Guarded by system checks `E001`/`E002` (importable, correctly typed) and
`E005`/`W001` — running the shipped single-scope provider is an ERROR where
this deployment has workspaces, a warning where it is genuinely standalone. A
host returns the active `workspace_id` and checks a real operator capability.

`E005` only fires where that "has workspaces" question is provable at boot
(`FUNCTION_TRANSPORT` `inprocess`/`http`). Over a bus transport (`nats`, or a
dotted custom transport) the answer is unknowable at boot by design — `comm.
function_unreachable_reason`'s own docstring says nothing there can, or
should, prove a remote provider is up — so the check downgrades to `W002`
instead of asserting a fact it cannot prove.

### Serializer seams (`views.py`)

`SerializerSeamMixin` — subclass a view, set `request_serializer_class` /
`response_serializer_class`, remount the URL.

### Settings — `STAPEL_CHAT` namespace (`conf.py`)

Resolution order per key: `settings.STAPEL_CHAT[key]` -> flat Django setting ->
environment variable -> default. Read lazily at call time.

| Key | Default | What it customizes | Semantics |
|---|---|---|---|
| `CHAT_KINDS` | `["direct","group","support"]` | Enabled conversation kinds | **axis** (list; drop `support` to disable the queue). Narrows the built-in kinds only: a host cannot add one, so the schema `enum` is the whole set. Existing explicit threads of a dropped kind are read-only on REST and the socket: 403 `error.403.chat_kind_disabled`, socket `kind_disabled`, no frames, typing, receipts or presence. A system line is stored and not pushed; hiding a message still works. Rooms are exempt: close a room to stop messages, hide it to take it off the lists. Unregistering its subject type closes it to every reader (§10) |
| `DISABLED_KINDS_READABLE` | `True` | Whether those threads are still listed and read; off = 404, and the socket is refused | **axis** (bool) |
| `ATTACHMENTS` | `True` | Whether messages may carry attachments | **axis** (bool) |
| `MAX_BODY_LENGTH` | `4000` | Hard cap on a text body (chars) | **axis** (int) |
| `ATTACHMENT_TYPES` | `{}` | The attachment-type registry | **merge over builtins** (`None` removes) |
| `LOCATION_ATTACHMENTS` | `False` | Whether the builtin `location` type (a map point, no CDN key) exists | **axis** (bool) |
| `ACTIVITY_STATES` | `{}` | The activity-state registry | **merge over builtins** (`None` removes) |
| `ATTACHMENT_METADATA` | `"cdn"` | `cdn` asks `cdn.describe`; `client` trusts the sender | **axis** (enum) |
| `MAX_ATTACHMENTS` | `10` | Attachments per message | **axis** (int) |
| `MAX_GROUP_PARTICIPANTS` | `50` | Other people one group may be created with (§9a) | **axis** (int) |
| `ATTACHMENT_URL_CACHE_S` | `60` | Seconds a describe snapshot (and its URLs) is reused across reads; keep under the CDN's `SIGNED_MEDIA_TTL_SECONDS`; 0 = off | tuning (int) |
| `MAX_PREVIEW_B64_BYTES` | `4096` | Ceiling on an inline `data:` preview | **axis** (int) |
| `EDIT_WINDOW_S` | `0` | Seconds an author may still edit (0 = forever) | **axis** (int) |
| `MODERATION_TARGET_TYPE` | `"chat_message"` | The stapel-moderation target registered for messages (`""` = none) | **axis** (enum) |
| `DIRECT_MESSAGE_PUSH` | `False` | Whether a direct message notifies the other person (§13) | **axis** (bool) |
| `VIEWING_LEASE_S` | `10` | Seconds one "on screen" signal holds that notification back; 0 = never (§13) | **axis** (int) |
| `DIRECT_MESSAGE_AUTHORIZER` | `stapel_chat.authorize.shared_workspace` | Who may open a direct thread with whom, write into one, and put whom into a group (§9a) | **axis** + replace (dotted path) |
| `WORKSPACE_BOUNDARY` | `"auto"` | Whether people meet only within a shared workspace: `auto`, `required`, `off` (§9b) | **axis** (enum) |
| `WORKSPACE_TIMEOUT_S` | `2.0` | Seconds one membership question may take, all its calls together | **axis** (float) |
| `SUPPORT_WORKSPACE_ID` | `""` | The workspace whose active members operate support (§9b) | **axis** (uuid) |
| `PUSH_URL_BUILDER` | `stapel_chat.notify.default_push_url` | The route a chat notification opens (§13); `""` / `None` = no link | replace (dotted path) |
| `EVENTS_CARRY_CONTENT` | `False` | Whether bus events repeat what a message says (*Events*) | **axis** (bool) |
| `SCOPE_PROVIDER` | `stapel_chat.scope.DefaultScopeProvider` | Scope resolution/filtering | replace (dotted path) |

**There is no realtime key.** See *Why there is no realtime switch*.

**The client reads them at runtime: `GET /chat/api/v1/capabilities`**
(0.17.0; any signed-in user, no conversation needed — unlike stapel-auth's
anonymous `capabilities/`, a chat UI only runs signed in, and an anonymous
caller has no business learning subject-type names or the moderation
target). `ChatCapabilitiesResponse` carries the axes a
client shapes its UI by, with this deployment's values, read at request
time (runtime registrations included): `chat_kinds`, `attachments`,
`location_attachments`, `attachment_types[]` (`{name, preview_kind, media,
point, fields[]}`, the effective registry), `attachment_metadata`,
`max_attachments`, `max_group_participants`, `blocks_enforced` (whether blocks
are in effect here), `max_preview_b64_bytes`, `max_body_length`,
`edit_window_s`, `activity_states[]` (`{name, ttl_s}`), `subject_types[]`
(names only), `moderation_target_type` (blank when stapel-moderation is
absent or the axis is off), `direct_message_push` and `viewing_lease_s` (0
where the `viewing` frame changes nothing), `workspace_boundary` (whether the
shared-workspace rule is in effect, resolved) and `disabled_kinds_readable`.
Server-only axes — `SUBJECT_CARD_TIMEOUT_S`, `BLOCK_FUNCTION`,
`BLOCK_TIMEOUT_S`, `WORKSPACE_TIMEOUT_S`, `SUPPORT_WORKSPACE_ID`,
`EVENTS_CARRY_CONTENT` and `DIRECT_MESSAGE_AUTHORIZER` (a dotted path) — are not served; `tests/test_capabilities_endpoint.py`
fails when a new axis is neither served nor named server-only. Core has no
shared capabilities view yet; this one is local (a core extraction
candidate).

The axes are **behavioral, not URL gates**: they narrow what a request may
create/operate/carry (enforced in the views), they never unmount an endpoint.

### 4. Attachment types — an OPEN registry (`attachments.py`)

Builtins <- `STAPEL_CHAT["ATTACHMENT_TYPES"]` <- `register_attachment_type()`,
later wins, `None` removes — the same idiom as every other Stapel registry.
Builtins: `image`, `gif`, `video`, `audio`, `file` — **the same names as
stapel-cdn's `BUILTIN_MEDIA_KINDS`**, because they name the same thing. Each
entry declares `fields` (what a UI may expect populated for the type — a
rendering contract, not a validation rule, because the CDN generates previews
asynchronously and an image whose preview is not ready yet must still be
sendable), `preview_kind` (what this type's `preview_b64` will depict, known
from the type alone) and `media` (whether the ref resolves to a CDN asset worth
describing).

Stickers are the named next type. Adding one is:

```python
STAPEL_CHAT = {"ATTACHMENT_TYPES": {
    "sticker": {"fields": ("mime", "bytes", "width", "height", "pack_id"),
                "preview_kind": "blur", "media": True},
}}
```

…paired with the same literal in `STAPEL_CDN["MEDIA_KINDS"]`, so the two
registries stay one vocabulary.

With `"media": True` the sender has to be the uploader. The files of a pack that
everybody may send are therefore uploaded public and without an uploader, which
stapel-cdn reports as shared from 0.37; on an earlier one such a send is a 403.

An **unregistered** type is refused (400 / `error.400.chat_unknown_attachment_type`).
An open registry is not a free-for-all: the point of registering a type is that
every subscriber knows what it may be asked to render. **Unknown *fields*, by
contrast, are carried through verbatim** on the socket and the bus — that is
what lets the CDN add a `blurhash` without a release here. REST returns only
the fields `AttachmentResponse` declares, so a host type whose fields are its
own (a sticker's `pack_id`) reaches REST readers without them.

**`location` — a map point, not a file.** `LOCATION_ATTACHMENTS = True` adds
the builtin `location` (`attachments.LOCATION_SPEC`) to the registry; it is
off by default and `ATTACHMENT_TYPES = {"location": None}` still removes it.
On the wire (REST `AttachmentResponse`, socket frame, `chat.message_for_user` —
the same keys everywhere):

| Field | Type | |
|---|---|---|
| `type` | `"location"` | |
| `key` | `null` | not a CDN object; a sent `key` is refused |
| `lat` | number, -90..90 | required; stapel-geo's name |
| `lon` | number, -180..180 | required; stapel-geo's name |
| `accuracy_radius_m` | number ≥ 0 or `null` | optional; metres, as the device reports it |
| `title` | string ≤ 200 chars or `null` | optional; trimmed, blank is `null` |
| `href` | `null` | there is nothing to download |
| `meta_status` / `meta_reason` | `"ok"` / `null` | nothing to describe |

Non-finite or out-of-range numbers, a non-number coordinate, or a `key` answer
`400 error.400.chat_invalid_attachment` (socket `invalid_attachment`). Every
other key the sender adds is dropped, and the ownership check and
`cdn.describe_many` skip it. A host may register its own point type with
`"point": True` in the spec and gets the same validation. The inbox row's
`last_message.attachment_types` names it `location`.

### 5. Activity states — an OPEN registry (`activity.py`)

Same merge semantics. Builtins: `idle`, `typing`, `recording_audio`,
`sending_video`, `uploading_file`. Each carries `ttl_s`, the client's expiry
hint — there is no "stop typing" obligation, because a state that expires on its
own is the only design that survives a tab closed mid-word.

### 6. The CDN contract — consumed, never reimplemented

stapel-cdn owns every number on an attachment. Chat calls
**`cdn.describe_many`** (`stapel_core.comm.call`, never an import) once per
message and merges the answer over what the client sent. Nothing here
re-derives a preview, an aspect or a duration — that is the CDN's job, and a
second implementation would be a second answer to "how big is this picture".

**One vocabulary.** Chat's attachment `type` names *are* the CDN's media
`kind` names — `image`, `gif`, `video`, `audio`, `file`, plus whatever a host
registers in both. Two tests assert the two registries stay equal (names, and
each type's `preview_kind` vs the CDN's `preview`); they exist because the two
briefly drifted (`voice` here, `audio` there) and agreeing by comment is how a
seam rots.

| Key | Used for |
|---|---|
| `mime`, `ext`, `bytes` | every type |
| `width`, `height`, `aspect`, `square` | image / gif / video — `aspect` reserves the box before the asset lands, i.e. stops the reflow |
| `animated` | whether to offer a play affordance instead of drawing a still |
| `preview_b64` | the inline placeholder, a `data:image/webp;base64,…` URI |
| `preview_kind` | what it depicts: `blur` / `poster` / `waveform` / `null` |
| `poster_url` | a video's full poster — only once it exists, never derived from the hash |
| `duration_ms` | audio, video. **`null` = unmeasured, never `0`** |
| `meta_status`, `meta_reason` | `ok` / `partial` / `missing`, and *why* |
| `variants[]` | `{tier, branch, url, width, height}` for a responsive `srcset` |

**The preview is a pair.** `preview_kind` follows from the *type*, so it is
known before any preview exists — a client reserves a waveform-shaped box for a
voice note whose waveform is still rendering. Collapsing the pair into one
nullable field destroys exactly the property the whole contract is for. A
client does not get to assert it; the registry decides it.

**Batching.** `cdn.describe_many` takes at most **50 refs per call** — each
snapshot may inline a preview, so batch size *is* response size. Chat pages at
that limit (`attachments.DESCRIBE_BATCH_LIMIT`, mirrored rather than imported:
cross-module is comm by string name).

**Degradation is data, at three levels.** An unreachable CDN or unwired comm
transport leaves the client's fields in place and logs — a missing *description*
never fails a send (a missing answer about ownership does, below). A ref the CDN *can* answer
about but does not know comes back in its `missing` list and becomes
`meta_status: "missing"`, `meta_reason: "unknown_ref"` on that one attachment,
so a message with one dead attachment still renders the other nine. And an
asset whose preview is not generated yet arrives `partial` with a named reason.
There is no path that returns an unexplained null.

**Budget.** Previews are capped at 4096 bytes on the finished data URI, by the
CDN (downgrade-then-refuse, never truncation — a truncated base64 string is a
broken image in every consumer) and again here by `MAX_PREVIEW_B64_BYTES`,
which matches it deliberately. `MAX_ATTACHMENTS` × that is the per-message
preview weight a client pays for.

**References at rest, URLs at read (0.12.0).** A CDN URL is a short-lived
grant, not a fact: from the stapel-cdn release after 0.30.0 every `File`/`Audio` original (voice
notes, documents) is served by a signed link that expires after
`SIGNED_MEDIA_TTL_SECONDS` (900 s by default). So a message row stores the
`key` and the facts that do not expire (`type`, `mime`, `bytes`, `name`,
`ext`, dimensions, `duration_ms`, `preview_b64`, `meta_*`) and **no URL**
(`attachments.URL_FIELDS`: `variants`, `poster_url`, `url`, `clean_url`,
`*_url`, `href`) — including any URL the sender claimed. Every read resolves
fresh URLs (`attachments.resolve_messages`): the history page, the send and
edit responses, the live socket frame and the socket replay — one batched
`cdn.describe_many` per response (paged at 50 refs), after the caller has
decided the reader may see those messages. A row written before 0.12.0 still
carries a snapshot's URLs; the read drops them and resolves like any other, so
it needs no migration to work (`chat_strip_attachment_urls` removes them at
rest, below). Snapshots are cached `ATTACHMENT_URL_CACHE_S` (60 s) per
sender and ref; keep it well under the CDN's TTL. A snapshot the CDN still marks pending
(`meta_reason: "not_generated"`, `attachments.PENDING_REASONS`: a voice note
sent a second after its upload, an image whose preview pass is queued) is
cached for `min(ATTACHMENT_URL_CACHE_S, PENDING_CACHE_S)` = 3 s only, so the
first read after that window, once the CDN's worker finished, carries the
duration, waveform, preview and variants, while readers inside the window
share one describe. The CDN's `meta_reason: null` overwrites the stored
reason; `meta_reason` is `null` whenever `meta_status` is `ok`, on every
path. There is no push when the CDN finishes: a client holding a pending
attachment reads the message again with a backoff (1, 2, 4, 8 s; stop after
about 60 s), never an unbounded poll. A ref the CDN did not answer about on
this read is `meta_reason: "cdn_unavailable"` with empty `variants` and its
stored facts intact — that item degrades, the thread does not. Works the same
against a CDN that still hands out permanent URLs: nothing is detected, every
read resolves.

**A link that does not expire — `href`.** Every attachment on the wire carries
`href`, this module's own route
`GET /conversations/{id}/messages/{message_id}/attachments/{index}`: it repeats
the history's checks (participant, the caller's cleared mark, not a tombstone)
on every request and answers `302` to a URL resolved for that request
(`Cache-Control: private, no-store`; `404 chat_attachment_not_found`,
`503 chat_attachment_unavailable` when the CDN did not answer). A browser
opens it without the active-scope header, so it finds the conversation by id,
not through `SCOPE_PROVIDER.filter`: the read gate admits (participant row;
scope membership and access policy for a room), and outside the request's
scope an explicit thread also needs `is_scope_member(user, conv.scope_key)`,
so a participant removed from the scope loses its links. Outside the request's
scope every refusal, a provider that cannot answer included, is `404`, as for
a missing conversation. Anything kept
longer than a page view — a download button, an e-mail, a push notification, a
webhook — uses `href`, never a `variants[].url`. Chat owns this route rather
than linking to the app's message screen because it does not know the host's
front-end routes, and a redirect behind the participation check is the one
link it can promise works later. `chat.message_for_user` answers with the
reference form plus `href`: its caller may use the answer after an unknown
delay, so it holds no signed URL.

**Who gets a resolved URL is decided here, in two steps.** *The reader*: every
path that resolves a URL runs after this module's own access decision. The
history page, the single message, the send/edit answer, the moderator's answers
and the attachment link check the caller is a participant (an operator only once
assigned to the support thread) and honour their cleared mark. *The live frame*
is one payload for many people: the conversation stream carries only sockets
that passed the same check when they subscribed and pass it again on the
realtime re-authorization interval; whoever leaves, is removed or is cut off is
disconnected, and people outside are disconnected before the frame goes out. The
inbox frame goes to the streams of the people who can read the conversation at
that moment (`services.readable_recipients`). A replay runs after the
subscription check. *The file*: a private object gets its URL only when it was
shared here (next paragraph). For those refs, and only for them, chat passes
`allow_private_urls: true` to `cdn.describe_many`; stapel-cdn needs it from 0.37
and earlier versions ignore it. `chat.moderation_content` returns refs, never
URLs; the Actions, `chat.message_for_user`, the quote and the inbox line carry
no signed URL. `tests/test_attachment_paths.py` walks these paths as a
participant, a stranger, a removed participant and a guest;
`tests/test_attachment_authorization.py` walks every mounted route as a stranger
and asserts no describe is reached.

**Which files a message may carry (`media_ownership.py`, stapel-cdn ≥ 0.31.0).**
Attaching a ref shares its bytes with every reader, so a send asks
**`cdn.ownership`** for all of its media refs (`attachments.verify_ownership`,
before the describe and before anything is stored):

| The ref is | The send |
|---|---|
| the sender's own upload, of any kind | allowed |
| a public file the CDN calls `shared` (no uploader; stapel-cdn 0.37 says so, earlier versions do not) | allowed |
| on a message of **this** conversation whose author uploaded it (or on a system line), and the sender can read that message: not deleted, not hidden, not before their cleared mark | allowed: a quote; how a support operator forwards the customer's file within the thread |
| anything else, unknown to the CDN included | refused: `403 error.403.chat_attachment_not_owned`, `params: {"index": n}`; socket `attachment_not_owned` |
| not answered about, or not completely, by a CDN that is configured (one before 0.31.0, which has no `cdn.ownership`, included) | refused: `503 error.503.chat_attachment_unavailable`; socket `unavailable`; nothing is stored, the send can be repeated |

System lines (`sender=None, kind="system"`) are the host's own and are not
checked; a retry with the same `client_msg_id` returns the stored message
without asking; an edit does not change attachments; `ATTACHMENT_METADATA =
"client"` asks nothing (that mode trusts the sender by definition), and a type
registered with `"media": False` is no CDN file.

**A read asks the same about stored messages.** The link of a private file is
handed out when the message's author uploaded it, when its uploader posted it in
the same conversation, or when it is on a system line. A message that a
moderator moved counts in both rooms. Otherwise the message is served with that
attachment drawn from its stored facts: empty `variants`, `href: null`,
`meta_reason: "not_authorized"`. No migration marks anything: the answer comes
from the CDN at the time of the read (one `cdn.ownership` call per 100 refs, and, for refs
whose oldest copy is not the sender's, one more per 100 of them for each such sender,
people who only shared the file again included) and is kept for
`ATTACHMENT_URL_CACHE_S`. Public files need no consent and keep their URLs. A
read without an answer shows the message with `meta_reason: "cdn_unavailable"`
and no URLs. `stapel_chat.W006` (security) says at boot that `cdn.ownership` is
unreachable wherever the transport can prove it (`inprocess`, `http`; over a bus
only the runtime WARNING can tell).

**An attachment is described as its sender's copy.** Several people may upload the
same bytes: one ref, and with stapel-cdn one copy per person. Where `cdn.ownership`
says that the message's sender uploaded the file, the URLs are those of the sender's
copy, also when an older copy has another uploader or none: `cdn.describe_many` gets
the sender as `owner_id`. This takes stapel-cdn 0.37.0 or later; earlier versions
ignore the parameter and always describe the oldest copy. A call names one person, so
refs whose oldest copy is the sender's, which is what the CDN describes to a call
without a name, share one call per 50 refs; each sender whose copy is a later one adds
their own. Snapshots are cached per sender and ref. Any other ref is described without
a name, and the CDN answers with the oldest copy, whoever uploaded it: a file the
sender quotes, forwards or was allowed to attach without having uploaded it, a system
line, a message whose sender's account was erased, and a public file while
`cdn.ownership` does not answer about the sender.

**Without any CDN** (`media_ownership.cdn_configured()` is false: `cdn.ownership`,
`cdn.describe` and `cdn.describe_many` are neither registered in this process nor
matched by `FUNCTION_ROUTES`) there is nobody to ask and nobody to sign: a send
is stored as the sender describes it, unchecked, and a read has no link
(`meta_reason: "cdn_unavailable"`). `nats` and custom transports address by name,
so there a CDN always counts as configured; such a host without one sets
`ATTACHMENT_METADATA = "client"`.

Rows written before 0.12.0 still hold the snapshot's URLs at rest. They read
correctly without any migration (the read drops them); to leave no expired or
formerly public URL in the table, run once, at any time, while serving:

```
manage.py chat_strip_attachment_urls [--batch-size 500] [--limit N] [--dry-run]
```

It walks the table in primary-key batches, each its own short transaction that
locks only the rows it rewrites and recomputes them from the locked value (a
message deleted meanwhile stays empty); tombstones are skipped, `rev_seq` does
not move, a rerun rewrites nothing.

**Claiming, and why it is not optional.** The CDN is a reference counter
with a collector attached: an upload is stamped `unreferenced_since` and
`sweep_unclaimed` reaps anything still zero-ref after `UNCLAIMED_TTL_HOURS` —
the blob *and* the row. Storing a ref is therefore not keeping a file. **The
module that owns the entity claims and releases it**, under the frozen key
`chat/message/<uuid>` (a test pins it), with every attachment `key` as a ref.

Since 0.18.0 the claim is owned by the field type, not by service code:
`Message.attachments` is a `CdnRefListField(item_key="key")` (stapel-core
0.105) and `Message.cdn_claim` declares the identity and `live = deleted_at is
None`. Every write of a message claims or releases on commit, wherever it
happens — `save()`, a queryset or cascade delete, `bulk_create` — and a
rolled-back write publishes nothing. Only hash-shaped values
(`<kind>/<64 hex>`, what stapel-cdn issues) are claimed; legacy bare-string
items are read too. Without a CDN module installed the claim is a no-op.

| Path | Claim |
|---|---|
| `post_message` | claims every ref on commit — never under the conversation lock, never for a send that rolled back |
| `delete_message`, `retract_system_message` | releases: the tombstone empties `attachments` |
| `erase_user_messages` (GDPR) | releases — the bytes must not outlive the right exercised over them |
| `move_message` | the copy claims, then the tombstone releases (on-commit order) — never unclaimed in between |
| a conversation delete (GDPR dead-direct, user-merge fold) | releases the cascaded messages on commit — including the counterparty's; a delete that fails or rolls back releases nothing |
| **`clear_conversation`** | **releases nothing.** A per-viewer cursor, not a deletion — the counterparty is still served the message, and releasing here reaps *their* media. A test pins this. |

**Never write `attachments` or `deleted_at` with `QuerySet.update()` /
`bulk_update()`**: core raises `UntrackedCdnRefWrite`. Use
`stapel_core.django.cdn.claims.update(queryset, **values)` (the URL-strip pass
does).

Not an HTTP claim from the browser: `refs/sync/` is `IsServiceRequest` and
cdn-react declines to wrap it on purpose — a client that may assert a
reference may pin any hash forever, and no browser is present at a tombstone
or an erasure. Not a claim at upload time either: the composer uploads before
the message exists.

**Reconcile / backfill**: stapel-core's generic pass,
`manage.py cdn_claims_sync --model chat.Message`, re-asserts every live
message's claim additively (`old_hashes=[]`, idempotent, measured `added` /
`unresolved` when the `cdn.refs_sync` Function is reachable).
Check the result with the CDN's own diagnostic,
`manage.py cdn_sweep_unclaimed --dry-run --as-of +49h --json`.

#### Upgrading to 0.18.0

Claims written by 0.17.x stay valid (same key). The upgrade re-asserts them
and repairs any that were lost:

1. Pause the CDN sweep (the `cdn-sweep-unclaimed` beat entry, or set
   `STAPEL_CDN["UNCLAIMED_TTL_HOURS"]` far above the oldest at-risk upload).
2. Deploy 0.18.0 (`stapel-core>=0.105.0`) and migrate — `0013` is one
   `AlterField` with no DDL (`sqlmigrate chat 0013` is `-- (no-op)` on
   PostgreSQL).
3. `python manage.py cdn_claims_sync --model chat.Message` (or the whole
   registry, without `--model`).
4. Run it again: it must report `added: 0`.
5. Restore the sweep.

### 7. Moderation — one target type, registered into a gap (`moderation.py`)

stapel-moderation is target-generic: its target registry ships EMPTY and it
learns what a "chat message" is from whoever knows. Nobody did, so until 0.5.0
the only way to complain about a message in the fleet was stapel-classified's
**evidence-based** `chat_message` policy — the reporter's own screenshot,
marked unverified, because no module served the content. This module stores
every message it delivers, so that was never the truth.

- `chat.moderation_content` (a comm Function) answers with the message as it
  is **now** — an edit after the complaint is what a moderator reads. Its
  `message_id` is either a bare id or the composite `<conversation_id>:<message_id>`
  stapel-classified names a message by (so that *who* may report it is
  answerable off that package's own conversation table — nobody can answer it
  from a message id alone). Given the composite form both halves must agree.
- `MESSAGE_TARGET_POLICY` is the policy registered for `chat_message`:
  `gate: "post"`, no intake topic (a case per message would screen every
  conversation in the deployment — cases here are opened by REPORTS),
  `id_field: "message_id"`, `verdict_event: None`, `media: False`, and the
  universal reason taxonomy minus the codes that are about goods.
- Registration happens at `ready()` **only into a gap**: a host that already
  declared the type keeps its own policy, because the runtime registry layer
  outranks settings and overwriting it would silently replace a composite's
  deliberate reasons list. `MODERATION_TARGET_TYPE = ""` registers nothing,
  and without stapel-moderation installed nothing here runs.

**A tombstone is gone, not empty.** A deleted or GDPR-erased message has an
empty body by construction; the function raises `MessageNotFound` (a
`LookupError`, the family's documented contract) so moderation renders
`target_not_found` rather than a blank card indistinguishable from a message
that said nothing. That is also what keeps a moderation case from becoming
the one place erased text survives.

**There is no verdict consumer, and no conversation target.** `verdict_event`
is an explicit `None` — a statement stapel-moderation announces as `W006`,
not an omission. Chat does not take a message down on a verdict: deletion
here is an author's act and a tombstone that travels to every client, and
wiring a moderator's verdict into it is a product decision with a
notification and an appeal attached. A complaint about a *thread* is a
complaint about the messages in it; each card carries its `conversation_id`
so the context is one click away.

### 8. Subject types — an OPEN registry (`subjects.py`)

What a conversation is **about**: `(subject_type, subject_key)`, an opaque
pair this module never parses. It is moderation's `(target_type, target_key)`
idiom for the same reason — the pair is a NAME, and a messaging engine that
learned what a listing is would be the wrong place for that knowledge.

The registry **ships EMPTY**. A generic chat has no subject types, and the
obvious one (`listing`) belongs to whoever owns listings. Merge over builtins:
settings ← runtime, `None` removes.

```python
STAPEL_CHAT = {
    "SUBJECT_TYPES": {
        "listing": {"card_function": "classified.subject_cards"},
    },
}
```

`card_function` is required — a subject nothing can render is a string in a
database, and a policy without one is refused at registration and
`stapel_chat.E020` at boot. It names a **batched** comm Function:
`{keys: [...]} -> {cards: {key: card}}`, one call per subject type for a whole
page (a `card_scoped` type: `{keys, scope_key, viewer_id}`, one call per
scope — see below). The card is passed through untouched.

Two rules a provider must honour, and chat holds it to both:

- **Answer for every key you were asked about.** A subject that was deleted
  comes back as a `gone` card, not as an omission. A key the provider drops is
  reported as `meta_reason: "card_missing"` — rendering it as "no subject"
  would hide a broken provider behind a plausible-looking header.
- **Degradation is data.** Every subject carries `meta_status`/`meta_reason`
  in the attachment vocabulary. A conversation never fails to open because a
  catalogue blinked.

**Scoped cards — opt in with `card_scoped: True` (0.15.2).** A provider that
can narrow its answer to the room and the reader (stapel-posts 0.2.3+
`posts.subject_cards`: a post of another scope, or one the reader may not
read, comes back `gone`) is declared so:

```python
STAPEL_CHAT["SUBJECT_TYPES"] = {
    "post": {"card_function": "posts.subject_cards", "card_scoped": True},
}
```

Chat then asks `{keys, scope_key, viewer_id}`: `scope_key` is the
conversation's scope, `viewer_id` the requesting user's id (omitted for a
call with no signed-in reader), and the page costs one call per scope instead
of one per type. A failed call is still `card_function_failed` with no card —
never an unnarrowed one. The default is `False`, and it stays the right one
for every provider whose request schema forbids extra fields
(`additionalProperties: false`, e.g. `classified.subject_cards`): such a type
is asked `{keys}` alone, exactly as before 0.15.2. A host that serves
`posts.subject_cards` without the flag gets the 0.2.2 answer — cards narrowed
by neither scope nor reader.

**Who the reader is.** Every HTTP path passes the requesting user, so a card a
client receives is narrowed to that user. A server-side caller of
`services.subject_cards_for` / `subjects.resolve_cards` that passes no viewer
asks with no `viewer_id` at all, and gets cards narrowed by **scope only**:
stapel-posts 0.2.3 then applies no reader rule, so a published post of that
scope comes back whole even if some member could not read it. Such a call
must not render cards to a user; pass `viewer=` / `viewer_id=` for anything a
person will see.

**For a DIRECT thread the subject is part of the thread's identity.** See the
0.6.0 CHANGELOG: the same two people asking about a different subject get a
different thread, where before they were folded into the single thread they
were allowed to have. A subject-less key is byte-identical to the pre-0.6.0
one, which is what lets every existing conversation keep its identity.

### 9. Block enforcement — a provider named, never imported (`blocks.py`)

**Both doors, since 0.6.1.** A block that only refuses NEW conversations is
half a block, and 0.6.0's block that only refused SENDS was the other half: a
blocked buyer opened the thread, typed, and met the wall on Enter. Chat now
holds both, which is why a composite can delete its own pre-creation door —
stapel-classified's is **gone in its 0.4.0**, along with the settings axis
that duplicated `BLOCK_ENFORCEMENT`. One fact, one axis, and it is this one.

Enforced in the **service layer**, so it covers the socket — the canonical
send path since 0.3.0 — and not only REST.

`STAPEL_CHAT["BLOCK_FUNCTION"]` (default `profiles.relationships`) is asked by
name: `{"pairs": [[a, b], ...]} -> {"blocked": [[a, b], ...]}`, either
direction. No import edge is created between two modules that must stay
independently deployable.

| Act | Blocked pair |
|---|---|
| `create_direct` opens a thread that does not exist | **refused** (403) |
| `create_direct` returns a thread that already exists | **allowed** — whatever the provider says or fails to say |
| `post_message` into any direct thread | **refused** (403) |
| `edit_message` in a direct thread | **refused** (403) |
| typing / activity in a direct thread, either way | **not broadcast** |
| presence between the two (live frame and REST) | **withheld** (reads offline) |
| `chat.read` / `chat.delivered` receipts in a direct thread | **not broadcast**; the marker itself still moves |
| the other party's `last_read_seq` / `last_delivered_seq` over REST, in the direct thread | **held** at the seq of their own last message there |

Activity, presence and receipts are signals, so a failing provider withholds
them instead of answering 503. REST presence is keyed by user per response: a
list page that holds the blocked thread shows that person offline in its other
rows too.

**The markers over REST, two rules.**

- **Under a block** the other party's markers show the seq of that party's own
  last message in the thread, and nothing they read since. Nobody can write
  while the block stands, so the number is frozen for as long as it does.
  Deleted and hidden messages count; an erased one (its row gone) does not.
- **While the block store cannot answer** the markers are the true ones. Only
  the live receipt frames are withheld.

**The markers a client sees are not guaranteed to be monotonic.** Putting up or
lifting a block can move one either way: A writes 1, B writes 2, A writes 3, B
reads 3, and the block shows 2. So can the repair of a marker stored past the
thread's end, and the erasure of a last message. The module does not store what
it last showed. **Clients MUST keep the highest value they have seen.**

**What stays visible to both, and why.** The history (a block does not delete
it), the other party's id, role and `left_at`, a deletion's tombstone, and
system lines, `chat.participant.left` included: all of it is the thread's own
record. A read marker past their last message is not: it moves after the
block, whenever the other person looks. Your own markers are always yours.

**Scoped to the direct thread.** Blocks apply to direct threads only; group
conversations and rooms do not consult them, for presence, receipts and
notifications included.

**What it costs.** One question, bounded by `BLOCK_TIMEOUT_S`, for each
conversation list page and conversation read that holds a direct thread, each
typing / activity signal and each marker move in one, and each socket connect
and disconnect that flips presence for somebody with direct threads.

**Returning the existing thread is the design, not an oversight.** Creating is
a write; returning the pair's existing thread is a READ of history, and across this
fleet a block never deletes history. Both parties keep seeing what was already
said; neither can add to it. Collapsing the first two rows either way is a defect —
refuse-always takes a conversation off two people as a side effect of one tap,
allow-always reopens the door the enforcement exists to close. Both directions
are asserted (`tests/test_blocks.py`). A consequence worth stating: since that
branch decides without the provider, **no outage of the block store can
stand between somebody and their own correspondence**.

| `BLOCK_ENFORCEMENT` | Provider reachable | Provider absent | Provider failing |
|---|---|---|---|
| `auto` (default) | enforced | allowed, `W003` at boot | **503** |
| `required` | enforced | **503**, `E017` at boot | **503** |
| `off` | not asked, `W004` | not asked, `W004` | not asked, `W004` |

**A provider that cannot serve this host counts as absent.** stapel-profiles in
this process takes UUIDs only. With integer user ids, `auto` runs without
blocks and says so (`stapel_chat.W013`, capabilities `blocks_enforced: false`),
and `required` refuses at boot (`stapel_chat.E026`) and answers 503. This is
read from the type of the user model's key and the registered provider, never
from a failure at run time: a malformed id in a request fails that request and
changes nothing for anybody else. **Known limit:** a text key holding ids that
are not UUIDs is not seen at boot; every direct message there is a 503 until
the host names its own `BLOCK_FUNCTION` or sets `off`. Where the default name
is served by another service, integer ids only warn (`stapel_chat.W012`): this
process cannot see who answers, so it goes on asking.

`off` is how a deployment says it has no blocks: nobody is asked, so there is
no outage to have.

**What counts as failing.** Any answer but the strict shape
`{"blocked": [[a, b], ...]}` (an empty list for "none of these"; missing or null
`blocked`, `None` and `{}` are not that). The default provider,
stapel-profiles, itself raises on a user id that is not a UUID, on more than
`PROFILES_PAIRS_MAX` (500) pairs in one call, and on any database error. Each of
those is an outage here, with one difference: a question longer than 500 pairs
is asked in parts of 500 under one `BLOCK_TIMEOUT_S`, and one failed part fails
the whole question. A host that lowers `PROFILES_PAIRS_MAX` below the size of
its pages or of `PRESENCE_FANOUT_LIMIT` (200 each at most, by default) brings
the outage back. A deployment whose user ids are not UUIDs needs its own
`BLOCK_FUNCTION` to have blocks at all.

| During an outage (a provider that can serve this host and does not answer), in `auto` and `required` | |
|---|---|
| open a new direct thread, send or edit in one | **503** `error.503.chat_blocks_unavailable` |
| typing and other activity, live receipts | withheld; the marker itself moves |
| presence in direct threads | withheld (reads offline) |
| conversation list and detail | 200, with the true markers |
| direct-message push | none, since nothing is sent |
| existing threads and their history | unchanged |
| groups, rooms, support | unchanged: they never ask |

**What `manage.py check` can see.** In process, and over `http`, whether a
provider is registered or routed: without one `auto` means "no blocks here"
(`W003`) and `required` is `E017`. Over `nats` or a custom transport there is
nothing to look at, so `auto` warns (`stapel_chat.W011`) until the host says
`required` or `off`. Not visible at boot anywhere: a provider that is routed or
declared but not running, too old, or answering in another shape; one that is
registered and fails at the first call (tables not migrated); a transport that
does not connect.

The default stays `auto`, deliberately: a generic messaging library deployed
without stapel-profiles must not 503 on every conversation. A composite that
knows it has blocks sets `required` itself.

Three rules that do not bend:

1. **A refusal discloses nothing, and there is only ONE refusal.** Both doors
   raise `SendRefused` → 403 `error.403.chat_send_refused` — a key that does
   not name a block, from an exception carrying no reason and no direction,
   and it must never grow either. A second vocabulary for the creation door
   would itself be a disclosure: a client that could tell "refused to open"
   from "refused to send" could tell a block from a coincidence.
2. **A provider present and failing is a 503, never "allowed".**
   `BlockCheckUnavailable` is deliberately not a `ChatError`, so a 503 cannot
   be caught as a 403. An outage is not consent — and it never opens a thread
   either.
3. **Direct threads only.** A group room is somebody else's convening;
   a support thread is never checked, because an operator is not a peer and a
   customer must not be able to mute the help desk. Both are asserted by tests.

### 9a. Who may write to whom — `DIRECT_MESSAGE_AUTHORIZER` (`authorize.py`)

A plain function `(initiator, target_id, context) -> bool`, called
positionally. The default, `shared_workspace`, asks for a shared active
workspace where the project has workspaces and lets everybody reach everybody
where it has none (§9b). `allow_any` is the open rule, for a host that wants it
by name. A rule of your own may call `shared_workspace` and add to it.
**It decides direct threads.** While the boundary is on (§9b), groups, mentions
and presence follow the boundary whatever this names: creating a group asks both,
and nobody's rule keeps a participant whom the boundary cuts off. Only
`WORKSPACE_BOUNDARY=off` does.
`context` is a `DirectContext`: `action`, `scope_key`,
`conversation_id` (only for `"send"`), `subject_type`, `subject_key`.

| `action` | asked | initiator → target |
|---|---|---|
| `"open"` | before a direct thread that does not exist is created | who opens → the other person |
| `"send"` | before a message or an edit in a direct thread | who writes → the other person |
| `"add"` | before a group is created | who creates it → each member, once; never member → member |

**The rule: it guards every act by which one person reaches another.** A denied
pair creates no thread, adds nothing to an existing one and causes no notification; an existing thread is still returned and its
history still read, exactly as under a block. Typing and receipts
follow blocks and the shipped rule, presence blocks and the boundary (§9b); none
follows a host's own. One refused member refuses the whole group and nothing is
created. Creating the group is the only way this module puts one user into a conversation at
another's word. Writing into a group, rooms (their membership is the scope's),
support and system lines never ask the authorizer.

Blocks apply to direct threads only; group conversations do not consult them.

**A group is created with at most `MAX_GROUP_PARTICIPANTS` other people** (50;
capabilities `max_group_participants`). Repeats, other spellings of one id and
the creator are not counted. One more is 400
`error.400.chat_too_many_participants` (`params.max`), before anybody is looked
up or asked about. The authorizer is called once per member, in turn, inside
the request, so the cap is also the most calls one request costs.
`stapel_chat.E025`: not an integer >= 1, and the default applies.

In an existing thread the initiator is whoever writes, so the pair is asked in
both directions. A rule about first contact only ("a buyer may open, the
seller may answer") returns `True` for `"send"`.

**Fail-closed, and one refusal.** Only `True` itself allows. An authorizer that
raises, returns nothing or returns anything else (`1`, a string, a coroutine,
an instance) refuses. The refusal is `SendRefused` — 403 `error.403.chat_send_refused`,
socket `send_refused` — and so is naming a user id that does not exist, for a
direct thread or a group, after the same lookups as for
anybody else: existence and the authorizer, and for a direct thread the block
too. The answer tells no caller which it was. The shipped rule refuses with its
own key (§9b), for an unknown id as well. A target id may therefore name nobody when the
authorizer sees it.

`stapel_chat.E023`: it cannot be imported, is not a callable, or is a class or
an `async def`. `stapel_chat.W009`:
`DIRECT_MESSAGE_PUSH` is on while everybody may write to everybody, so any
signed-in user can put a notification on any other user's phone.

### 9b. The workspace boundary — `WORKSPACE_BOUNDARY` (`boundary.py`, `cutoff.py`)

Two people meet when both hold an ACTIVE membership in one workspace at the
moment of the action; an invitation or a suspended membership is none. While the
boundary is on it holds at every door below; at the two of a direct thread only
where `DIRECT_MESSAGE_AUTHORIZER` is the default (`stapel_chat.W018`: `required`
with another one, or the boundary on with `allow_any`). Capabilities `workspace_boundary` serve the resolved value.

| `WORKSPACE_BOUNDARY` | the rule |
|---|---|
| `auto` | on where stapel-workspaces is installed in this process or `FUNCTION_ROUTES` leads to `workspaces.`; off without either. **Over a bus, or with a catch-all route, nothing here can tell: off, and `stapel_chat.W014` asks for a choice.** A `STAPEL_WORKSPACES` dict decides nothing |
| `required` | on. Membership that cannot be asked is `stapel_chat.E028` |
| `off` | off (`stapel_chat.W015` where there are workspaces). Any other value reads as `required` (`stapel_chat.E027`) |

`boundary.DOORS` lists every place a second person appears, and
`boundary.shared(door, anchor, people)` (or `outside`) is the only way to ask:

| Door | Outside |
|---|---|
| open a direct thread, create a group | 403, nothing is created |
| write, edit in a direct thread | 403; the history stays readable; no typing, receipts or presence, and no inbox frame for a new line. A change to a line they already have still reaches both: deleting your own message or `retract_system_message` sends a tombstone without text, `unhide_message` the whole body. Both read that history over REST anyway |
| a group's participant | cut off, below |
| a mention or reply in a room | the message is sent, that person is not notified |
| online and last seen, in every kind of conversation: direct, group, support, room | offline, no last-seen. A stream has one frame for all, so with anybody outside on it none is sent; REST answers per reader |
| operate support | 403 |

The refusal is `error.403.chat_workspace_boundary` (socket
`workspace_boundary`). It names nobody. Not answered in `WORKSPACE_TIMEOUT_S`:
503 `error.503.chat_workspaces_unavailable` (socket `unavailable`), retryable.

**A group is anchored on its owner** (`Conversation.owner`, who created it): a
participant belongs while they share a workspace with the owner. Whoever does
not is cut off, and the group goes on for the rest. `cut_seq` on their row is
the journal position before the first message withheld, set in the transaction
that writes that message, and every read is bounded by it: history, one
message, quotes, attachments, search, counters, the last line, the replay. They
get no frame, notification or presence, their socket is closed (kick
`workspace_boundary`, 4410), and write, edit and delete are refused. A message
edited or deleted after the cut leaves their history. What they do or read asks
again, at most once in 5 s; back inside, they see everything, the interval
included. Nobody else's message asks about them.

| State | Set by | Reads | Goes away by |
|---|---|---|---|
| no mark | a yes | everything | |
| provisional | a line stored with no answer about them; a row saved by hand | up to `cut_seq` | a yes lifts it, a no confirms it |
| confirmed | two answers: the owner is an active member somewhere, they are in none of those workspaces | up to `cut_seq` | a yes about the same owner; an operator |
| confirmed, the owner has changed since | an heir or a transfer | up to `cut_seq` | an operator only |
| the owner | stands while their row exists without a confirmed mark | as above | |
| owner in no workspace, or no owner | | the group is read-only for everybody | the owner is back, or a transfer |

- Every mark ends the person's open subscriptions to the conversation.
- An answer is stored only for the owner it was asked about. If a transfer came
  in between, the write asks again.
- **The owner active in no workspace** (suspended, say): read-only for all, as
  with no owner. The group works again once they are back, once it is
  transferred, or, if they are erased, under the heir.
- **The owner is gone** when their participant row is: erased, deleted, merged
  away. Hiding a thread is not leaving; who hid it stays the owner. The heir is
  asked about, also when only one person is left: at erasure, who shares a
  workspace with the owner; later, who is an active member of a workspace this
  group was last found in (`via_workspace`). The unmarked come before the
  provisional, then the earliest; the heir's provisional mark is lifted. Never
  one whose cut is confirmed. No answer: 503, nothing stored.
- Nobody qualifies, or nothing is remembered (**every group made before the
  column**): read-only until an operator names an owner. The audit counts these.
  `chat_transfer_group_ownership --all-unowned --earliest [--apply]` seats the
  earliest participant of every such old group in one step, before the rule goes
  on; it skips and lists those it cannot or should not guess about. A deactivated
  account with a participant row is seated too, while workspaces calls it active.
- A line stored in a group with no owner, or beside one in no workspace, is not
  sent, and everybody in it is marked provisionally before it: each sees it once
  an owner answers for them.
- `services.transfer_group_ownership(conversation=, new_owner_id=)`, or
  `manage.py chat_transfer_group_ownership --conversation ID --owner USER_ID
  [--readmit] [--apply]`, makes another participant the owner;
  `OwnershipRefused` for somebody absent, or with a confirmed cut unless
  `readmit=True`. A provisional mark is lifted. Idempotent. Naming a derived
  owner confirms them
  (`Conversation.owner_derived`). With the boundary off an owner means nothing
  and can be set in advance.
- `services.readmit_participant(conversation=, user_id=)`, or `--readmit USER_ID`
  without `--owner`, lifts a confirmed cut and keeps the owner. They read what
  was withheld; the next message cuts them again unless they share a workspace
  with the owner. Both log the conversation, the actor and the person.
- No answer: a person's write is 503. A system line is stored, not pushed, and
  whoever is unconfirmed, the owner included, sees it on their next confirmed
  read (`ConversationParticipant.cut_provisional`).
- **Cost** of a message, in calls: `H`, and where that leaves `U` people
  unconfirmed, `1 + W` more if `W <= 2` or `4W <= U`, else at most `1 + 2U`.
  `H` = distinct workspaces remembered for the participants not cut off
  (`via_workspace`; 1 where everybody is in one), `W` = the owner's other
  workspaces. Everybody where they were: `H`,
  whatever `W`. Somebody falls out: up to 3 more, once. Already cut off: 0. A
  common workspace that lists a person and does not admit them (a second
  factor) adds one. Typing and receipts reuse the last answer for 5 s.
- **A slow service**: all calls of one message share `WORKSPACE_TIMEOUT_S`; past
  it the message is 503. Who was confirmed or cut by then stays so, and the next
  attempt asks about the rest. Only `H` calls are repeated every time: a group
  where those alone take longer than `WORKSPACE_TIMEOUT_S` stays unavailable
  until it is raised. The log names it, at most once a minute per group: warning
  `stapel_chat: group <conversation id> takes no messages now`, with `H`.

**Support.** The customer is never asked about: a person with no workspace opens
a thread and writes, also while workspaces is down. Operators are the active
members of `SUPPORT_WORKSPACE_ID` (the shipped `can_operate` only); unset while
the boundary is on, nobody claims (`stapel_chat.W016`; `E029` for a bad id).
With the boundary on, a customer who shares no workspace with an operator does
not see them online, nor the operator them.

`python manage.py chat_audit_workspace_boundary [--verbose]` counts the threads
the rule separates and those of disabled kinds, groups with no owner or a derived
one, rooms of unregistered types (§10) and conversations with an empty
`scope_key` (§3). Read-only; run it with
`WORKSPACE_BOUNDARY=off` before the rule goes on.

Known limits: no HTTP route transfers a group or removes a participant. Whoever is
cut off cannot delete their own messages there; export and erasure of their data
are unaffected. **In a read-only group (owner in no workspace, or none) nobody
deletes their own message and no moderator hides one**: 403 until an owner
answers. A verdict of the moderation queue still hides. Typing and receipts may reach somebody for 5 s after they fell
outside. Whoever loses the host's scope with a conversation open keeps receiving its
messages for up to `AUTHORIZE_CACHE_S` (30 s by default); what they send is refused at
once. An unknown user id answers with the boundary code. A host whose scope
travels in a header cannot close a kind on the socket through `filter`: use
`CHAT_KINDS`. Rooms belong
to the scope provider, and the shipped one admits every account
(`stapel_chat.E005`). An operator who lost the workspace stays assigned until
the thread is resolved. A direct thread's open socket stays open; nobody can
write into it.

### 10. Room access policies — per subject type, resolved per room (`access.py`)

A room about a subject (`open_subject_room`, `membership=scope`) is read by the
whole scope unless its subject type declares an access policy. The host
declares it in the type's registration — chat never learns what the subject is:

```python
STAPEL_CHAT["SUBJECT_TYPES"] = {
    # the correspondence on a tracked request: its author + staff
    "request": {"card_function": "requests.subject_cards",
                "access_function": "requests.room_access"},
    # staff-only notes beside it: static, the same for every room
    "request_notes": {"card_function": "requests.subject_cards",
                      "access": {"mode": "staff",
                                 "read_capability": "requests.process"}},
}
```

`access_function` is a batched comm Function: `{"subject_type", "scope_key",
"keys": [...]}` -> `{"policies": {key: policy}}`. A policy is `{"mode":
"scope"|"restricted"|"staff", "participants": [user ids], "read_capability",
"write_capability"}`:

| mode | readers (always also members of the room's scope) |
|---|---|
| `scope` | every scope member (the 0.13 room; the default) |
| `restricted` | `participants` ∪ holders of `read_capability` |
| `staff` | holders of `read_capability` only (required) |

`write_capability`, when set, narrows posting (and editing) to readers who
hold it. Capabilities are answered by the scope provider's
`holds_capability` / `capability_holders` (§3).

**Asked at every access, never stored, never cached across requests.** A host
that changes who may read a subject changes nothing here: the next REST read
asks again, and an open socket re-asks on the substrate's periodic
re-authorization (`STAPEL_REALTIME['AUTHORIZE_CACHE_S']`, 30 s by default) and
closes 4403. To end open sockets at once, the host calls
`chat.refresh_room_access` `{scope_key, subject_type, subject_key}`, which
kicks every participant the policy no longer admits (kick reason
`access_revoked`).

**Unresolved is closed.** A function that fails, times out, omits a key or
answers an invalid policy: the door answers `503
error.503.chat_access_unavailable`, the list leaves the row out, the inbox
fan-out leaves the recipient out. Never the scope-wide default.

**An unregistered type is closed.** A room whose `subject_type` nobody registers
has lost its policy, so it has no reader on either transport: 404
`error.404.chat_conversation_not_found`, the answer for a room that does not
exist; it is on no list and sends no frame. System lines, the admin and erasure
still reach it. Registering the type again opens it as before.

Enforcement, one choke point per path:

| path | how |
|---|---|
| every per-conversation REST door (detail, history, send, edit/delete, read, activity, clear, leave, rejoin, attachment) | `views._gate` -> `services.room_participant`; a reader the policy leaves out gets **404** `chat_conversation_not_found` (the room's existence is private too); a non-member of an open room keeps the 0.13 `403` |
| send / edit, any door (REST, socket, a sibling service) | `services.post_message` / `edit_message` -> `require_can_post` (`403 chat_write_forbidden`, socket `write_forbidden`) |
| conversation list, `unread`, `search`, `last_message`, badge | `_join_scope_rooms` mints no row for an unreadable room; `_exclude_foreign_rooms` drops unreadable and unresolvable rooms before the page is taken |
| socket subscribe, `hello` re-subscribe, replay after reconnect, every write frame | `ChatConsumer.authorize` -> `_is_participant` -> `room_participant` (unresolvable raises: 1011 on the periodic check, never 4403) |
| live inbox fan-out (new, edited, deleted, erased message) | `services.readable_recipients`: participant rows filtered through scope membership and the policy, after commit |
| live conversation-stream frames | only authorized subscribers are in the group; withdrawn rights close within `AUTHORIZE_CACHE_S`, or at once via `chat.refresh_room_access` |

Each room on a list and detail carries `access_mode` and `can_post` for the
requesting user. Guarded by `E022` (invalid static policy, or both keys) and
`W007` (unreachable `access_function`).

### 11. Room topics — description, open/closed, hidden, pinned

A room (`membership=scope`) carries a topic card: `title`, `description`,
`state` (`open` | `closed`), `hidden`, `pinned`. `POST /conversations` takes
`description`; `PATCH /conversations/{id}` changes any of them (omitted fields
are left alone; a PATCH that changes nothing writes, emits and announces
nothing). Authority: `ScopeProvider.can_update_rooms(request, scope_key)`,
which defaults to `can_manage_rooms` — override it where creating a topic and
managing one are different capabilities. The caller must also read the room
(§10). Only rooms: an explicit thread answers `400 chat_not_a_room`.

- **closed** is read-only for everyone, managers included: send, edit and
  delete answer `403 error.403.chat_room_closed` (socket `room_closed`), from
  every door, because the check is in `require_can_post` / `delete_message`
  and is taken again on the locked conversation row: no authored line lands
  after the close marker, whatever raced it.
  History stays readable. Close and reopen post a system line
  `chat.room.closed:<actor id>` / `chat.room.reopened:<actor id>` (give them
  words in `SYSTEM_LINE_LABELS`).
- **hidden** takes a room off the default list (`?hidden=true` lists only
  hidden ones); it stays readable by id. Archive = hide (+ close).
- **Hidden and closed rooms stay readable by id for their readers.** Neither
  flag is an access rule: `GET /conversations/{id}`, its message history and
  its attachment links answer every caller the room's read gate (§10) admits,
  exactly as for an open, listed room. Restricting who reads a room is the
  access policy's job (`access_mode`), never `hidden`'s.
- **pinned**: `?pinned=true` lists pinned rooms — a "general chat on top,
  topics below" screen is two calls (`?pinned=true` and `?membership=scope&
  pinned=false`). Other list filters: `membership=scope|explicit`,
  `subject=none|any`, `subject_type=<name>`.
- A change is written with `update()` so renaming is not inbox activity.
- Live: `chat.room.updated` on the room's stream and `chat.inbox.room_updated`
  on each reader's inbox (§10 filtering), both carrying the whole card and
  `changed`. Durable: the conversation over REST, and the event
  `chat.conversation.updated` (`changed: {field: [before, after]}`, `actor_id`,
  `room`).

### 12. Message moderation — hide keeping the original, unhide, move

`ScopeProvider.can_moderate(user, scope_key)` (closed on the base class; the
mandate on the default provider) names the scope's moderators.

- `POST …/messages/{id}/hide` `{reason}` / `…/unhide` (moderators who read
  the room): the row keeps `body` and `attachments` and gets `hidden_at`,
  `hidden_by`, `hide_reason`, `hide_source`, under a fresh `rev_seq`.
  Idempotent. The author may not edit a hidden message (`403
  chat_message_hidden`, socket `hidden`); deleting it is still theirs.
- `POST …/messages/{id}/move` `{conversation_id}` (moderators of the scope,
  reading the source and able to post in the target — its
  `write_capability` included, `403 chat_write_forbidden`): a COPY in the
  target room (same sender, body, attachments, `created_at`; `moved_from`; no
  `reply_to`; the CDN claim is taken for the copy, then released for the
  original) and a tombstone here with `moved_to`. Not a re-parent: a thread's
  order is its `seq`. Refused (`400 chat_move_refused`) across scopes, to
  or from a non-room, into a closed room, for a system line, a tombstone or
  a hidden message.
- Verdicts: the `chat_message` target now declares `verdict_event:
  moderation.completed` — `rejected` hides (source `verdict`, reason code as
  the reason), `approved`/`dismissed` lift a verdict's hide only — and
  `can_report: chat.can_report_message` (a reader of the thread, about a
  live message somebody else wrote). A `rejected` decided at or before the
  message's last lift (`hide_lifted_at`, migration `0012`) is a redelivery
  and changes nothing; a verdict whose event names a `scope_key` other than
  the message's is ignored. A report's `scope_key` is still the reporting
  client's to send (stapel-moderation does not derive it from the target,
  and `moderation.completed` does not carry it yet): pass the
  conversation's `scope_key` for a per-scope queue.
- Lock order, every write: the conversation row(s) first (by pk for a move),
  then the message row, and every decision (hidden, deleted, closed) is
  taken again under those locks — so a hide racing an edit, a close racing a
  send and two opposite moves neither deadlock nor let a stale instance win.
  PostgreSQL tests: `tests/test_concurrency_postgres.py` (marker `postgres`).

**Who receives the body of a hidden message: its author and holders of the
moderation capability (`ScopeProvider.can_moderate` for the conversation's
scope), over REST only. Every other reader receives a tombstone** — the same
`id` and `seq`, `body` "", `attachments` [], `hidden: true`, `deleted: false`.
`hidden: true` with a body therefore means the caller is the author or a
moderator, never a leak. Where a message body leaves the server, and what a
hidden one does there:

| exit | hidden message |
|---|---|
| REST history (`GET …/messages`), send/edit/delete/hide/unhide/move responses | whole for its author and moderators; `body` "" and `attachments` [] for everyone else; `hidden_by`/`hide_reason` moderators only |
| `GET …/attachments/{i}` | 404 unless author or moderator |
| socket `live` / `replay` frames, inbox `chat.inbox` signal | always redacted, `hidden: true` — a frame goes to every reader |
| inbox `last_message`, `?search=`, `unread_count` / `?unread=` | drawn as `preview_reason: "hidden"`, never matched, never counted — for every viewer |
| events `chat.message*` | none carries a body, whatever the message's state (*Events*). A consumer that keeps a copy drops it on `chat.message.hidden` and reads it again on `chat.message.unhidden` |
| `chat.message_for_user` | `{status: "hidden", message: null}` for everybody, its author and moderators included |
| `chat.moderation_content` | whole, with `hidden: true` — the moderation module's reader is who must see it |
| GDPR export | whole — the author's own data |
| notifications (§13) | never for a hidden message |
| a reply's `reply_preview` (§14) | `state: "hidden"`, no text, no attachment marks, no thumbnail — for every reader, its author and moderators included; they read it whole by id (`GET …/messages/{id}`) |

### 13. Notifications — mentions, replies, direct messages, new topics (`notify.py`)

With `STAPEL_CHAT["NOTIFICATION_TYPES"]` naming a type per kind (all `""` =
off by default), chat calls core's `request_notification` after commit:

| kind | when | to whom |
|---|---|---|
| `mention` | a message's `mention_ids` (REST and socket `send`, ≤50) | the named users who read the conversation |
| `reply` | a message replies to another | that message's author, if a reader |
| `direct_message` | any message in a `direct` thread, **and `DIRECT_MESSAGE_PUSH` is on** (default off) | the other participant, unless the thread is on their screen |
| `new_topic` | a manager creates a subjectless room over REST | `ScopeProvider.topic_audience(scope_key, room)` (base: nobody) ∩ readers |

One notification per person and message: mention wins over reply, reply over
direct message. Groups, rooms and support have no every-message kind. The
axis on with no `direct_message` type is `stapel_chat.W008` and sends nothing;
capabilities `direct_message_push` is true only when both are set.

Never the sender, never for a system line or an idempotent retry, never for
a message hidden or deleted by the time the commit lands. An id that is not a
well-formed user pk is dropped, and a failure after commit is a log line,
never the sender's response.

**Registering and muting.** The host registers each type in
`STAPEL_NOTIFICATIONS["TYPES"]`, with a `category` to let a user mute it.
Quiet hours, preferences and device fan-out are stapel-notifications'.

**Request.** Dedup key `chat.<kind>.<message or room id>.<user id>`.
Variables:

| variable | kinds | value |
|---|---|---|
| `conversation_id` | all | |
| `object_type`, `object_id` | all | `"conversation"` and its id (the inbox item) |
| `push_url` | all | the link below; absent when there is none |
| `title` | all | the room's title; blank for a direct thread |
| `message_id`, `sender_id` | `mention`, `reply`, `direct_message` | |
| `sender_name` | `mention`, `reply`, `direct_message` | full name, else username; `""` when neither is there or both look like an e-mail address or a phone number |
| `preview` | `mention`, `reply`, `direct_message` | the text, at most 140 characters; `""` when the message is only attachments |
| `attachment_type` | `mention`, `reply`, `direct_message` | the first attachment's registry type (`image`, `audio`, …); `""` when none |
| `attachment_kind` | `mention`, `reply`, `direct_message` | one word for all of them: `photo` when every one is an image, their type when they share another one, `mixed` when they differ; `""` when none |
| `attachment_count` | `mention`, `reply`, `direct_message` | how many; `0` when none |
| `description`, `creator_id` | `new_topic` | |

A message that is only attachments has an empty `preview`, and no text is made
up for it: this module owns no language. `attachment_type` and
`attachment_count` are enough for a template that can branch (a Django e-mail
template). Push, SMS and messenger strings in stapel-notifications only
substitute `{variables}`, so `{sender_name}: {preview}` ends in a bare colon
for a photo. Word those so they read with nothing after them: `{sender_name}`
as the title and `{preview}` as the body, or a body without `{preview}`. stapel-notifications 0.37.0
and later also has `{message_label}`: the preview, else "Photo", "Photos: 3" or
"Attachment" in the recipient's language, from `attachment_kind` and
`attachment_count`. The text is read after the commit, and a message hidden or deleted
by then sends nothing.

**Link.** `push_url` comes from `PUSH_URL_BUILDER`
(`f(*, kind, conversation, message) -> str`; default
`/chat/<conversation id>[?message=<id>]`) and reaches the device as
`data.url`. A builder that raises or returns something other than a string
sends no link. stapel-notifications prefers it over the type's own `link`; a host
that routes by `link` sets `PUSH_URL_BUILDER` to `""` or `None`, or returns
`""` for a kind, and no `push_url` is sent. `data` carries no `conversation_id` of its own: read it from
the URL.

**On screen.** The `direct_message` kind is held back only while the
recipient's client says the thread is on screen. The client's contract, on the
conversation socket:

- `viewing {"active": true}` when the thread is on screen (tab visible and
  focused, app in the foreground on it), **repeated every ~4 s** while that
  stays true. Each one holds for `VIEWING_LEASE_S` (10; capabilities
  `viewing_lease_s`, 0 = do not send it). A host that lowers the setting keeps
  it at two repeats or more.
- `viewing {"active": false}` ends it at once. A client **MUST** send it when
  it leaves the thread screen, when the tab is hidden (`visibilitychange`),
  when the app is backgrounded or the device locks (lifecycle pause / stop),
  and before it closes the socket.

The end of the connection ends its lease too: a close from either side, or an
error in the consumer. A lease belongs to one connection of one user, so
ending it leaves that user's other devices and every other user alone. A
subscribed socket alone never counts, so a client that does not send the frame
gets every push. Mentions and replies are never held back. Suppression is per
user, not per device: a thread on one screen silences the others.

A message the recipient's read marker already covers when the commit lands is
not pushed either; a stored marker past the thread's end is not believed.

**In doubt, the push goes out**: no cache shared between processes (LocMem,
Dummy; `stapel_chat.W010`), a cache that is down, a check that raises.

**The window.** A client that dies silently (no `active: false`, no close seen
by the server) goes on suppressing for at most `VIEWING_LEASE_S`, 10 s by
default, after its last signal. A direct message sent inside that window is
never pushed; it stays unread in the inbox, and the next message after the
window is pushed. This module schedules no delayed work, so nothing re-checks
it.

**Known limitation.** Several messages in one thread arrive as separate
notifications: the request API has no collapse key.

**Asking who chat would push** (extension points, for a host in the same
process that decides about its own notification). Both are public from
0.21.3, and `tests/test_push_candidates.py` pins their signatures.

```python
from stapel_chat.notify import message_recipients, notification_type

message_recipients(msg, conv, mention_ids=()) -> dict   # {user id (str): kind}
notification_type(kind: str) -> str
```

- `message_recipients` takes a `Message`, its `Conversation` and the
  `mention_ids` of its `chat.message` event (`()` where that is `null`). `kind`
  is `"mention"`, `"reply"` or `"direct_message"`, one per person: the
  send-time filters applied to `push_candidate_ids`. It writes nothing; it asks
  the database and the same providers chat asks (scope, room policy,
  workspaces).
- `notification_type` is the type `NOTIFICATION_TYPES` names for a kind (those
  three and `"new_topic"`), `""` when none: what to check a preference for.
- **Ask after the commit**, as chat does; a handler that runs inside the send
  defers with `transaction.on_commit`.
- **It is not whom chat pushed.** It answers for the moment of the call:

  | case | chat's own request | a later call |
  |---|---|---|
  | message hidden or deleted before chat asked | none | still names the other person: the message's state is checked by `schedule_message_notifications`, not here. Check `hidden_at` and `deleted_at` on a freshly read row |
  | direct message read after the push | made | `{}` |
  | the request to stapel-notifications failed | lost | the same names; the failure does not show |
  | the copy a move posts | none | `{}` (with the `()` its event calls for) |
- **A provider that does not answer gives fewer people, not an error**, so
  `{}` can mean "could not find out".
- **It does not know** the user's category switch, quiet hours or devices:
  those are stapel-notifications'.

### 14. Replies — `reply_preview`, a message by id, the window around it

A reply stores only `reply_to`. **`reply_preview`** (`replies.reply_preview`)
is what the quote draws, read from the ORIGINAL'S row at every read and never
stored — so a quote of a message deleted, hidden or moved since says so, with
nothing to rewrite when the original changes. ONE builder feeds REST
(`MessageResponse.reply_preview`), the socket's message payload and
`chat.message_for_user`, so the three are equal:

| Field | |
|---|---|
| `id` | the original's id (= `reply_to`) |
| `seq` | the original's place in the thread — the `center` anchor |
| `kind` | `text` / `system` |
| `sender_id` | the original's author; null for a system line or an erased author |
| `state` | `live` / `deleted` / `hidden` / `moved` (`models.ReplyState`) |
| `text` | the inbox line's rule (`drawn_last_line`, ≤140 chars, one line); `""` unless `live` |
| `attachment_types`, `attachment_count` | the inbox line's rule (`last_line_attachments`); empty / `0` unless `live` |
| `thumbnail` | the first attachment whose `preview_kind` is `blur` or `poster` (image, GIF, video), in the `AttachmentResponse` shape, **reference form**: `preview_b64`, `aspect`, `href` set, `variants` `[]`, `poster_url` null — a quote issues no signed URL and costs no CDN call; null unless `live` |

`reply_preview` is `null` when `reply_to` is null, when the reply itself is a
tombstone or hidden from this reader, when the original is gone or (defensively)
in another conversation, and — over REST and on a socket **replay** — when the
original is at or before the reader's own `cleared_at` (`reply_to` stays).
A **live** frame is shared by every subscriber and carries the thread's view,
as live frames of edits already do.

Cost: history pages and replays load the original with
`select_related("reply_to")` — no query per reply
(`tests/test_reply_preview.py` compares a 1-reply and a 12-reply page).

**Staleness is the client's to fix, cheaply.** A delivered quote does not
change when its original does; the original's own tombstone / hidden `live`
frame names its id, and a client redraws every quote whose
`reply_preview.id` matches. The next REST read answers the current state.

**`GET /conversations/{id}/messages/{message_id}`** answers exactly the row
the history would list, to exactly the callers the history admits: the read
gate (`views._gate`: participant; scope membership and access policy for a
room — a restricted room's outsider gets 404 `chat_conversation_not_found`;
hidden and closed rooms stay readable), the caller's `cleared_at` (404
`chat_message_not_found`), the hidden-message rule of §12, a tombstone as a
tombstone. An id from another conversation, or an unknown one, is 404
`chat_message_not_found` — the same answer, so nothing leaks about whether it
exists elsewhere.

**The window around a message is `anchor=<seq>&direction=center`** on the
existing history (`AnchorPagination`): the page holds that message (when this
reader may see it) and up to `limit/2` on each side, newest first. No
`around=<id>` parameter: the `seq` comes from `reply_preview.seq` for a quote
and from the by-id read for a link, and one pagination vocabulary stays one.

### Events (comm surface)

**An Action says which message, never what it says.** It is stored by the
outbox, the broker and every subscriber (a webhook delivery, an analytics row)
for longer than the message may live. So no Action carries message text, a
reply's quote, attachment names or keys, or a moderator's own words, and
`tests/test_event_content.py` fails on a key that is not in this table.
`…message position` below is `message_id, conversation_id, conversation_kind,
scope_key, sender_id?, seq, rev_seq`.

| Kind | Name | Payload | Schema |
|---|---|---|---|
| Emit | `chat.message` | `{…message position, kind, reply_to?, has_attachments, attachment_count, edited, edited_at?, deleted, deleted_at?, hidden, hidden_at?, moved_from?, moved_to?, created_at, mention_ids?, reply_to_sender_id?, push_candidate_ids}` (*Who a message is for*, below) | `schemas/emits/chat.message.json` |
| Emit | `chat.message.edited` | the same shape without the three recipient fields, `edited_at` non-null, fresh `rev_seq` | `schemas/emits/chat.message.edited.json` |
| Emit | `chat.message.deleted` | `{…message position, deleted_at}` — at least once per message, when its content goes (below) | `schemas/emits/chat.message.deleted.json` |
| Emit | `chat.message.hidden` | `{…message position, hidden_at, actor_id?, source, reason_code}` — `reason_code` is a verdict's code, `""` for a moderator and for a code that does not match `[a-z0-9][a-z0-9_.-]{0,63}`; their note is stored for moderators and not emitted | `schemas/emits/chat.message.hidden.json` |
| Emit | `chat.message.unhidden` | `{…message position, actor_id?, source}` | `schemas/emits/chat.message.unhidden.json` |
| Emit | `chat.message.moved` | `{…message position, moved_to, target_conversation_id, actor_id?, moved_at}` — the original's; the copy is a `chat.message` with `moved_from`. No `chat.message.deleted` beside it: a copy kept under `message_id` goes here | `schemas/emits/chat.message.moved.json` |
| Emit | `chat.conversation.deleted` | `{conversation_id, kind, scope_key, subject_type, subject_key, merged_into?, deleted_at}` — the row is gone; drop message copies by `chat.message.deleted`, not by this one | `schemas/emits/chat.conversation.deleted.json` |
| Emit | `chat.conversation.updated` | `{conversation_id, scope_key, subject_type, subject_key, actor_id?, changed, room, updated_at}` — a ROOM's card, its title and description included, before and after | `schemas/emits/chat.conversation.updated.json` |
| Emit | `chat.support.assigned` | `{conversation_id, operator_id, scope_key}` | `schemas/emits/chat.support.assigned.json` |
| Emit | `chat.conversation.created` | `{conversation_id, kind, scope_key, subject_type, subject_key, creator_id?, participant_ids[], created_at}` — **only on a real create**; an idempotent `create_direct` that returned an existing thread is not one | `schemas/emits/chat.conversation.created.json` |
| Consume | `user.deleted` | `{user_id, ...}` | `schemas/consumes/user.deleted.json` |
| Consume | `user.merged` | `{from_user_id, into_user_id, reason}` | `schemas/consumes/user.merged.json` — an anonymous guest absorbed into an existing account; messages, participations and operator assignments move to the survivor, read marks fold by `max()`, and a direct thread's stale `direct_key` is recomputed (a collision folds the guest's thread into the survivor's, appending messages after its high-water `seq`). A guest with no chat is a quiet no-op; a guest with chat while the survivor has no local user row raises `MergeTargetNotReady` so the outbox redelivers rather than losing the transfer |
| Function | `chat.moderation_content` | in `{message_id}` → out `{text, title, language, media[], author_id, url, kind, conversation_id, conversation_kind, scope_key, seq, edited, created_at}` | `schemas/functions/chat.moderation_content.json` |
| Function | `chat.message_for_user` | in `{message_id, user_id}` → out `{status, message?}` — one message as that user may see it now (below) | `schemas/functions/chat.message_for_user.json` |
| Function | `chat.can_report_message` | in `{reporter_id, target_type, target_key}` → out `{allowed}` (§7) | `schemas/functions/chat.can_report_message.json` |
| Function | `chat.refresh_room_access` | in `{scope_key, subject_type, subject_key}` → out `{conversation_id?, revoked[]}` (§10) | `schemas/functions/chat.refresh_room_access.json` |
| Function | `chat.conversation_participants` | in `{conversation_ids[]}` → out `{conversations: {id: {exists, kind, scope_key, subject_type, subject_key, participants[{user_id, role}]}}}` — every id asked about is answered, `exists: false` included | `schemas/functions/chat.conversation_participants.json` |
| Function | `chat.post_system_message` | in `{conversation_id, body, client_msg_id?}` → out `{message_id, seq, conversation_id}` — appends ONE system line (`sender=null`, `kind=system`) on behalf of no user. The only WRITE on this surface, and narrow on purpose: there is no way for a caller to name an author, because a bus-reachable "post as this person" is a forgery tool in a product where the thread is the record of a deal. `body` is a marker key the reader renders (`video.call.ended:188`), never a rendered sentence. An unknown conversation raises `ConversationNotFound` (a `LookupError`) rather than answering a quiet success | `schemas/functions/chat.post_system_message.json` |
| Function | `chat.open_subject_room` | in `{scope_key, subject_type, subject_key, title?, creator_id?}` → out `{conversation_id, created}` — get-or-create THE room about a subject in a scope. The caller answers "may this person open that discussion"; chat answers scope membership on every later read and write | `schemas/functions/chat.open_subject_room.json` |
| Call | `profiles.relationships` | out `{pairs: [[a, b], …]}` → in `{blocked: [[a, b], …]}` — consulted on every send into a direct thread and before a NEW direct thread is opened (never when an existing one is returned), **by name, never imported** | owned by stapel-profiles |
| Call | *(a subject type's `card_function`)* | out `{keys: [...]}` → in `{cards: {key: card}}` — batched, one call per subject type per page; a `card_scoped` type gets `{keys, scope_key, viewer_id?}`, one call per scope (§8) | owned by the provider, e.g. `classified.subject_cards`, `posts.subject_cards` |
| Signal | `chat.read` | `{conversation_id, user_id, last_read_seq}` | ephemeral — no schema, no outbox |
| Signal | `chat.delivered` | `{conversation_id, user_id, last_delivered_seq}` | ephemeral |
| Signal | `chat.activity` | `{conversation_id, user_id, state, ttl_s}` | ephemeral |
| Signal | `chat.inbox` | `{conversation_id, conversation_kind, last_seq, message{…}}` | ephemeral, on `chat:user:<id>` |
| Signal | `chat.conversation.cleared` | `{conversation_id, user_id, cleared_at}` | ephemeral, on `chat:user:<id>` — the clearer's OWN tabs, never the counterpart's |
| Signal | `chat.presence.changed` | `{conversation_id, user_id, online, last_seen_at, online_until}` | ephemeral, on `chat:conv:<id>` |

**Who a message is for** (`chat.message`, since 0.21.3). For a host that sends
its own notification about the same message.

```json
{"message_id": "0d4f…", "conversation_id": "7a1c…", "sender_id": "11", "…": "…",
 "mention_ids": ["12", "14"], "reply_to_sender_id": "12",
 "push_candidate_ids": ["12", "14"]}
```

| Field | |
|---|---|
| `mention_ids` | the users the send named: well-formed, distinct, the first 50 given. The sender's input, not checked: it can hold the sender and people who cannot read the conversation |
| `reply_to_sender_id` | the author of the message replied to, deleted or hidden included; `null`: no reply, or no author |
| `push_candidate_ids` | the users chat's push rules pick for this message, each once |

**`push_candidate_ids` means neither "chat asked stapel-notifications to
deliver" nor "a push will arrive".** It means: chat asks for a push for nobody
outside this list. It is written with the message; who is really pushed is
decided after the commit, and a subscriber can run before that.

- **Not in the list:** chat pushes them nothing for this message.
- **In the list:** they may still get nothing. Chat drops somebody who does not
  read the conversation, shares no workspace with the sender where a room asks
  that, or has a direct message on screen or read; it drops everybody when the
  message is hidden or deleted before the commit; a request can fail.
- **A category the user switched off, quiet hours and devices are known to
  stapel-notifications only.** With the category off, your notification still
  has to go out, and this list cannot tell you to send it: skip yours for a
  listed user only if losing it is acceptable, or after checking their
  preference for chat's type in stapel-notifications. That check covers the
  switch only: not quiet hours, and not a request that fails.
- One push per person: the mention type wins over the reply type, the reply type
  over the direct-message type (a kind with no `NOTIFICATION_TYPES` name picks
  nobody).

`[]` is nobody. `mention_ids: null` is not known: the copy a move posts
(mentions are not stored; its `push_candidate_ids` is `[]`, a move pushes
nobody), or a value from a Python caller that is not a list of ids. A missing key is an event written before 0.21.3. REST, the socket and
`services.post_message` fill the fields alike; a system line has `[]`, `null`,
`[]` (or the mentions a caller gave it). An idempotent retry emits no second
event. `chat.message.edited` carries none of them and pushes nobody. A block
changes nothing outside a direct thread, where it refuses the send. Before
notifying an id from `mention_ids` yourself, ask `chat.message_for_user`.

The lists hold at most the 50 named, the replied-to author and the other person
of a direct thread, whatever the size of the room. Extra queries per send: one
for a reply, one in a direct thread with `DIRECT_MESSAGE_PUSH` on.

**Reading the message: `chat.message_for_user`** (`services.message_for_user`).
A handler that acts for one recipient, a push above all, calls it with the ids
from the event:

```python
@on_action("chat.message")
def push(event):
    for user_id in recipients(event.payload):
        got = call("chat.message_for_user", {
            "message_id": event.payload["message_id"], "user_id": user_id,
        })
        if got["status"] == "ok":
            send(user_id, got["message"]["body"])
```

`message` is the socket's message shape (`body`, `reply_preview`, `attachments`
in the reference form) plus `conversation_kind`, `scope_key` and
`conversation_title`. It is `null` in every other answer:

| `status` | |
|---|---|
| `ok` | the message as it is now, edits included |
| `deleted` | a tombstone: deleted, erased with its author, or moved |
| `hidden` | hidden by moderation, for everybody (its author and moderators read it over REST) |
| `cleared` | the user cleared their history after it |
| `not_participant` | the user does not read the conversation, or not this far: a stranger, somebody who left the thread, is outside its scope, is refused by the room's policy, was cut off before the message; also an inactive or unknown account |
| `not_found` | no such message: an unusable id, or it went with its conversation |
| `unavailable` | the scope provider, the room's policy or the workspaces did not answer. The only one worth asking again |

No answer raises for what the ids name, so a message that is gone cannot hold a
handler in a retry loop. A stranger gets `not_participant` whether the message is
live, deleted or hidden. Asking creates no participant row and moves no read
marker. Where a cut-off of the user no longer holds (§9b), asking removes it from
their row, as any read does. A block does not hide what was sent before it, as in
the history. The scope is asked without a
request header, as for a push: a provider whose `filter` needs one answers
`not_participant` for everybody until it has `is_scope_member`
(`stapel_chat.W019`). Like the rest of this family the Function trusts its
caller about who `user_id` is.

**What takes content away, and what says so.** At least one
`chat.message.deleted` per message, in the transaction that does it. A repeated
delivery of the cause emits nothing more, but an operator deleting a conversation
while an author deletes a message in it announces that message twice: a consumer
must be idempotent by `message_id`.

| Cause | Emits |
|---|---|
| the author deletes a message, `retract_system_message` | `chat.message.deleted` |
| `user.deleted` | `chat.message.deleted` for every message they wrote that was not a tombstone, `sender_id` null |
| … and a direct thread left with one person (or `user.merged` making its two people one) | `chat.message.deleted` for the other person's messages, then `chat.conversation.deleted` |
| `user.merged` folding two direct threads into one | `chat.conversation.deleted` with `merged_into`; the messages live on there under their ids |
| an operator or host code deletes the rows (`Conversation` or `Message`, the admin included) | the same two, from `stapel_chat.signals`. A delete that bypasses the ORM's signals emits nothing |
| moderation hides, unhides, moves | `chat.message.hidden` / `unhidden` / `moved` |
| closing or hiding a room | `chat.conversation.updated`: the messages stay |
| leaving a thread, clearing one's own history | nothing: no message is gone |

**`EVENTS_CARRY_CONTENT = True`** puts back what the events carried before
0.21.0: `body`, `reply_preview`, `attachments`, `client_msg_id`, `hidden_by` and
`hide_reason` on `chat.message` and `chat.message.edited`, `reason` on
`chat.message.hidden`. The keys of the table stay beside them, so a subscriber
can be moved while it is on. `stapel_chat.W020` warns.

`services.retract_system_message(message)` takes such a line back for everyone:
a tombstone under a fresh `rev_seq`, `chat.message.deleted` with `sender_id`
null, the same frames as a deletion, and its `client_msg_id` freed (a late
redelivery of the original post therefore posts it again). `NotAuthor` for a
message somebody wrote. In-process only: no route, frame or Function.

Every signal's payload, field by field with types and nullability, is in
`docs/wire.json` (below).

Signals are **not** Actions: no outbox, no retry, no history. Delivering
"typing…" five minutes late is worse than not delivering it.

### The wire contract (`consumers.py`, `realtime.py`)

**Machine-readable: `docs/wire.json`** (0.14.0). Both sockets, every client
frame with the fields its handler reads and the error codes it can answer,
every server frame with its payload schema, whether it is durable (journal,
carries `seq`) or a signal, the stream key and path of each socket, the
handshake auth channels, the close codes, and where the socket message differs
from REST's `MessageResponse` (`message_id` is REST's `id`). The envelope and
the protocol frames are referenced from stapel-realtime's
`schemas/wire/envelope.v1.json`, not restated. Generate a client's socket
types from it instead of from this section.

It is rendered by `python -m stapel_chat._wire` (part of `make contract`) from
the code, not written next to it: every payload is built by
`stapel_chat.wire.Payload.build`, which refuses a key its declaration lacks;
the signal table is `realtime.SIGNALS`; sockets come from `routing.py`; the
client frames, the keys each handler reads and its error codes are read from
the consumers' own handlers, and emission aborts if they disagree with the
declarations. `tests/test_wire_artifact.py` then drives both sockets end to
end and checks every frame against the committed artifact in both directions
(a frame sent but not listed, or listed but never sent, fails), including that
each nullable field is seen both null and non-null.

Everything below is `stapel-realtime` wire **v1**. Every frame, both
directions:

```json
{"v": 1, "type": "<name>", "stream": "chat:conv:<uuid>",
 "payload": { }, "seq": 42}
```

`seq` is present on **journal frames only** (`replay`, `live`). Frame kind is
structural, not a flag: a signal physically cannot carry `seq`, because nothing
persisted it. **The envelope's `seq` is `rev_seq` — a resume cursor. The
payload's `seq` is the message's place in the thread — the sort key.**

#### Endpoints

| Path | Consumer | Kind |
|---|---|---|
| `ws/chat/<uuid:conversation_id>` | `ChatConsumer` | resumable journal |
| `ws/chat/inbox` | `ChatInboxConsumer` | ephemeral (no id in the URL — it comes from the token) |

A browser's handshake carries no scope header: `is_scope_member` then decides
(§3), and a kind is closed with `CHAT_KINDS`.

Auth is the substrate's G14 JWT stack, behind an origin guard. Close codes are
the substrate's canon: `4401` unauthenticated, `4403` not a participant (or a
refused origin, or access lost mid-socket), `4404` unknown stream, `4408`
heartbeat timeout, `4410` revoked, `4413` client too slow, `4504` unanswered
(a later stapel-realtime with `SESSION_RECHECK`; reconnect with a growing random
delay). Terminal close
codes, the substrate's `TERMINAL_CLOSE_CODES`: `4403`, `4404`, `4410` — do not
retry with the same credential. `4401` is NOT terminal: the token expired or is
missing, so refresh it and reconnect (transparent in cookie mode). Everything
else is a normal reconnect.

Membership is re-checked on the socket, not only at the door: every write frame
(`send`, `edit`, `delete`, `read`, `delivered`, `activity`) asks it again
uncached, and the substrate re-asks every `AUTHORIZE_CACHE_S` seconds even on a
socket that only listens. Removing a participant row by any path (leave, admin,
merge, erasure) also revokes the open subscription at once.

#### client → server

| type | payload | notes |
|---|---|---|
| `hello` | `{last_seq}` | `last_seq` is the highest **envelope** seq you hold. `0` = full replay. Re-authorized on every hello. |
| `ping` / `pong` | `{}` | the substrate's heartbeat |
| `send` | `{body, attachments[], reply_to?, client_msg_id?}` | `client_msg_id` makes the retry idempotent and lets you reconcile your optimistic bubble |
| `edit` | `{message_id, body}` | author only |
| `delete` | `{message_id}` | author only; leaves a tombstone |
| `read` | `{upto_seq}` | message seq, not envelope seq |
| `delivered` | `{upto_seq}` | "my client holds this", distinct from read |
| `activity` | `{state}` | a name from the activity registry |
| `viewing` | `{active}` | this thread is (`true`) or is no longer (`false`) on screen; holds back the caller's own direct-message push (§13). Not re-authorized: nobody else sees it |

Writes get **no direct ack**. On success the committed row comes back as a
`live` frame to every subscriber including the sender, carrying your
`client_msg_id` — one delivery path, nothing to keep in step. On refusal you get
an `error` frame.

#### server → client

| type | payload | seq |
|---|---|---|
| `welcome` | `{server_seq}` (conversation) / `{ephemeral: true}` (inbox) | — |
| `replay` | a message | ✔ |
| `replay_done` | `{up_to_seq}` | — |
| `live` | a message | ✔ |
| `resync` | `{gap, window, server_seq}` | — — a normal instruction to re-hydrate over REST history, **not** an error; the socket stays open |
| `kick` | `{reason}` — `left_conversation`, `removed_from_conversation`, `account_deleted`, `access_revoked` or `workspace_boundary` (§9b) | — — followed by close `4410` |
| `error` | `{code, message}`; an error answering `send` adds `client_msg_id` (as sent, or null) | — |
| `chat.read` | `{conversation_id, user_id, last_read_seq}` | — |
| `chat.delivered` | `{conversation_id, user_id, last_delivered_seq}` | — |
| `chat.activity` | `{conversation_id, user_id, state, ttl_s}` | — |
| `chat.inbox` | `{conversation_id, conversation_kind, last_seq, message}` | — (inbox stream) |
| `chat.conversation.cleared` | `{conversation_id, user_id, cleared_at}` | — (inbox stream) |
| `chat.presence.changed` | `{conversation_id, user_id, online, last_seen_at, online_until}` | — |

#### the message payload

```json
{
  "message_id": "uuid", "conversation_id": "uuid", "sender_id": "uuid|null",
  "seq": 12, "rev_seq": 19, "kind": "text|system",
  "body": "…", "reply_to": "uuid|null",
  "reply_preview": {
    "id": "uuid", "seq": 7, "kind": "text", "sender_id": "uuid|null",
    "state": "live|deleted|hidden|moved", "text": "…",
    "attachment_types": ["image"], "attachment_count": 1,
    "thumbnail": {"key": "…", "type": "image", "preview_b64": "…", "aspect": 1.5,
                  "href": "…", "variants": [], "poster_url": null, "…": "…"}
  } | null,
  "attachments": [{
    "key": "product/<hash>", "type": "image",
    "mime": "image/webp", "ext": "webp", "bytes": 91234, "name": null,
    "width": 1200, "height": 800, "aspect": 1.5,
    "square": false, "animated": false,
    "duration_ms": null,
    "preview_b64": "data:image/webp;base64,…",
    "preview_kind": "blur",
    "poster_url": null,
    "meta_status": "ok", "meta_reason": null,
    "variants": [{"tier": 240, "branch": "w", "url": "…", "width": 240, "height": 160}]
  }],
  "client_msg_id": "c-7|null",
  "edited": false, "edited_at": null,
  "deleted": false, "deleted_at": null,
  "created_at": "2026-08-24T…Z"
}
```

Every attachment key is always present, `null` where unknown — a client never
has to test for a field's existence. `variants` and `poster_url` are resolved
for this delivery (a live frame at push time, a replay at replay time) and a
private object's URL expires; a client that keeps a payload past that refetches
the message rather than replaying its URL.

#### `error` codes on this socket

Substrate: `bad_envelope`, `bad_type`, `unauthorized`. Chat: `empty`,
`too_long`, `attachments_disabled`, `invalid_attachment`,
`attachment_not_owned` (the message names the index), `unknown_attachment_type`, `invalid_reply`, `not_found`, `not_author`,
`not_editable`, `deleted`, `unknown_activity`, `send_refused` (a block or the
deployment's authorizer; says nothing more), `workspace_boundary` (§9b),
`kind_disabled` (the kind is not in `CHAT_KINDS`), `unavailable` (blocks or
workspaces could not be asked; retry).
`docs/wire.json` → `errors` maps each code to the frames that can draw it.

An error that answers a `send` carries that send's `client_msg_id` (exactly as
sent, or null when it had none), so a client with several sends in flight
marks the right outbox entry failed. The substrate's own `unauthorized`, sent
when a re-check finds the sender no longer a participant, does not carry it.

#### the client loop, in full

1. `GET /chat/api/v1/conversations` → each row carries `stream_key` and
   `socket_path`. Open `ws/chat/inbox` for the list.
2. Open `socket_path` for the open thread; send `hello{last_seq: <highest
   envelope seq you have cached, else 0>}`.
3. On `welcome` → `replay`* → `replay_done`, you are live. On `resync`, page
   `GET .../messages` instead and hello again with the new cursor.
4. For every `replay` / `live`: **upsert by `message_id`**, sort by
   `payload.seq`, store `envelope.seq` as your cursor. A `deleted` payload means
   purge your local copy of that id.
5. Enter sends a `send` frame with a fresh `client_msg_id` and renders the
   bubble optimistically; the `live` frame that echoes that id replaces it.
6. `read` / `delivered` as the viewport moves; `activity` while composing,
   re-sent no faster than the state's `ttl_s`; `viewing` while the thread is on
   screen, where capabilities' `viewing_lease_s` is not 0.

### HTTP surface

Everything above also exists over REST, because rehydration, history paging and
the support lifecycle are not socket work:

```
GET        /chat/api/v1/capabilities            (any signed-in user)
GET|POST   /chat/api/v1/conversations           ?search=… &unread=true &left=true
GET|DELETE /chat/api/v1/conversations/{id}
GET|POST   /chat/api/v1/conversations/{id}/messages
GET|PATCH|DELETE /chat/api/v1/conversations/{id}/messages/{message_id}
POST       /chat/api/v1/conversations/{id}/rejoin
POST       /chat/api/v1/conversations/{id}/clear
POST       /chat/api/v1/conversations/{id}/read        {upto_seq, delivered_upto_seq?}
POST       /chat/api/v1/conversations/{id}/activity    {state}
GET        /chat/api/v1/support/queue
POST       /chat/api/v1/support/conversations/{id}/{assign,resolve,reopen}
```

`DELETE` on a **message** answers **200 with the stripped message**, not 204 —
the caller is handed the exact row shape that says "this id is now empty",
which is what a local cache purges against.

#### Leaving a conversation — `DELETE /conversations/{id}` (0.8.5)

`DELETE` on a **conversation** is the caller leaving it, and answers `204`.
It is not a delete, and the distinction is the whole design:

| | the leaver | everybody else |
|---|---|---|
| the thread on the list | gone (and out of `?unread=true` and `?search=`) | unchanged |
| the messages | still reachable by id — hidden, not erased | untouched |
| the participant row | stamped `left_at`, kept | untouched |
| the live subscription | revoked; presence stops being announced into it | unchanged |

The thread is **hidden, not destroyed**. In a marketplace thread the messages
are the record of a deal between two people, and one of them tidying their
inbox is not the other's consent to destroy it. The participant row has to
stay for a second reason: it carries the read markers, and it is what a direct
thread's uniqueness is built on.

A `system` line records the departure in the thread —
`chat.participant.left:<user_id>`, machine vocabulary like every other marker
here, drawn by `STAPEL_CHAT["SYSTEM_LINE_LABELS"]`. Its durable half is
`participants[].left_at` on every conversation response, so a client that was
away when the line was posted reads the state instead of replaying history.

**A new message brings it back.** Any *authored* message clears the marker for
everyone in the thread: nobody can be talked to in a thread they cannot see,
so a new line resurfaces it rather than being delivered into a closed room. A
**system** line resurfaces nobody — including the departure line, which would
otherwise put the thread back in the leaver's inbox with their own goodbye
drawn on the row. Read markers are never touched: a thread that comes back
comes back with the badge it had.

`DELETE` is idempotent (a second call is another `204` and writes no second
line). A caller who is not a party gets `403 error.403.chat_not_participant` —
the same answer `GET` on that URL gives them.

**Staff erasure is not on this surface.** User data has one deletion path in
this fleet — `user.deleted` into `ChatGDPRProvider`, which anonymizes authored
messages into tombstones and publishes the erasure — and a second door onto
the same rows is a second door to get wrong.

#### The way back — `?left=true` and `POST /conversations/{id}/rejoin` (0.8.6)

0.8.5 hid a left thread correctly and destroyed nothing, and that combination
had a hole in it: no listing showed the thread, so a person who pressed
«Покинуть диалог» by mistake could reach it only by a URL they had kept.

```
GET  /chat/api/v1/conversations?left=true&limit=20   -> only the threads you LEFT
POST /chat/api/v1/conversations/{id}/rejoin          -> 204, and it is on your list again
```

`?left=true` is the **exact complement** of the default list among the threads
that are shown, never a widening of it: `services.inbox_of` and
`services.left_of` are written as one another's negation, so every shown thread a
person is party to is on exactly one of the two. An empty direct conversation is
on neither (`listing.py`). The default list is unchanged — the whole
point of leaving is that the thread is not on it.

| | default list | `?left=true` |
|---|---|---|
| which threads | party, has not left | party, **has** left |
| ordered by | the thread's `updated_at` | **the caller's `left_at`**, newest departure first |
| what `anchor` means | an `updated_at` | a `left_at` |
| `search` / `unread` | as documented below | identical, composed the same way |

Every conversation response now carries **`left_at`** at the top level — the
requesting user's own departure, the same instant as their row in
`participants`. It is `null` on every row of the default list and never null
on `?left=true`, which is the value that list is anchored on.

One consequence of the search rule, unchanged and worth stating: a left
thread's **last line is the departure marker**, and an unlabelled marker draws
nothing and is therefore found by nothing (`drawn_last_line`, one rule for the
preview and the search). So `?left=true&search=…` finds these rows by the
counterpart's name and by the subject card's title, not by the last thing that
was said in them.

`POST …/rejoin` is a verb beside `read`, not a `PATCH` clearing a field: this
module spells its transitions as named POSTs (`read`, `activity`, `assign`,
`resolve`, `reopen`), and a body whose only legal value is the one the server
writes is not a body. It answers `204`, and `204` again on a retry.

What it does, in full: it clears the caller's `left_at`. That is the whole
verb — **read markers are not touched** (the thread comes back with the badge
it had), `updated_at` is not touched (it comes back where the departure left
it, so restoring five threads does not shuffle an inbox five times), and no
participant row is created (`403 error.403.chat_not_participant` for a
non-party — an undo, never a door into a conversation nobody put you in).

**No system line is posted on the way back**, and the asymmetry with the
departure is deliberate. A departure is announced because the counterpart is
otherwise left facing silence they cannot explain; a return is a person
undoing their own mistake, and the state a client renders from —
`participants[].left_at` — is cleared by the call. The module already clears
that same marker silently whenever anyone writes an authored message
(`_resurface_participants`); a line here and none there would announce one
half of one transition and make a client's rendering depend on which of the
two paths the thread came back by.

#### Clearing your own history — `POST /conversations/{id}/clear` (0.9.0)

The standard messenger affordance, and standard in what it does **not** do.
The caller's participant row is stamped `cleared_at`; not one message row is
read or written.

```
POST /chat/api/v1/conversations/{id}/clear   -> 204
```

| | the clearer | the other participant |
|---|---|---|
| messages before the mark | gone from `GET …/messages`, from `unread_count`, from `last_message` and from `?search=` | untouched, all of them |
| the message rows | **not one is deleted, edited or re-journalled** | — |
| the thread on the list | still there, live, writable — with no badge and no preview | unchanged |
| the participant row | stamped `cleared_at` | untouched, and not told |
| messages after the mark | listed, counted, previewed, searched — normally | unchanged |

**It is a mark on the reader, never a delete.** A participant may erase only
the words they wrote themselves (`error.403.chat_not_author`), and the system
lines — `video.call.ended:0`, `chat.participant.left:…` — cannot be removed by
anybody at all. A "clear history" implemented as a delete would hand either
party exactly the power the rest of this module refuses them, over a thread
that is the record of a deal between two people. Erasure keeps its one path in
this fleet: `user.deleted` into `ChatGDPRProvider`.

The mark is a floor on `Message.created_at` — deliberately not on `seq`, which
doubles as the revision journal, so a mark stored as a seq would be crossed by
the next edit of an older message and let it back in. One rule
(`services.visible_messages`) and one page annotation
(`services.with_viewer_cleared_at`) bound **every** read: the history
endpoint, the single-message read by id (`404`, the same answer the list gives
by not listing it), the inbox preview, `?search=` (which matches the very
annotations the preview is drawn from, so the two cannot drift apart) and the
socket's **replay** — an old message edited after the mark takes a fresh
`rev_seq`, which is exactly the row a catch-up would otherwise hand back to
the person who cleared it.

Every conversation response carries **`cleared_at`** at the top level: the
requesting user's own mark, `null` until they clear. It is deliberately *not*
on `participants[]` beside `left_at` — clearing changes nothing the other
party can observe, and a field telling one person the other tidied their view
of the thread would turn a private act into a notification. For the same
reason **no system line is posted**, unlike a departure.

**Not idempotent, on purpose**: clearing again moves the mark to now, because
"clear history" means "from here", and a person looking at a thread they have
written in since means a later here. `204` every time; a caller who is not a
party gets `403 error.403.chat_not_participant`.

The clearer's own clients are told on their **inbox** stream —
`chat.conversation.cleared` `{conversation_id, user_id, cleared_at}` on
`chat:user:<id>`, and on nobody else's: their other tabs are the whole
audience, and the conversation stream is shared with the counterpart. It is
ephemeral like the read receipt: the durable answer is `cleared_at` on the
conversation, so a client that missed the signal learns on its next read.

#### Finding one conversation — `?search=` and `?unread=true` (0.8.2)

`GET /conversations` takes two filters beside `anchor` / `direction` / `limit`:

```
GET /chat/api/v1/conversations?search=bicycle&unread=true&limit=20
```

`search` is a case-insensitive substring over **the four things an inbox row
draws**, and nothing else:

| Field | Where it comes from |
|---|---|
| the conversation's **title** | `Conversation.title` (a room's topic); blank on a thread that has none. Like every term, it narrows the list the caller already has and never adds a row to it. |
| the counterpart's **display name** | the user-model paths `STAPEL_CHAT["SEARCH_NAME_FIELDS"]` names (`username`, `first_name`, `last_name` out of the box — swap them where a host's display name comes from somewhere else). Your own name is not one of them: the row says who it is *with*. |
| the **subject card's title** | the card the subject type's `card_function` resolves, read at the fields that type's `search_fields` policy names (`title` by default). This is the one place anything reads inside a card, and the host says where. |
| the **last message's body** | the thread's newest message — and specifically the text that row *draws* for it, which since 0.8.3 is the same `last_message.body_preview` the row ships (`services.drawn_last_line`, one rule for both). A tombstone is never matched (it draws as deleted), and neither is a system marker unless this deployment gave it words in `SYSTEM_LINE_LABELS` — then the row draws the label and those words find it. An *older* message is not matched either: it is not on the row. |

`unread=true` keeps the conversations whose `unread_count` is above zero for
the caller — the same subquery the count itself comes from, so the chip and the
badge cannot disagree. Any other value is no filter; a list endpoint that 400s
on a query parameter breaks every client that adds one.

**Both filter BEFORE the page is taken.** The anchor then walks the filtered
list, so `anchor` / `direction` / `limit` mean exactly what they mean without a
filter, and paging a search can never surface a row the search excluded.

Two costs are bounded on purpose. The unread count is annotated for the whole
page (two subqueries), not read per row. And because a subject's title lives in
whoever owns the subject rather than in this database, matching it resolves
cards for at most `STAPEL_CHAT["SEARCH_SUBJECT_SCAN"]` of the caller's newest
subject threads (500; `0` turns it off) — one batched call per subject type,
reused by the page that is about to render, never one call per row. Past that
bound a thread is still found by title, name and last line, and the truncation
is logged rather than looking like an empty catalogue.

#### The line a row draws — `last_message` (0.8.3)

Every conversation on the list (and on a single read) carries the line the row
paints under its title:

```json
"last_message": {
  "seq": 42, "kind": "text",
  "sender_id": "…", "created_at": "…",
  "body_preview": "Is the bicycle still there?",
  "preview_reason": null,
  "attachment_types": [], "attachment_count": 0,
  "attachment_kind": "", "body": ""
}
```

A projection, not a message: no id, no attachment *descriptors*, no `rev_seq`.
A client that wants those opens the thread. `null` means there is no line to
draw: nobody has written in the thread yet, or all it holds are deleted system
lines.

**`body_preview` is what the row DRAWS** — plain, one line, at most 140
characters — and it is `null` in exactly the three cases the search excludes,
because both read one function (`services.drawn_last_line`):

- a **tombstone** (the row draws "deleted", never the withdrawn body),
- a message with **no body** at all (attachment-only),
- a **system line** whose marker this deployment gave no words. A marker is
  machine vocabulary (`video.call.ended:188`) and this module owns it in no
  language, so `STAPEL_CHAT["SYSTEM_LINE_LABELS"]` is empty out of the box:
  `{"video.call.ended": "Call ended"}` makes that row draw *Call ended* **and**
  makes "call ended" find it, in one move. `kind` says which case a `null` is,
  so a client can render its own phrase instead of guessing.

**Which kind of attachment, not just "some" (0.10.0).** `preview_reason:
"attachment"` says the last line is a file rather than words and says nothing
about *which*, so an inbox drew one generic clip for a photo, a voice note and
a PDF alike. `attachment_types` is the **distinct** types **in order of
appearance** (`image` / `gif` / `video` / `audio` / `file`, or anything this
deployment registered) and `attachment_count` is the **total** — the number a
`+N` next to two icons has to be counting. Both come from the message's own
stored descriptors, in the query the page already runs
(`services.last_line_attachments`, off `last_message_attachments`): describing
them again would be a `cdn.describe_many` per row, which is the cost this whole
projection exists to delete, and the inbox has to paint on deployments where
the CDN is not reachable at all. The type registry is **open**, so this is not
an enum — a client maps the names it knows and falls back to its generic mark
for the rest. A **tombstone draws neither**: the arrays are empty and the count
is `0`, so a withdrawn message never announces "and it had three photos" on the
one surface its sender was taking it off.

**`body` and `attachment_kind` (0.21.7).** For a `system` line `body` is the
message's `body` as the message response carries it — the event's code, with
its argument after a colon (`video.call.missed:42`) — so a client words the row
with the code it uses on the message. A label in `SYSTEM_LINE_LABELS` still
draws in `body_preview`. `body` is `""` on a `text` line and on a hidden one.
It comes off the row the preview comes from, under the reader's own bounds
(cleared history, cut-off position). Every reader of the list row gets `body`
and `attachment_kind`, as it gets `body_preview`; in the support queue that
includes an operator who may take the thread and does not read its messages
yet. `attachment_kind` is one word for all the attachments —
`photo`, their common type, `mixed`, or `""` — by the function the message
notifications use (`attachments.attachment_kind`). Neither adds a query.

A **deleted system line is never the last line**: the row shows the newest
message before it, with that message's author. A deleted message somebody wrote
stays the last line and reads as deleted.

The last line is otherwise the thread's **newest message by `seq`** — never the row at
`Conversation.last_seq`, which is the trap: that counter is shared with the
revision journal, so it runs ahead of every `seq` the moment anything in the
thread is edited or deleted. (0.8.2's search had exactly that bug: a thread
where anyone had edited or deleted anything quietly stopped being findable by
its own last line.)

The rows of one page are annotated by one query after paging
(`services.with_page_rows`, over `with_last_message` and `with_viewer_unread`):
their correlated subqueries run for the page's conversations, not for every
conversation the reader has. `unread=true` and `search` filter on the same
annotations, so those two still compute them for the whole list. And `tests/test_inbox_search.py`
measures the page against its own pre-projection cost so a per-row read cannot
creep back in. `GET /messages?limit=1` per row is not an answer: it is fifty
requests for a fifty-row inbox. A caller holding a single unannotated
conversation pays one query (`services.last_message_of`).

Live updates need none of this: the inbox signal has always carried the whole
message (`chat.inbox`). What was missing was the FIRST paint.

### Host ASGI assembly (`routing.py`)

One call. `build_websocket_application()` discovers every installed app's
`routing.websocket_urlpatterns`, so nothing here is named:

```python
# asgi.py — the whole file
from django.core.asgi import get_asgi_application
from stapel_realtime.asgi import build_websocket_application

application = build_websocket_application(http_application=get_asgi_application())
```

The hand-written `ProtocolTypeRouter` this module used to document is gone.
Three hand-written ASGI files are why the fleet had three auth stacks and three
close-code sets — and in the deployment that prompted 0.3.0, an origin guard
nobody had put in front of a socket that authenticates by cookie.

## Anti-patterns

- **Don't publish a CDN claim by hand.** `Message.attachments` owns it; a
  `sync_cdn_refs` call in this module is a second mechanism (that is how four
  dialects of it appeared across the framework). Don't write `attachments` /
  `deleted_at` with `QuerySet.update()` — use `claims.update`.

- **Don't ship a polling fallback.** Not in a client, not behind a flag, not
  "just for hosts without Redis". A fallback a product can end up in silently is
  how this module shipped a chat that refreshed every few seconds while its
  websockets were "done". If the socket cannot run, the deployment is broken and
  says so at boot.
- **Don't render presence from your own socket.** "My websocket is open" and
  "they are here" are different facts, and a client that draws the second from
  the first tells every reader their counterparty is present for exactly as
  long as their own network holds. Read `participants[].online` /
  `last_seen_at`, or subscribe to `chat.presence.changed`. Your transport's
  health belongs in a control that talks about your transport.
- **Don't announce a presence renewal.** Only a flip is news. A heartbeat that
  fanned out would put a signal on every one of a user's threads every few
  seconds to say nothing changed.
- **Don't replay by `seq`.** Anchor on `rev_seq`. Filtering on `seq` silently
  drops every edit and every tombstone that happened while a client was away —
  and it looks completely correct in a test where nobody goes offline.
- **Don't sort by the envelope's `seq`.** That is a journal cursor; an edited
  message would jump to the end of the thread. Sort by the payload's `seq`.
- **Don't order messages by timestamp** either. `seq` is the total order; two
  messages in the same millisecond still have a definite order and a stable
  anchor.
- **Don't `DELETE` a message row.** A tombstone is the only delete that reaches
  the machines still displaying the message. A removed row erases it on the
  server and nowhere else, and drops a `rev_seq` the replay of an offline
  client still expects to receive. This applies to erasure too — see `services.erase_user_messages`.
- **Don't allocate a sequence outside the locked path.** `post_message`,
  `edit_message`, `delete_message` and `erase_user_messages` all take it under
  `select_for_update`. Hand-inserting a `Message` with a chosen `seq` bypasses
  the counter, emits nothing, and reaches no open socket.
- **Don't give two rows the same `rev_seq`.** The socket deduplicates by seq, so
  a shared one delivers the first frame and swallows the rest — the bug
  `erase_user_messages` reserves a contiguous block to avoid.
- **Don't store files here.** An attachment is an opaque CDN key plus render
  metadata; the module never sees bytes.
- **Don't compute render metadata here.** Transcoding a 16px webp, measuring an
  aspect or drawing a waveform is `stapel-cdn`'s job, asked for by comm. A second
  implementation is a second answer to "how big is this picture".
- **Don't close the registries.** A new attachment kind or activity state is a
  settings line. Turning either into an enum means the sticker work reopens this
  contract.
- **Don't put content on a wide stream.** `chat:conv:<id>` and `chat:user:<id>`
  may both carry a message body because on both the `authorize()` gate equals the
  right to read that body. A workspace-wide stream would not.
- **Don't add a draft/compose concept.** Enter sends. A server-side draft puts a
  round trip between the key and the message.
- **Don't depend on realtime for correctness.** Durable facts replay by
  `rev_seq`; ephemeral ones are recoverable by refetch. Both remain true.
- **Don't emit outside the transaction.** Use `mutate_and_emit()` so the row and
  its event commit together (the emit-check gate enforces this).
- **Don't hand-write `asgi.py`.** `build_websocket_application()` — see above.
- **Don't import other stapel modules** — cross-module is comm by string name.
  `stapel_realtime` is the exception and not a peer: it is the substrate whose
  consumers this module subclasses, the way every socket in the fleet does.
- **Don't bypass the settings namespace** with `os.getenv` at import time.

## Contract emission — the `schema` + `flows` + `errors` + `capabilities` + `wire` set

This module emits its **own** machine-readable API contract, per-module
(contract-pipeline.md §2). Chat is not yet mounted in stapel-example-monolith,
so there is no aggregate slice to diff against for byte-identity; standalone
validation substitutes (contract-pipeline.md §9 fallback): determinism,
self-contained `$ref` closure, `JWTCookieAuth` security on every protected
operation, canonical `/chat/api/*` prefix. `tests/test_contract.py` asserts all
of it.

`docs/wire.json` is the socket half (see *The wire contract*), emitted by
`python -m stapel_chat._wire` and gated by `tests/test_wire_artifact.py`.

Regenerate after any serializer/view/url/error/axis or socket payload change:

    make contract        # or: python -m stapel_chat._codegen --out docs

then commit `docs/{schema,schema.v2,flows,errors,capabilities,wire}.json`.

## Running the tests — the suite declares its own siblings

    pip install -e ".[test]"
    pytest tests/

The `test` extra is **the** list of what the suite needs, siblings included
(`stapel-moderation`, `stapel-cdn`, `stapel-tools`). It is not a convenience:
`tests/test_test_dependencies.py` parses every file of the suite — `conftest.py`
too, and imports nested inside functions, fixtures and `try` blocks — and fails
if a `stapel_*` package is imported without being declared here or as a runtime
dependency. 0.5.0 was tagged and never published because that gate did not
exist: the shared development virtualenv of this fleet has every module
installed, so it can never be what tells you a dependency is missing.

`stapel-cdn` is installed into the test harness (its app and its routes), so
`tests/test_cdn_seam.py` sends a voice note uploaded through the CDN's own
intake and reads it back through chat after a shortened
`SIGNED_MEDIA_TTL_SECONDS`: the earlier link has expired, a fresh read plays,
a stranger gets nothing — neither through chat nor through the CDN's own
`POST /describe/` — and a stranger who attaches the uploader's voice note in a
thread of their own is refused. `tests/test_attachment_paths.py` does the same for
every path and reader. Against a CDN that still hands out permanent URLs the
same test asserts the permanent path.

`tests/test_cdn_claims.py` proves the media claims against the real CDN
sweep a TTL plus an hour ahead (`stapel_cdn.testing.sweep_survival`): a photo
sent over HTTP survives, a delete / erasure / dead-thread cascade reaps it, a
clear does not, a move hands the claim to the copy, and `cdn_claims_sync`
restores a lost claim and reports `added: 0` on its second run.
`pyproject.toml` sets `cdn_claim_proof = "require"`: a whole run (the
`postgres` CI job runs `-m ""`) with an unproven claim model is red.

Two rules hold in this suite and are worth reusing:

- **A test that claims to prove interop is never faked**, and it reaches for
  the real sibling through `tests/siblings.requires(...)` rather than a bare
  import at module scope. A test that proves only *this* module's half of a
  contract must not need the sibling installed at all.
- **A skip that can never not happen is not a test.** CI sets
  `STAPEL_TEST_STRICT_SIBLINGS=1`, which turns a missing *declared* sibling
  from a skip into a failure — because there the extra is installed, so a skip
  would mean the install step silently did not run.

The row-lock and race tests (`tests/test_concurrency_postgres.py`, marker
`postgres`) run in the CI `postgres` job; with `STAPEL_TEST_DATABASE_URL` set,
one of them skipping fails the run, and deselecting one (the default options
do) stops it before the first test: run with `-m ""`.

## App-layer override vs upstream contribution — rule of thumb

**App-layer** (host project, no fork) if the change fits a seam above: a settings
key, a subclass + URL remount, a comm subscriber.

**Upstream contribution** if it needs new model fields/migrations, new endpoints,
a new settings key or seam, or changes a committed schema.
