# Changelog

## [0.21.8] - 2026-12-31

Patch. No migration, no setting, no change of the wire.

### Changed

- **An attachment is described as its sender's copy.** stapel-cdn keeps one copy
  per person when several people upload the same bytes. Where `cdn.ownership`
  says that the message's sender uploaded the file, its URLs are those of the
  sender's copy, in every answer that has them, also when an older copy has
  another uploader or none; `cdn.describe_many` gets the sender as `owner_id`.
  It takes stapel-cdn 0.37.0 or later; earlier versions ignore the parameter and
  answer as before.
- What a page asks the CDN is the same as in 0.21.7, except where the oldest copy
  is not the sender's. A sender who uploaded a later copy adds one
  `cdn.describe_many` call per 50 such refs. For public files each such sender,
  with or without a copy, adds one `cdn.ownership` call per 100 refs. The answers
  are kept for `ATTACHMENT_URL_CACHE_S`, per sender and ref.

Attachments their sender did not upload (a file shared again in the same
conversation, a system line) are answered as in 0.21.7.

## [0.21.7] - 2026-12-31

Patch: additive. **Typed clients are to be regenerated.** No migration, no
setting; no field is removed, renamed or changed.

### Added

- **`last_message.body`**: for a `system` line, the message's `body` as the
  message response carries it (the event's code and argument, such as
  `video.call.missed:42`), so a list can say "Missed call" rather than "System
  message". `""` for a `text` line and for a hidden one. `body_preview` and
  `preview_reason`, `SYSTEM_LINE_LABELS` included, are unchanged.
- **`last_message.attachment_kind`**: `photo`, the attachments' common type,
  `mixed`, or `""` — the rule of the 0.21.5 notifications, now
  `attachments.attachment_kind` for both.

Both are on the list, the single conversation, `?search=` and every other
answer that carries `last_message`, and every reader of the row gets them; in
the support queue that includes an operator who may take the thread and does
not read its messages yet. They are read off columns the row already reads: no
query more.

### Fixed

- **A malformed `anchor` answered 500** on `?left=true` and on the list of a
  reader who is cut off from a conversation. It is now the 400 on `anchor` that
  the message history and the other lists give.

## [0.21.6] - 2026-12-31

**Typed clients are to be regenerated.** No migration, no setting; answers are
the same as in 0.21.5.

### Fixed

- **Byte sizes are declared `format: int64`**: `AttachmentResponse.bytes` and
  `ChatCapabilitiesResponse.max_preview_b64_bytes` in the OpenAPI schemas,
  `attachments[].bytes` in the `chat.message` and `chat.message.edited` event
  schemas. Without the format a typed client reads a 32-bit number and fails on
  a whole list of messages at one attachment over 2 GiB. No value changes. The
  socket contract (`wire.json`) declares no byte size.
- **The conversation list no longer draws every conversation to show one page.**
  The unread count and the last line are read after paging, for the page's rows
  (one query more per request), and the rule for empty direct conversations of
  0.21.4 no longer reads the whole message table. PostgreSQL, default list, one
  page of 50, database time of all its queries, for a reader with 10 / 1001 /
  5000 conversations: 0.21.3 1.7 / 20.6 / 100.1 ms, 0.21.5 1.7 / 29.5 / 130.9
  ms, this release 1.5 / 9.8 / 21.6 ms (5 queries before, 6 now). `unread=true`
  at 5000: 127.6, 189.6, 94.5 ms. `search` still reads every conversation's last
  line, and at 5000 takes 163.5, 248.7, 212.1 ms.

## [0.21.5] - 2026-12-31

No migration, no setting, no change of the API.

### Fixed

- **A notification about a photo without text says "Photo".** The variables of a
  mention, a reply and a direct message now carry `attachment_kind`, the name
  `{message_label}` of stapel-notifications reads: `photo` when every attachment
  is an image, the type they share otherwise, `mixed` when they differ, `""` when
  there is none. Without it such a message was called "Attachment".
  `attachment_type` (the type of the first one) and `attachment_count` are
  unchanged. A template of your own that does not use `{message_label}` is not
  affected.

## [0.21.4] - 2026-12-31

**Changed by default: a direct conversation with no message and no call is no
longer shown to anybody, its creator included.** No migration, no setting, no
data cleaning.

### Upgrade

1. **What people see.** Opening a chat with somebody no longer puts an empty
   conversation on either list. It is on no list (`?left=true` included), search,
   unread filter or inbox stream. The first message or call puts it on both, and
   both inboxes get the `chat.inbox` signal then. For a person who has left it
   the rules of leaving hold as before.
2. **Empty conversations that exist today disappear from the lists** on upgrade.
   Nothing is deleted: writing to the same person again opens the same one.
3. **By id nothing changes.** Creating still answers 201 with the conversation
   (the same one again for the same people and subject), and
   `GET /conversations/<id>`, messages, attachments, markers,
   `chat.conversation_participants` and `chat.conversation.created` work as
   before.
4. **A host that reads the list to find a new conversation** takes its id from
   the answer to the create, or from `chat.conversation.created`, and opens it by
   id. A host that announces a new conversation to people from
   `chat.conversation.created` should wait for the first `chat.message` that is
   not a line of this library (`stapel_chat.listing.LIBRARY_LINE_MARKERS`;
   leaving an empty conversation emits one). A host with a list of its own puts
   its queryset through `stapel_chat.listing.listed`.
5. **What counts.** Any message row, a deleted message's among them (deleting
   every message leaves it listed; a host that removes the rows themselves takes
   it off), and any system line a host or a sibling service posts, a
   call's among them. A call is on the list once its service posts its line. The
   lines this library writes by itself (`chat.participant.left` and the others
   in `stapel_chat.listing.LIBRARY_LINE_MARKERS`) do not count.
6. **Direct conversations only.** Groups, rooms and support threads are listed
   as before, with two participants too. A host that opens a conversation of its
   own as `direct` with a subject gets this rule for it as well.

### Also

- `docs/wire.json` lists close code 4504 `unanswered`, kept for a later
  stapel-realtime. No released version sends it.

## [0.21.3] - 2026-12-30

Patch: additive. **`chat.message` says who the message is for.** No migration, no
new setting, the pushes are unchanged.

A host that sends its own notification about a chat message reads three new
fields of the event:

- `mention_ids`: the users the message named (`null` on the copy a move posts:
  not stored);
- `reply_to_sender_id`: the author of the message replied to;
- `push_candidate_ids`: chat pushes nobody outside this list. Somebody in it may
  still get nothing, and a category switched off or quiet hours are known to
  stapel-notifications only, so do not read it as "a push will arrive"
  (MODULE.md, *Who a message is for*).

`stapel_chat.notify.message_recipients` and `notification_type` are documented
extension points (MODULE.md §13): they answer for the moment of the call, not
for whom chat pushed.

An event written before 0.21.3 has none of them. Sending costs one more query for
a reply and one in a direct thread with `DIRECT_MESSAGE_PUSH` on.

## [0.21.2] - 2026-12-29

Patch. **Attachments: a sender attaches their own files, and links of private files
work with stapel-cdn 0.37.** No migration, no new setting.

### Upgrade

1. **Install 0.21.2 before stapel-cdn 0.37.** It works with stapel-cdn 0.33.0 to 0.36.2
   and with 0.37. Earlier versions of chat get no links for voice messages and
   documents from 0.37.
2. **With a stapel-cdn, chat has to reach its `cdn.ownership`** unless
   `ATTACHMENT_METADATA` is `"client"`. stapel-cdn has it from 0.31.0. In one process it is
   there; over http it needs a route like the one of `cdn.describe_many`. While it is
   missing or does not answer, a message with an image, video, voice note or document is
   refused with 503, and stored ones are shown without links. So raise a stapel-cdn
   before 0.31.0 first.
   - **A host without a stapel-cdn changes nothing:** sends work as before, and
     attachments have no links, as before. Chat takes a host for one when `cdn.ownership`,
     `cdn.describe` and `cdn.describe_many` are neither registered in the process nor
     matched by `STAPEL_COMM["FUNCTION_ROUTES"]`.
   - **Over a bus (`nats`) or a custom transport** chat cannot see whether there is a
     stapel-cdn and takes it that there is one. Such a host without a stapel-cdn sets
     `ATTACHMENT_METADATA = "client"`.
   - `manage.py check` says which of the two cases a host is in (`stapel_chat.W006`, a
     Warning as before; not over a bus).
3. **A client has to handle two answers to a send with attachments:**
   - `403 error.403.chat_attachment_not_owned` (socket `attachment_not_owned`) now also
     for images, GIFs and videos: the file has to be uploaded by the sender, or be shared
     in this conversation by the person who uploaded it. To forward a file from another
     conversation, upload it again.
     **With `DEDUP_SCOPE = "global"` in stapel-cdn before 0.37** (the default is
     `"owner"`) equal files have one uploader, the first one, and uploading again does not
     change that: anybody else gets this 403, for images now too. Set `"owner"` before
     installing 0.21.2.
     Their earlier voice messages and documents have a link again once that person has
     uploaded the same file again.
   - The same 403 applies to attachment types a host registers with `"media": True`.
     Files meant for everybody, a sticker pack for example, are uploaded without an
     uploader and need stapel-cdn 0.37; before it only the uploader can send them.
   - `503 error.503.chat_attachment_unavailable` (socket `unavailable`) when the CDN does
     not answer. Nothing was stored; the same send can be repeated.
4. **A client has to handle an attachment without a link:** `variants` empty, `href`
   `null`, `meta_reason: "not_authorized"`. The message and the stored facts of the
   attachment (type, name, duration) are there.
5. Code that calls `services.post_message` with a sender and attachments can now get
   `attachments.AttachmentCheckUnavailable`. A file that the host itself puts into a
   conversation goes on a system line (`sender=None, kind="system"`).

### Changed

- A ref that is already in the conversation may be attached again when its uploader posted
  it there and the sender can read that message: it is not deleted, not hidden, and not
  before the sender's own cleared mark.
- A public file without an uploader may be attached when the CDN says that it is shared
  (`shared` in `cdn.ownership`, stapel-cdn 0.37). Earlier versions do not say so, and
  the file is refused.
- A read hands out the link of a private file when the author of the message uploaded it,
  when its uploader posted it in the same conversation, or when it is on a system line.
  This holds for stored messages too. A quote of a private file loses its link when the
  uploader's own message is deleted.
- Reading a page with attachments asks `cdn.ownership` once more than before, and further
  times only for private files whose uploader is not the author. The answers are kept for
  `ATTACHMENT_URL_CACHE_S`.
- `attachments.ownership_unverified_total()` counts the sends that were refused because
  the CDN did not answer. Sends of a host without a stapel-cdn are no longer counted.

### Known limits

- With `ATTACHMENT_METADATA = "client"`, and without a stapel-cdn, nothing is asked, as
  before.
- Attachment types that a host registers with `"media": False` are not CDN files and are
  not asked about.
- A private file that a service uploaded without an uploader has a link on a system line
  only.

## [0.21.1] - 2026-12-25

Inbox search and the last line of a conversation. No migration.

### Upgrade

- **`?search=` on the conversation list also matches the conversation's title.**
  A query can return rows it did not return before. Which conversations the
  caller may list is unchanged.
- **A deleted system line is no longer the last message of a conversation.**
  `last_message` is the newest message that is not one, or `null` when there is
  none. A client that special-cased `preview_reason: "deleted"` on system rows
  keeps working.
- **The realtime `inbox` signal still carries the changed message.** A client
  that patches list rows from it should refetch the row after a retraction.

### Fixed

- A conversation, a room with no subject included, is found by its own title.
- The inbox row, `?search=` on the last line and the single-conversation read
  skip deleted system lines. A deleted message somebody wrote is still the last
  line and reads as deleted. For a reader cut off from a group, whose
  `updated_at` and list position come from the last message they still have,
  both now come from the message before the deleted line.

## [0.21.0] - 2026-12-24

Bus events name a message and no longer repeat it. No migration. REST and the
sockets are unchanged.

### Upgrade

- **`chat.message` and `chat.message.edited` no longer carry `body`,
  `reply_preview`, `attachments`, `client_msg_id`, `hidden_by` or `hide_reason`,
  and `chat.message.hidden` no longer carries `reason`.** A subscriber that reads
  one of them must be changed before the upgrade, or run with the setting below.
- **What they carry instead.** `chat.message` and `chat.message.edited`: the ids
  (`message_id`, `conversation_id`, `sender_id`, `reply_to`, `moved_from`,
  `moved_to`), `conversation_kind`, `scope_key`, `kind`, `seq`, `rev_seq`, the
  state and its times (`edited`, `deleted`, `hidden`, each with its `_at`,
  `created_at`), and two new keys: **`has_attachments`** (bool) and
  **`attachment_count`** (int). `chat.message.hidden`: `reason_code`, a verdict's
  code, `""` when a moderator hid the message by hand. **A verdict's code that does
  not match `[a-z0-9][a-z0-9_.-]{0,63}` (`SPAM`, say) goes out as `""` too.**
- **Read the message by id, for the person you act for.** The new Function
  `chat.message_for_user` takes `{message_id, user_id}` and answers
  `{status, message}`. `status` is `ok`, `deleted`, `hidden`, `cleared`,
  `not_participant`, `not_found` or `unavailable`; `message` is null unless it is
  `ok`, and then holds the keys the event used to have (`body`, `attachments`, …)
  and `conversation_title`. Only `unavailable` is worth a retry:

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

  Where chat runs in another process, its Functions must be routed there.
- **More time: `STAPEL_CHAT["EVENTS_CARRY_CONTENT"] = True`** (or the environment
  variable) puts the removed keys back beside the new ones. Off by default. While
  it is on, `manage.py check` warns (`stapel_chat.W020`): deleted, hidden and
  erased text then stays wherever the events are stored.
- **stapel-webhooks: subscriptions to `chat.message`, `chat.message.edited` and
  `chat.message.hidden` deliver the new shape.** Rewrite a `payload_filter` that
  names a removed key: a comparison with it no longer matches, a negated one
  (`$not`, `$ne`, `$exists: false`) now matches every event. The receiver outside
  gets ids; what may be read with them is REST's to decide.
- **stapel-analytics: a `COMM_BRIDGE` entry gets the new shape** as well. One with
  neither `props` nor a `mapper` stores every scalar key of the event: the
  message text (`body`) until now, ids and counts from now on.
- **System lines too:** the marker (`chat.support.resolved`,
  `video.call.ended:188`) was the `body`. Read it by id.
- **An erased account and a removed conversation now emit events.** Subscribers
  get `chat.message.deleted` for every message an erasure or a cascade takes: an
  event per message, so erasing an account that wrote many sends as many. There is
  a new Action, `chat.conversation.deleted`. Drop copies by `message_id`, and be
  idempotent by it: a deletion is announced **at least once** (Known limits).

### Added

- The comm Function `chat.message_for_user` (`services.message_for_user`).
- `chat.message.deleted` where nothing was emitted before: every message of an
  erased account, the other person's messages when the last erasure removes a
  direct thread, and messages or conversations deleted in the admin or by host
  code. Emitted in the transaction of the delete; a repeated erasure emits none.
- `chat.conversation.deleted`. After `user.merged` folds two threads,
  `merged_into` names the one the messages moved to.
- `EVENTS_CARRY_CONTENT` and the check `stapel_chat.W020`.
- `services.hide_message(reason_code=…)`: a code that goes out with the event.
  `reason` is stored for the moderators and stays here.

### Fixed

- An erasure interrupted between removing the person from their direct threads and
  deleting those threads left them behind, with the other person's messages, and
  no later delivery found them. Both now commit together.

### Compatibility

- `docs/errors.json` gains two codes of stapel-core 0.108.0:
  `error.400.expected_account_invalid` and `error.409.account_mismatch`. The
  package's range for stapel-core is unchanged.

### Known limits

- **Events emitted before the upgrade keep the text.** Chat cannot reach them:
  they are in stapel-core's outbox table, in the broker and in the stores of
  subscribers. stapel-webhooks removes deliveries by its retention
  (`SUCCEEDED_RETENTION_DAYS`, `DEAD_RETENTION_DAYS`) where its purge is
  scheduled, and the broker by its own. **The outbox has no retention of its own**
  (stapel-core 0.108.0): a dispatched row stays until an operator deletes it. Rows
  of one message are found by text, without an index: `topic` starting with
  `chat.message` and `event_json` containing the message id. Rows that are not
  dispatched yet are delivered in the old shape.
- Messages erased with an account before this version sent no event. In chat they
  are tombstones without a sender: `Message.objects.filter(kind="text",
  sender=None, deleted_at__isnull=False)`. Direct threads an earlier erasure
  removed left no row at all. A store that kept copies has to be checked against
  chat once: by whether the message id is still there and not a tombstone.
- **Notifications still carry a preview.** Where `NOTIFICATION_TYPES` names a type,
  the request chat sends to stapel-notifications holds the first characters of
  the message, the sender's name and the title, and is stored there. All types are
  off by default.
- `chat.conversation.updated` still carries a room's title and description, before
  and after.
- The id events ask a subscriber to drop its copies; nothing makes it. Neither
  stapel-webhooks nor stapel-analytics acts on them today.
- A delete that bypasses the ORM's signals (raw SQL, `_raw_delete`) emits nothing.
- **A deletion may be announced twice**: an operator deleting a conversation while
  an author deletes a message in it sends `chat.message.deleted` for that message
  from both.
- **Attachment keys still travel on stapel-core's bus topic
  `stapel.cdn.ref-sync`**, which tells the CDN what a message holds. Keys only: no
  names, URLs or text. Unchanged from 0.20.0.
- **Direct threads an interrupted erasure left behind on 0.20.0 or earlier are not
  repaired by the upgrade.** They are among the direct threads with fewer than two
  participants: `Conversation.objects.filter(kind="direct").annotate(
  n=Count("participants")).filter(n__lt=2)`.

## [0.20.0] - 2026-12-24

Where a project has workspaces, people meet in a chat only when they share one,
and both transports ask the same questions. Migrations 0014 (five nullable
columns) and 0015 (an index).

### Upgrade

- **A fleet that reaches stapel-workspaces over a bus is NOT covered until it
  sets `WORKSPACE_BOUNDARY=required`.** `auto` (the default) turns the rule on
  where the package is installed in the process or routed over http; over `nats`
  or a custom transport it cannot tell, stays off and warns
  (`stapel_chat.W014`). A fleet without workspaces sets `off`.
- **The default `DIRECT_MESSAGE_AUTHORIZER` asks for a shared active
  workspace** wherever the boundary is on: opening or writing a direct thread
  and creating a group answer 403 `error.403.chat_workspace_boundary` without
  one, and 503 `error.503.chat_workspaces_unavailable` when nobody can say.
  Needs stapel-workspaces >= 0.42.0. Projects without workspaces see no change.
- **An authorizer of your own decides direct threads as before, and only them.**
  In a project with workspaces, groups, mentions and presence follow the
  boundary whatever the authorizer is; creating a group asks both. `required`
  with an authorizer other than the default warns (`stapel_chat.W018`).
- **`allow_any` no longer opens groups.** A host that set it to open everything
  must set `WORKSPACE_BOUNDARY=off`. `allow_any` with the boundary on warns
  (`stapel_chat.W018`); `off` warns where there are workspaces
  (`stapel_chat.W015`).
- **Support customers no longer see operators online**, nor operators them,
  where the boundary is on and they share no workspace.
- **A group whose owner is active in no workspace is read-only** until they are
  back or `chat_transfer_group_ownership` names another owner. A system line
  stored meanwhile is shown once an owner answers. Nobody deletes or hides a
  message there either. The audit counts these.
- **Groups made before this version have no stored owner. Give them one BEFORE
  the rule is on** (step 5 below): one command seats the earliest participant of
  each. A group nobody seated is read-only for everybody once the rule is on:
  its history stays, nobody writes, and system lines wait unseen. It works again
  as soon as an operator names an owner. `auto` turns the rule on by itself where
  the package is installed in the process, so start with step 1.
- **A room whose subject type is not registered is closed to every reader**: 404
  `error.404.chat_conversation_not_found`, on no list, the socket refused. A
  host that unregistered a type must register it again, with its access policy,
  or accept that those rooms are closed. Nothing is deleted; system lines, the
  admin and erasure still reach them. The audit counts them.
- **A project with workspaces that uses support must set
  `SUPPORT_WORKSPACE_ID`**, or its threads stay unclaimed (`stapel_chat.W016`).
  Customers write either way. A `SCOPE_PROVIDER` with its own `can_operate` is
  not affected.
- **Threads that already cross workspaces** stay readable and are not deleted.
  Nobody writes into such a direct thread; in a group, a participant who shares
  no workspace with its owner keeps the history up to that moment and the rest
  go on. `manage.py chat_audit_workspace_boundary [--verbose]` counts them.
- **Run the audit before the rule is on.** In this order:
  1. Set `WORKSPACE_BOUNDARY=off`.
  2. `manage.py migrate`. 0014 adds nullable columns: a brief exclusive lock on
     the conversation and participant tables, no rewrite, no scan, no lock on
     the users table (there is no foreign key constraint). 0015 builds one
     index, on PostgreSQL `CONCURRENTLY`, while people write. If it is
     interrupted, run `migrate` again.
  3. Roll the code out. Old and new processes may run side by side while the
     boundary is off: old code neither reads nor needs the columns.
  4. `manage.py chat_audit_workspace_boundary --verbose`. A group made before
     this version is listed under "groups without a derivable owner" with its
     earliest participant, usually who made it.
  5. When no old process is left (old code creates groups without an owner),
     `manage.py chat_transfer_group_ownership --all-unowned --earliest`, a dry
     run; with `--apply` it writes. It can be repeated. It lists what it skips: a
     group whose earliest participant is in no workspace, has no single earliest
     one, or had an owner who is gone. Those stay read-only under the rule until
     `--conversation ID --owner USER_ID --apply` names one. Run the audit again:
     it now compares the participants with the owners.
  6. Set `WORKSPACE_BOUNDARY=required`. Removing `off` leaves `auto`, which stays off
     over a bus.
- **`CHAT_KINDS` applies to threads that exist.** An explicit thread of a
  dropped kind is read-only: 403 `error.403.chat_kind_disabled`, socket
  `kind_disabled`. `DISABLED_KINDS_READABLE=False` hides its history too. Rooms
  are exempt. To keep a room readable and take no more messages, close it; to
  take it off the lists, hide it. Unregistering its subject type closes it to
  every reader (above).
- **The conversation socket asks `SCOPE_PROVIDER.filter`**, with the handshake
  as the request, on connect and before every write. A provider that reads its
  scope from a header browsers cannot send there must implement
  `is_scope_member`. The inbox frames and pushes of a direct thread or a group are
  asked about the same way, per recipient, without a header: whoever left the
  conversation's scope gets no more of them.
- **A header-scoped provider WITHOUT `is_scope_member` loses all three for
  everybody**, whatever `WORKSPACE_BOUNDARY` is: the conversation sockets are
  refused, and no inbox frame and no push of a direct thread or a group reaches
  anybody, members of the scope included. 0.19.1 delivered them. Implement the
  method before the upgrade; `manage.py check` warns (`stapel_chat.W019`).
- **Conversations with an empty `scope_key` under a provider that has scopes.**
  Where the provider refuses a request without its header, or `filter` answers
  nothing, their sockets, inbox frames and pushes are closed to everybody, unless
  `is_scope_member` admits somebody to the empty scope. Where
  `resolve` answers `""` then and `filter` lets that through, all three stay open,
  as in 0.19.1, also to somebody who has left the scope. Either way, give them
  their scope with `chat_set_scope_key` (command lines below), and pass
  `scope_key` to `create_direct` and `create_group`.
- **Command lines.** Both are dry runs until `--apply`, and can be repeated:

  ```
  python manage.py chat_audit_workspace_boundary --verbose

  # One scope for every conversation without one. KEY is what your
  # SCOPE_PROVIDER.resolve returns.
  python manage.py chat_set_scope_key --to KEY --all
  python manage.py chat_set_scope_key --to KEY --all --apply
  # With several scopes, name the conversations of each:
  python manage.py chat_set_scope_key --to KEY --conversation ID ID --apply

  # An owner for every group made before this version (step 5 above).
  python manage.py chat_transfer_group_ownership --all-unowned --earliest
  python manage.py chat_transfer_group_ownership --all-unowned --earliest --apply
  ```

  `chat_set_scope_key` lists and skips a direct thread whose two people already
  have one in that scope, and a room about a subject the scope already has one
  about. It merges nothing. **`--all` puts EVERY conversation without a scope,
  support threads and rooms included, into that one scope.** A room is read by the
  members of the scope it is in, so moving it changes who reads it. No event is
  emitted; open sockets are asked again within `AUTHORIZE_CACHE_S` (30 s by
  default).
- **Rolling back: the code first, then the schema.** The old code runs on the new
  columns; the new code does not run without them. When no new process is left,
  `manage.py migrate chat 0013` drops the columns, and with them the owners and
  the cut-offs. Leaving them in place is safe too. The old code has no workspace
  boundary: whoever was cut off reads everything again.
- **Push links.** The default stays `/chat/<conversation>?message=<id>`. Where
  the project declares `SUBJECT_TYPES`, set `PUSH_URL_BUILDER` to open the
  subject's own screen (`stapel_chat.W017`).

### Added

- `WORKSPACE_BOUNDARY`, `WORKSPACE_TIMEOUT_S`, `SUPPORT_WORKSPACE_ID`,
  `DISABLED_KINDS_READABLE`; capabilities `workspace_boundary` and
  `disabled_kinds_readable`. MODULE.md §9b.
- `Conversation.owner`, and a cut-off position on the participant row that
  bounds every read of a participant outside the owner's workspaces. Kick reason
  `workspace_boundary`.
- A mention or reply in a room notifies only people who share a workspace with
  the author; presence is told only to them.
- System checks `E027`–`E029` and `W014`–`W019`.
- `chat_audit_workspace_boundary`, read-only: threads the rule separates, groups
  without an owner or with a derived one, rooms of unregistered types, threads of
  disabled kinds and conversations with an empty `scope_key`.
- `chat_set_scope_key` (a dry run without `--apply`) sets the scope of
  conversations that exist, and the key a direct thread or a room is found by.
- `services.transfer_group_ownership` and `chat_transfer_group_ownership` (a dry
  run without `--apply`): make another participant a group's owner.
  `services.readmit_participant` and the command's `--readmit` lift a confirmed
  cut-off, which a change of owner leaves to an operator. `--all-unowned
  --earliest` seats every group made before an owner was stored.
- `services.retract_system_message(message)`: the server withdraws its own system
  line for everyone, with the outcome of a deletion. In-process only.

### Changed

- `chat.conversation_participants` leaves out participants a group no longer
  reaches, and fails instead of answering a short list when nobody can say.
- Presence is told only within a shared workspace in rooms and support threads
  too. A stream has one frame for everybody, so a room with somebody outside on
  it gets none; REST answers each reader.
- Deleting a message can answer 403 or 503, as sending does.

### Known limits

- No HTTP route transfers a group to another owner or removes a participant.
- A group whose people share a different workspace each with the owner costs one
  question per workspace remembered. Where those together take longer than
  `WORKSPACE_TIMEOUT_S`, writing answers 503 until it is raised; a warning in the
  log names the conversation.
- Blocks still apply to direct threads only.
- Whoever is cut off from a group cannot delete their own messages there, and in
  a read-only group nobody can, nor can a moderator hide one. Export and erasure
  of their data are unaffected.
- Typing and receipts reuse a membership answer for 5 seconds. Whoever comes
  back inside may wait as long to see it.
- **Whoever loses the host's scope while a conversation is open keeps receiving
  its messages, text included, for up to `STAPEL_REALTIME['AUTHORIZE_CACHE_S']`
  (30 s by default)**, until the socket is asked again. What they send is refused
  at once.
- An unknown user id answers with the workspace-boundary code.
- A host whose scope travels in a header closes a kind on the socket with
  `CHAT_KINDS`, not with its `filter`.

## [0.19.1] — 2026-12-23

0.19.0 was tagged but never published: the publish workflow lacked a system
library its tests need. 0.19.1 is the same code; install this one.

## [0.19.0] — 2026-12-23

Direct-message notifications, a rule for who may write to whom, a screen link
on every chat notification, and blocks closing the rest of an existing direct
thread. No migration.

### Upgrade

- **A custom `BLOCK_FUNCTION` that returns `None`, `{}` or `{"blocked": null}`
  is now an outage**: opening a new direct thread, sending and editing in one
  answer 503 until it returns the strict shape, `{"blocked": [[a, b], ...]}`
  with `{"blocked": []}` for nobody. stapel-profiles already returns it.
- **`BLOCK_ENFORCEMENT` over `nats` or a custom transport**: `auto` cannot see
  whether a provider exists there, and a missing one is a 503 on every direct
  message. `manage.py check` now warns (`stapel_chat.W011`) until the host sets
  `required` (a provider is deployed) or `off` (this deployment has no blocks).
- **A host that sets `DIRECT_MESSAGE_AUTHORIZER` gets refusals on groups too.**
  Creating a group asks it once per member (who creates → who is added,
  `context.action == "add"`), and one refused member refuses the whole request
  with `error.403.chat_send_refused`. At the default nothing changes.
- **Creating a group takes at most 50 other people** (`MAX_GROUP_PARTICIPANTS`,
  capabilities `max_group_participants`): a contract change, there was no limit.
  More is 400 `error.400.chat_too_many_participants`, with nothing created. A
  host with larger groups raises the setting. `stapel_chat.E025` for a value
  that is not an integer >= 1.
- **Integer user ids with stapel-profiles in the same process.** Before: that
  provider refuses an id that is not a UUID, and chat answered 503 to every new
  direct thread and direct message. Now: with `BLOCK_ENFORCEMENT` at `auto`
  direct messages work and blocks are not in effect, which `manage.py check`
  (`stapel_chat.W013`) and capabilities (`blocks_enforced: false`) say; with
  `required` it is a boot error (`stapel_chat.E026`). To have blocks, name your
  own `BLOCK_FUNCTION`. Where the provider is another service nothing changes
  but a warning (`stapel_chat.W012`).
- **Clients MUST keep the highest read and delivery marker they have seen.** A
  block, a repaired marker or an erased last message can show a lower one.

### Added

- `DIRECT_MESSAGE_PUSH` (default **off**) with
  `NOTIFICATION_TYPES["direct_message"]`: a message in a direct thread asks for
  a notification to the other participant, one per person and message (mention
  and reply win). Capabilities `direct_message_push`; `stapel_chat.W008` for
  the axis without a type.
- Socket frame `viewing {"active": bool}`: a client says the thread is on
  screen, and that person's direct-message notification is held back for
  `VIEWING_LEASE_S` (default 10; capabilities `viewing_lease_s`, 0 = no
  effect). Clients repeat it every ~4 s, and must send `active: false` when the
  thread leaves the screen, the app is hidden or the device locks. That frame,
  the end of the connection or the lease running out ends it, for that
  connection only. A client that never sends it always gets the
  push, and so does everybody where no cache is shared between processes
  (`stapel_chat.W010`) or the cache is down. `stapel_chat.E024` for a bad
  value.
- `DIRECT_MESSAGE_AUTHORIZER` (default: everybody): a function deciding who may
  open a direct thread with whom, write into one, and put whom into a group
  (MODULE.md §9a). Only `True` allows; refused as `error.403.chat_send_refused` / `send_refused`.
  `stapel_chat.E023` when unusable, `stapel_chat.W009` when the push is on
  with the default.
- Notification variables `sender_name`, `attachment_type` and
  `attachment_count` for mentions, replies and direct messages, so a template
  can word a message that is only attachments (MODULE.md §13 lists all).
- `push_url` on every chat notification (`data.url` on the device), built by
  `PUSH_URL_BUILDER`; `object_type` / `object_id` naming the conversation.
- Enums in the schema, same values on the wire: conversation kind
  (`ConversationResponse`, `CreateConversationRequest`, capabilities
  `chat_kinds`), message kind (`MessageResponse`, `LastMessageResponse`),
  `membership` (`ConversationResponse`, `CreateConversationRequest`) and
  `ParticipantResponse.role`. `support_status` stays a string.

### Changed

- **Existing `mention`, `reply` and `new_topic` notifications now carry
  `push_url`**, which stapel-notifications prefers over the type's own `link`.
  To keep routing by `link`, set `PUSH_URL_BUILDER` to `""` or `None`.
- With a block provider reachable, these now ask it once each, with
  `DIRECT_MESSAGE_PUSH` off too: a conversation list page or conversation read
  that holds a direct thread, a typing signal and a read / delivery marker move
  in a direct thread, and a socket connect or disconnect that flips presence.
  Each waits at most `BLOCK_TIMEOUT_S`, and a provider that fails withholds the
  signal rather than failing the request.
- Opening a direct thread with, or creating a group containing, a user id that
  does not exist or is not an id answers 403 `error.403.chat_send_refused`
  instead of a server error, and creates nothing. Ids are compared as ids: your
  own in another spelling is the usual 400 `error.400.chat_invalid_direct`.
- Read and delivery markers stop at the conversation's `last_seq`: a larger
  `upto_seq` is stored and broadcast as `last_seq`. A larger one stored by an
  earlier version keeps that person's unread count at 0 until their next read
  mark, which repairs it; REST shows it as `last_seq` meanwhile.

### Security

- Edits, typing, presence, and read and delivery receipts no longer cross a
  block in an existing direct thread. An edit is refused as a send is (REST
  403 / 503, socket `send_refused` / `unavailable`); the other party reads as
  offline, with both markers frozen at their own last message. Typing, presence
  and live receipts are also withheld while the block store cannot answer; the
  REST markers are then the true ones. Blocks apply to direct
  threads only; group conversations do not consult them.
- Creating a group no longer tells an existing user id from an unknown one
  where `DIRECT_MESSAGE_AUTHORIZER` refuses strangers.
- A client can no longer store or broadcast a read or delivery marker past the
  end of a thread.

### Known limitations

- A user model with a text primary key holding ids that are not UUIDs is not
  recognised at boot: with stapel-profiles every direct message there answers
  503. Such a host names its own `BLOCK_FUNCTION` or sets `off`.
- Blocks apply to direct threads only; group conversations do not consult them.
  Creating a group with a person, and writing in a shared group, are not
  refused by a block.
- The last marker shown is not stored, so the value the server shows is not
  fully monotonic (see Upgrade).
- A client that dies silently, without `active: false` or a close the server
  sees, suppresses a direct-message push for at most 10 s (`VIEWING_LEASE_S`)
  after its last signal. A message sent in that time is not pushed later; it
  stays unread in the inbox.
- Several messages in one thread arrive as separate notifications until the
  notifications library gains a collapse key.

### Tests

- The default `BLOCK_FUNCTION` is tested against stapel-profiles itself, now in
  the `test` extra.
- With `STAPEL_TEST_DATABASE_URL` set, a PostgreSQL-only test (marker
  `postgres`) that skips fails the run, as in stapel-core, and one that is
  deselected stops it; the CI `postgres` job sets the variable.

### Removed — breaking for anyone calling the command

- `manage.py chat_backfill_cdn_refs`, deprecated in 0.18.0. Use stapel-core's
  `manage.py cdn_claims_sync --model chat.Message` (same `--limit` and
  `--dry-run`).

## [0.18.0] — 2026-12-16

Media claims by construction. **Breaking for deployments** (core floor, one
migration, upgrade procedure below); the HTTP, socket and event contracts are
unchanged (`docs/schema.json` does not move — the react pair has nothing to
read).

### Changed — `Message.attachments` owns its CDN claim

- `Message.attachments` is a `CdnRefListField(item_key="key")` (stapel-core
  0.105) and `Message.cdn_claim` declares the frozen key
  `chat/message/<uuid>` (the key 0.9.2–0.17.x wrote, so existing claims stay
  valid) with `live = deleted_at is None`. Every write claims or releases on
  commit — send, tombstone, erasure, move, a conversation cascade, any
  `save()`, queryset delete or `bulk_create` — and a rolled-back write
  publishes nothing.
- Removed the hand-rolled mechanism: `services._message_cdn_refs`,
  `_sync_message_cdn_refs`, `_schedule_message_cdn_ref_sync`,
  `_delete_conversation_row`, `CDN_SERVICE` / `CDN_ENTITY_TYPE` and
  `cdn_refs_backfill.py`. Seven call sites no longer publish anything.
- A save re-asserts the full claimed set (`old = stored − new`, `new` = the
  whole set) instead of publishing only a moved set: racing writers cannot
  leave a held ref unclaimed. A save that does not write `attachments` /
  `deleted_at` publishes nothing.
- Only hash-shaped values (`<kind>/<64 hex>`, what stapel-cdn issues) are
  claimed. A non-CDN string in `key` was claimed before and answered
  `unresolved` by the CDN; it is now ignored.
- Erasure tombstones are written with `save()`, the URL-strip pass with
  `stapel_core.django.cdn.claims.update`. A bare `QuerySet.update()` of
  `attachments` / `deleted_at` now raises `UntrackedCdnRefWrite`.

### Deprecated — `manage.py chat_backfill_cdn_refs`

A thin alias of stapel-core's `manage.py cdn_claims_sync --model chat.Message`
(additive, idempotent, measured `added` / `unresolved`); prints a deprecation
line, removed in 0.19.0. `--limit` now bounds rows scanned, not rows with
refs.

### Migration

`0013_cdn_ref_fields`: one `AlterField`, no DDL (`sqlmigrate chat 0013` is
`-- (no-op)` on PostgreSQL).

### Floors

`stapel-core>=0.105.0,<1.0`; test extra `stapel-cdn>=0.33.0,<1.0`;
`cdn_claim_proof = "require"` in the pytest config.

### Tests

- `tests/test_cdn_claims.py` (new) runs the real CDN sweep a TTL plus an hour
  ahead: a photo sent over HTTP survives; clear keeps it; delete, GDPR
  erasure and the dead-direct cascade reap it; `cdn_claims_sync` restores a
  lost claim and reports `added: 0` on the second run; the key is pinned.
  A move hands the claim to the copy (`tests/test_moderation_hardening.py`).
  Against 0.17.0 the key and reconcile proofs are red; the survival paths
  were already correct by hand and stay green — the behaviour is preserved.
- `tests/test_cdn_refs.py` stays the regression net, with hash-shaped refs and
  the removed private helpers replaced by the public write paths.

### Upgrade

1. Pause the CDN sweep (beat entry, or `STAPEL_CDN["UNCLAIMED_TTL_HOURS"]`
   far above the oldest at-risk upload).
2. Deploy 0.18.0 and migrate.
3. `python manage.py cdn_claims_sync --model chat.Message`.
4. Run it again: it must report `added: 0`.
5. Restore the sweep.

## [0.17.0] — 2026-12-10

Minor, additive: a new nullable field on every message, a new read and a
capabilities endpoint. No migration, no setting.

### Added — `reply_preview`: the quote a reply draws

- `MessageResponse.reply_preview` (REST), `reply_preview` on the socket's
  message payload (`docs/wire.json` `$defs/reply_preview`) and on the
  `chat.message` / `chat.message.edited` Actions — the same object on all
  three: `{id, seq, kind, sender_id, state, text, attachment_types,
  attachment_count, thumbnail}`. `reply_to` is unchanged beside it.
- `state` is `live` / `deleted` / `hidden` / `moved` (`models.ReplyState`).
  Only `live` carries `text` (the inbox line's rule: one plain line, at most
  140 characters), the attachment marks (the inbox line's
  `attachment_types` / `attachment_count`) and `thumbnail`: the first image,
  GIF or video attachment in the `AttachmentResponse` shape, reference form
  (`preview_b64`, `aspect`, `href`; no signed URL, no CDN call).
- Computed from the original at every read, never stored: a quote of a
  message deleted, hidden or moved later says so on the next read. A HIDDEN
  original is drawn `hidden` with nothing for every reader, its author and
  the scope's moderators included (the inbox line's rule); they read it whole
  by id, as before over REST.
- `null` when `reply_to` is null, when the reply itself is a tombstone or
  hidden from the reader, and, over REST and on a socket replay, when the
  original is at or before the reader's own `cleared_at`.
- History pages and replays load originals with `select_related`: no query
  per reply.

### Added — `GET /conversations/{id}/messages/{message_id}`

- One message by id, under the history's own rules (read gate, cleared mark,
  hidden-message rule, tombstones). An id of another conversation is
  `404 error.404.chat_message_not_found`, as for an unknown one.

### Added — `GET /chat/api/v1/capabilities`

- Any signed-in user (no conversation needed); anonymous callers get the
  module's usual unauthenticated answer. The client-facing axes with
  this deployment's values, read at request time (`ChatCapabilitiesResponse`:
  `chat_kinds`, `attachments`, `location_attachments`, `attachment_types[]`
  `{name, preview_kind, media, point, fields[]}`, `attachment_metadata`,
  `max_attachments`, `max_preview_b64_bytes`, `max_body_length`,
  `edit_window_s`, `activity_states[]` `{name, ttl_s}`, `subject_types[]`,
  `moderation_target_type`). A client no longer needs a host-passed flag to
  know whether `LOCATION_ATTACHMENTS` is on. Server-only axes (timeouts, the
  block provider) are not served.

### Documented — the window around a message

- `GET …/messages?anchor=<seq>&direction=center` opens the history around a
  message; the `seq` comes from `reply_preview.seq` or from the by-id read.
  The history's `anchor` and `direction` parameters say so in
  `docs/schema.json`.

## [0.16.0] — 2026-12-10

Minor: an additive wire change and a new setting, off by default. No
migration. `AttachmentResponse.key` becomes nullable, so a typed client
regenerated from `docs/schema.json` must handle `key: null`.

### Added — a shared location attachment

- `STAPEL_CHAT["LOCATION_ATTACHMENTS"]` (bool, default `False`) adds the
  builtin attachment type `location`: a map point, not a file. A project
  turns it on; `ATTACHMENT_TYPES = {"location": None}` still removes it.
  The axis is in `docs/capabilities.json` (group `chat.attachments`).
- Wire shape, the same on REST (`AttachmentResponse`), the socket frame and
  the `chat.message` / `chat.message.edited` Actions: `type: "location"`,
  `key: null`, `href: null`, `lat` (number, -90..90) and `lon` (number,
  -180..180) required, `accuracy_radius_m` (number >= 0, metres) and `title`
  (string, at most 200 characters, trimmed, blank is null) optional,
  `meta_status: "ok"`. `lat` / `lon` are stapel-geo's names for the same
  numbers. Every other `AttachmentResponse` field is null for it, and the
  four new fields are null on every other type.
- A non-number, non-finite or out-of-range coordinate, a negative accuracy,
  an over-long title or a `key` on a location answer
  `400 error.400.chat_invalid_attachment` (socket `invalid_attachment`). Any
  other key the sender adds is dropped. With the axis off a location is
  `400 error.400.chat_unknown_attachment_type`.
- The request side: `SendMessageRequest.attachments[]` in `docs/schema.json`
  and the socket `send` payload in `docs/wire.json` take one of three shapes
  (`oneOf`): `KeyedAttachmentInput` (`key` + `type`, open; `type` is never
  `location`), `LocationAttachmentInput` (`type: "location"`, `lat`, `lon`
  required, `accuracy_radius_m` and `title` optional and nullable, no other
  keys) and the bare ref string. Both artifacts are built from one
  declaration, `wire.attachment_input_schema`.
- A host may register its own point type with `"point": True` in its
  registry spec and gets the same validation.
- The inbox row's `last_message.attachment_types` names it `location`; the
  ownership check, `cdn.describe_many` and the CDN ref claim skip it, and
  `chat.moderation_content` lists no media entry for it.

### Changed

- The `ATTACHMENT_TYPES` capability said a product could add "stickers,
  locations or contact cards" in configuration. Only file kinds can be added
  that way: every non-point attachment needs a CDN key, and REST returns only
  the fields `AttachmentResponse` declares. The text now says so.
- `href` is set by this module on every attachment it serves and is `null`
  for a type with no CDN object; a stored or client-sent `href` on such a
  type is no longer passed through. The socket frame now always carries
  `href`, as `docs/wire.json` requires.
- `docs/wire.json` declares `key`, `type`, `href` and the four point fields
  on the attachment item.

## [0.15.4] — 2026-12-09

Patch. No migration, no new setting, no wire change.

### Fixed — an attachment sent before the CDN finished with it stays pending

- A voice note sent within a second of its upload was described while the
  CDN's worker had not measured it yet (`meta_status: "missing"`,
  `meta_reason: "not_generated"`, `duration_ms: null`, no waveform). That
  answer was cached for `ATTACHMENT_URL_CACHE_S` (60 s), so the live frame,
  the history page and every other read in that window kept serving it after
  the CDN had the duration and the waveform.
- A snapshot whose `meta_reason` is still pending
  (`attachments.PENDING_REASONS`, the CDN's `not_generated`) is now cached
  for `min(ATTACHMENT_URL_CACHE_S, attachments.PENDING_CACHE_S)` = 3 s, then
  described again in the batched `cdn.describe_many` call that already runs
  for uncached refs. Readers inside that window share one describe per ref,
  so a busy thread does not turn a pending attachment into one CDN call per
  read. Settled snapshots are cached for the full TTL as before. Images
  whose preview pass is still queued follow the same rule.
- `meta_reason: null` from the CDN now overwrites the reason stored on the
  attachment. The defect was wider than pending media: every media
  attachment described at send time stored the placeholder
  `meta_reason: "not_described"` beside the CDN's `meta_status: "ok"`, and a
  pending one kept `"not_generated"` beside `ok` once the CDN had settled.
  New rows store `null`.
- Rows written before 0.15.4 still hold those values. Reads that ask the CDN
  overwrite them. The paths that make no CDN call — `stored_attachments`
  (the `chat.message` Action) and `ATTACHMENT_METADATA = "client"` — now
  serve `meta_reason: null` whenever `meta_status` is `ok`; the stored row is
  not rewritten.
- Nothing is pushed when the CDN finishes. A client holding an attachment
  with `meta_reason: "not_generated"` reads the message again with a
  backoff (for example after 1, 2, 4 and 8 s) and stops after about 60 s;
  an attachment still pending then is drawn from its placeholder until the
  next ordinary read. Do not poll without a ceiling.
- `tests/test_attachment_settles.py` walks upload, send, the CDN worker and
  the read against the real stapel-cdn, and bounds the describe calls a
  burst of readers makes.

## [0.15.3] — 2026-12-09

Patch. No migration, no new setting. One route changes how it finds its
conversation; every other route answers as in 0.15.2.

### Fixed — the attachment link opens outside the active scope

- `GET /conversations/{id}/messages/{message_id}/attachments/{index}` (the
  `href` on every attachment) found its conversation through the scope
  provider's `filter(queryset, request)`. A browser opens `href` from
  `<img src>`, `<audio src>` and `<a href>`, which send the session and never
  a header a workspace-aware provider reads to choose the active scope. A
  reader in two or more scopes then got `404` for every conversation outside
  the fallback scope — and for all of them when the provider resolves no
  scope at all.
- The link now finds the conversation by id and admits through the same read
  gate as every other door: the participant row for an explicit thread, scope
  membership and the access policy for a room (asked on every open), then the
  caller's cleared mark, tombstones and hidden messages, unchanged. The
  conversation socket already looked conversations up this way.
- Outside the request's scope an explicit thread (direct, group, support)
  also asks the scope provider `is_scope_member(user, conv.scope_key)`: a
  participant removed from that scope keeps their participant row but no
  longer opens the thread's links. A provider that does not override
  `is_scope_member` (base answer `False`) gets the 0.15.2 answer there.
- Every refusal for a conversation outside the request's scope answers
  `404 chat_conversation_not_found`, the answer for one that does not exist,
  so the link does not disclose conversations in other scopes. That includes
  a scope provider that could not answer (`MandateUnavailable` or any other
  `APIException`): `404` outside the scope, never `503`. Inside the request's
  scope the answers are those of 0.15.2 (`403 chat_not_participant` to a
  non-participant, `503` when the provider is down).

## [0.15.2] — 2026-12-09

Patch. No migration. One opt-in behaviour (scoped subject cards); a host that
does not set it gets byte-for-byte what 0.15.1 does, on the wire and in every
card call. The contract documents say more, and say it in whole sentences.
`docs/wire.json` is unchanged but for its version.

### Added — scoped subject cards (`card_scoped`, opt-in)

- A subject-type policy may set **`card_scoped: True`** (default `False`).
  Its card calls then carry `{keys, scope_key, viewer_id}` — the
  conversation's scope and the requesting user's id (`viewer_id` omitted when
  there is no signed-in reader) — one call per scope on the page instead of
  one per type, so a provider that narrows by room and reader can. This is
  what stapel-posts 0.2.3 `posts.subject_cards` accepts: a host serving
  `post` subjects sets the flag to stop a card leaking a post of another
  scope, or one the reader may not read (MODULE.md §8).
- The flag is opt-in because every other card provider's request schema is
  `additionalProperties: false`: such a type is still asked `{keys}` alone.
  A failed scoped call stays `card_function_failed` with no card, never an
  unnarrowed answer. The inbox search matches titles on the narrowed card.
- `subjects.resolve_cards` takes `(type, key[, scope_key])` tuples and a
  `viewer_id` keyword; `services.subject_cards_for` takes `viewer`, and every
  HTTP path passes the request's user.

### Fixed — the contract

- **Every path parameter is described.** `conversation_id`, `message_id` and
  the attachment `index` had no description anywhere (25 parameters; seven of
  them new in 0.15.0, on `PATCH /conversations/{id}`, `…/hide`, `…/unhide`
  and `…/move`). The description says what the id is resolved through: the
  conversation's read gate (a conversation the caller may not read answers
  404 or 403, never its content; a hidden or closed room stays readable by
  id), and for a message, its conversation only.
- `HideMessageRequest.reason` and `SendMessageRequest.mention_ids` (and
  `SendMessageRequest.attachments`) carry their descriptions; the
  `membership` and `subject` list filters' enums carry one too.
- **Descriptions no longer stop mid-sentence.** stapel-core's DTO docstring
  parser keeps only the first line of an `Attributes:` entry, so 55
  descriptions reached the schema cut off (`state` ended "…Always",
  `access_mode` "…(every scope member),", `can_post` "…False when a", and
  `MessageResponse.hidden` lost who still reads the body). Every wrapped
  entry now opens with a complete statement of its contract.
- Stated explicitly (schema and MODULE.md §11/§12): **the body of a hidden
  message goes to its author and to holders of the moderation capability
  (`ScopeProvider.can_moderate`), over REST only; every other reader gets a
  tombstone** (`body` "", `attachments` [], `hidden: true`, `deleted:
  false`). **A hidden or closed room stays readable by id for every reader its
  read gate admits** — neither flag is an access rule.

### Changed — closed value sets declared in the schema

Four string fields whose values were listed only in prose are now `enum`s in
`docs/schema.json` and `docs/schema.v2.json`. The values are exactly those the
code already produced or accepted, and the wire type stays `string`, so an
existing client reads and sends exactly what it did; a client generator now
emits a closed type instead of a free string.

| field | values | producer |
|---|---|---|
| `LastMessageResponse.preview_reason` | `deleted`, `hidden`, `attachment`, `system`, `null` | `services.last_line_reason` (`services.PREVIEW_REASONS`) |
| `ConversationResponse.access_mode` | `""`, `scope`, `restricted`, `staff` | `services.room_states` over `access.MODES` |
| `ConversationResponse.state` | `open`, `closed` | `models.RoomState` |
| `PATCH /conversations/{id}` `state` | `open`, `closed`, `null` | declared only: any other value still answers `error.400.chat_invalid_room_state` from the view, as before |

`preview_reason` is a closed set from this release: a new value is a contract
change and will be announced here. Open registries stay strings on purpose —
`attachment_types`, attachment `type`, activity `state`, subject `type`.

**Generated KMP clients:** regenerated against this schema, `state`,
`access_mode` and `preview_reason` become Kotlin enums (an unrecognised value
decodes to `Unknown`) instead of `String`, a source change for code that
compared strings. stapel-kmp re-pins chat 0.15.2 for that, as planned.

### Gates

- `tests/test_contract_docs.py`: the documentation ratchet over
  `docs/schema.v2.json` — undocumented parameters 0 (25 at 0.15.1), properties
  2 (5), types 3 (5), the rules a native client generator counts by; what is
  left is stapel-core's anchor pagination (`direction`, the page envelopes).
  A wrapped DTO attribute must open with a whole sentence; no description in
  either schema may end on a dangling word; the enums above must equal what
  the code produces (`last_line_reason` over every input combination).
  Each rule has an inversion test.

## [0.15.1] — 2026-12-02

Patch. Both chat sockets now really close when their access token expires.

### Fixed — an accepted socket outlived its token

The conversation and inbox sockets inherit stapel-realtime's expiry check,
which never fired: core's JWT middleware delivered socket claims without `exp`
before stapel-core 0.100.0. A socket opened with a one-hour token stayed open,
receiving and writing, for as long as the connection held.

- Floors: `stapel-core>=0.100.0` (claims carry `exp`/`iat`) and
  `stapel-realtime>=0.2.4` (closes 4401 at the next heartbeat tick after
  `exp`, refuses an expired or `exp`-less token at connect, and closes 4401 on
  a frame from an expired token without processing it — a `send` after `exp`
  stores nothing).
- `tests/test_token_expiry_real_path.py` mints a real token, admits it through
  core's real middleware over chat's own routing, and covers both sockets, a
  write after `exp`, the `exp - 1` boundary and a refused reconnect. It fails
  on core 0.99.8 + realtime 0.2.3 and passes on 0.100.0 + 0.2.4.
- Contract artifacts regenerated under core 0.100.0: `docs/errors.json` and
  `docs/llms.txt` gain core's `error.403.delegation_scope`. `docs/wire.json`
  is unchanged — no frame was added (there is no in-band token refresh).

**Upgrade note.** 4401 mid-socket is now real. Web and mobile clients must
treat it as "refresh the access token, then reconnect and `hello` with the last
seen `seq`" (not terminal), and should refresh before `exp` rather than wait
for the close. A reconnect with the expired token is refused 4401 at the
handshake. Cookie-mode browsers are re-minted at the handshake from the
refresh cookie where the deployment allows refresh.

## [0.15.0] — 2026-12-02

Minor. Existing consumers are unchanged by default: a subject type that
declares no access policy keeps the 0.13 room, read by the whole scope.

Upgrade notes: migrations `0010`–`0012` only add columns (nullable or with a
constant default: no table rewrite on PostgreSQL 11+) and are reversible;
`0011` also builds three foreign-key indexes on the message table
(`hidden_by`, `moved_to`, `moved_from`), which holds writes to that table
while they build — on a large table, apply it in a quiet window. A room's
inbox fan-out now asks the scope provider who is still a member: a provider
that does not override `scope_members` pays one `is_scope_member` per
participant row per message (see MODULE.md §3).

- **Access-restricted subject rooms** (`stapel_chat.access`). A subject type
  may declare `access` (a static policy) or `access_function` (a batched comm
  Function resolving it per room): `mode` `scope` | `restricted`
  (`participants` the host names ∪ holders of `read_capability`) | `staff`
  (capability holders only), plus an optional `write_capability`. Resolved at
  every access and never stored, so a host flipping a subject's visibility
  takes effect at the next read with no migration. Unresolved is closed: 503
  `error.503.chat_access_unavailable` on the door, off the list, out of the
  fan-out.
- Enforced on every per-conversation REST door (a reader the policy leaves
  out gets 404 `error.404.chat_conversation_not_found`: the room's existence
  stays private), on send and edit from any door (`403
  error.403.chat_write_forbidden`, socket error `write_forbidden`), on the
  conversation list with its badge, `unread` and `search`, on socket
  subscribe, re-subscribe and replay, and on the inbox fan-out.
- `ScopeProvider.holds_capability(user, scope_key, capability)` (closed on the
  base class; the mandate on the default provider) and the batch forms
  `scope_members(user_ids, scope_key)` / `capability_holders(user_ids,
  scope_key, capability)` (looping defaults; override with one query each).
- `chat.refresh_room_access` (comm Function) re-asks a subject room's policy
  and kicks every open socket it no longer admits, kick reason
  `access_revoked` (new in `realtime.KICK_REASONS` and `docs/wire.json`).
  Without it a withdrawn right closes an open socket within
  `STAPEL_REALTIME['AUTHORIZE_CACHE_S']`.
- `ConversationResponse.access_mode` (`scope` | `restricted` | `staff`, blank
  on explicit threads) and `can_post` (for the requesting user).
- **Room topics.** A room carries `description`, `state` (`open` |
  `closed`), `hidden` and `pinned` (migration `0010_room_topics`, additive:
  every existing room is open, listed, unpinned). `POST /conversations`
  takes `description`; `PATCH /conversations/{id}` renames, describes,
  closes/reopens, hides and pins, under the new
  `ScopeProvider.can_update_rooms` (defaults to `can_manage_rooms`). A closed
  room is read-only for everyone: `403 error.403.chat_room_closed`, socket
  error `room_closed`; close and reopen leave system lines
  `chat.room.closed:<actor>` / `chat.room.reopened:<actor>`. New errors
  `error.400.chat_not_a_room`, `error.400.chat_invalid_room_state`.
- List filters `hidden`, `pinned`, `membership`, `subject` (`none` | `any`),
  `subject_type`. A hidden room is off the default list.
- Event `chat.conversation.updated` (`changed: {field: [before, after]}`);
  socket signals `chat.room.updated` (room stream) and
  `chat.inbox.room_updated` (inbox), in `docs/wire.json`.
- **Message moderation.** Hide keeping the original (`POST
  …/messages/{id}/hide` `{reason}`, `…/unhide`): the author and the scope's
  moderators (`ScopeProvider.can_moderate`, new) still read it over REST;
  every shared surface — socket frames, replay, inbox line, search, unread,
  events — carries it as a tombstone with `hidden: true`. Move (`POST
  …/messages/{id}/move` `{conversation_id}`): a linked copy in another room of
  the same scope keeping sender, body, attachments and `created_at`, and a
  tombstone with `moved_to` here. Migration `0011_message_moderation`
  (additive). New message fields on REST and the socket: `hidden`,
  `hidden_at`, `hidden_by` / `hide_reason` (moderators only, empty
  otherwise), `moved_to`, `moved_from`; `preview_reason: "hidden"`. Errors
  `error.403.chat_not_moderator`, `error.403.chat_message_hidden`,
  `error.400.chat_move_refused`; socket error `hidden`. Events
  `chat.message.hidden`, `chat.message.unhidden`, `chat.message.moved`.
- The `chat_message` moderation target now consumes verdicts
  (`verdict_event: moderation.completed`: rejected hides, approved/dismissed
  lift a verdict's own hide) and answers who may report
  (`can_report: chat.can_report_message`). A host that declared
  `chat_message` itself keeps its own policy.
- **Notifications** (`stapel_chat.notify`), off by default:
  `STAPEL_CHAT["NOTIFICATION_TYPES"]` `{mention, reply, new_topic}` name the
  types to request. `mention_ids` on REST `SendMessageRequest` and the socket
  `send` frame; replies notify the parent's author; a manager's new topic
  notifies `ScopeProvider.topic_audience(scope_key, room)` (new, base empty).
  Readers only, never the sender, never a hidden message.
- Every write locks the conversation row(s) first (by pk for a move), then
  the message, and re-decides hidden/deleted/closed under those locks: an
  edit racing a hide can no longer land after it (and re-deliver a body), a
  send racing a close no longer lands after the close marker, opposite moves
  no longer deadlock. A move needs the mover to be able to post in the
  target (`403 error.403.chat_write_forbidden`) and hands the attachments'
  CDN claim to the copy. A redelivered `rejected` verdict decided before the
  last lift no longer re-hides (`Message.hide_lifted_at`, migration
  `0012_message_hide_lifted_at`, additive); a verdict naming another
  `scope_key` is ignored. A provider that cannot answer a capability
  question leaves that room off the list instead of failing the list. A
  malformed `mention_ids` entry is dropped instead of failing the send.
- PostgreSQL concurrency tests (marker `postgres`,
  `STAPEL_CHAT_TEST_DATABASE=postgres`; CI job `postgres`).
- **Fixed:** a room's inbox fan-out went to every participant row, including
  people who had left the scope since their row was created; it now goes to
  current scope members only.
- System checks `stapel_chat.E022` (invalid static policy, or both keys) and
  `stapel_chat.W007` (unreachable `access_function`).
- Docs: `seq` is total and strictly increasing but not gapless (edits and
  deletes advance the same counter); MODULE.md said otherwise.

## [0.14.1] — 2026-12-02

Patch. No migration. Carries everything listed under 0.14.0, which was tagged
but never published.

- `docs/schema.json` and `docs/schema.v2.json` regenerated under stapel-core
  0.99.8: the anchors of the conversation list and the support queue
  (`next_anchor` / `prev_anchor`) are declared as an opaque string. The message
  history anchor (`seq`) is unchanged.

## [0.14.0] — 2026-12-02

Minor. No migration. REST is unchanged.

- **Socket wire contract:** `docs/wire.json`, the machine-readable description
  of both WebSocket consumers — every client frame with the fields its handler
  reads and the error codes it can answer, every server frame with its payload
  schema and whether it is durable (journal, envelope `seq` = `rev_seq`) or a
  signal, socket paths and stream keys, handshake auth channels, close codes,
  and the one field the socket message names differently from REST
  (`message_id` for REST's `id`). The envelope and protocol frames are
  referenced from stapel-realtime's `envelope.v1.json`. Emitted by
  `python -m stapel_chat._wire` in `make contract`, drift-gated by
  `make contract-check`, shipped in the wheel.
- Socket payloads are built from declarations in `stapel_chat.wire`
  (`Payload.build` refuses an undeclared key); signals are listed in
  `realtime.SIGNALS`, kick reasons in `realtime.KICK_REASONS`.
- An `error` frame that answers a `send` carries that send's `client_msg_id`
  (as sent, or null), so a client can match the refusal to its outbox entry.
- Gates: `tests/test_wire_artifact.py` drives both sockets and checks every
  frame against the committed `docs/wire.json` in both directions, plus field
  reads and nullability.

## [0.13.0] — 2026-11-28

Minor. Migration `0009_rooms` (additive: three columns with defaults, one
index, one partial unique constraint).

- **Rooms:** `Conversation.membership` (`explicit` | `scope`) and `title`. A
  room is a `group` every member of its scope reads and writes; participant
  rows are created on first contact and carry markers only. Every REST gate
  and the conversation socket ask `ScopeProvider.is_scope_member` on each
  access, so leaving the scope closes the room at once. The inbox seeds rows
  for unopened rooms of the caller's scope and drops rooms of scopes the
  caller left.
- `POST conversations` takes `membership` and `title`; a room needs
  `ScopeProvider.can_manage_rooms` (`error.403.chat_rooms_forbidden`) and no
  participant list (`error.400.chat_invalid_membership`). Conversations on
  the wire carry `membership` and `title`.
- `services.create_room`, `services.open_subject_room` (one room per scope and
  subject, `room_key`) and the comm Function `chat.open_subject_room`.
- `ScopeProvider.is_scope_member` / `can_manage_rooms`: closed on the base
  class; a custom provider must implement them before it serves rooms.

## [0.12.1] — 2026-11-20

Patch. No migration. Requires stapel-core 0.99.3.

- **Contract profile 2:** `docs/schema.v2.json` beside the unchanged-profile
  `docs/schema.json`, for a native client generator; `make contract-check`
  runs in CI.
- `errors.json` regenerated under stapel-core 0.99.3 (`error.429.rate_limit`
  text and params, `param_types`, core's `error.400.too_many_ids`).
- Gates: `tests/test_contract_profile2.py` on stapel-tools 0.84.0's
  `contract_gates` (profile 2 of the same surface, bound codes from
  `errors.json`, every example valid, no dead `@action` declaration).
- Fixed: `POST /conversations/{id}/read` and `/activity` declared `200` with
  no body while they answer `{updated, delivered}` and `{state, ttl_s}`; they
  now declare `MarkReadResponse` / `ActivityResponse`, driven by the wire gate.

All notable changes to stapel-chat are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project adheres
to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.12.0] — 2026-11-13

Minor (pre-1.0: breaking). No migration.

**Breaking:** message attachments store a CDN reference and resolve URLs on
every read; URLs stored by earlier versions are no longer served, and the
`chat.message` / `chat.message.edited` Actions carry `href` instead of signed
URLs. A send asks stapel-cdn's `cdn.ownership` (stapel-cdn 0.31.0+) and
refuses a private object the sender does not own (`403
error.403.chat_attachment_not_owned`); against an older stapel-cdn sends keep
working unverified (`stapel_chat.W006`).

### Changed — attachment URLs are resolved per read, never stored (behaviour change)

stapel-cdn signs every URL of a private object (voice notes, documents) with
an expiring link, so a URL written into a message row stops working minutes
after the send. A message attachment now stores its CDN `key` and the
non-expiring metadata only — no `variants`, `poster_url` or other URL field,
whatever the sender claimed — and every read resolves fresh URLs in one
batched `cdn.describe_many` per response: the history page, the send and
edit responses, the live socket frame and the socket replay. Rows written
earlier are read the same way (their stored URLs are dropped, not served).
A ref the CDN does not answer about degrades that attachment
(`meta_reason: "cdn_unavailable"`, empty `variants`), never the thread.
New tuning setting `ATTACHMENT_URL_CACHE_S` (60): how long a snapshot is
reused across reads. The `chat.message` / `chat.message.edited` Actions and
any payload built without a read carry the stored reference form.

### Added — `href`: a link to an attachment that does not expire

`GET /conversations/{id}/messages/{message_id}/attachments/{index}` checks the
caller's access to the message like the history does and redirects (`302`,
`private, no-store`) to a URL resolved for that request; `404
chat_attachment_not_found`, `503 chat_attachment_unavailable`. Every attachment
carries its route as `href` (REST, socket, Actions). Download links, e-mails,
push notifications and webhooks use it instead of a signed URL. The
`chat.message` / `chat.message.edited` Actions hold no signed URL.

### Security — only a reader of the message gets a resolved URL

The CDN signs for whoever asks it with a ref, so chat decides first: every
path that resolves attachment URLs runs after the participant check (assigned
operators for support threads, the reader's cleared mark honoured), and a
containment test walks every mounted route as a stranger and asserts no
describe is reached.

### Security — a sender may attach only private objects they own

Attaching a ref shares its bytes with every reader of the thread, so a send
now asks stapel-cdn's `cdn.ownership` (0.31.0+) about every media ref in one
call, before anything is stored: a private or protected object the sender
does not hold — or a ref that does not exist — refuses the message with
`403 error.403.chat_attachment_not_owned` (`params.index` names the
attachment; the socket answers `attachment_not_owned`). Public objects
(images, video) are shareable as before, and a ref already on a live message
of the same thread may be attached again (a quote, or a support operator
forwarding the customer's file). Edits cannot change attachments, so the send
is the only write path. With `ATTACHMENT_METADATA = "client"` nothing is asked.

Against a stapel-cdn without the Function (0.30.0) or one that does not
answer, sends keep working as before; each unverified send logs a WARNING and
is counted (`attachments.ownership_unverified_total()`), and the new
`stapel_chat.W006` check says ownership checks are inactive wherever the comm
transport can prove the Function unreachable at boot.

### Added — `chat_strip_attachment_urls`

`manage.py chat_strip_attachment_urls [--batch-size N] [--limit N] [--dry-run]`
removes the URLs that rows written before this release still hold at rest.
Not needed for correctness (reads already ignore them); bounded batches, one
short transaction each, tombstones skipped, `rev_seq` unchanged, rerunnable.

## [0.11.0] — 2026-10-22

### Fixed — a removed participant's socket stops writing and listening

Membership was checked only at connect and on `hello`; the six write frames
(`send`, `edit`, `delete`, `read`, `delivered`, `activity`) never asked again,
and only leave and GDPR erasure revoked the open subscription. A participant
removed in the admin, folded away by `user.merged` or deleted with its
conversation kept receiving live frames and could keep sending until
reconnect. Now:

- every write frame re-asks membership uncached before it runs
  (`ChatConsumer.reauthorize_frames`, stapel-realtime 0.2.3), and a removed
  participant gets `error{code=unauthorized}` and close 4403;
- deleting a `ConversationParticipant` row by any path revokes the open
  subscription on commit (`kick{reason=removed_from_conversation}`, close
  4410), and a guest row reassigned by `user.merged` is revoked too;
- the substrate re-asks every listening socket every `AUTHORIZE_CACHE_S`.

### Fixed — send idempotency is per sender

The idempotency lookup and the unique constraint keyed `client_msg_id` per
conversation, so two participants using predictable ids (`tmp-1`, counters)
collided: the second sender's REST `201` and socket send returned the FIRST
participant's message, and the second message was lost. The key is now unique
per (conversation, sender) for authored messages and per conversation for
system lines. Migration `0008` adds the two new constraints before dropping the
old one; both are looser than it, so no row is rewritten or deleted. A
`user.merged` fold blanks a guest key that the survivor already used in the
same thread before moving the guest's messages.

### Fixed — a malformed write frame answers an error instead of killing the socket

`body: 5`, `attachments: 5`, a non-UUID `message_id` or `reply_to` escaped
`receive_json` as AttributeError/TypeError/ValidationError and closed the
socket with no reason. They now answer `error{code=bad_envelope}` naming the
field, and the socket stays open.

### Fixed — the docs name the substrate's terminal close codes

MODULE.md said `4401`/`4403`/`4404` are terminal. The canon is
`TERMINAL_CLOSE_CODES` = `4403`, `4404`, `4410`; `4401` means refresh the token
and reconnect. A client built from the old sentence died at every token expiry
and kept retrying a revoke. A test pins the docs to the substrate's set.

### Changed
- **`stapel-realtime>=0.1.2` → `>=0.2.3`** for `reauthorize_frames` and the
  periodic re-authorization.

## [0.10.1] — 2026-09-18

### Fixed — the history page declared a string anchor and sent an integer

`PaginatedMessageResponseList.next_anchor` / `prev_anchor` were declared
`string` (nullable) while `MessageHistoryPagination` anchors on `seq`, an
integer field, so every page with a neighbour answered a number. A generated
client believed `string | null` for every conversation longer than one page.

The envelope's schema comes from the shared `AnchorPagination`, and
stapel-core 0.75.0 declares the anchor as the union the paginator can send —
string or integer. `docs/` is re-emitted against 0.84.0 and the single
`KNOWN_MISMATCHES` entry in `tests/test_contract_wire.py` is deleted: the dict
is empty and every driven operation answers the body it declares, in both
states.

### Changed
- **`stapel-core>=0.45.0` → `>=0.84.0`.** The emitted contract is the floor: on
  an older core this wheel ships a document that types an integer anchor as a
  string.

## [0.10.0] — 2026-09-14

### Added — an inbox row can say WHICH kind of attachment, not just "some"

`LastMessageResponse` carried `preview_reason: "attachment"` and nothing else
about the file on the last line, so an inbox had exactly one mark to draw and
drew it for a photo, a voice note and a PDF alike. The row that says the most
at a glance in every messenger people actually use said the least here.

Two fields, on the same projection and from the same query:

- **`attachment_types`** — the DISTINCT types the last message carries, **in
  order of appearance**: `image` / `gif` / `video` / `audio` / `file`, or any
  type this deployment registered. Distinct, because two photos are one kind
  of row; in order of appearance, because the first icon should be the
  attachment the bubble leads with. The registry is OPEN
  (`stapel_chat.attachments`), so this is **not an enum** — a client maps the
  names it knows and falls back to its generic mark for the rest.
- **`attachment_count`** — how many attachments, the TOTAL and not the number
  of distinct types, because that is what a `+N` drawn next to two icons has
  to be counting.

Both are read from the message's **own stored descriptors**
(`services.last_line_attachments`, over the `last_message_attachments`
annotation `with_last_message` has carried since 0.8.3). There is no CDN call
and there must not be one: `describe_attachments` per row would put back the
fifty requests for a fifty-row inbox that this whole projection exists to
delete, and an inbox has to paint on deployments where the CDN is unreachable.
A test registers a `cdn.describe_many` provider, clears its call log after the
send, and asserts drawing the row calls it zero times.

A **tombstone draws neither** — empty types, count `0` — and the rule honours
the deletion flag rather than trusting the stored list to be empty: rows
deleted before tombstones cleared `attachments` are in live databases, and a
withdrawn message announcing "and it had three photos" on the one surface its
sender was taking it off is the single failure this projection must not have.

Additive and defaulted, so an older client sees fields it ignores. `docs/`
regenerated: `schema.json` gains the two properties (neither required),
`capabilities.json` one surface entry (38 → 39), and the `llms.txt` ceiling
moves 7800 → 8000 for it (see the Makefile note).

## [0.9.3] — 2026-09-14

### Fixed — the conversation-delete release was published before the delete

0.9.2 released the CDN claims of the messages a conversation delete cascades,
and released them one statement too early. `GDPRService._handle_delete` calls
`provider.delete()` in no transaction of its own, so the `on_commit` the
release is scheduled through fires *immediately* — and a `conv.delete()` that
then failed would have left every one of those messages alive with its media
handed to `sweep_unclaimed`. The same defect the release exists to prevent,
reached by the fix for it.

`services._delete_conversation_row()` now owns both halves: the claims are read
BEFORE the delete (the rows have to be there) and published AFTER it, so a
delete that fails changes nothing. It is one function and not a release the two
callers remember to make in the right order, because the order is the whole
content of the rule. A test monkeypatches `Conversation.delete` into a failure
and asserts nothing was released and the message still exists — it fails
against 0.9.2's ordering, which is the only reason to trust it.

## [0.9.2] — 2026-09-14

### Fixed — chat attachments were a 48-hour lease

stapel-chat stored CDN refs and never claimed them. stapel-cdn is a reference
counter with a collector attached: an upload is stamped `unreferenced_since`,
and `sweep_unclaimed` reaps anything still zero-ref after
`UNCLAIMED_TTL_HOURS` — the blob AND the row, unrecoverably. Listings and
profiles have always claimed through
`stapel_core.django.cdn.ref_sync.sync_cdn_refs`; this module never did, so
every photo and voice note a user sent was live only until the next sweep
after its TTL. Measured on a live deployment, not inferred: `grep -rn
apply_ref` in the installed package returned nothing, and the CDN's own
`cdn_sweep_unclaimed --dry-run` listed real chat media among its candidates.

The module that owns the entity claims and releases it, so the claim lives
here — entity `chat/message/<uuid>`, hashes taken from every attachment
`key`, published on the `stapel.cdn.ref-sync` topic the CDN's consumer
already reads. Not an HTTP claim from the browser: a client that may assert a
reference may pin any hash forever, and no browser is present at a tombstone
or a GDPR erasure.

- **Claimed on send** (`_post_once`), scheduled `on_commit` — never inside the
  conversation lock, where a broker round trip would serialize every sender in
  the thread, and never for a send that rolled back on a seq collision.
- **Released on the tombstone** (`delete_message`) and on **erasure**
  (`erase_user_messages`): the attachments leave the row, so the claim goes
  with them. Erasure that left the media claimed would keep the bytes alive
  past the right that was exercised over them.
- **Released before a conversation delete cascades** (GDPR's dead-direct
  cleanup, and the user-merge fold of a thread down to one participant). Those
  cascades take messages *nobody erased* — the counterparty's — and their refs
  would have stayed claimed by an entity that no longer exists, which is the
  mirror defect: media no sweeper can ever reap.
- **`clear_conversation` releases nothing, and a test says so.** It is a
  per-viewer cursor (`cleared_at`), not a deletion: the other party is still
  being served the message, and releasing there would reap their media.

### Added — `manage.py chat_backfill_cdn_refs [--limit N] [--dry-run]`

Messages already in the table announce no claim of their own — nothing about
them changes — so they stay zero-ref and on the sweeper's clock. The command
publishes an ADDITIVE claim (`old_hashes=[]`) for every live message that
carries refs: idempotent and rerunnable by construction, since `apply_ref_sync`
derives its removals from the old set and this one is always empty. Tombstones
are skipped — `deleted_at` means the refs were released deliberately. A failed
publish is counted, not raised; rerun once the broker is reachable. Verify with
the CDN's own diagnostic, `manage.py cdn_sweep_unclaimed --dry-run`, rather
than by arithmetic on `unreferenced_since`.

`[tool.setuptools].packages` now lists `stapel_chat.management[.commands]`: a
command missing from the wheel exists in the source tree and in nobody's
install, and it is the operator on the stand who has to run this one.

## [0.9.1] — 2026-09-14

### Fixed — the schema said `voice`; the registry has said `audio` since 0.3.1

`_AttachmentInputField`'s OpenAPI description still listed the open attachment
registry as "image / gif / video / **voice** / file" — the exact name this
fleet already agreed was the seam defect (`attachments.py`'s own module
docstring calls the `voice`/`audio` divergence out by name, and a test asserts
the two packages share one vocabulary). The serializer's schema description
was the last generated artifact still carrying the stale name, and every
frontend pair generates its attachment types from `docs/schema.json` — so the
typo was reaching client code, not just a docstring. Two more surviving
listings of the builtin type names were fixed alongside it:
`_capabilities.py`'s CTO-facing axis comment and `docs/capabilities.meta.json`'s
curated `ATTACHMENT_TYPES` summary. `docs/schema.json`, `docs/capabilities.json`
and `docs/llms.txt` are regenerated by `make contract`. No behaviour change —
`audio` was already the only name the registry, the CDN and the tests accept.

## [0.9.0] — 2026-09-12

### Added — clear history, for me

A participant could delete only the messages they wrote themselves
(`error.403.chat_not_author`), and the system lines — `video.call.ended:0`,
`chat.participant.left:…` — could be removed by nobody at all. Both rules are
right and neither is going away; what was missing beside them is the affordance
every messenger has, which is not a delete:

```
POST /chat/api/v1/conversations/{id}/clear   ->  204 No Content
```

It stamps `cleared_at` on the **caller's own participant row**. Not one message
row is read or written. Everything created at or before that instant simply
stops being served to that one caller — it leaves their message list, their
`unread_count`, their `last_message` preview and their `?search=`. The other
participant's thread does not change by a field, and is not told.

| | the clearer | the other participant |
|---|---|---|
| messages before the mark | gone from every read they make | untouched, all of them |
| the message rows | **none deleted, edited or re-journalled** | — |
| the thread on the list | still there, live and writable — no badge, no preview | unchanged |
| messages after the mark | listed, counted, previewed, searched — normally | unchanged |

**Why a mark and not a delete.** In this fleet a thread is the record of a deal
between two people. A "clear history" that removed rows would hand either party
exactly the power the rest of this module refuses them — over the other's words
and over the lines that say what happened. Erasure keeps its one path,
`user.deleted` into `ChatGDPRProvider`.

**The mark is a floor on `created_at`, never a state on a message** — and
deliberately not a `seq`: that counter doubles as the revision journal, so a
mark stored as a seq would be crossed by the next edit of an older message and
let it back into a cleared thread.

**One rule bounds every read**, not just the obvious one. `services.visible_messages`
(the per-row form) and `services.with_viewer_cleared_at` (the page annotation)
are what the history endpoint, the single-message read by id, the unread count,
the inbox preview, `?search=` and **the socket's replay** all go through. The
last two are the ones a narrower implementation gets wrong: the search matches
the very annotations the preview is drawn from, so a cleared line cannot stay
findable by words the row no longer draws; and `rev_seq` is re-allocated on
every edit, so a message from before the mark that the counterpart corrects
afterwards is exactly the row a catch-up would otherwise hand back to the
person who cleared it.

- `cleared_at` rides at the **top level** of every conversation response — the
  requesting user's own mark, `null` until they clear. It is deliberately *not*
  on `participants[]` beside `left_at`: clearing changes nothing the other
  party can observe, and a field telling one person that the other tidied their
  view of the thread would turn a private act into a notification. For the same
  reason **no system line is posted**, unlike a departure.
- **Not idempotent, on purpose.** Clearing again moves the mark to now —
  "clear history" means "from here", and a person looking at a thread they have
  written in since means a later here. `204` every time.
- `403 error.403.chat_not_participant` for a non-party; `404` for an unknown
  thread — the same answers `GET` on that conversation gives them.
- **Realtime:** `chat.conversation.cleared` `{conversation_id, user_id,
  cleared_at}` on `chat:user:<id>` — the clearer's OWN inbox stream and nobody
  else's, so their other tabs drop the bubbles they hold. Ephemeral like the
  read receipt: the durable answer comes back on the conversation.
- **Migration** `0007_participant_cleared_at`: one nullable column, purely
  additive, nothing backfilled, no message row touched.
- The floor a never-cleared reader is compared against is a **value**, not
  `NULL` — `created_at > NULL` is `NULL` in SQL, which reads as false and would
  hide every message from everybody who never cleared anything.

## [0.8.6] — 2026-09-06

### Added — leaving a conversation is undoable

0.8.5 gave a person a way out of a thread and no way back into it. Every half
of it was right on its own: the thread is off `inbox_of`, out of the unread
counts and out of `?search=`, and it is deliberately **not** destroyed — the
messages are all there and `GET /conversations/{id}` still serves them to the
person who left. Together those two make a hole: nothing listed a left thread,
so somebody who pressed «Покинуть диалог» by mistake could reach it only by a
URL they happened to have kept.

```
GET  /chat/api/v1/conversations?left=true&limit=20   ->  only the threads you LEFT
POST /chat/api/v1/conversations/{id}/rejoin          ->  204 No Content
```

**`?left=true` is the exact complement of the default list, not a widening of
it.** `services.inbox_of` and the new `services.left_of` are written as one
another's negation, so every thread a person is party to is on exactly one of
the two and none can fall between them and become unreachable again. The
default listing is byte-for-byte what it was: the whole point of leaving is
that the thread is not on it.

- ordered by **when the caller left**, newest departure first — so `anchor` on
  this list is a `left_at`, where on the default list it is an `updated_at`;
- `search`, `unread`, `anchor` / `direction` / `limit` compose exactly as they
  do on the inbox, over the same `filter_inbox`, so neither list has a second
  opinion about what a search means;
- the stamp it orders on is a **subquery**, `viewer_left_at`, not the joined
  participant column: on a thread both parties walked out of, ordering on the
  join sorts by whichever departure the join happened to produce. It is one
  subquery per page, and `TestQueryCount` measures the page at two rows and at
  six and requires the same number.

Every conversation response now carries **`left_at`** at the top level — the
requesting user's own departure, the same instant their row in `participants`
already carried, lifted out because it is what the ROW is rendered from. It is
`null` on every row of the default list and never `null` on `?left=true`.

**`POST …/rejoin` clears the caller's `left_at`, and that is the entire verb.**
A named POST beside `read` rather than a `PATCH` clearing a field: this module
spells its transitions as verbs (`read`, `activity`, `assign`, `resolve`,
`reopen`), and a body whose only legal value is the one the server writes is
not a body. What it deliberately does not touch is the whole content of it:

- **read markers** — the thread comes back with the badge it had. Leaving was
  not reading, and coming back is not reading either;
- **`updated_at`** — it comes back where the departure left it, not at the top
  of the inbox. Restoring five threads must not shuffle a person's list five
  times;
- **membership** — no participant row is created. A non-party gets `403
  error.403.chat_not_participant`, the same key `GET` and `DELETE` on that
  thread give them. This is an undo, never a door into a conversation nobody
  put you in.

Idempotent: rejoining a thread you are already in is another `204` and writes
nothing.

**No system line is posted on the way back**, and the asymmetry with the
departure is deliberate rather than an omission. A departure is announced
because the counterpart is otherwise left facing silence they cannot explain;
a return is a person undoing their own mistake, and the state a client renders
from — `participants[].left_at` — is cleared by the call. This module already
clears that same marker silently whenever anybody writes an authored message
(`_resurface_participants`); a line here and none there would announce one half
of one transition and make a client's rendering depend on which of the two
paths the thread came back by.

One consequence of the unchanged search rule, worth stating because it looks
like a bug and is not: a left thread's **last line is the departure marker**,
and an unlabelled marker draws nothing and is found by nothing
(`drawn_last_line`, one rule for the preview and the search). So
`?left=true&search=…`
finds these rows by the counterpart's name and the subject card's title, not
by the last thing anyone said in them.

Compatible: a new query parameter that is off unless asked for, a new endpoint,
and one nullable field added to a response. Nothing that existed answers
differently.

## [0.8.5] — 2026-09-06

### Added — a person can leave a conversation

`DELETE /chat/api/v1/conversations/{id}` answered **405**: there was no route,
so nobody could get a thread off their list and a test fixture had no way to
clean one up. The verb now exists, and it is the caller **leaving**:

```
DELETE /chat/api/v1/conversations/{id}   ->  204 No Content
```

What it does, in full:

- the caller's participant row is stamped `left_at` — the thread drops off
  their conversation list, out of their unread counts and out of `?search=`
  (one rule, `services.inbox_of`, which the list, the badge and the `unread`
  chip all read);
- their live subscription to that thread is revoked, and presence stops being
  announced into it — a green dot for somebody who is not in the room is the
  same lie as a badge over a thread nobody can open;
- a `system` line records the departure in the thread itself:
  `chat.participant.left:<user_id>`. Machine vocabulary like every other
  marker this module writes — the words a row draws come from
  `STAPEL_CHAT["SYSTEM_LINE_LABELS"]`, and the id after the colon is there so
  a client can name the person without this module inventing a sentence in a
  language it does not own;
- `ConversationResponse.participants[].left_at` carries the durable half of
  that line, so a client that was not connected when it was posted reads the
  state instead of replaying history.

What it deliberately does **not** do:

- **it deletes nothing.** Every message stays, every other participant keeps
  the thread exactly as it was, and the leaver still reaches their own history
  by id. In a marketplace thread the messages are the record of a deal between
  two people, and one of them tidying their inbox is not the other's consent
  to destroy it. The participant row stays for the same reason it must: it
  carries the read markers and it is what a direct thread's uniqueness is
  built on.
- **it is not a staff hard delete.** Erasure has one path in this fleet —
  `user.deleted` into `ChatGDPRProvider` — and a second door onto the same
  rows is a second door to get wrong.

**A new message brings the thread back.** Any *authored* message clears the
marker for everyone in the thread. The alternative is a counterpart typing
into a room that silently no longer reaches anybody, and this module will not
deliver into a thread the recipient cannot see. A **system** line resurfaces
nobody — including the departure line itself, which would otherwise put the
thread straight back in the leaver's inbox with their own goodbye on it.

Read markers are **not** touched: leaving is not reading, and a thread that
comes back comes back with the badge it had. `DELETE` is idempotent — a second
call is another `204` and writes no second line — and a caller who is not a
party gets the module's one membership refusal, `403
error.403.chat_not_participant`, the same answer `GET` on that URL gives them.

Migration `0006_participant_left_at`: one nullable column, no backfill,
reversible by dropping it.

## [0.8.4] — 2026-09-06

### Added — `preview_reason` names which `body_preview: null` this is

`body_preview: null` collapsed three cases into one indistinguishable
absence — a tombstone, a body-less (attachment-only) message, and a system
marker this deployment gave no words to. A consumer that wanted to draw
"Message deleted" could not tell that case apart from an attachment, and
defaulted to "Attachment" for both: right for the common case, and wrong —
never "deleted" over a withdrawn message — for the other.

`LastMessageResponse` now carries `preview_reason`:

```json
"last_message": {
  "seq": 42, "kind": "text", "sender_id": "…", "created_at": "…",
  "body_preview": null, "preview_reason": "deleted"
}
```

`null` whenever `body_preview` has words; otherwise `"deleted"`,
`"attachment"` or `"system"` — one new function, `services.last_line_reason`,
decided once over the same columns `services.drawn_last_line` already reads
(`services.with_last_message`'s annotation gains the raw `attachments` list;
`services.last_message_of` already carried it). The query-count test stays
flat: the reason rides in the same SELECT the preview always did.

## [0.8.3] — 2026-09-06

### Added — a conversation-list row carries the line it draws

`ConversationResponse` carried `last_seq`, `unread_count` and `updated_at` and
no message, so a thread list could say a row had moved but not what it said.
A client had two options and both are defects: draw an empty row, or spend a
request per row (`GET /messages?limit=1`, fifty of them for a fifty-row inbox)
filling it in. Every row now ships the line it paints:

```json
"last_message": {
  "seq": 42, "kind": "text",
  "sender_id": "…", "created_at": "…",
  "body_preview": "Is the bicycle still there?"
}
```

It is a **projection, not a message** — no id, no attachments, no `rev_seq`. A
client that wants those opens the thread. `null` means nobody has written in
the thread yet.

**`body_preview` is what the row DRAWS**, plain, one line, at most 140
characters — and `null` in exactly the three cases 0.8.2's search already
excluded, because both now read ONE function
(`services.drawn_last_line`): a tombstone (the row draws "deleted", never the
withdrawn body), a message with no body at all (attachment-only), and a system
line whose marker this deployment gave no words. Two rules would have meant
rows found by a word their own preview does not contain — the same defect
0.8.2's search rule exists to prevent, arriving from the other side.

A system marker is machine vocabulary (`video.call.ended:188`) and this module
owns it in no language, so the new `SYSTEM_LINE_LABELS` registry is **empty out
of the box**: an unlabelled marker draws nothing (`kind` says which case a
`null` is, so a client renders its own phrase) and is found by nothing.
`{"video.call.ended": "Call ended"}` makes that row draw *Call ended* **and**
makes "call ended" find it, in one move — because it is one rule.

### Fixed — a thread that was ever edited had no last line

0.8.2 matched the last message as the row at `seq == Conversation.last_seq`.
That counter is **shared with the revision journal** (`_allocate_seq` hands out
one sequence for both roles), so it runs ahead of every `seq` in the thread the
moment anything is edited or deleted — and the match silently found nothing.
A thread quietly stopped being findable by its own last line as soon as anybody
edited a message in it: the threads people use most, failing first, with no
error anywhere. The last line is the thread's **newest message by `seq`**, in
both the search and the new projection.

### Performance

The whole page is annotated in the SELECT the list already runs
(`services.with_last_message`): six correlated subqueries however many rows,
the same budget `with_viewer_unread` set in 0.8.2. `tests/test_inbox_search.py`
now measures the page against its own **pre-projection** cost, not just at two
sizes — "it did not grow with the row count" also holds for a projection that
costs one flat extra query, and one extra query per page is still the request
a client should never have had to make. A caller holding a single unannotated
conversation pays one query (`services.last_message_of`); the detail read
annotates instead and pays none.

Live updates needed nothing: `chat.inbox` has always carried the whole message.
What was missing was the first paint.

### Notes

- New config: `SYSTEM_LINE_LABELS` (wiring, like the `SEARCH_*` pair — not a
  CTO-facing axis). New surface: `with_last_message`, `last_message_of`,
  `drawn_last_line`, `preview_of`, `system_line_label`.
- `llms.txt` budget raised 6200 → 6600, with the argument in the Makefile.
- The `sender_id` in the projection carries the user model's own primary-key
  field as its output field: a bare subquery over an FK column hands back
  whatever the driver stored (SQLite: a UUID with its dashes rubbed out), and
  an id a client cannot match against the participant list on the same row is
  worse than no id.
- Patch, not minor: additive. The one behavior change is the fix above, and it
  only ever turns a wrong empty answer into the right one — unless a
  deployment sets `SYSTEM_LINE_LABELS`, which is opt-in and widens the search
  to exactly the words it just chose to show.

## [0.8.2] — 2026-09-06

### Added — the conversation list can be searched and narrowed to unread

`GET /chat/api/v1/conversations` took `anchor`, `direction` and `limit` and
nothing else, so a thread list's toolbar could only narrow the pages a client
had **already loaded**: a search box that reads twenty rows and reports
"nothing found" over an inbox of three hundred. Two query parameters now make
that server-side and exact.

**`search` matches the three things an inbox row DRAWS, and nothing else** —
who the thread is with, what it is about, and the last line. That constraint
is the design, not a shortcut: a row that comes back for a word nobody can see
on it reads as a bug in the search box, and the obvious wider implementation
(one `icontains` over message bodies) finds rows by an old message, by a
tombstone and by a system marker like `video.call.ended:188`, while still
missing the two fields that are not in this database at all.

- **The counterpart's display name** — over the user-model paths
  `SEARCH_NAME_FIELDS` names (`username`, `first_name`, `last_name` by
  default, traversal allowed). It is a config axis rather than three hard-coded
  columns because a display name is the host's to define, and a search that
  matched a field nobody renders would find rows by invisible text again. A
  path that does not resolve is `stapel_chat.E021` **at boot**, not a 500 on
  the first search somebody types. The reader's OWN name is not searched: the
  row says who it is *with*.
- **The subject card's title** — resolved through the same batched
  `card_function` the header uses, read only at the fields the subject type's
  new `search_fields` policy names (`title` by default). This is the one place
  anything here looks inside a card, and it is the host pointing at its own
  title rather than this module learning what a listing is.
- **The last message's body** — the row at `Conversation.last_seq`, and only
  when it is neither a tombstone nor a system line.

**`unread=true`** keeps the conversations whose `unread_count` is above zero
for the caller. It filters on the same subquery the count itself is produced
from, so the chip and the badge cannot disagree — a filter with its own
private definition of "unread" is how a list ends up showing rows with no
badge on them.

**Both filter BEFORE the page is taken**, so `anchor` / `direction` / `limit`
mean exactly what they mean without a filter and paging a search cannot
surface a row the search excluded.

### Changed — a page of conversations no longer costs a query per conversation

`unread_count` was read per row: fifty conversations, fifty counts. The list
now annotates the count for the whole page (`services.with_viewer_unread` — the
read marker, then a count over it) and `conversation_to_dto` reads the
annotation, falling back to the per-row call for the single-conversation reads
that have none. Same numbers, two queries instead of N.

The other new cost is bounded on purpose. A subject's title lives in whoever
owns the subject, so matching it resolves cards for at most
`SEARCH_SUBJECT_SCAN` (500) of the caller's newest subject threads — one
batched call per subject type, handed on to the page that is about to render
so the same provider is not asked the same keys twice in one request, and
never one call per row. Past the bound a thread is still found by name and by
its last line, and the truncation is logged rather than looking like an empty
catalogue. `0` turns title matching off for a deployment whose catalogue is
slow or absent.

### Notes

- New config: `SEARCH_NAME_FIELDS`, `SEARCH_SUBJECT_SCAN` (wiring and tuning —
  not CTO-facing axes, like the `PRESENCE_*` pair). New check
  `stapel_chat.E021`. New subject-type policy key `search_fields`.
- An `unread` value that is not a yes is no filter, rather than a 400: a list
  endpoint that refuses an unknown query parameter breaks every client that
  adds one.
- `llms.txt` budget raised 6000 → 6200, with the argument in the Makefile.
- Patch, not minor: additive, nothing existing changes shape or meaning.

## [0.8.1] — 2026-09-05

### Added — `chat.post_system_message`: a sibling service can record what happened

A thread is where two people agreed something, and things that happen outside
chat belong in it — a call ended, a booking was confirmed, an order shipped.
Until now a sibling module had exactly two ways to write that line: import
`stapel_chat.services`, which this shelf does not permit, or go through the
REST endpoint as a user, which is not what it is. So most of them wrote
nothing, and the thread quietly stopped being the record it is supposed to be.

The Function is **narrow, and the narrowness is the whole design**. Its
payload is `{conversation_id, body, client_msg_id?}` and nothing else:
`sender=None` and `kind=system` are hard-coded in
`services.post_system_message`, `additionalProperties: false` is on the
schema, and there is no argument anywhere in the path that names an author. A
general `chat.post_message` on the bus would be a way to put words in a user's
mouth — in a product where a conversation is evidence about a deal — and the
distance between "we need to write a line" and "anything on the bus can
impersonate anybody" is one convenience parameter.

Three smaller decisions, each of which had a wrong-looking obvious answer:

- **The body is a marker key, not a sentence.** `video.call.ended:188`, the
  convention this module's own `chat.support.assigned` already uses. A
  rendered string freezes one language and one number format into a row that
  outlives both, and the reader's locale is not the writer's. (Known gap: a
  `Message` has no structured-parameter field, so an argument rides after a
  colon. The marker keeps its meaning if such a field arrives.)
- **An unknown conversation raises `ConversationNotFound`** — a `LookupError`,
  matching `MessageNotFound` and for the same reason. A caller on the far end
  of a bus has to tell "the thing you named is gone, stop retrying" from "I
  could not answer, retry". A quiet no-op would make a service that lost its
  thread reference look exactly like one whose writes are landing.
- **Block rules are not consulted.** There is no sender for a block to be
  about, and a system line is a statement of what happened rather than
  somebody reaching somebody. Two people who blocked each other still see that
  their call was declined.

`client_msg_id` is the existing per-conversation idempotency key, so a caller
on an at-least-once transport passes one derived from the fact it is recording
and a redelivery writes one line, not two.

### Notes

- The first WRITE on this module's comm surface; the other two Functions stay
  reads.
- `llms.txt` budget raised 5800 → 6000, deliberately, with the argument in the
  Makefile: the line that cannot be cut is the one saying why the Function is
  shaped this narrowly, because an agent that reads only "posts a system
  message" writes the general one it was reaching for.
- Patch, not minor: additive, nothing existing changes shape.

## [0.8.0] — 2026-09-04

### Presence is told to accounts, not to sessions

Found on a live stand: an anonymous visitor taps "message the seller", the
storefront mints a guest, and the room that opens carries the seller's
`last_seen_at` and `online_until` — "last seen 38 minutes ago" handed to
somebody who has not named themselves, one tap at a time and once per
throwaway browser profile.

Nothing was bypassed. A guest is a stored user; it passes `IsAuthenticated`
like everybody else, which is the point of guests — the storefront's whole
guest wall is "an account is minted at the moment of the action". The wrong
part was that this module asked `is_authenticated` when the question it
needed answered was **is there a person with an account behind this
session**. Those are two different questions and only one of them is about
consent.

Both paths now ask the second one (`presence.is_account`):

- **REST** — `services.presence_for(conversations, viewer=…)` answers a guest
  with an empty map, so every participant ships the offline default the DTO
  already documents. Every HTTP path passes its `request.user`; a server-side
  caller that passes no viewer reads unfiltered, as before.
- **The live flip** — `presence.announce` skips a conversation a guest takes
  part in. The frame is addressed to a stream, not to a person, so there is
  no per-recipient filter at delivery: the choice is between telling the
  guest and not sending it.

The account on the other side of the thread loses nothing over REST — it is
the guest's session that is answered short, not the seller's. A deployment
whose user model has no guests is unaffected: the field this reads does not
exist there and the test is exactly `is_authenticated` again.

`PRESENCE_REQUIRES_ACCOUNT=False` restores the old answer as something a
deployment states rather than inherits.

Minor, not patch: a guest that used to read a counterpart's presence now
reads the offline default. That is the fix, and a client rendering the
default is a client already rendering "last seen — unknown".

## 0.7.4

- CONFIG.MD: `ATTACHMENT_TYPES`/`ACTIVITY_STATES` declare source `env` (the two-token contract has no `settings`); the 0.7.3 wheel shipped the invalid rows and broke `assemble_scaffold` for every selection including chat.

## [0.7.3] — 2026-08-30

### An "online" nobody ever takes back

Found on a live stand, not in a test: a reader's header said the other person
was online ninety seconds after they were gone — while the server had already
said offline. Nothing in the server was broken. The lease had expired exactly
as 0.7.0 designed it, and that is the whole problem.

`chat.presence.changed` is announced from a **disconnect**. A lease running
out announces nothing, because nothing happens: no socket closes, no row is
written, there is no event to send. And the lease exists precisely for the
case where no disconnect ever runs — a killed tab, a lost worker, the socket
that dies without telling anybody. So exactly when the counter cannot help,
the server heals silently on its own clock and every subscribed client keeps
rendering the last thing it was told, forever.

`online_until` now rides on `ParticipantResponse` and in the
`chat.presence.changed` payload. It is the deadline the server itself
evaluates, handed to the reader so the reader reaches the same answer alone —
**a fix by data rather than by event**. An `online` frame is now
self-limiting: it says how long it is good for, so a client that never hears
another frame still expires it. No poll, no extra traffic, and no invented
event for a non-happening.

Additive: the field is absent from the schema's `required` list, like `online`
and `last_seen_at` before it, so a client on the 0.7.0 contract reads a 0.7.3
body unchanged and simply keeps its old behaviour.

The pinned case is the one the stand produced — `connections > 0` because the
disconnect never ran, `online_until` in the past — and the assertion is both
halves: the body says offline, and it carries the deadline that makes that
answer checkable by the client on its own.

## [0.7.2] — 2026-08-30

### Fixed — the poison-pill guard needed a floor on stapel-moderation

0.7.1's fix is correct and unchanged; its new test is not self-contained. This
suite installs stapel-moderation for real (a fake would assert nothing but this
suite's own idea of the other side), and that module subscribes to
`user.deleted` too. On <= 0.3.0 its handler raised `ValidationError` on the
malformed id, so the test failed on the sibling's bug rather than passing on
ours. The test-extra floor is now `stapel-moderation>=0.3.1`, which carries the
same fix. 0.7.1 was never published.


## [0.7.1] — 2026-08-30

### Fixed — a malformed id in an action payload was a poison pill

`ValidationError` is not a `ValueError`. Django answers a key it cannot coerce
to a column's type — a malformed UUID above all — with
`django.core.exceptions.ValidationError`, which does **not** subclass
`ValueError` or `TypeError`. The `user.deleted` / `user.merged` guards here
caught only `(ValueError, TypeError)`, so a bad id walked straight through
them, the handler raised, `consume_actions` re-raised to the bus, and the
event came back forever: a redelivery loop over a payload no retry can repair,
burning the consumer's retry budget while looking exactly like a downstream
outage.

The consumed contracts do not save anyone from this. They type an id as
`{"type": "string"}` — and where they do say `format: uuid`, `jsonschema`
does not enforce `format` unless a format checker is passed, which the comm
registry does not do. A malformed id is a well-formed payload.

`handle_user_deleted` (previously unguarded — the call went straight at
`ChatGDPRProvider`) and `handle_user_merged` now catch `ValidationError`
alongside `ValueError`/`TypeError` and take the same quiet path they always
took for an id they have never seen.

`user.merged` had a second door: the *from* id was probed under the guard but
the survivor probe, `get_user_model().objects.filter(pk=into_user_id)`, sat
outside it, so a malformed *into* id still escaped whenever the guest genuinely
owned chat. That read moved inside the guarded block — still before the first
write, so the "survivor not projected yet" path can no more leave a thread
half-moved than it could before.

`MergeTargetNotReady` is untouched: a survivor id that *parses* but has no row
here still raises, because that one is a real ordering lag and redelivery does
fix it.


## [0.7.0] — 2026-08-30

### "На связи" was never about the other person

The thread header said *"На связи"* — "connected" — whenever **the reader's
own** websocket was up. In a classified marketplace it sat next to the
seller's name and it read as *"the seller is online"*. It was never that. It
was the browser reporting that it could still reach the server, and two people
sitting in a dead thread were each told the other one was there.

Presence is now a server-side fact about a **user**, derived from that user's
own connections (`presence.py`, `UserPresence`):

- `participants[].online` and `participants[].last_seen_at` on every
  conversation body, so a header paints correctly on first load with no extra
  round trip and nothing to derive;
- `chat.presence.changed` on the conversation streams the user takes part in —
  the stream a thread is already subscribed to, so presence costs no second
  subscription;
- `PRESENCE_TTL_S` / `PRESENCE_WRITE_THROTTLE_S` / `PRESENCE_FANOUT_LIMIT`.

**Online is the AND of a connection count and a lease.** The counter makes the
last tab closing visible to the peer at once; the lease is the part a worker
killed mid-socket cannot leave behind, because a counter that never decrements
would keep that user online forever. Whichever fact is wrong, the answer
degrades to *offline* — a false "online" is the whole defect, so that is the
direction this has to fail in. A disconnect whose connect was never recorded
floors the counter at zero rather than driving it negative, which would
otherwise strand a user offline while a real tab of theirs was open.

**A heartbeat is evidence of life, not a write.** Every inbound frame touches
presence — the substrate's `pong` included, which is the cheapest liveness
signal there is — but `touch()` writes at most once per
`PRESENCE_WRITE_THROTTLE_S`, in one conditional UPDATE that needs no read, and
each socket holds a second in-process guard so a throttled touch does not even
cost a thread hop. `stapel_chat.E021` refuses to boot a deployment whose
throttle is not below its TTL: a healthy socket would let its own lease lapse
between two permitted writes, and the peer would watch somebody sitting right
there blink offline on a timer.

Only flips are announced. A renewal that changes nothing tells nobody
anything, and fanning one out would put a signal on every one of a user's
threads every few seconds.

**The client's own transport health is untouched.** `stapel-realtime`'s
degradation states are the honest indicator for "my connection", and they stay
exactly where they were. What is gone is one control answering both questions.

No backfill: a user nobody has seen connect is offline with no last-seen, and
the read path says exactly that. Stamping "now" on everyone at migration time
would tell every peer that everybody had just been here — a worse lie than the
one this release deletes.

## [0.6.3] — 2026-08-28

### A merge deleted the guest and their conversations went with it

`user.merged` arrives when an anonymous visitor signs into a real account.
This package now consumes it and moves the guest's participations, authored
messages and any `assigned_operator` rows onto the survivor.

Nothing consumed it before, so the guest row was deleted and every CASCADE
foreign key died with it: a visitor who wrote to a seller and then signed in
lost the conversation, silently.

The consumer decides inside a transaction before any write, and the order is
deliberate: a guest that owns nothing here returns quietly — which also covers
the second delivery of an already-completed merge, so idempotency stays silent
— and only a guest that owns something and a survivor with no local row yet
raises, so the outbox redelivers rather than tearing the transfer in half.
A test asserts the rows are still under the guest after such a raise, not
merely that it raised.

`direct_key` is recomputed for a moved thread, and a test pins that it is
unchanged when the raise happens.

## [0.6.2] - 2026-08-28

### Fixed — `E017` now says what it cannot see

The boot check that fires when `BLOCK_ENFORCEMENT` is `required` and the
provider is unreachable told an operator how to fix a *local* mount and
nothing about the case this fleet actually deploys. Over a bus transport
`function_unreachable_reason` cannot prove a remote provider is up — the
subject IS the function name and there is no route table — so a green boot is
not evidence, and a profiles service one release too old surfaces only at the
first call. stapel-classified's own `E002` said that out loud and this one did
not; the sentence is ported before that check is deleted, so the honesty is
not lost with it.

The hint now also names the floor explicitly — **`stapel-profiles >= 0.16.0`**
is the first release serving `profiles.relationships` — instead of naming the
package with no version. Text only: no behaviour, no signature, no id changes.

### The promised deletion happened

0.6.1 said stapel-classified's pre-creation block door "is deleted by its next
patch now that this has shipped". It was: **stapel-classified 0.4.0** removes
its `blocks.py`, its `BLOCK_ENFORCEMENT` / `BLOCK_FUNCTION` keys, its
`E001`/`E002`/`W001`/`W002`, its `ContactRefused`, and the error keys
`error.403.classified_contact_refused` /
`error.503.classified_blocks_unavailable`. Both write doors are this module's
alone now, and the composite's whole statement about blocking is the value
`required` it sets on `STAPEL_CHAT["BLOCK_ENFORCEMENT"]` in its preset — one
fact, one axis. That release floors itself at `stapel-chat>=0.6.1`, because
against 0.6.0 the deletion would re-open the door.

## [0.6.1] - 2026-08-26

### SECURITY — a block now refuses the thread, not just the message

**A behaviour tightening on an existing verb: `create_direct` can now refuse.**
Nothing about its signature or its return changed, and no caller has to change
anything — but a call that always succeeded before can now raise, so read this
before upgrading.

0.6.0 enforced blocks at **send**. The consequence was a door left ajar: a
blocked buyer could still open a thread with a seller who had blocked them,
type a message, press Enter and only *then* be refused. Composites that wanted
that shut earlier had to keep a pre-creation block check of their own —
stapel-classified's "contact the seller" door existed partly for this, is
recorded there as ask #5, and **is deleted by its next patch now that this has
shipped.** That deletion is the consumer-visible point of this release.

`create_direct` consults `STAPEL_CHAT["BLOCK_FUNCTION"]` (default
`profiles.relationships`, asked by name, never imported) before creating a new
direct conversation, and refuses if the pair is blocked in either direction.

### The distinction this release is actually about — create vs return

`create_direct` is idempotent: it returns the pair's existing thread. Those
two branches are **not** the same act and are not treated the same.

| Act | Blocked pair | Why |
|---|---|---|
| opening a thread that does not exist | **refused** | it is a write, and it is the door the ask exists to close |
| returning a thread that already exists | **allowed** | it is a READ of history, and across this fleet **a block never deletes history** |

Both parties keep seeing everything already said to each other; neither can add
to it, because the send enforcement from 0.6.0 still refuses. What a client
renders for a blocked pair with history is an open thread with no composer.

Collapsing the two rows in either direction is a defect, and both directions
are asserted rather than trusted: refuse-always would take a conversation off
two people as a side effect of one of them tapping "block", and allow-always
would reopen the door. `tests/test_blocks.py::TestReturningAnExistingThread`
fails a refuse-always implementation; `TestCreatingANewThread` fails 0.6.0.

A property that follows from the ordering — the existence lookup runs first and
the provider is asked only on the create branch — is that **no outage of the
block store can ever stand between somebody and their own correspondence.**

### One refusal vocabulary, not two

The creation refusal **is** the send refusal: the same `services.SendRefused`,
the same 403 `error.403.chat_send_refused`, a key that names no block, no
direction, no blocker identity. A second key for the creation door would itself
be a disclosure — a client that could tell "refused to open" from "refused to
send" could tell a block from a coincidence, which is the whole thing
non-disclosure exists to prevent.

### The availability posture is unchanged, and now covers both doors

A provider that is present and **failing** answers 503
(`error.503.chat_blocks_unavailable`), never a created thread.
`BlockCheckUnavailable` remains deliberately **not** a `ChatError`, so a 503
can never be caught as a 403 — asserted at the new door too. An outage is not
consent, and it does not open a thread either.

`BLOCK_ENFORCEMENT` keeps its default of **`auto`**, for 0.6.0's reason
unchanged: a generic messaging library deployed without stapel-profiles must
not 503 on every conversation. A composite that knows it has blocks sets
`required` itself, as stapel-classified does. `off` is still a decision on the
record — its `W004` text now says plainly that *both* doors are unlocked, since
nothing else in the fleet is covering for that setting any more.

### Unchanged

- **Group and support threads are not checked**, at creation any more than at
  send. A group room is somebody else's convening; an operator is not a peer,
  and a customer must not be able to mute the help desk.
- **The send path.** No change to `post_message`; its tests are untouched and
  still green.
- **`chat.conversation.created`** is still emitted only on a real create — a
  refused create emits nothing, and a returned thread never did.
- **stapel-core floor stays `>=0.45.0`.** 0.46.0 adds the `verification` drop
  verbs (`drop_challenge`, `drop_verification_token`, `revoke_grants`); chat
  uses none of them, and nothing this module relies on moved.

## [0.6.0] - 2026-08-24

### ⚠️ BREAKING — a direct thread's identity now includes what it is ABOUT

**Read this before upgrading: it changes what `create_direct` returns.**

Through 0.5.x a direct conversation was keyed by an order-independent hash of
the participant PAIR and uniquely constrained on it. One buyer and one seller
could therefore hold **exactly one thread, forever**, however many things they
discussed. A buyer asking about a second listing landed in the conversation
about the first — under the first one's header.

Nobody could work around that correctly, and the module that tried says so
plainly. stapel-classified could not refuse the second listing, *because
refusing it would have rendered the wrong card*, so it made its own
conversation binding **append-only with several subjects per conversation**
and picked which to show. That table exists only because of this defect and is
marked for deletion now that this has shipped.

`direct_key` is now computed over `(scope, {both user ids}, subject_type,
subject_key)`.

**What happens to threads that already exist — the important part.**

- **Nothing is migrated, and nothing is lost.** The subject segments are
  appended to the key *only when there is a subject*, so a subject-less key is
  **byte-identical** to the one 0.5.x produced. Every conversation that exists
  today keeps its id, its messages, its participants and its key, and an
  unchanged `create_direct(owner=…, other_user_id=…)` still returns it.
  `tests/test_subjects.py::test_a_subjectless_key_is_byte_identical_to_the_old_one`
  is that guarantee, asserted rather than trusted — had it drifted by one
  byte, the module would have opened a silent second thread beside every live
  one.
- **An existing thread is the pair's "about nothing in particular" thread.**
  That is now a real, permanent category, not a placeholder.
- **The first subject-bearing contact after the upgrade opens a NEW thread**
  rather than adopting the pair's existing one. This is deliberate: the old
  thread genuinely is not about that subject, and quietly relabelling it would
  put a listing's header over a conversation that predates it. A deployment
  that would rather adopt an existing thread must decide *which* subject it
  was about — a question only that product can answer, which is exactly why
  this module does not answer it. Expect users with existing correspondents to
  see one additional thread appear the first time a subject is used.
- Migration `0004` is expand-only: two blank-defaulted columns, one widened
  `CharField` (`direct_key` 600 → 900), one index. No backfill, no rewrite, no
  drop.

### Added — subjects: what a conversation is about, with the card inlined

- **`subject_type` / `subject_key` on a conversation** — an opaque pair, never
  parsed here. It is moderation's `(target_type, target_key)` idiom for the
  same reason: the pair is a NAME, and a messaging engine that learned what a
  listing is would be the wrong place for that knowledge.
- **`STAPEL_CHAT["SUBJECT_TYPES"]`** — merge-over-builtins registry
  (`subjects.py`), **shipping EMPTY**. A generic chat has no subject types,
  and the obvious one (`listing`) belongs to whoever owns listings. Settings
  ← runtime, `None` removes, same semantics as the attachment and activity
  registries. Each policy names a **`card_function`**; a policy without one is
  refused at registration and `stapel_chat.E020` at boot.
- **Cards are batched, and designed to `classified.subject_cards`** —
  `{keys: [...]} → {cards: {key: card}}`, one call per subject type for a
  whole page, never one per conversation. The card is passed through
  untouched. A provider that answers a deleted subject with a `gone` card
  (which classified's contract requires) simply works; a provider that
  *omits* a key it was asked about is reported as a degraded card, because
  rendering that as "no subject" would hide a broken provider behind a
  plausible header.
- **Degradation is data**: every subject carries `meta_status` /
  `meta_reason` (`subject_type_unregistered`, `card_function_unreachable`,
  `card_function_failed`, `card_missing`) in the attachment vocabulary. A
  conversation never fails to open because a catalogue blinked.
- Creating a conversation with an **unregistered** subject type is refused
  (400 `chat_unknown_subject_type`), and half a subject — a type without a key
  or vice versa — is refused too (400 `chat_incomplete_subject`).

### Added — `chat.conversation.created`

A thread was opened. Written into the outbox in the same transaction as the
row, and emitted **only on a real create** — an idempotent `create_direct`
that returned an existing thread is not one, and a consumer that bound a
domain object per idempotent retry would be right to double-bind.

Before this, nothing downstream could react to a new conversation at all: a
consumer learned one existed when its first message arrived on `chat.message`.
That is the entire reason stapel-classified's binding was **client-driven** —
a client telling the server what had happened, in a fleet that is otherwise
server-authoritative about exactly this.

### Added — `chat.conversation_participants`

Who is a party to these conversations, batched, with each thread's kind and
subject. stapel-classified stored `initiator_id`/`counterparty_id` on its own
row **only** because chat exposed no way to ask; a copy nothing can refresh
goes stale the moment a participant changes here.

Every id supplied is answered, including one that names nothing
(`{"exists": false}`) or is not a well-formed id at all — the same rule
`classified.subject_cards` follows for a deleted listing: a caller holding a
dead id must be told, not left to infer it from an absence. Deliberately **not**
a permission check: it answers who is a party, and what that entitles them to
is the caller's policy.

### SECURITY — a block now stops a send, not just a new conversation

A block that only refuses NEW conversations is **half a block**: nothing
stopped the next message in a thread that already existed. Enforced in the
service layer, so it covers the socket — the canonical send path since 0.3.0 —
and not only REST.

The provider is asked **by name, never imported**:
`STAPEL_CHAT["BLOCK_FUNCTION"]`, default `profiles.relationships`
(stapel-profiles), `{"pairs": [[a, b], …]} → {"blocked": [[a, b], …]}`, either
direction. Chat and the block owner stay independently deployable, and this
shipped without waiting on that module.

- **The refusal discloses nothing.** 403 `error.403.chat_send_refused` — a key
  that does not name a block, from an exception that carries no reason and no
  direction and must never grow either. Telling the blocked party "they
  blocked you" turns a quiet boundary into a notification.
- **A provider that is present and FAILING answers 503, never "allowed".**
  `BlockCheckUnavailable` → `error.503.chat_blocks_unavailable`, deliberately
  *not* a `ChatError`, so a 503 can never be caught as a 403. This is
  stapel-classified's precedent kept identical, so the two modules cannot
  disagree about what an unreachable block store means. An outage is not
  consent; failing open would deliver a message to somebody who blocked the
  sender, and they would never know.
- **`BLOCK_ENFORCEMENT`** — `auto` (enforce when a provider is reachable;
  `W003` says so at every boot when none is), `required` (an unreachable
  provider is `E017` at check time and 503 at send), `off` (a decision on the
  record, `W004`). "Blocks are not enforced here" is a sentence an operator
  reads, never something they discover.
- **Direct threads only.** A group room is somebody else's convening and
  silently dropping one member's messages out of it is a different product; a
  support thread is never checked, because an operator is not a peer and a
  customer must not be able to mute the help desk by blocking an agent. Both
  exclusions are asserted by tests so neither can drift into an accident.

### Changed

- **Floor: `stapel-core>=0.45.0`** (was 0.43.0).
- New checks: `E017`/`W003`/`W004` (block enforcement), `E018` (an
  unrecognized enforcement mode — not a thing to leave implicit for a security
  control), `E020`/`W005` (subject types and their card functions).
- `ConversationResponse` gains `subject` (null on a thread about nothing in
  particular); `CreateConversationRequest` gains `subject_type`/`subject_key`.
  Both are additive — an existing client keeps working unchanged.

## [0.5.1] - 2026-08-24

*(0.5.0 was tagged and never reached PyPI: its moderation-seam tests imported
`stapel_moderation` from an autouse fixture, which errored **every** test in
the file at setup on a clean runner — `ModuleNotFoundError`, green here only
because the shared development virtualenv has the whole fleet installed. The
release gate did its job. **0.5.0 does not exist on PyPI — floor on
`>=0.5.1`**; this release is 0.5.0's feature set unchanged, plus the gate
below. Third instance of this class in one night, after stapel-core 0.44.0 and
a stapel-tools nav-manifest test, which is why the fix is a mechanism rather
than an import.)*

### Fixed — the test suite now declares what it needs, and it is checkable

**`[project.optional-dependencies].test`** is new: the siblings this suite
imports, named in one place, installed by CI as `pip install -e ".[test]"`
instead of a hand-kept package list in a workflow file that no test could
disagree with. `stapel-moderation` and `stapel-cdn` are in it.

**`tests/test_test_dependencies.py`** is the gate. It parses every file of the
suite — including `conftest.py`, and including imports nested inside
functions, fixtures and `try` blocks, which is where both of tonight's hid —
collects the `stapel_*` packages they import, and fails if one is declared
neither as a runtime dependency nor in the `test` extra. "It works in my venv"
stops being a dependency declaration; `pyproject.toml` is. A second test walks
the other direction so the extra cannot rot into a wish list.

**The quieter half of the same defect is also closed.** 0.4.0 added two tests
asserting that chat's attachment types and stapel-cdn's `BUILTIN_MEDIA_KINDS`
are the same set — "asserted rather than agreed by comment". They were wrapped
in `except ImportError: pytest.skip(...)`, stapel-cdn was installed on no CI
runner, and so the agreement was enforced **nowhere** while the changelog said
it was enforced. A skip that can never not happen is not a test. stapel-cdn is
declared now and both tests run.

**`STAPEL_TEST_STRICT_SIBLINGS=1`** (set by both workflows) turns a missing
declared sibling from a skip into a failure. On CI the extra is installed, so
a skip there means the install step did not do what the workflow says — and
that would be exactly this bug wearing its other face.

### Changed — which tests meet the real module, and which do not

The split in `tests/test_moderation_seam.py` is deliberate and is the rule
worth reusing: **a test that claims to prove interop is never faked, and a
test that proves only this module's half must not need the sibling
installed.**

- Chat's own half — the `chat.moderation_content` Function, the tombstone and
  erasure rules, the composite `<conversation_id>:<message_id>` key — needs no
  moderation queue at all. It never did; only the autouse fixture did. That
  fixture is now requested by name, by the tests that actually want it.
- The interop half — registering the target type and reading a message back
  through `stapel_moderation.services.fetch_content`, the host-declaration
  precedence, the reachability of the registered `content_function` — still
  runs against the real stapel-moderation, which is now installed on CI. A
  registered fake there would assert nothing but this suite's own idea of the
  other side of the seam.

No library code changed in this release. `stapel_chat` 0.5.1 is byte-for-byte
0.5.0 in everything a host imports.

## [0.5.0] - 2026-08-24

### Added — a message can be reported, and the report is about the message

stapel-moderation is target-generic: its target registry ships EMPTY and it
learns what a "chat message" is from whoever knows. Nobody did. The only way
to complain about a message anywhere in the fleet was stapel-classified's
**evidence-based** `chat_message` policy — the reporter's own screenshot,
carried in the report and stamped unverified, because no module served a
message's content. This module stores every message it delivers, so that was
never the truth; it was a gap wearing a workaround.

- **`chat.moderation_content`** (comm Function, `schemas/functions/`) — one
  message's live content for an external moderation module: body, attachment
  KEYS, author, and the conversation it came from. Fetched when it is looked
  at, so a case opened hours ago shows the message as it is now, edits
  included. `services.moderation_content` is the same call in-process.
- **`stapel_chat.moderation`** — `MESSAGE_TARGET_POLICY` (the `chat_message`
  policy: `gate: "post"`, no intake topic, `id_field: "message_id"`,
  `verdict_event: None`, `media: False`, the universal taxonomy minus the
  codes that describe goods) and `register_moderation_target()`, called from
  `apps.ready()`.
- **`MODERATION_TARGET_TYPE`** (default `"chat_message"`, `""` disables) — a
  config axis, curated in `docs/capabilities.meta.json`.

**Registered only into a gap.** stapel-moderation's runtime registry layer
outranks settings, so registering unconditionally would silently overwrite a
composite's deliberate policy — stapel-classified declares this very type.
A host declaration always wins; ours fills a hole. Without stapel-moderation
installed nothing here runs: it is not a dependency in either direction.

**A tombstone is gone, not empty.** A deleted or GDPR-erased message has an
empty body by construction, and handing that back would show a moderator a
blank card indistinguishable from a message that said nothing. The new
`services.MessageNotFound` (a `LookupError` — the `*.moderation_content`
family's documented contract) makes moderation answer `target_not_found`
instead, which is also what stops a moderation case from becoming the one
place erased text survives.

There is deliberately **no verdict consumer and no conversation target** — see
MODULE.md §7 for why each is a statement rather than an omission.

### Changed

- `_codegen_settings.settings_kwargs(extra_apps=…)` — test-harness only, so
  the seam is exercised against the real queue instead of a stand-in. The
  contract harness never passes it: a co-mounted module would put its error
  keys in this module's emitted catalogue.

## [0.4.0] - 2026-08-24

### ⚠️ BREAKING — chat and the CDN now speak one vocabulary instead of two

**stapel-cdn 0.16.0 shipped the metadata half of the attachment contract this
module defined in 0.3.x**, and it named some of the same things differently.
Rather than translate between the two, chat adopts the CDN's names. Two names
for one thing, kept in step by comment, is the exact class of seam defect this
fleet keeps paying for — and it is much cheaper to close it now, with one
consumer, than after a frontend has been built against both.

| 0.3.x | 0.4.0 | why |
|---|---|---|
| type `voice` | type **`audio`** | the CDN's media kind for it. A voice-note bubble is a render choice; `audio` is what the thing *is* |
| `waveform_b64` | **`preview_b64` + `preview_kind: "waveform"`** | one preview slot, one discriminator — see below |
| — | `preview_kind`, `poster_url`, `square`, `animated`, `meta_status`, `meta_reason` | new, all from the CDN |

Two tests now assert the agreement rather than a comment: chat's builtin
attachment types and the CDN's `BUILTIN_MEDIA_KINDS` must be the same set, and
each type's `preview_kind` must equal the CDN's `preview`. If they ever drift
again, the suite fails.

### Changed — the preview is a pair, on purpose

`preview_b64` is the bytes; `preview_kind` says what they depict (`blur` /
`poster` / `waveform` / `null`). They are two fields and not one nullable field
because **`preview_kind` follows from the type, so it is known before any
preview exists** — a client can reserve a waveform-shaped box for a voice note
whose waveform the CDN is still rendering. That is the whole point of not
jumping the layout, and collapsing the pair throws it away. The client does not
get to assert `preview_kind` either; the registry decides it.

### Changed — one comm call per message, not one per attachment

Enrichment moved from `cdn.describe` (one ref) to **`cdn.describe_many`** (a
page), which resolves in one query per model. A ten-attachment message costs
one round trip instead of ten. Batches are paged at the CDN's limit of **50
refs per call**, because every snapshot may inline a preview and so the batch
size *is* the response size.

### Changed — degradation is data, and so is a dead ref

- **`meta_status` / `meta_reason` travel with every attachment.** A degraded
  attachment stays renderable, and the reason is named (`ffmpeg_missing`,
  `not_generated`, `preview_over_budget`, `unknown_ref`) so a client can tell
  "still generating" from "this deployment has no ffmpeg" and draw the right
  placeholder for each. An attachment nothing has described yet says so —
  `missing` / `not_described` — rather than presenting unexplained nulls.
- **An unresolvable ref comes back as data, not an exception**, mirroring
  `describe_many`: a message with one dead attachment still renders the other
  nine, and that one carries `meta_reason: "unknown_ref"`.
- **`duration_ms: null` from the CDN now overwrites a client's guess.** `null`
  means *unmeasured* and never zero — a zero-length voice message and an
  unmeasured one are different facts a UI draws differently — so a sender's
  optimistic number must not survive the authority saying it does not know.
  (`preview_b64`, `preview_kind` and `poster_url` are authoritative-null the
  same way; everything else still falls back to the client's value when the
  CDN is silent, which is what keeps a send working during an outage.)

### Changed

- **`MAX_PREVIEW_B64_BYTES` default 8192 → 4096**, matching stapel-cdn's
  `MICRO_PREVIEW_MAX_BYTES` and measured the same way (on the finished `data:`
  URI). A larger number here would have accepted what the authority already
  refused. With `MAX_ATTACHMENTS` at 10 that bounds previews at ~40 KB per
  message; the CDN enforces its own budget by downgrade-then-refuse, never
  truncation, so an over-budget preview arrives as `null` plus a reason rather
  than as a broken image.
- **`stapel-core` floor `>=0.43.0`** (was `0.41.0`) — the floor stapel-cdn
  0.16.0 already stands on. The canonical `SerializerSeamMixin` was adopted in
  0.3.0 and the local copy is already gone.

### Migration

Stored attachments from 0.3.x keep working — `type: "voice"` simply is not a
registered type any more, so a host that shipped 0.3.x voice messages either
re-registers it (`STAPEL_CHAT = {"ATTACHMENT_TYPES": {"voice": {...}}}`) or
rewrites those rows to `audio`. Given 0.3.1 was on PyPI for under an hour and
0.3.0 never published at all, no data migration ships for it: inventing one
would be ceremony for rows that do not exist.

**Tests:** 164 pass (155 on 0.3.1) — the nine new ones cover the batch call, the shared vocabulary, the authoritative null and the named degradation.

## [0.3.1] - 2026-08-24

### Fixed — 0.3.0's tag could not be installed

The `v0.3.0` tag never reached PyPI. `stapel-realtime` 0.1.1 declared
`stapel-core>=0.33.2,<0.34` — the standard one-minor window, and the wrong
discipline for a substrate every socket-serving module builds on, because its
ceiling becomes theirs. 0.3.0 raised its core floor to `>=0.41.0` for the
canonical serializer seam, and the pair was unresolvable:

```
stapel-chat 0.3.0 depends on stapel-core<1.0 and >=0.41.0
stapel-realtime 0.1.1 depends on stapel-core<0.34 and >=0.33.2
ERROR: ResolutionImpossible
```

Fixed upstream in **stapel-realtime 0.1.2** (ceiling widened to `<1.0`; no code
change, its 193 tests pass unmodified against core 0.43 — the frame-type
equality test, not a version range, is what guards that seam). This release
raises the floor to `stapel-realtime>=0.1.2` accordingly.

0.3.1 is 0.3.0 plus that one-line floor. **Everything in the 0.3.0 entry below
describes this release** — read it as the upgrade note.

## [0.3.0] - 2026-08-24 — *tagged but never published; see 0.3.1*

### ⚠️ BREAKING — the WebSocket wire, the attachment shape, and the boot gate

**Read this before upgrading.** Three contracts changed at once and one new
class of deployment now fails `manage.py check` on purpose. Every one of them
exists because of the same finding, described below.

1. **The socket speaks the fleet's v1 envelope.** The flat frames of 0.2.x
   (`{"type": "message", "seq": 3, "body": "hi"}`) are gone. Every frame in
   both directions is now `{"v": 1, "type": ..., "stream": "chat:conv:<id>",
   "payload": {...}}`, with `seq` present on journal frames only. A 0.2.x
   client cannot read a 0.3.0 socket and vice versa.
2. **`attachments` is a list of objects, not a list of strings.** Migration
   `0003` converts existing rows; a bare ref string is still accepted on the
   way in.
3. **A deployment that cannot serve a socket no longer boots.** Five new
   ERROR-level checks (`stapel_chat.E010`–`E014`). There is no setting that
   turns them off, and that is the point — see *Why this is a boot error*.

### The finding

A live product's chat was opened, and Enter did not send. The panel said
"updates every few seconds". Websockets had been built, mounted, proxied and
smoke-tested; the product polled anyway, and nothing anywhere said so.

The root cause was not in this module. A browser cannot set an `Authorization`
header on `new WebSocket()`. The deployment authenticates HTTP with an httpOnly
JWT **cookie**; `stapel_core.django.jwt.channels` reads a token from the
Authorization header, the `Sec-WebSocket-Protocol` subprotocol or `?token=`,
and has no cookie branch. So every browser handshake closed **4401**, the
client read 4401 as a permanent refusal and stopped retrying, and the seam fell
through to its polling half — permanently, silently, and looking exactly like a
product decision. The one end-to-end proof that existed passed an
`Authorization` header a browser can never send.

That is a stapel-core fix and it is reported upstream. What this release owns
is everything that let the fallback stay invisible.

### Why this is a boot error and not a setting

A polling fallback that a product can end up in silently is itself the defect:
it is what made "websockets are done" a false claim. So realtime is not an
option a consumer wires — it is the module, and a deployment that cannot serve
it says so at boot instead of degrading into a timer. There is deliberately no
`REALTIME = False`. A knob would reproduce the defect, because the deployment
that shipped "updates every few seconds" never chose it either.

### Added — realtime, rebuilt on the substrate instead of beside it

- **`ChatConsumer` is now a `stapel_realtime.ResumableStreamConsumer`.** The
  hand-rolled socket is gone. `stapel-realtime`'s own module map named chat as
  one of the three duplicate WebSocket implementations it exists to end; this
  release stops being one. Chat supplies two journal hooks, the participation
  gate and its write frames. Authentication, the envelope, the heartbeat with
  token-expiry re-check, backpressure, revoke-to-kick, the close-code canon and
  the origin guard are all the substrate's, once.
- **`ChatInboxConsumer` — `ws/chat/inbox`.** A conversation list had no socket
  at all, by construction: one route existed and it was per-conversation, so
  the inbox refreshed on a 15-second timer no matter how live the open thread
  was. A chat that polls its inbox is a polling chat. The inbox stream is
  ephemeral (everything on it is recoverable by re-listing over REST) and its
  stream key is derived from the authenticated scope, so the route carries no
  user segment to tamper with.
- **Send, edit and delete over the socket** — `send` / `edit` / `delete` /
  `read` / `delivered` / `activity` frames, all through the same service layer
  the REST views call. One validation path, one emit, one fan-out.
- **`client_msg_id` — idempotent send.** Enter pressed once, socket dropped,
  client retried: one message, not two. Unique per `(conversation,
  client_msg_id)`, echoed back so an optimistic bubble reconciles with the real
  row. There is no draft concept anywhere in the contract, deliberately: a
  compose box is client state, and a save round trip between Enter and the
  message is the thing that must not exist.
- **Every conversation carries `stream_key` and `socket_path`.** A client never
  constructs a socket URL, and a UI that ignores the field is visibly ignoring
  something rather than quietly defaulting to a timer.

### Added — edit, and deletion as a tombstone

- **`PATCH /conversations/{id}/messages/{mid}`** sets the body, stamps
  `edited_at` and returns `edited: true`. Author only, optionally bounded by
  the new `EDIT_WINDOW_S`.
- **`DELETE /conversations/{id}/messages/{mid}` leaves a tombstone**, and
  answers `200` with the stripped row rather than `204`. The id keeps being
  delivered — by history, by replay, by this response — with `body: ""`,
  `attachments: []` and `deleted: true`, precisely so a client cache, a service
  worker or an offline database learns *which id to purge*. An id that stops
  arriving is an id nobody can purge; a row that vanished from the table would
  leave the copy on the client forever, which is the opposite of what a delete
  is for. (Same reasoning as core 0.40/0.41's deletion tombstone: the fact has
  to outlive every window in which somebody could still be holding the thing it
  invalidates.)
- **Retention of the tombstone is permanent.** Unlike a JWT tombstone there is
  no bounded credential lifetime to expire against — a client-side chat cache
  can be offline for months, so no TTL is safe, and the surviving row is an id,
  a sequence and two timestamps. It also keeps `seq` gapless and keeps
  `reply_to` resolvable. The single thing that removes content is erasure,
  which now *also* tombstones rather than deleting (below).
- **`Message.rev_seq` — a second sequence, and the reason edits work at all.**
  `seq` is the message's position in the thread: allocated once, immutable, the
  sort key and the history anchor. `rev_seq` is its position in the
  conversation's revision journal, re-allocated from the same counter on every
  edit and delete. Realtime replay is anchored on `rev_seq`, so a message
  edited or deleted while a client was offline arrives in the catch-up.
  Anchored on `seq` it never could: the row sits behind a cursor the client has
  already acknowledged. **A client upserts by `message_id`, orders by the
  payload's `seq`, and treats the envelope's `seq` purely as a resume cursor.**
- **Erasure publishes the destruction it performs.** The GDPR provider used to
  run `Message.objects.filter(sender_id=...).delete()`. That destroyed the
  content on the server and left every copy on every other participant's
  device, because nothing told those devices which ids had ceased to exist — and
  it tore holes in a sequence the whole protocol assumes is gapless. Erased
  messages now become anonymous tombstones with sequences reserved as one
  contiguous block per thread, and any socket the departing user still holds
  open is revoked before the row authorizing it disappears.

### Added — attachments that render on first paint

`attachments` moves from `["product/<hash>"]` to a list of descriptors carrying
everything a bubble needs to paint without a second round trip **and without
reflowing when the asset lands**:

| type | what it carries |
|---|---|
| `image`, `gif` | `aspect`, `bytes`, `preview_b64` (~16px webp data URI), `variants` |
| `video` | the above plus `duration_ms`, poster in `preview_b64` |
| `voice` | `duration_ms`, `waveform_b64` (a waveform **image**, so the client paints one `<img>`) |
| `file` | `mime`, `ext`, `name` |

- **The type set is an OPEN registry**, merge-over-builtins with `None`
  removing an entry: builtins ← `STAPEL_CHAT["ATTACHMENT_TYPES"]` ←
  `register_attachment_type()`. Stickers are already named as the next type;
  adding one is a settings line, not a reopened contract.
- **The metadata comes from `stapel-cdn` by comm, once, at send time** —
  `call("cdn.describe", {"ref": ...})`, whose answer is merged *over* the
  client's. Nothing is re-derived here: transcoding a 16px webp or drawing a
  waveform is the CDN's job, and a second implementation would be a second
  answer to "how big is this picture". An unreachable CDN leaves the client's
  values in place rather than failing the send.
- Inline previews are bounded (`MAX_PREVIEW_B64_BYTES`, default 8 KiB) and must
  be `data:image/...` URIs — they are untrusted bytes riding inside every
  message frame on their way to other people's screens.

### Added — receipts and activity states

- **Delivery and read receipts.** `ConversationParticipant.last_delivered_seq`
  joins `last_read_seq`; both move forward only, both are returned with the
  conversation, and both fan out `chat.delivered` / `chat.read` as ephemeral
  Signals when they move. Holding a message and having looked at it are two
  different facts, and only the client knows the difference — which is why
  delivery is an explicit call rather than something inferred from an open
  socket.
- **Activity states — another OPEN registry.** `typing`, `recording_audio`,
  `sending_video`, `uploading_file`, `idle` out of the box; "choosing a
  sticker" is a settings line. Each carries a `ttl_s` so an indicator expires
  on its own — the only design that survives a tab closed mid-word. Nothing is
  persisted.

### Added — the checks

| Id | Level | Fires when |
|---|---|---|
| `stapel_chat.E010` | error | `stapel_realtime` is not in INSTALLED_APPS |
| `stapel_chat.E011` | error | No `CHANNEL_LAYERS["default"]` — fan-out is a no-op and the product will poll |
| `stapel_chat.E012` | error | HTTP authenticates by cookie and the Channels middleware cannot read one — **the defect above, as a boot failure** |
| `stapel_chat.E013` | error | `SIGNAL_TRANSPORT` resolves to nothing — dead ticks, a dead inbox, and a journal that still works |
| `stapel_chat.E014` | error | Cookie auth with an empty `STAPEL_REALTIME["ALLOWED_ORIGINS"]` — a cookie is ambient authority, so an unguarded socket is CSWSH of a live conversation |
| `stapel_chat.E015/E016` | error | A malformed attachment-type / activity-state registry entry |

`E012` is a **behavioural probe**, not a version pin: it hands the core's
extractor a handshake carrying only a cookie and reads the verdict off the
result, so it stays true however the core reorganizes. A probe that cannot ask
never asserts.

### Changed

- **`stapel-core` floor `>=0.41.0`** (was `0.36.0`) — the canonical
  `SerializerSeamMixin` / `StapelAPIView` from 0.37.0, and the deletion gate
  whose reasoning the message tombstone reuses.
- **`stapel-realtime>=0.1.1` is a required dependency**, not an extra. The
  extra is now `stapel-chat[realtime]` and pulls Channels;
  `stapel-chat[channels]` stays as an alias for one release.
- `stapel_chat.views.SerializerSeamMixin` is re-exported from
  `stapel_core.django.api.views` — the local copy is deleted. A host that
  subclassed it by name keeps working.
- `routing.py` now mounts two patterns and documents
  `build_websocket_application()` as the host assembly. The hand-written
  `ProtocolTypeRouter` recipe is gone from the docs: three hand-written ASGI
  files are why the fleet had three auth stacks, and in the deployment that
  prompted this release, an origin guard that nobody had put in front of a
  cookie-authenticated socket.
- `unread_count` no longer counts tombstones — a message deleted before you
  read it must not leave a badge you can never clear by reading anything.
- `docs/llms.txt` budget raised deliberately to 4600 tokens (see the Makefile):
  the addressable surface roughly doubled in this release.

### Migration

```
pip install 'stapel-chat[realtime]>=0.3.0'
python manage.py migrate chat        # 0002 schema, 0003 backfill
python manage.py check               # E010-E014 will tell you what is missing
```

Host settings that are now required:

```python
INSTALLED_APPS = [..., "stapel_realtime", "stapel_chat"]
CHANNEL_LAYERS = {"default": {"BACKEND": "channels_redis.core.RedisChannelLayer",
                              "CONFIG": {"hosts": [REDIS_URL]}}}
STAPEL_COMM = {..., "SIGNAL_TRANSPORT": "channels"}
STAPEL_REALTIME = {"ALLOWED_ORIGINS": ["https://app.example.com"]}  # WITH the port
```

and `asgi.py` becomes one call:

```python
from django.core.asgi import get_asgi_application
from stapel_realtime.asgi import build_websocket_application

application = build_websocket_application(http_application=get_asgi_application())
```

Migration `0003` backfills `rev_seq = seq` (a default of 0 would replay every
message on every resume) and converts `["<ref>"]` to `[{"key": "<ref>", "type":
"file"}]`. It cannot invent an aspect ratio or a thumbnail for a historical
row, so it refuses to guess: old attachments render as documents until a host
re-describes them from the CDN.

**Tests:** 155 pass (85 on 0.2.3) — 21 on the socket protocol, 16 on edit and
tombstone semantics, 23 on the attachment registry and the CDN contract, 19 on
the boot checks.

## [0.2.3] - 2026-08-24

### Fixed — history paging now requires the core `direction=prev` fix

`stapel-core` 0.36.0 fixed `AnchorPagination` returning the wrong page for
`direction=prev`. `test_prev_returns_newer_side` had been loosened to
`len(seqs) == 2 and all(s > 2 for s in seqs)` to tolerate the bug instead of
asserting the exact page; it now asserts `seqs == [4, 3]`, matching every
sibling test in the module. The floor on `stapel-core` moves to `>=0.36.0`
since `direction=prev` paging now relies on the fixed semantics.

## [0.2.2] - 2026-08-22

### Added — `routing.py` (the missing mount for the realtime consumer)

`ChatConsumer` has been resumable and store-first since 0.1.0 (hello →
welcome → seq replay → live, seq-dedup, `REPLAY_LIMIT`, `error{resync}`), but
every host had to invent its own mount path — none ever did, so the socket
shipped and stayed unmounted on every deployment, including the client fleet.

`stapel_chat.routing.websocket_urlpatterns` mounts it at
`ws/chat/<uuid:conversation_id>`, mirroring the one existing fleet precedent
(`stapel_video.routing`). Auth stays the host's job — wire it behind core's
G14 `stapel_core.django.jwt.channels.JWTAuthMiddlewareStack`, the same as
every other Channels consumer in the fleet; MODULE.md's new "Host ASGI
assembly" section has the copy-paste `asgi.py` block, since the scaffolder
does not generate this wiring yet.

No behavior change to the consumer itself and nothing breaks for a host that
already hand-rolled its own `routing.py` — this only adds the file that was
missing.

## [0.2.1] - 2026-08-21

### Fixed — `stapel_chat.E005` false positive on every NATS fleet

`E005` asks whether this deployment has workspaces, by asking whether
`workspaces.check_mandate` is reachable. Under `FUNCTION_TRANSPORT=nats` (or
any dotted custom transport), `comm.function_unreachable_reason` returns
`None` unconditionally — by its own docstring, nothing at boot can, or
should, prove a bus provider is up. The check read that "not provably
unreachable" as "workspaces present" and fired `E005` on every such fleet
running the shipped provider, whether or not workspaces was actually there
(found on a client NATS deploy).

`E005` now only fires where the answer is provable at boot — `inprocess`/
`http` `FUNCTION_TRANSPORT`, where the local registry or the route table
settles it. Over a bus transport it downgrades to a new `stapel_chat.W002`:
an honest "cannot verify" advisory rather than a guess dressed up as a
verdict. A deployment that genuinely has workspaces behind the bus and is
still running the shipped provider keeps its live tenancy hole either way —
`W002` says so in its own message — but it is not asserted as a boot-time
fact this process cannot actually check.

## [0.2.0] - 2026-08-16

### Security — ask who may operate before the participant row answers

`SupportAssignView` was first-come-served behind `IsAuthenticated`. Assigning
writes a `ConversationParticipant` with `role=OPERATOR`, and every later check
on the thread asked the participant table — which then answered with the row
the caller had just minted. One POST and a stranger's support conversation was
readable, postable and resolvable by an account holding no mandate anywhere.

- `ScopeProvider.can_operate(request, conversation=None)` — the question that
  comes *before* the participant row. The support queue, the claim, and
  resolve/reopen all ask it first. False means no; `MandateUnavailable` (503)
  means "could not find out" — admitting on a failed lookup is how the seam was
  open to begin with. Deliberately not applied to the customer half: a person
  opening a ticket typically holds no mandate, and refusing them would close
  the product to fix the door.
- `DefaultScopeProvider` answers it from the third principal state
  (`stapel_core.django.scope`), so a registered account with no mandate is not
  an operator of anything; in a genuinely standalone deployment it stays
  permissive and `checks.py` says so out loud.
- New system checks: `stapel_chat.E005` / `W001` — the shipped single-scope
  default carrying a multi-tenant host is now an error, not a silence.
  Importability and type were the only things ever validated here.

**Breaking for custom providers**: `can_operate` is abstract on `ScopeProvider`.
A host that subclasses it directly must implement the method (or mix in
`stapel_core.django.scope.MandateScopeMixin`), which is why this is 0.2.0 and
not a patch.

### Changed — `stapel-core` floor raised to 0.27.0

`django/scope.py` — `MandateScopeMixin` and `check_shipped_scope_provider` —
exists only in 0.27.0, and core owns `error.503.mandate_unavailable` in the
committed `docs/errors.json`.

## [0.1.9] - 2026-08-15

### Changed — `stapel-core` floor raised to 0.26.0

`docs/errors.json` carries an `owner` per entry, and only stapel-core 0.26.0
emits it. The floor lagged behind, so a consumer resolving an older core
regenerated an artifact without `owner` and the drift gate went red — the
field was declared but never required. The floor now matches the artifact
that is committed.

## [0.1.8] - 2026-08-02

### Added
- `docs/llms.txt` — the fifth contract artifact, an agent-sized slice of the
  schema/flows/errors/capabilities triad, wired into `make contract` /
  `make contract-check` (badge-canon §3).
- Badge canon in README, Python 3.14 classifier.
- CI matrix now tests Python 3.14 (the version actually in production),
  alongside the existing 3.11-3.13.

### Fixed
- `docs/capabilities.json`, `docs/flows.json`, `docs/errors.json`,
  `docs/llms.txt` and `CONFIG.MD` now ship in the wheel via `package-data`
  (#184); previously repo-only, invisible to `--from-installed` tooling.

## [0.1.6] - 2026-07-17

Fix-up #2: 0.1.5's regen still baked the old version into
`docs/capabilities.json` (`make contract` ran before the version bump
landed). Re-ran with 0.1.6 already in `pyproject.toml`; verified match,
suite green.

## [0.1.5] - 2026-07-17

Fix-up: 0.1.4's CI/publish failed on contract drift — `docs/capabilities.json`
embeds the package version and wasn't regenerated for the 0.1.4 bump.
Regenerated via `make contract`; no other diff.

## [0.1.4] - 2026-07-17

Fleet follow-up to stapel-core 0.12.0 (legacy shim sweep). No source
changes needed. Full suite green against core 0.12.0.

### Changed
- `stapel-core` dependency ceiling `<0.12` → `<0.13` (base + `channels`/`all` extras).

## [0.1.3] - 2026-07-17

### Removed
- Dead `default_app_config` in the package `__init__` — the pattern was
  deprecated in Django 3.2 and removed in Django 4.1; `AppConfig` is
  auto-discovered. Inert on every supported Django, no behavior change.

## [0.1.2] - 2026-07-17

### Changed
- `stapel-core` ceiling raised `>=0.10,<0.11` → `>=0.10,<0.12` in both the
  base dependency and the `channels` extra (core 0.11 fleet re-pin:
  default bus, nav, config-checks, error params/language — additive for
  modules).
- Contract artifacts regenerated (version bump); no other drift.

## [0.1.0] - 2026-07-10

Initial alpha release.

### Added
- **Conversations** — one model, three kinds: `direct` (1:1, idempotent by
  participant pair per scope), `group`, and `support`. Participants carry a
  role (`member` / `operator`) and a per-participant read marker.
- **Messages** — monotonic per-conversation `seq` (gapless, allocated under a
  row lock with a unique-constraint + retry backstop), `text` / `system` kinds,
  optional reply, and opaque attachment keys (files live in the host's CDN —
  the module stores keys only).
- **Send path** — persist the row and emit `chat.message` in one transaction
  (outbox / `mutate_and_emit`); best-effort realtime fan-out scheduled
  `on_commit`.
- **Read markers & unread counts**, **mark-read** (monotonic).
- **History & conversation lists** — anchor-paginated (core `AnchorPagination`);
  message history anchors on `seq`, newest-first, both directions.
- **Support layer** — unassigned queue, first-come `assign` (emits
  `chat.support.assigned`), `open` / `pending` / `resolved` statuses with
  `reopen`.
- **Realtime** — optional Channels consumer (`stapel_chat.consumers.ChatConsumer`)
  on `stapel_core.django.jwt.channels`: live delivery, resume-by-`seq` replay,
  resync on too-wide gaps. Correctness never depends on delivery.
- **Config axes** — `CHAT_KINDS`, `ATTACHMENTS`, `MAX_BODY_LENGTH`; the one
  extension seam is `SCOPE_PROVIDER`.
- **Contract** — per-module `docs/{schema,flows,errors,capabilities}.json` +
  emit/consume JSON schemas; GDPR `user.deleted` handler.

[0.1.0]: https://github.com/usestapel/stapel-chat/releases/tag/v0.1.0
