# CONFIG.MD — stapel-chat

Config registry for **stapel-chat** (`static-scaffold-and-config.md` §2). One
row per configuration key the module reads, its **source** (`env` = the process
environment / the `STAPEL_CHAT` settings dict), what it is for, whether it is
required, and its default.

Every key is read through `chat_settings` (`stapel_chat.conf.AppSettings`,
namespace `STAPEL_CHAT`). Resolution order per key: `settings.STAPEL_CHAT` dict →
a flat Django setting of the same name → environment variable → the default
below.

**There is no key that turns realtime off.** Since 0.3.0 the WebSocket is the
path a message takes, and a deployment that cannot serve one fails
`manage.py check` (`stapel_chat.E010`–`E014`) instead of degrading into a
product that refreshes on a timer. A knob would reproduce the defect: the
deployment that shipped "updates every few seconds" never chose it either.

## stapel-chat

| Key | Source | Purpose | Required | Default |
|-----|--------|---------|----------|---------|
| CHAT_KINDS | env | axis: enabled subset of {direct, group, support}. Dropping `support` removes the operator queue; dropping `group` leaves only 1:1. Existing explicit threads of a dropped kind take no writes on any transport (403 `error.403.chat_kind_disabled`). Rooms (`membership=scope`) are exempt: close or hide a room instead. A room whose subject type is not registered is closed to every reader (404). | no | [direct, group, support] |
| DISABLED_KINDS_READABLE | env | axis: whether threads of a kind missing from CHAT_KINDS are still listed and read. False = 404, and the socket is refused. | no | true |
| ATTACHMENTS | env | axis: whether messages may carry attachments (opaque CDN key + render metadata; no files stored). When off, an attachment-bearing message is rejected. | no | true |
| MAX_BODY_LENGTH | env | axis: hard cap on a text message body (characters). | no | 4000 |
| ATTACHMENT_TYPES | env | OPEN registry, merged over the builtins {image, gif, video, audio, file} — the SAME names as stapel-cdn's media kinds; `None` removes one. Where a host adds stickers (in both). | no | {} |
| LOCATION_ATTACHMENTS | env | axis: whether the builtin `location` attachment type exists — a map point (`lat` -90..90, `lon` -180..180, optional `accuracy_radius_m` ≥ 0 and `title` ≤ 200 characters), no CDN key, `href` null. When off, a location is an unknown attachment type. `ATTACHMENT_TYPES` merges over it. | no | false |
| ACTIVITY_STATES | env | OPEN registry, merged over the builtins {idle, typing, recording_audio, sending_video, uploading_file}; `None` removes one. | no | {} |
| ATTACHMENT_METADATA | env | axis: `cdn` asks `cdn.describe_many` by comm (one call per message, paged at 50 refs) and merges its answer over the client's, and `cdn.ownership` whose the files are; `client` trusts the sender and makes no call. | no | cdn |
| MAX_ATTACHMENTS | env | axis: attachments per message. | no | 10 |
| MAX_GROUP_PARTICIPANTS | env | axis: other people one group may be created with; repeats and the creator are not counted. More is 400 `error.400.chat_too_many_participants`. Not an integer >= 1 is `stapel_chat.E025`, and the default applies. | no | 50 |
| ATTACHMENT_URL_CACHE_S | env | tuning: seconds a CDN describe snapshot (and its URLs) is reused across reads. Attachments are stored as refs and every read resolves fresh URLs; keep this well under stapel-cdn's `SIGNED_MEDIA_TTL_SECONDS`. A snapshot still pending at the CDN (`meta_reason: not_generated`) is cached for `min(this, 3)` seconds only. 0 disables the cache. | no | 60 |
| MAX_PREVIEW_B64_BYTES | env | axis: ceiling on an inline `data:` preview (micro-thumbnail / poster / waveform) — untrusted bytes rendered on other people's screens. Matches stapel-cdn's MICRO_PREVIEW_MAX_BYTES and is measured the same way. | no | 4096 |
| EDIT_WINDOW_S | env | axis: seconds an author may still edit their own message; 0 = no deadline. | no | 0 |
| DIRECT_MESSAGE_PUSH | env | axis: whether every message in a direct thread asks for a notification to the other participant (skipped while they have it on screen). Needs NOTIFICATION_TYPES["direct_message"] (`stapel_chat.W008`). | no | false |
| NOTIFICATION_TYPES | env | wiring: notification type per kind {mention, reply, new_topic, direct_message}; "" = off. A dict: set it in `STAPEL_CHAT`. | no | all "" |
| VIEWING_LEASE_S | env | axis: seconds one socket `viewing` frame ("this thread is on my screen") holds back that person's direct-message notification; clients repeat it every ~4 s and send `active: false` when the thread leaves the screen. Also the longest a client that died silently keeps suppressing. 0 = never held back. Needs a cache shared between processes (`stapel_chat.W010`); not an integer >= 0 is `stapel_chat.E024`. | no | 10 |
| DIRECT_MESSAGE_AUTHORIZER | env | axis + seam: dotted path `f(initiator, target_id, context) -> bool`: who may open a direct thread with whom, write into one, and put whom into a group. In a project with workspaces a group, a mention and presence follow `WORKSPACE_BOUNDARY` as well, whatever this names. A plain function; only `True` allows (`stapel_chat.E023` when it is unusable, a class or `async`; `W009` when the push is on and everybody may write to everybody). `stapel_chat.authorize.allow_any` is the open rule. Never read from an env var. | no | stapel_chat.authorize.shared_workspace |
| WORKSPACE_BOUNDARY | env | axis: whether people meet only within a shared active workspace. Groups, mentions and presence follow it always, direct threads while DIRECT_MESSAGE_AUTHORIZER is the default (`stapel_chat.W018` when `required` meets another one, or the boundary is on with `allow_any`): `auto` (on where stapel-workspaces is installed or routed over http; over a bus or a catch-all route it cannot tell, stays off and warns, `stapel_chat.W014`), `required` (on; `stapel_chat.E028` when membership cannot be asked) or `off` (`stapel_chat.W015` where there are workspaces). Anything else is `stapel_chat.E027` and reads as `required`. Capabilities `workspace_boundary`. | no | auto |
| WORKSPACE_TIMEOUT_S | env | seconds one membership question may take, all its calls together. Running out is 503. | no | 2.0 |
| SUPPORT_WORKSPACE_ID | env | axis: the workspace whose active members operate support, with the shipped SCOPE_PROVIDER. Customers are never checked. Empty while the boundary is on = nobody claims (`stapel_chat.W016`); not a workspace id is `stapel_chat.E029`. | no | "" |
| BLOCK_ENFORCEMENT | env | whether a block closes direct threads: `auto` (enforce when a provider is reachable; none in process or routed over http means no blocks, `W003`), `required` (a provider is deployed; none reachable is `E017` and 503) or `off` (this deployment has no blocks: nobody is asked, no outage, `W004`). Integer user ids with stapel-profiles in this process count as no provider: `auto` runs without blocks (`stapel_chat.W013`), `required` is `stapel_chat.E026`. Capabilities `blocks_enforced`. Over `nats` or a custom transport `auto` cannot tell and warns (`stapel_chat.W011`): choose `required` or `off`. | no | auto |
| BLOCK_FUNCTION | env | the comm Function asked: `{"pairs": [[a, b], ...]}` → `{"blocked": [[a, b], ...]}`. Any other answer is an outage. At most 500 pairs a call. | no | profiles.relationships |
| BLOCK_TIMEOUT_S | env | seconds one block question may take, all its calls together. Running out is an outage. | no | 2.0 |
| PUSH_URL_BUILDER | env | dotted path `f(*, kind, conversation, message) -> str`: the route a chat notification opens (`push_url` → `data.url`); "" or None sends no `push_url`, so the notification type's own `link` applies. Never read from an env var. | no | stapel_chat.notify.default_push_url |
| EVENTS_CARRY_CONTENT | env | axis: whether `chat.message` / `chat.message.edited` repeat the text, the reply's quote and the attachments, and `chat.message.hidden` the moderator's own words, as before 0.21.0. For the time subscribers need to move to the `chat.message_for_user` function: events outlive the message in the outbox, the broker and every subscriber's store (`stapel_chat.W020` while it is on). | no | False |
| SCOPE_PROVIDER | env | dotted path to a ScopeProvider (resolve/filter the opaque scope_key). | no | stapel_chat.scope.DefaultScopeProvider |
| PRESENCE_TTL_S | env | tuning: seconds a live socket's evidence of life stands without renewal. Keep it above PRESENCE_WRITE_THROTTLE_S. | no | 90 |
| PRESENCE_WRITE_THROTTLE_S | env | tuning: least seconds between two presence writes for one user; 0 writes on every touch. | no | 30 |
| PRESENCE_FANOUT_LIMIT | env | tuning: most conversation streams one presence transition fans out to, newest first; 0 leaves presence a REST-only fact. | no | 200 |
| SEARCH_NAME_FIELDS | env | wiring: the user-model field paths a counterpart's DISPLAY NAME is made of, for `GET /conversations?search=`. Traversal allowed (`profile__display_name`); a path that does not resolve is `stapel_chat.E021` at boot. `[]` searches no name at all. | no | [username, first_name, last_name] |
| SEARCH_SUBJECT_SCAN | env | tuning: how many of the caller's newest SUBJECT threads one search may resolve cards for (a subject's title lives in whoever owns the subject — one batched call per type, never one per row). Older threads are still matched by name and last line; 0 turns title matching off. | no | 500 |
| PRESENCE_REQUIRES_ACCOUNT | env | axis: whether presence is disclosed only to participants with an ACCOUNT. A guest session (IsAuthenticated, nobody registered) is answered with the offline default and sent no flip. False is the pre-0.8.0 answer. | no | true |

## Host settings this module requires (not its own namespace)

These live in the project's settings, and `manage.py check` refuses to boot
without them:

| Setting | Why | Check |
|---|---|---|
| `INSTALLED_APPS` contains `stapel_realtime` | both consumers, the wire envelope and the signal transport are the substrate's | `stapel_chat.E010` |
| `CHANNEL_LAYERS["default"]` | without it the fan-out is a no-op: sockets connect, replay once, then go silent | `stapel_chat.E011` |
| A WebSocket credential the browser can actually send | a browser cannot set `Authorization` on `new WebSocket()` | `stapel_chat.E012` |
| `STAPEL_COMM["SIGNAL_TRANSPORT"] = "channels"` | typing, receipts and the live inbox are Signals, silently dropped otherwise | `stapel_chat.E013` |
| `STAPEL_REALTIME["ALLOWED_ORIGINS"]` (with ports) | a cookie is ambient authority; an unguarded socket is CSWSH of a live conversation | `stapel_chat.E014` |
