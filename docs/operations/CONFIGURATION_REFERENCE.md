# Configuration Reference

This document provides a comprehensive reference for all environment variables and configuration
options in Family Assistant.

## Configuration Hierarchy

Configuration is loaded in the following order (later sources override earlier ones):

1. **Code Defaults** - Built-in defaults in `__main__.py`
2. **config.yaml** - Main configuration file
3. **Environment Variables** - Runtime overrides (highest priority)
4. **CLI Arguments** - Command-line overrides (highest priority for supported options)

Environment variables can be set directly or loaded from a `.env` file.

______________________________________________________________________

## Core Configuration

### DATABASE_URL

Database connection string for the application.

| Property  | Value                                                            |
| --------- | ---------------------------------------------------------------- |
| Required  | No                                                               |
| Default   | `sqlite+aiosqlite:///family_assistant.db`                        |
| Sensitive | Yes (may contain credentials)                                    |
| Example   | `postgresql+asyncpg://user:pass@localhost:5432/family_assistant` |

Supports SQLite (for development) and PostgreSQL (for production). PostgreSQL is recommended for
production use with pgvector extension for vector search.

______________________________________________________________________

### POSTGRES_STATEMENT_TIMEOUT_MS

Server-side ceiling, in milliseconds, on any single PostgreSQL statement the application runs.

| Property  | Value         |
| --------- | ------------- |
| Required  | No            |
| Default   | `60000` (60s) |
| Sensitive | No            |
| Example   | `30000`       |

A backstop, not a latency target — nothing the application runs should come close to it. It exists
so that a statement whose caller has gone away cannot keep consuming database capacity indefinitely;
without it, a request cancelled after 2.9 seconds left its query running for 41 minutes. Set `0` to
disable, which is PostgreSQL's own meaning for the setting.

Startup migrations are exempt: they run on a connection from this same pool, so the migration runner
lifts the ceiling for their duration (a large index build or backfill is the one place a long
statement is legitimate). The exemption is local to the migration transaction and disappears when
that transaction commits. Ignored on SQLite.

______________________________________________________________________

### SERVER_URL

Base URL of the running server, used for generating links and webhooks.

| Property  | Value                           |
| --------- | ------------------------------- |
| Required  | No                              |
| Default   | `http://localhost:8000`         |
| Sensitive | No                              |
| Example   | `https://assistant.example.com` |

______________________________________________________________________

### METRICS_ENABLED

Whether to serve Prometheus metrics. Off by default: the endpoint has no authentication of its own
and carries token spend, model line-up and error rates, so a deployment that wants it says so. See
[MONITORING.md](MONITORING.md#metrics) for the metric reference.

| Property  | Value   |
| --------- | ------- |
| Required  | No      |
| Default   | `false` |
| Sensitive | No      |
| Example   | `true`  |

______________________________________________________________________

### METRICS_BIND_HOST

Address the metrics endpoint binds. Defaults to loopback, so enabling metrics does not by itself
expose them to the network. Set to `0.0.0.0` when the scraper is not on the same host — a Kubernetes
pod scrape reaching the pod IP, for instance. Getting this wrong breaks scraping, which is visible;
the opposite default would publish the data, which is not.

| Property  | Value       |
| --------- | ----------- |
| Required  | No          |
| Default   | `127.0.0.1` |
| Sensitive | No          |
| Example   | `0.0.0.0`   |

______________________________________________________________________

### METRICS_PORT

Port the metrics endpoint listens on. Deliberately separate from the application port: the
application port is normally published by an Ingress in its entirety, and token spend, model line-up
and error rates should not be public. Do not route this port from an Ingress.

Setting it equal to `SERVER_PORT` while metrics are enabled is a startup error. The exporter binds
first, so on a collision it is the application that fails to bind — in a background task nobody
observes, leaving a process that is up and serving metrics for an API that is gone.

| Property  | Value  |
| --------- | ------ |
| Required  | No     |
| Default   | `9090` |
| Sensitive | No     |
| Example   | `9100` |

______________________________________________________________________

### TIMEZONE

Default timezone for date/time operations.

| Property  | Value                                     |
| --------- | ----------------------------------------- |
| Required  | No                                        |
| Default   | `UTC` (or as configured in `config.yaml`) |
| Sensitive | No                                        |
| Example   | `Australia/Sydney`                        |

Uses IANA timezone database identifiers.

______________________________________________________________________

### DEV_MODE

Enable development mode features.

| Property  | Value   |
| --------- | ------- |
| Required  | No      |
| Default   | `false` |
| Sensitive | No      |
| Example   | `true`  |

Enables development-specific features like hot reloading and debug endpoints.

______________________________________________________________________

## Task Worker Pool

Background work -- reminders, delegated runs, automations, indexing and the nightly cleanups -- runs
on a pool of in-process task workers. The pool has two kinds of worker, and each is sized
separately. See [docs/design/task-queue-priority-lanes.md](../design/task-queue-priority-lanes.md)
for the lanes themselves.

### task_worker_count

Number of **general** workers. A general worker runs any queued task it has a handler for, taking
interactive work (reminders, confirmations, delegated runs, automations) ahead of background work
(indexing, cleanups) whenever both are due.

| Property  | Value |
| --------- | ----- |
| Required  | No    |
| Default   | `2`   |
| Sensitive | No    |
| Example   | `4`   |

### reserved_task_worker_count

Number of **reserved** workers, in addition to the general ones. A reserved worker runs interactive
tasks only, so a burst of background work cannot delay a reminder or a confirmation.

| Property  | Value |
| --------- | ----- |
| Required  | No    |
| Default   | `1`   |
| Sensitive | No    |
| Example   | `2`   |

Background LLM turns -- delegated runs, a web thread's first turn, delegation follow-ups, scheduled
callbacks and reminders, and memory reviews -- do not hold a worker while they run; see
`max_background_turns`.

### max_background_turns

How many background turns may run at once: delegated runs' turns, including a web thread's first
turn, the follow-up turns that deliver a delegation's result, scheduled callbacks and reminders
(including scripts' and automations' wakes), and memory reviews. None of them occupies a worker
while it runs, and a turn cut off by a restart is resumed rather than failed. Delegated and
follow-up turns run on budgets of their own rather than a worker's handler timeout; a callback or
memory review still runs under its task's handler timeout, and is retried when it overruns. This
bounds model and tool load. A run that finds every slot taken stays queued and tries again a few
seconds later; a delivery is not held back, because its run was already admitted. See
[docs/design/background-turns-off-the-task-worker.md](../design/background-turns-off-the-task-worker.md).

| Property  | Value |
| --------- | ----- |
| Required  | No    |
| Default   | `4`   |
| Sensitive | No    |
| Example   | `6`   |

### Restarts and in-progress turns

A web, iOS or Telegram chat turn that is running when the process stops is resumed by the next
process; Telegram slash-command turns are not. On SIGTERM the process suspends running turns at a
safe point (letting a tool that has started finish), waits up to 60 seconds for them, and hands them
off so the replacement resumes them as soon as its task workers start. A turn on a Claude Code tier
is interrupted cleanly instead, after 45 seconds if a tool is still running, and the replacement
resumes the same Claude Code session. A turn killed without a graceful shutdown (SIGKILL, OOM, node
loss) is resumed about two minutes later, once its lease expires. Resumption runs on the task worker
pool as an interactive `resume_interrupted_turn` task.

Give the pod at least 90 seconds to stop (`terminationGracePeriodSeconds`; Kubernetes defaults to
30\) so the suspension window and the rest of shutdown fit inside it. See
[docs/design/turn-resumption-across-restarts.md](../design/turn-resumption-across-restarts.md).

______________________________________________________________________

## Privacy Policy Page

Every deployment serves a privacy policy at `/privacy`. The path is in `PUBLIC_PATHS`, so it renders
without authentication — App Store Connect and TestFlight require a policy URL reachable by
reviewers who have no account. Use your `SERVER_URL` with `/privacy` appended as the privacy policy
URL.

The policy text lives in `src/family_assistant/templates/privacy_policy.html.j2` and describes the
software's data handling; the two settings below identify the operator of your instance, who is the
data controller.

### PRIVACY_POLICY_OPERATOR

Name of the person or household operating this instance, shown in the policy.

| Property  | Value                                                    |
| --------- | -------------------------------------------------------- |
| Required  | No                                                       |
| Default   | `the person who operates this Family Assistant instance` |
| Sensitive | No                                                       |
| Example   | `The Garrett household`                                  |

______________________________________________________________________

### PRIVACY_POLICY_CONTACT_EMAIL

Contact address for privacy questions and data deletion requests. When unset, the policy directs
readers to the operator instead of showing an address. Set it on any instance reachable from the
internet, and especially where email intake is enabled — inbound mail can come from people who are
not users of the instance and have no other way to reach its operator.

| Property  | Value                 |
| --------- | --------------------- |
| Required  | No                    |
| Default   | Unset                 |
| Sensitive | No                    |
| Example   | `privacy@example.com` |

______________________________________________________________________

## Storage Paths

### DOCUMENT_STORAGE_PATH

Directory for storing uploaded documents.

| Property  | Value                                 |
| --------- | ------------------------------------- |
| Required  | No                                    |
| Default   | `/mnt/data/files`                     |
| Sensitive | No                                    |
| Example   | `/var/lib/family-assistant/documents` |

______________________________________________________________________

### ATTACHMENT_STORAGE_PATH

Directory for storing email attachments.

| Property  | Value                                   |
| --------- | --------------------------------------- |
| Required  | No                                      |
| Default   | `/mnt/data/mailbox/attachments`         |
| Sensitive | No                                      |
| Example   | `/var/lib/family-assistant/attachments` |

______________________________________________________________________

### CHAT_ATTACHMENT_STORAGE_PATH

Directory for storing chat message attachments.

| Property  | Value                                        |
| --------- | -------------------------------------------- |
| Required  | Yes (for production)                         |
| Default   | `/tmp/chat_attachments`                      |
| Sensitive | No                                           |
| Example   | `/var/lib/family-assistant/chat-attachments` |

> **⚠️ WARNING**: The default `/tmp/chat_attachments` is for development only. Files in `/tmp` may
> be deleted on reboot. Configure a persistent path for production.

______________________________________________________________________

### SHARED_WORKSPACE_PATH

The shared workspace (`shared_workspace_path`): the directory the `workspace_*` tools read and
write, and which AI workers mount (see [AI Workers](#ai-workers)).

| Property  | Value                                 |
| --------- | ------------------------------------- |
| Required  | No                                    |
| Default   | `/workspace`                          |
| Sensitive | No                                    |
| Example   | `/var/lib/family-assistant/workspace` |

______________________________________________________________________

### DOCS_USER_DIR

Directory containing user documentation files.

| Property  | Value                                       |
| --------- | ------------------------------------------- |
| Required  | No                                          |
| Default   | `docs/user` (or `/app/docs/user` in Docker) |
| Sensitive | No                                          |
| Example   | `/app/docs/user`                            |

______________________________________________________________________

## User Identities

Use top-level `users` to map each human to a canonical application user id across web/OIDC,
Telegram, and email intake. This is the id stored on durable confirmations and other user-scoped
records.

```yaml
users:
  - id: "alice@example.com"
    label: "Alice"
    oidc:
      emails:
        - "alice@example.com"
      subjects: []
    telegram:
      user_ids:
        - 123456789
      developer: true
    email_intake:
      sender_addresses:
        - "alice@gmail.com"
      recipient_addresses:
        - "assistant+alice@mg.example.com"
```

Use the stable Keycloak/OIDC email as `id` unless you have a stronger local convention. Telegram
`user_ids` are Telegram user IDs, not chat IDs.

The optional `label` is the human-friendly display name the assistant uses to address the user (for
example in the web chat). When a web/OIDC or API-token user has a `label`, the assistant uses it
instead of a generic placeholder; if it is omitted the assistant falls back to the OIDC display name
and then the canonical `id`. It is also the name a memory review attributes an entry to — see
[Who a review says said something](#who-a-review-says-said-something).

When `users` is configured, unknown OIDC users, Telegram users, and required email mappings are
rejected at the interface boundary. When it is empty, the app keeps the legacy behavior:
`allowed_user_ids`, `developer_chat_id`, and `email_intake.user_mappings`.

If you do not want Telegram identifiers in `config.yaml`, keep the non-sensitive user shape in YAML
and inject sensitive identity details with `USER_IDENTITIES_FILE`:

```yaml
users:
  - id: "alice@example.com"
    oidc:
      emails:
        - "alice@example.com"
    email_intake:
      sender_addresses:
        - "alice@gmail.com"
```

```yaml
# /run/secrets/family-assistant-users.yaml
users:
  - id: "alice@example.com"
    telegram:
      user_ids:
        - 123456789
      developer: true
```

```bash
USER_IDENTITIES_FILE=/run/secrets/family-assistant-users.yaml
CHAT_ID_TO_NAME_MAP='123456789:Alice'
```

The file can contain either a top-level `users:` list or a bare user list. Entries are merged into
`config.yaml` by `id`, so secret-backed files can add only the sensitive fields. This is useful for
GitOps deployments that keep numeric Telegram IDs and display names in a Kubernetes Secret or
SealedSecret while leaving email/OIDC mappings editable in the normal config.

### Migration From Legacy Identity Settings

| Legacy field                                       | New field                                  |
| -------------------------------------------------- | ------------------------------------------ |
| `allowed_user_ids`                                 | `users[].telegram.user_ids`                |
| `developer_chat_id`                                | `users[].telegram.developer: true`         |
| `email_intake.user_mappings[].user_id`             | `users[].id`                               |
| `email_intake.user_mappings[].sender_addresses`    | `users[].email_intake.sender_addresses`    |
| `email_intake.user_mappings[].recipient_addresses` | `users[].email_intake.recipient_addresses` |

`email_intake.allowed_sender_addresses` and `allowed_recipient_addresses` are still security
allowlists. They answer "which inbound addresses are accepted at all"; `users[].email_intake`
answers "which canonical user owns this accepted email".

______________________________________________________________________

## Email Intake Security

The `/webhook/mail` endpoint accepts Mailgun inbound email webhooks. Use this configuration when
Mailgun routes are enabled, especially before allowing any assistant action from forwarded email.

```yaml
email_intake:
  mailgun_webhook_signing_key: "your-mailgun-http-webhook-signing-key"
  mailgun_signature_max_age_seconds: 300

  allowed_sender_addresses:
    - "alice@gmail.com"
    - "bob@gmail.com"

  allowed_recipient_addresses:
    - "assistant-intake@mg.example.com"
    - "assistant+alice@mg.example.com"
    - "assistant+bob@mg.example.com"

  require_authenticated_sender: true

  require_user_mapping: true

  enable_actions: true
  action_profile_id: "email_intake"

  outbound_mailgun_domain: "mg.example.com"
  outbound_from_address: "Family Assistant <assistant@mg.example.com>"

  max_raw_request_bytes: 26214400
  max_attachment_bytes: 10485760
  max_total_attachment_bytes: 26214400
```

Set secret values with environment variables where possible:

```bash
MAILGUN_WEBHOOK_SIGNING_KEY=your-mailgun-http-webhook-signing-key
MAILGUN_OUTBOUND_API_KEY=your-mailgun-messages-api-key
EMAIL_INTAKE_ENABLE_ACTIONS=true
```

### mailgun_webhook_signing_key

Mailgun HTTP webhook signing key for the receiving domain. Set it from the
`MAILGUN_WEBHOOK_SIGNING_KEY` environment variable; find the value in the Mailgun dashboard under
Sending → Webhooks.

| Property  | Value                                   |
| --------- | --------------------------------------- |
| Required  | Yes when any email intake policy is set |
| Default   | `null`                                  |
| Sensitive | **Yes**                                 |
| Example   | `0123456789abcdef0123456789abcdef`      |

If this key is unset, the app skips Mailgun signature verification only for permissive indexing-only
deployments. If sender allowlists, recipient allowlists, sender authentication, or user mapping are
enabled, the webhook fails closed until the signing key is configured. This prevents direct HTTP
clients from forging Mailgun form fields such as `sender`, `recipient`, `dmarc`, `spf`, and `dkim`.

### allowed_sender_addresses

Authorized email accounts that may forward messages into the assistant.

These are the SMTP envelope senders reported by Mailgun in the `sender` form field. In the common
CUJ where Alice forwards an order confirmation from Gmail, this should contain Alice's Gmail
address, not the merchant's address from the original forwarded message.

| Property  | Value                        |
| --------- | ---------------------------- |
| Required  | Recommended for email intake |
| Default   | `[]` (unrestricted)          |
| Sensitive | No                           |
| Example   | `["alice@gmail.com"]`        |

Use concrete lowercase addresses. If this list is non-empty, the Mailgun signing key must also be
set.

### allowed_recipient_addresses

Mailgun inbound addresses or aliases that this app should accept.

These are the recipient addresses Mailgun reports in the `recipient` form field. They are addresses
at your Mailgun receiving domain, not the order vendor's email address and not the human user's
normal Gmail address unless Gmail is also the Mailgun recipient. Examples:

- Shared intake mailbox: `assistant-intake@mg.example.com`
- Per-user aliases: `assistant+alice@mg.example.com`, `assistant+bob@mg.example.com`
- Per-user local parts: `alice@mg.example.com`, `bob@mg.example.com`

Mailgun can route a catch-all or regex recipient pattern to the same `/webhook/mail` endpoint, while
the app uses `allowed_recipient_addresses` to reject unexpected recipients. Per-user recipient
aliases add friction because operators need to provision or communicate the aliases, but they give a
clean way to distinguish which user intended the email intake path.

| Property  | Value                                     |
| --------- | ----------------------------------------- |
| Required  | Recommended for production Mailgun routes |
| Default   | `[]` (unrestricted)                       |
| Sensitive | No                                        |
| Example   | `["assistant+alice@mg.example.com"]`      |

If this list is non-empty, the Mailgun signing key must also be set.

### User Mapping

`users[].email_intake` resolves accepted inbound email to a canonical application user id. The
resolved value is stored on the received email as `target_user_id`, so later action-processing and
confirmation flows can deterministically choose the right user context.

Mappings can match by authorized forwarding sender, by Mailgun recipient alias, or by both:

```yaml
users:
  - id: "alice@example.com"
    oidc:
      emails: ["alice@example.com"]
    email_intake:
      sender_addresses: ["alice@gmail.com"]
      recipient_addresses: ["assistant+alice@mg.example.com"]

email_intake:
  require_user_mapping: true
```

When `require_user_mapping` is true, accepted email must map to exactly one configured user. If no
mapping matches, the webhook returns `401`. If sender and recipient mappings point to different
users, the webhook also returns `401` rather than guessing.

For the least operational friction, map each user's stable forwarding address in `sender_addresses`.
For stronger routing and clearer confirmation behavior, also give each user a Mailgun inbound alias
and include it in `recipient_addresses`.

| Option                 | Default | Recommended for actions |
| ---------------------- | ------- | ----------------------- |
| `require_user_mapping` | `false` | `true`                  |
| `users[].email_intake` | `[]`    | One entry per user      |

If `require_user_mapping` is true or `users[].email_intake` is non-empty, the Mailgun signing key
must also be set.

### Action Processing

`enable_actions` controls whether accepted, mapped inbound emails become assistant turns. When it is
false, the webhook stores and indexes email only. When it is true, the webhook enqueues an
`email_intake_action` task for the restricted `action_profile_id` profile.

Action-capable email intake should use all of these controls together:

| Option                         | Recommended    |
| ------------------------------ | -------------- |
| `mailgun_webhook_signing_key`  | Set            |
| `allowed_sender_addresses`     | Set            |
| `allowed_recipient_addresses`  | Set            |
| `require_authenticated_sender` | `true`         |
| `require_user_mapping`         | `true`         |
| `enable_actions`               | `true`         |
| `action_profile_id`            | `email_intake` |

The built-in `email_intake` profile treats email body text, forwarded content, HTML, links, and
attachments as untrusted evidence. Its policy allows bounded reads, blocks destructive/code/browser/
delegation/worker/automation tools, and requires durable confirmation for calendar writes, note
writes, reminders, callbacks, and messages to known users. Confirmation is surfaced through trusted
interfaces such as Telegram or Web, not by trusting the email body.

### Outbound Email Replies

Outbound email support is reply-only. The email interface resolves `email:{received_email_id}` back
to the stored inbound email and sends text only to the envelope sender address from that row, and
only when that sender address is explicitly mapped to the resolved user in
`users[].email_intake.sender_addresses`. Recipient-only mappings can route an inbound email to a
user for storage and confirmation creation, but they do not authorize emailing assistant responses
back to arbitrary external senders. This is intentional: the email intake profile may use bounded
read tools, so outbound replies require a per-user sender mapping to avoid data exfiltration. It is
not a general-purpose arbitrary-recipient email tool.

The assistant's answer to an inbound email is a reply-all: it goes to the mapped sender and copies
every other address on that email's `To` and `Cc` lines, minus the sender and the assistant's own
addresses (the envelope recipient, `outbound_from_address` and `allowed_recipient_addresses`). If
none of the assistant's addresses is on those lines, the sender Bcc'd it, and nobody else is copied.
The turn's prompt names everyone who will read the reply. Other messages on the conversation, such
as confirmation results, go to the sender only. The copied people never receive anything the sender
did not address to them, but they do read model output from a turn that can use the profile's read
tools. That is an accepted residual: the authenticated sender chose them, and the prompt tells the
model to leave out private household details nobody asked it to share.

| Option                     | Default        | Environment variable             | Sensitive |
| -------------------------- | -------------- | -------------------------------- | --------- |
| `outbound_mailgun_api_key` | `null`         | `MAILGUN_OUTBOUND_API_KEY`       | Yes       |
| `outbound_mailgun_domain`  | `null`         | `MAILGUN_OUTBOUND_DOMAIN`        | No        |
| `outbound_from_address`    | `null`         | `EMAIL_OUTBOUND_FROM_ADDRESS`    | No        |
| `outbound_timeout_seconds` | `10.0`         | None                             | No        |
| `enable_actions`           | `false`        | `EMAIL_INTAKE_ENABLE_ACTIONS`    | No        |
| `action_profile_id`        | `email_intake` | `EMAIL_INTAKE_ACTION_PROFILE_ID` | No        |

If outbound Mailgun settings are absent, or the inbound sender is not mapped in
`users[].email_intake.sender_addresses` for the resolved user, email action processing can still
create confirmations and store conversation history, but final email replies are not delivered.

### Sender Authentication Policy

`require_authenticated_sender` makes the webhook require a DMARC `pass` result that the app computes
locally from the raw MIME message. The app verifies DKIM signatures and evaluates DMARC alignment
with [`authheaders`](https://pypi.org/project/authheaders/) and
[`dkimpy`](https://pypi.org/project/dkimpy/); it no longer trusts Mailgun's `dmarc`, `SPF`, or
`Dkim` form fields or the embedded `Authentication-Results` header.

Because local DKIM verification needs the byte-exact raw message, Mailgun must be configured to
forward the MIME payload rather than the parsed representation. Mailgun only includes the raw
message in the `body-mime` form field when the route's Destination URL path ends in `mime` or
`raw-mime`; otherwise it sends parsed `body-plain`/`body-html` fields instead. The app therefore
exposes the same webhook at both `/webhook/mail` and `/webhook/mail/mime`. Point the Mailgun route
at the `/webhook/mail/mime` URL so Mailgun triggers raw-MIME forwarding. When
`require_authenticated_sender` is true, requests without `body-mime` fail closed with `401`. DMARC
failures always fail closed.

DMARC authenticates the `From:` header, while `allowed_sender_addresses` and the user mapping read
the SMTP envelope sender, which any client can set. So the policy also requires the message to have
exactly one `From:` address and that address to equal the envelope sender. Otherwise a message from
an attacker's own DMARC-passing domain, sent with a forged allowlisted envelope sender, would be
accepted. Mail sent directly from a user's mailbox (including a forward) satisfies this. The
sender's domain must publish a DMARC record: without one the result is `none`, not `pass`, even when
DKIM and SPF pass.

| Option                         | Default | Recommended |
| ------------------------------ | ------- | ----------- |
| `require_authenticated_sender` | `false` | `true`      |

If `require_authenticated_sender` is true, the Mailgun signing key must also be set.

The setting also decides whose words an email turn treats as a request. With it on, mail whose
envelope sender is mapped to the target user in `users[].email_intake.sender_addresses` carries the
text that sender typed as a trusted request, separate from the quoted, forwarded and signature
material, so the `email_intake` profile's `review` rules can be satisfied by tool-call review. With
it off, the whole email stays untrusted material and reviewed calls escalate to confirmation. See
[email-authored-request.md](../design/email-authored-request.md).

### Size Limits

Application-level payload limits for inbound email.

| Option                       | Default    | Meaning                                 |
| ---------------------------- | ---------- | --------------------------------------- |
| `max_raw_request_bytes`      | `26214400` | Full webhook request body limit         |
| `max_attachment_bytes`       | `10485760` | Per-attachment limit                    |
| `max_total_attachment_bytes` | `26214400` | Total attachments for one inbound email |

The webhook checks `Content-Length` before buffering the request body when the header is present,
and also checks the actual buffered body length.

______________________________________________________________________

## Authentication - Telegram

### TELEGRAM_BOT_TOKEN

Telegram Bot API token from BotFather.

| Property  | Value                                           |
| --------- | ----------------------------------------------- |
| Required  | Yes (for Telegram integration)                  |
| Default   | None                                            |
| Sensitive | **Yes**                                         |
| Example   | `123456789:ABCdefGHIjklMNOpqrsTUVwxyz123456789` |

Obtain from [@BotFather](https://t.me/botfather) on Telegram.

______________________________________________________________________

### ALLOWED_USER_IDS

Comma-separated list of Telegram user IDs allowed to interact with the bot.

| Property  | Value                  |
| --------- | ---------------------- |
| Required  | **Yes** (for security) |
| Default   | Empty                  |
| Sensitive | No                     |
| Example   | `100000001,123456789`  |

> **⚠️ SECURITY WARNING**: If this is empty or unset, the bot will accept messages from **any
> Telegram user**. Always set this in production to restrict access to authorized users only.

Also accepts `ALLOWED_CHAT_IDS` as an alias.

______________________________________________________________________

### DEVELOPER_CHAT_ID

Telegram chat ID for receiving error notifications and system alerts.

| Property  | Value       |
| --------- | ----------- |
| Required  | No          |
| Default   | None        |
| Sensitive | No          |
| Example   | `100000001` |

______________________________________________________________________

### CHAT_ID_TO_NAME_MAP

Mapping of Telegram chat IDs to display names.

| Property  | Value               |
| --------- | ------------------- |
| Required  | No                  |
| Default   | Empty               |
| Sensitive | No                  |
| Example   | `123:Alice,456:Bob` |

Format: comma-separated `chat_id:name` pairs.

______________________________________________________________________

### USER_IDENTITIES_FILE

Path to a YAML file containing user identity entries to merge into top-level `users`.

| Property  | Value                                                    |
| --------- | -------------------------------------------------------- |
| Required  | No                                                       |
| Default   | Unset                                                    |
| Sensitive | Yes, if the file contains sensitive identity identifiers |
| Example   | `/run/secrets/family-assistant-users.yaml`               |

The file can contain either:

```yaml
users:
  - id: "alice@example.com"
    telegram:
      user_ids: [123]
```

or:

```yaml
- id: "alice@example.com"
  telegram:
    user_ids: [123]
```

Entries are merged with configured users by `id`. Nested objects are deep-merged; lists follow
normal YAML config semantics and are replaced by the overlay value.

______________________________________________________________________

### message_batching_config (config.yaml)

How incoming Telegram messages are coalesced into one turn.

| Key                            | Default     | Meaning                                                                       |
| ------------------------------ | ----------- | ----------------------------------------------------------------------------- |
| `strategy`                     | `"default"` | `"default"` waits `delay_seconds` after the last message; `"none"` starts now |
| `delay_seconds`                | `5.0`       | Quiet period before a batch of plain messages starts a turn                   |
| `media_group_quiet_seconds`    | `1.0`       | Quiet period for an album once every expected photo has arrived               |
| `media_group_max_wait_seconds` | `60.0`      | Longest wait for an album whose attachments are still downloading             |

The delay lets a question followed by a forward or a file ("can you print this?" plus the PDF) reach
the assistant as one request. A message sent while a turn is already running steers that turn
instead of waiting for the delay.

______________________________________________________________________

## AI/LLM Services

### GEMINI_API_KEY

Google Gemini API key for Google AI models.

| Property  | Value                     |
| --------- | ------------------------- |
| Required  | Yes (for Google provider) |
| Default   | None                      |
| Sensitive | **Yes**                   |
| Example   | `AIzaSy...`               |

Required when using `provider: "google"` in service profiles or for video generation.

______________________________________________________________________

### OPENAI_API_KEY

OpenAI API key for GPT models.

| Property  | Value                     |
| --------- | ------------------------- |
| Required  | Yes (for OpenAI provider) |
| Default   | None                      |
| Sensitive | **Yes**                   |
| Example   | `sk-...`                  |

Required when using `provider: "openai"` in service profiles.

______________________________________________________________________

### OPENROUTER_API_KEY

OpenRouter API key for accessing multiple LLM providers.

| Property  | Value                       |
| --------- | --------------------------- |
| Required  | Yes (for OpenRouter models) |
| Default   | None                        |
| Sensitive | **Yes**                     |
| Example   | `sk-or-v1-...`              |

Used when model names start with `openrouter/`. The shipped `kimi_k3` delegation preset is one, and
every tier a profile may run on gets its client built at startup, so a deployment with the shipped
presets needs this key or must drop `kimi_k3` from `default_profile_settings.delegation_model_tiers`
and from `council_member`'s own list (and re-seat council member C).

______________________________________________________________________

### ANTHROPIC_API_KEY

Anthropic API key for Claude models.

| Property  | Value                        |
| --------- | ---------------------------- |
| Required  | Yes (for Anthropic provider) |
| Default   | None                         |
| Sensitive | **Yes**                      |
| Example   | `sk-ant-...`                 |

Required when using `provider: "anthropic"` in service profiles.

______________________________________________________________________

### CLAUDE_CODE_OAUTH_TOKEN

Claude subscription token for model tiers whose `runtime` is `claude_code`. A turn on such a tier
runs in a Claude Code session, on the tier's primary model, billed to the subscription instead of
per token on the API. The shipped `deep` (Opus 5.6) and `frontier` (Fable 5.2) tiers are both
`claude_code`, as are the Claude presets (`claude_opus_5_6`, `claude_sonnet_5_6`,
`claude_fable_5_2`), so on a deployment with a token every turn on Deep, Max or a Claude preset runs
on the subscription, whichever profile it is on.

| Property  | Value                                         |
| --------- | --------------------------------------------- |
| Required  | No (without it the tiers run on the API)      |
| Default   | None                                          |
| Sensitive | **Yes**                                       |
| Example   | `sk-ant-oat01-...`, from `claude setup-token` |

Generate it with `claude setup-token` (a one-year token; requires a Pro, Max, Ultra, Team or
Enterprise plan) on any machine with Claude Code installed, and set it in the application's
environment. Without it, a `claude_code` tier runs on its `chain` like any other tier, and the log
says so at startup.

**Fallback.** When a session fails before it has produced anything — the subscription's window is
exhausted, the token is rejected, the CLI will not start, or Claude Code reports that it would bill
an API key — the turn reruns on the tier's `chain` through the ordinary API clients, and a warning
is logged. A session that fails after producing output fails the turn, because rerunning it could
repeat a tool call that already took effect. A fallback costs API money, so watch the session
outcomes below.

The session refuses to start a turn unless Claude Code reports that no API key is in use. The
application's own `ANTHROPIC_API_KEY` is blanked in the Claude Code subprocess's environment for
this reason; it is still used by the `anthropic` provider everywhere else, including the fallback.

**Configuring a tier.** `runtime: "claude_code"` requires the chain's primary to be an `anthropic`
model without `flex`, run with only adaptive thinking, `output_config.effort` and
`custom_instructions` as parameters; the chain may keep a fallback, which serves the API path. A
profile that can reach such a tier may not set `taint_sink_class`. Claude Code itself is the binary
bundled with the `claude-agent-sdk` package, so its version follows the lockfile; the top-level
`claude_code.cli_path` points at another executable instead. See
[claude-agent-sdk-profile.md](../design/claude-agent-sdk-profile.md), including its note on
Anthropic's terms of use.

**Checking it works.** At startup the application runs `claude auth status` (no model request, no
quota) and logs, for each profile that reaches a `claude_code` tier, either
`Profile '<id>' can run Claude Code sessions on the subscription` or an error saying why not. It
also exports these Prometheus metrics:

| Metric                                                                    | Meaning                                                                                                                                                         |
| ------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `family_assistant_claude_agent_ready{profile}`                            | 1 when the startup check passed. It cannot prove the token is accepted.                                                                                         |
| `family_assistant_claude_agent_sessions_total{profile,outcome}`           | Sessions by outcome: `completed`, `max_turns`, `ended_quietly`, `review_terminated`, `cancelled`, `billing_refused`, `auth_failed`, `rate_limited`, `error`.    |
| `family_assistant_claude_agent_wakes_total{profile,decision}`             | Delegation wakes: `resumed` the stored session, or rebuilt it from history because there was `no_session`, the `conversation_moved_on`, or the `setup_changed`. |
| `family_assistant_claude_subscription_rate_limit_status{rate_limit_type}` | 0 allowed, 1 approaching the limit, 2 limit hit, as Claude Code last reported each window.                                                                      |
| `family_assistant_claude_subscription_utilization{rate_limit_type}`       | Fraction of the window used, when Claude Code reports it.                                                                                                       |
| `family_assistant_claude_subscription_resets_at_seconds{rate_limit_type}` | When the window resets.                                                                                                                                         |

Each model call is also counted in `family_assistant_llm_calls_total` and
`family_assistant_llm_tokens_total` with `provider="claude_agent_sdk"`, and saved messages carry
that provider in their usage, so subscription turns are visible beside the API providers without
being priced as API spend. `billing_refused` sessions mean Claude Code would have used an API key;
`auth_failed` usually means the token was revoked, mistyped or expired (they last a year).

______________________________________________________________________

### ChatGPT plan (Sign in with ChatGPT)

Lets OpenAI models run on a household member's ChatGPT Plus or Pro plan through OpenAI's
[Sign in with ChatGPT plan usage](https://developers.openai.com/siwc/token-sharing-open-source),
instead of billing `OPENAI_API_KEY`. There is nothing to configure per model: once someone signs in
under Settings → Connected Accounts, every chat model that calls OpenAI directly tries the plan
first and uses its API key only when the plan cannot serve the request.

| Property  | Value                                                     |
| --------- | --------------------------------------------------------- |
| Required  | `CREDENTIAL_ENCRYPTION_KEY`, and a sign-in in the web app |
| Default   | Available; unused until someone signs in                  |
| Sensitive | Tokens are stored encrypted in `chatgpt_plan_credentials` |

- **`chatgpt_plan.enabled`** (default `true`) is the only switch. `false` removes the sign-in from
  the web app and keeps every model on its API key.
- The deployment holds **one** sign-in, used whoever is acting, automations included. Any signed-in
  user can sign in or out.
- Covered: the `openai` provider at OpenAI's own endpoint. Not covered: OpenRouter, a `base_url` or
  `OPENAI_BASE_URL` endpoint, embeddings and image generation.
- The plan is skipped for a model whose `llm_parameters` set something the route refuses
  (`temperature`, `top_p`, `max_tokens`/`max_output_tokens`, `metadata`, `user`, `service_tier`,
  `store: true`, `truncation`, `prompt_cache_retention`, `use_responses_api: false`, and the other
  fields OpenAI lists under its preview limitations). `reasoning_effort` and `custom_instructions`
  are fine.
- Falls back to the API key, before anything has been streamed, when the plan's usage limit is
  reached, the plan refuses the model, or the sign-in lapsed. A usage limit pauses the plan for that
  model for 15 minutes, and a refusal pauses it for an hour. Without `OPENAI_API_KEY` the plan is
  the only route, and its error reaches the user.
- A refresh token lapses after 30 days without use, and someone signs in again.
- `chatgpt_plan.agent_name` (default `Family Assistant`) is the app name shown on ChatGPT's consent
  screen. `chatgpt_plan.credential_encryption_key` overrides `CREDENTIAL_ENCRYPTION_KEY` for these
  tokens alone.

See [docs/design/chatgpt-plan-usage.md](../design/chatgpt-plan-usage.md).

______________________________________________________________________

### LLM_MODEL

Default LLM model identifier.

| Property  | Value                               |
| --------- | ----------------------------------- |
| Required  | No                                  |
| Default   | `gemini/gemini-2.5-pro`             |
| Sensitive | No                                  |
| Example   | `gpt-4o`, `anthropic/claude-3-opus` |

______________________________________________________________________

### llm_parameters (reasoning and thinking)

`llm_parameters` in `config.yaml` maps a model name or prefix to keyword arguments passed to that
provider for every matching model. It is shared by all profiles, including both halves of a
`retry_config`. A single model tier entry can overlay it for itself — see
[model_tiers](#model_tiers) below.

```yaml
llm_parameters:
  "claude-sonnet-4-6":
    thinking:
      type: enabled
      budget_tokens: 4096
  "some-openai-model":
    use_responses_api: false # opt a model back out; the default is on
```

#### Custom instructions per model

The reserved key `custom_instructions` holds text appended to the system prompt of every request
sent to a matching model, whichever profile, tier, fallback or experiment arm sent it. It is for
correcting a model's habits rather than shaping a profile, which is what the profile's own prompt is
for. The key is removed before the request is built, so no provider sees it as a parameter.

```yaml
llm_parameters:
  "gpt-":
    custom_instructions: |
      Avoid drafting communications unless specifically asked to.
```

- Every pattern that matches the model contributes, in map order, separated by a blank line, so a
  broad entry (`"gpt-"`) and a specific one (`"gpt-6.2-sol"`) combine. Identical text is included
  once.
- The text goes at the end of the first system message, inside its prompt-cache prefix; a request
  with no system message gets one. It therefore reaches background calls on that model too
  (summaries, classifiers, tool-call review), not only conversation turns.
- To confine it to one tier, set it on that tier's chain entry instead: `chain[].llm_parameters`
  overlays the global map for that entry only (see [model_tiers](#model_tiers)). For an inline-model
  profile that cannot use a tier (such as the native computer-use visual profiles),
  `processing_config.llm_parameters` applies the same per-profile overlay under that profile's model
  id and cannot be combined with `model_tier` or `retry_config`.
- The shipped `standard` tier's Sonnet fallback and the `claude_sonnet_5_6` preset carry a
  completion policy this way (run the read-only checks that could change the answer before
  replying). An operator entry keyed by the exact model id `claude-sonnet-5-6` is overridden by it
  on those entries, because the chain entry's overlay wins key by key; a broader key such as
  `"claude-"` still adds to it.

#### Reasoning propagation, by provider

Reasoning state has to be replayed on each turn of a tool loop or the model restarts its reasoning
from scratch on every step. How that works differs:

- **Google (Gemini)** — chat runs on the Interactions API, which records the model's steps (thoughts
  and their signatures included) with each assistant message and replays them verbatim. No
  configuration.

- **OpenAI** — direct OpenAI models use the **Responses API by default**. Only Responses returns the
  encrypted reasoning items that can be replayed; Chat Completions has no equivalent, so anything
  left on it loses reasoning between tool-loop steps. Defaulting on means a newly configured model
  gets reasoning propagation without anyone remembering to enrol it. Set `use_responses_api: false`
  to pin a specific model back to Chat Completions. Direct OpenAI only; OpenRouter and other
  `base_url` backends implement Chat Completions, and the flag is ignored for them.

  Switching a model between the two APIs is observable beyond reasoning: parallel tool-calling
  behaviour can differ for the same prompt, and structured output (`generate_structured` /
  `generate_json`) always uses Chat Completions regardless of this setting.

- **Anthropic** — extended thinking is off by default. Once enabled, thinking blocks are captured
  and replayed automatically.

#### Anthropic thinking

The configuration shape differs by model generation and the two are **not** interchangeable — a
single `"claude-"` prefix entry cannot serve both:

| Model generation               | Shape                                                                  |
| ------------------------------ | ---------------------------------------------------------------------- |
| `claude-sonnet-4-6`, `4-5`     | `thinking: {type: enabled, budget_tokens: N}`                          |
| `claude-fable-5`, `5-1`, `5-2` | `thinking: {type: adaptive}` plus `output_config: {effort: low\|high}` |

Applying the `enabled` shape to a model that wants `adaptive` is rejected by the API at request time
with a message naming the alternative.

`budget_tokens` must be less than `max_tokens`. A budget that cannot fit is rejected up front with
both values named, rather than failing mid-conversation.

The Anthropic client picks `max_tokens` by call path rather than by model: 64000 on a streamed
request (every agent turn) and 16000 otherwise (structured output, attachment selection, tool-call
review). Thinking spends this budget before the reply does, so a tight cap returns a turn that is
all thinking and no answer. Setting `max_tokens` in a model's `llm_parameters` overrides both; keep
it at or below about 21000 if that model is ever called without streaming, because the SDK refuses
larger non-streaming requests.

Enabling thinking is worthwhile mainly for long tool loops — the profile running Claude (`engineer`)
is the candidate. Note that thinking is incompatible with a non-default `temperature`.

#### Gemini thinking and other request fields

Gemini parameters are `GenerateContentConfig` field names from the `google-genai` SDK. `max_tokens`
is accepted as the name the other providers use for `max_output_tokens`.

Chat (streamed and not) runs on the **Interactions API** by default, statelessly: each request
carries the whole conversation. Structured output stays on `generateContent`. Only the parameters
with an Interactions equivalent can be used for a model whose chat runs there: `temperature`,
`top_p`, `seed`, `max_output_tokens`, `stop_sequences`, `thinking_config.thinking_level`,
`thinking_config.include_thoughts`, `media_resolution` and `service_tier`. Any other field
(`safety_settings`, `thinking_config.thinking_budget`, ...) fails at startup naming the model. Set
`use_interactions_api: false` to keep that model's chat on `generateContent`, where every
`GenerateContentConfig` field is accepted; computer-use profiles stay there regardless.

```yaml
llm_parameters:
  "gemini-3.8-flash":
    thinking_config:
      thinking_level: low # minimal | low | medium | high; Gemini 3 and later
      include_thoughts: true # thought summaries, recorded with the message's usage
  "gemini-2.5-":
    use_interactions_api: false # opt a model back out; the default is on
    thinking_config:
      thinking_budget: 2048 # Gemini 2.5 takes a token budget instead of a level
```

A key that is not a field, or one the client sets itself per request (`tools`, `tool_config`,
`system_instruction`, the response format fields), fails at startup naming the model, rather than
being dropped from every request. Media resolution defaults to high unless configured.

On-demand tools (`tools_config.on_demand_local_tools`, on-demand MCP servers) use Gemini's native
**tool retrieval** on the Interactions API: `activate_tools` is declared as a client-side
`tool_search`, the on-demand tools are not declared, and an activation hands the model the tools'
definitions in its result, whether `activate_tools` or a skill's `get_note` made it. The declared
tool list then never changes, so activating a tool no longer costs a prompt-cache miss. It is on by
default; `native_tool_retrieval: false` turns it off for a model. A model that refuses it (tool
retrieval is a preview, enabled per model) is detected on its first request, which is resent without
it, and that client narrows its tool list instead from then on.

```yaml
llm_parameters:
  "gemini-3.5-flash-lite":
    native_tool_retrieval: false # skip the refused first attempt on a model without it
```

#### OpenAI-compatible extensions

An OpenAI-client parameter the installed SDK does not take as an argument — OpenRouter's `reasoning`
object, say, or a field newer than the SDK — is sent in the request body as-is, merged over any
configured `extra_body`. SDK parameters (`reasoning_effort`, `temperature`, `max_tokens`, ...) are
sent as themselves.

______________________________________________________________________

### model_tiers

A **model tier** is a named model recipe: a primary provider/model, an optional availability
fallback, and the request parameters each is served with. A tier says how inference runs; a profile
says how the agent operates (prompt, tools, iteration limit). A profile selects one with
`processing_config.model_tier`, so replacing a model is an edit here rather than in every profile
that named it.

```yaml
model_tiers:
  standard:
    label: "Standard" # user-facing name; may differ from the config name
    description: "Everyday conversation, retrieval and straightforward tool use."
    chain:
      - provider: "google"
        model: "gemini-3.8-flash"
      - provider: "openai"
        model: "gpt-5.6-terra"
  frontier:
    label: "Max"
    chain:
      - provider: "anthropic"
        model: "claude-fable-5"
        llm_parameters:
          thinking:
            type: "adaptive"
          output_config:
            effort: "xhigh"

service_profiles:
  - id: "default_assistant"
    processing_config:
      model_tier: "standard"
    allowed_model_tiers: ["standard", "frontier"]
```

| Key                      | Meaning                                                                     |
| ------------------------ | --------------------------------------------------------------------------- |
| `chain`                  | One or two entries: primary, then optional availability fallback. Required. |
| `chain[].provider`       | Optional; auto-detected from the model name when omitted.                   |
| `chain[].model`          | Required on every entry.                                                    |
| `chain[].llm_parameters` | Request parameters for **this entry only**, overlaid on the global map.     |
| `chain[].flex`           | Send this entry's background calls at the Flex price class. Default false.  |
| `label`                  | User-facing name for the tier.                                              |
| `description`            | One line on when the tier is worth its cost.                                |
| `slash_command`          | Per-message chat command that runs one request on this tier.                |

Tier names must start with a lowercase letter and contain only lowercase letters, digits and
underscores. A chain is capped at two entries because that is what the retry client serves: a chain
answers "what if the selected model is unavailable", never "the cheap model's answer was poor, run
it again on the expensive one".

**Write the map cheapest and weakest first.** Insertion order is the one order every surface
presents tiers in — the profile listing a composer builds its intelligence control from, the tier
catalog `delegate_to_service` advertises, and the list the Auto classifier is shown, whose prompt
tells it these are ordered cheapest first and to prefer the least expensive that will do. Nothing
validates the ordering, because "cheaper" is not a property this configuration can see; a map
written in some other order will simply be presented, and routed on, in that order.

#### Per-entry `llm_parameters`

The global `llm_parameters` map stays the source of model defaults. An entry's own block is merged
over the global entry for that model and re-inserted under the model's exact id **after** every
global pattern, so it applies last and reaches no other entry.

This exists because the global map is matched by *substring* in insertion order, which makes the
same model at two efforts inexpressible there — the first matching pattern wins for every use of the
model. Put the shared defaults in the global map and the tier-specific difference on the entry. In
the example above, no `claude-fable-` entry exists in the global map at all — it matches by
substring, so one would reach every model in the family — and Fable 5.2 therefore inherits no
thinking configuration wherever a deployment names it, while Fable 5 gets adaptive thinking only in
`frontier`.

Tier names must not collide with each other's `slash_command`, with any profile's `slash_commands`,
or with the bot's own commands (`/start`, `/interrupt`): a chat surface dispatches a leading `/word`
by looking it up, so a collision means one of the two silently never runs — and against a built-in
it is always the configured one that loses. Compared case-insensitively, since Telegram treats
`/Deep` and `/deep` as one command. Shipped: `/deep` and `/max`.

#### Flex: `chain[].flex`

`flex: true` sends the entry's **background** calls at the provider's Flex price class — about half
the token price, in exchange for queueing and occasional capacity rejections. A call is background
when it runs inside a task nobody waits on: scheduled automations and callbacks, event listener
wakes, reminders, email intake, memory review, conversation-list summaries, document, email and note
indexing, and script execution. Chat turns, resumed turns, delegated runs and confirmed actions are
interactive and never use Flex.

A Flex attempt that is rate limited, unavailable, times out, or has not started responding within
120 seconds is made again at Standard on the **same model**; only a failure at Standard reaches the
chain's fallback. After a capacity failure the entry stops attempting Flex for ten minutes. Neither
number is configurable.

Flex is available on Google (Gemini Developer API) and OpenAI-compatible providers, including
OpenRouter for models that list a Flex endpoint. On OpenRouter, a model with no Flex endpoint is
served at Standard prices regardless. Setting `flex` on an Anthropic entry, an Interactions API
agent model, an Antigravity profile's tier, or an entry whose `llm_parameters` already set
`service_tier` is a startup error. `flex` also works on a profile's `retry_config` entries. Leave it
off where the caller has a shorter deadline of its own than the Flex wait — conversation summaries
give up after 20 seconds, so a queued Flex call there fails the summary instead of falling back.

Shipped: on the `standard` tier's Gemini entry. Each call's metrics carry a `service_tier` label —
the tier the provider reported serving, where it reports one, otherwise the tier requested — and
message history records the served tier in `reasoning_info.service_tier`.

#### Eligibility: `model_tier`, `allowed_model_tiers`, `auto_model_tiers`, `delegation_model_tiers`

- `processing_config.model_tier` — the tier the profile runs on when a request names none.
- `allowed_model_tiers` (top level on the profile, beside `tools_policy`) — the tiers **a user** may
  explicitly run the profile on. Omitted means "only its own `model_tier`".
- `auto_model_tiers` (likewise top level) — the subset **a model** may select without a
  confirmation: a `delegate_to_service` `model_tier` argument, and the Auto classifier. Omitted
  means "only its own `model_tier`".
- `delegation_model_tiers` (likewise top level) — further tiers **a delegating model** may name for
  the profile, which the Auto classifier never routes to and the intelligence control lists only
  under its "Specific model" submenu, apart from the tiers. This is where exact-model presets go: a
  tier holding one model and no fallback (startup refuses one with a fallback), so a delegation that
  names it gets that model's answer or a visible failure, never another model's answer under its
  name. It is what lets one profile put the same question to several specific models and compare the
  answers. A person may also choose a preset, since a model may not reach what a person would be
  refused; the web and iOS clients offer them in that submenu. Omitted means none.

The lists are replaced, never merged, when a profile or an operator overrides one, so they can only
narrow. Every name must exist in `model_tiers`; the profile's own `model_tier` must appear in
`allowed_model_tiers`; `auto_model_tiers` may not reach past `allowed_model_tiers`, because
automatic selection is the weaker authority of the two; and setting any of them on a profile with no
`model_tier` is a startup error. Every tier in any of the lists gets a client built at startup.

The distinction is who authorized the spend. An authenticated person choosing Max on their own
request *is* the authorization. A model choosing it is not, which is why the shipped
`default_assistant` allows `standard`, `deep` and `frontier` but admits only `standard` and `deep`
automatically.

The shipped presets — `gpt_6_3_astra`, `gpt_6_2_sol`, `gpt_6_1_terra`, `claude_opus_5_6`,
`claude_sonnet_5_6`, `claude_haiku_5_5`, `claude_fable_5_2`, `kimi_k3`, `gemini_4_carbon`,
`gemini_4_hydrogen`, `gemini_helium` and `gemini_4_neon` — are listed once, in
`default_profile_settings.delegation_model_tiers`, so a delegating model may pin any profile that
has a tier to any of them without a confirmation ("run complex_tasks on Gemini 4 Neon"). A profile
that names an inline model drops the inherited list, and a profile that declares its own replaces
it, so `delegation_model_tiers: []` keeps a profile off presets entirely. Adding a preset is a
`model_tiers` entry plus a name in that list. The profile catalog lists the presets most profiles
share once, rather than under each profile.

#### The council's seats

The `council` profile convenes four members through the shared `council_member` profile, one
exact-model preset per seat (see [the user guide](../user/council.md) and
[the design doc](../design/council.md)). Two settings have to agree:

- **The roster** is in the `council` profile's system prompt: which preset sits in seats A, B, C and
  D, and which preset is the alternative Anthropic seat. The shipped roster is `gpt_6_3_astra`,
  `claude_fable_5_2`, `kimi_k3` and `gemini_4_carbon`, with `claude_opus_5_6` as the alternative.
  `council_member` also admits `gemini_4_neon`, so the Gemini seat can be moved to it by editing the
  roster alone.
- **The admissions** are `council_member`'s `delegation_model_tiers`. It declares its own list
  rather than inheriting the default one, so a change to the shared presets cannot unseat a member.

To change a seat, add the preset to `model_tiers` if it is new (one model, no fallback), list it in
`council_member.delegation_model_tiers`, and edit the roster. A seat whose preset the member does
not admit fails that member's delegation visibly rather than running on another model.

#### Selecting a tier per request

- **Web/API:** `model_tier` on `POST /api/v1/chat/turns` and `POST /api/v1/chat/send_message`. Bound
  by `allowed_model_tiers`; a tier the profile does not accept is a 400 naming the ones that would
  have worked. `GET /api/v1/profiles` reports each profile's `model_tiers` and `default_model_tier`,
  which is what a client renders its intelligence control from — an empty list means the profile is
  pinned to one model — and `model_presets`, the profile's `delegation_model_tiers` not already in
  `model_tiers`, which a client offers as specific models. Plus `model_selection`, which says
  whether a request naming no tier gets `default_model_tier` or gets one chosen for it.
  `model_selection` reports **effective** behaviour: a profile configured for Auto reads as
  `explicit` while `model_routing.mode` is `off` or `shadow`, because that is what its requests
  actually do.
- **Delegation:** `model_tier` on `delegate_to_service`, bound by the *target's* `auto_model_tiers`
  and `delegation_model_tiers`, which the delegating model sees in its profile catalog.
  `get_delegation_status` and `list_delegations` report each run's `model_tier`. The resolved tier
  is persisted with the queued run and re-applied verbatim when a worker executes it, so a restart
  or a deployment cannot change the models of a run that was already authorized. A parent's tier
  never propagates: each delegation decides independently.
- **Chat commands:** a tier's `slash_command` runs one message on that tier, on whatever profile the
  conversation is already using.

Selection is one-shot: it applies to the request that carries it and nothing else. The tier a turn
ran at, what was requested and who chose it are recorded with the reply and on its trace span.

#### Auto routing: `model_routing` and `processing_config.model_selection`

When nobody names a tier, a profile can have one chosen per request instead of always taking its
default. Auto is a routing policy over tiers, not a tier: a cheap classifier runs once before the
turn, picks from the profile's `auto_model_tiers`, and the choice is frozen for the whole run.

```yaml
model_routing:
  mode: "shadow" # off | shadow | active
  classifier:
    provider: "google"
    model: "gemini-helium"
    llm_parameters:
      thinking_config:
        thinking_level: "medium"
  timeout_seconds: 10
  history_messages: 6
```

- **`mode`** — `off` never calls the classifier. `shadow` calls it and records what it would have
  chosen while the run executes on the profile's configured tier, which is how Auto is evaluated
  against real outcomes before anything acts on it. `active` lets the decision pick the tier.
  Shipped as `shadow`. **Shadow is not free:** it is a serial classifier call, up to
  `timeout_seconds` of it, in front of every turn on an auto profile, and it changes nothing about
  what that turn runs on — the cost is the price of the evaluation data.
- **`classifier`** — one classifier for the whole deployment, in the same `provider`/`model` shape
  as a `retry_config` entry. What varies per request is the tier list and the profile's guidance,
  both of which travel with the call. Required whenever `mode` is not `off`; omitting it is a
  startup error rather than a run of failures that look like a provider outage.
- **`timeout_seconds`** — a classification that has not answered by here is abandoned and the run
  continues on the configured tier. A lost turn is worse than a weaker one.
- **`history_messages`** — how many recent messages of the conversation the classifier sees,
  alongside the current request and the names and types (never the contents) of its attachments.

Two settings turn it on for a profile:

- **`processing_config.model_selection`** — `explicit` (default) or `auto`. `auto` requires a
  `model_tier` and a non-empty `auto_model_tiers`; both are startup errors otherwise, because a
  classifier with nothing to choose from would spend a call to say so.
- **`auto_routing_guidance`** (top level on the profile) — where this agent's routing threshold
  sits, in the classifier's own words. Replaced wholesale rather than merged when a profile
  overrides it. The classifier's shared instructions live in `prompts.yaml` under
  `model_routing_prompt`.

Routing runs only when nothing else has decided: an explicit user selection, a slash command, or a
`delegate_to_service` `model_tier` bypasses the classifier entirely, and a queued run replays the
envelope frozen when it was created rather than being routed again. A delegation that named *no*
tier **is** routed, because each agent boundary decides its own — routed against the target profile
when the delegation is created, so the persisted envelope a worker later replays is already a routed
one.

**A routing failure is visible, never a silent decision.** The run continues on the configured tier
and the outcome is recorded beside it, so a classifier outage cannot read as a run of confident
`Auto → Standard` decisions. Every routed turn's assistant row records `model_tier_routing_outcome`
(`decided`, `timeout`, `invalid` or `error`) and `model_tier_classifier_model` in
`message_history.reasoning_info`, and a shadow-mode row also records `model_tier_would_choose` —
together the shadow evaluation dataset, queryable directly against that column, and durable in a way
traces are not. Routing is also on the trace span as `llm.model_tier.routing_outcome`,
`llm.model_tier.would_choose` and `llm.model_tier.classifier_model`, and on the
`family_assistant_model_routing_decisions` and `family_assistant_model_routing_latency_seconds`
metrics. The classifier's own token spend is attributed to the profile it routed for, under the tier
label `router` rather than under the tier the turn then ran at.

Where a [decision model](#decision-models) (TypeSafe Jev or Gemini Decisions) is configured for
`model_routing`, it is the classifier instead: one choice question over the profile's
`auto_model_tiers`, with the same inputs and the profile's `auto_routing_guidance` as its rubric.
`classifier` and `model_routing_prompt` are then unused, and each routed row also records
`model_tier_probabilities` — a probability per tier, to tune a threshold against.

Shipped: `default_assistant` is `auto` over `standard` and `deep`, with `mode: shadow`, so nothing
routes yet. `frontier` stays outside the automatic range — a classifier false positive there has
asymmetric cost, so reaching Max remains a person's explicit choice.

#### Live model experiments: `experiments`

Compares tiers on real use: each turn an experiment covers is randomly assigned one of its arms.
Without `tiers`, an experiment covers the turns nobody chose a tier for (no explicit choice, no
sticky choice carried from earlier in the conversation). With `tiers`, it covers every turn on those
tiers, including turns a person picked the tier for.

```yaml
experiments:
  - id: argon-vs-opus-2026-10
    profiles: [default_assistant]
    arms:              # tier id -> relative weight
      claude_opus_5_6: 1
      gemini_4_argon: 1
    enabled: true
  - id: frontier-fable-vs-astra-2026-10
    profiles: [default_assistant]
    tiers: [frontier]  # whoever chose Frontier
    arms:
      claude_fable_5_2: 1
      gemini_astra: 1
```

- Each arm must be a configured tier the profile can run on (`allowed_model_tiers` or
  `delegation_model_tiers`); startup fails otherwise. Per profile, one enabled experiment may cover
  unchosen turns and one may cover each tier; an experiment naming the tier a turn is on wins over
  one covering unchosen turns.
- A person who picks a covered tier keeps it: it stays sticky and the tier picker still shows it,
  and their turns keep landing on their conversation's arm. The reply records the tier they chose in
  `model_tier_requested`.
- The arm is a hash of the experiment id and the conversation, so every turn of a conversation runs
  on the same arm and keeps its prompt cache. Home is drawn again each day in the profile's time
  zone. A delegated run (for example `browser_profile` or `complex_tasks` reached through
  `delegate_to_service`) is drawn per delegation, and a tier the delegating model names counts as
  chosen, like a person's pick. Turns a person chose Auto for are not enrolled.
- Enrolled replies record `model_tier_source: experiment`, `experiment_id` and `experiment_arm` in
  `message_history.reasoning_info`; the web and iOS badges show "Experiment" rather than the tier,
  so ratings are blind. An enrolled turn is not Auto-routed.
- Assignment is not stored. Changing a running experiment's arms or weights reshuffles
  conversations, so start a new `id` instead.

Compare arms by joining per-turn ratings (`turn_feedback`) to the replies:

```sql
SELECT mh.reasoning_info->>'experiment_arm' AS arm,
       count(DISTINCT mh.turn_id) AS turns,
       count(DISTINCT f.id) FILTER (WHERE f.rating = 'up') AS up,
       count(DISTINCT f.id) FILTER (WHERE f.rating = 'down') AS down
FROM message_history mh
LEFT JOIN turn_feedback f ON f.turn_id = mh.turn_id
WHERE mh.role IN ('assistant', 'error')
  AND mh.reasoning_info->>'experiment_id' = 'argon-vs-opus-2026-10'
GROUP BY 1;
```

A delegated run's reply is not shown to the person, so its rating sits on the turn that delivered
it: the delegating turn when the run finished inline, or a later wake turn when it was handed off.
The wake turn is not recorded on the run, so the query below rates inline runs only. It counts
outcomes for every run from the arm persisted on the run when it was queued, so a run that failed
before it started is counted too. A thread's reply is shown to the person and rated where it
appears, like any other turn, so thread runs are left to the query above:

```sql
SELECT dr.model_selection_json->>'tier' AS arm,
       count(DISTINCT dr.delegation_id) AS runs,
       count(DISTINCT dr.delegation_id) FILTER (WHERE dr.status = 'failed') AS failed,
       count(DISTINCT f.id) FILTER (WHERE f.rating = 'up') AS up,
       count(DISTINCT f.id) FILTER (WHERE f.rating = 'down') AS down
FROM delegation_runs dr
LEFT JOIN turn_feedback f
       ON f.turn_id = dr.source_turn_id AND dr.handed_off_at IS NULL
WHERE dr.run_kind = 'delegation'
  AND dr.model_selection_json->>'experiment_id' = 'browser-argon-vs-sol-2026-10'
GROUP BY 1;
```

See [docs/design/live-model-experiments.md](../design/live-model-experiments.md).

#### Precedence against `retry_config` / `llm_model` / `provider`

A profile names **either** a tier **or** an inline model, never both:

- Declaring both in the same block is a startup error.
- Declaring `model_tier` drops any `provider`, `llm_model` and `retry_config` inherited from
  `default_profile_settings` or from the shipped profile an operator is overriding.
- Declaring `provider`, `llm_model` or `retry_config` drops an inherited `model_tier` the same way.

The same rule applies to `default_profile_settings` itself: an operator who sets a chain or an
inline model there replaces the shipped `model_tier` rather than colliding with it, and one who sets
`model_tier` replaces a shipped chain or model. A bare `retry_config: null` asks for no chain and
says nothing about tiers, so it leaves the shipped tier in place.

`default_profile_settings.processing_config.model_tier` therefore sets the tier for every profile
that does not select its own or pin an inline model.

#### Profiles that cannot use a tier

Refused at startup, because the runtime is coupled to one provider or one API surface and a tier
offers to replace it:

- `enable_computer_use` profiles (Google GenAI client only).
- any tier whose chain names an Interactions API agent (Antigravity or Deep Research) — those run
  server-side rather than as chat models.
- `remote_a2a` profiles, where the remote agent chooses its own model. A remote profile inherits no
  model selection at all — neither a tier nor an inline model reaches it from
  `default_profile_settings` — so only a `model_tier` written on the profile itself is refused.
- profiles pinned for perception reasons rather than by a config flag, such as `media_analyst` (only
  the Gemini adapter represents audio and video), which stay on an inline model by choice.

Profiles with `antigravity_config` are the exception: they **require** a tier, and the tier names
the model the agent reasons with rather than the model a request is sent to. Every tier such a
profile can reach — default, `allowed_model_tiers`, `auto_model_tiers`, `delegation_model_tiers` —
must be exactly one Google model with no `llm_parameters`; see
[antigravity_config](#antigravity_config).

______________________________________________________________________

### Decision Models

Optional external calibrated decision models — either [TypeSafe](https://docs.typesafe.ai)'s Jev
(`provider: "typesafe"`, default model `jev-1.13.0`) or Google's
[Gemini Decisions API](https://aistudio.google.com/docs/decisions-api) (`provider: "google"`,
default model `gemini-decision-2`) — answer typed yes/no and multiple-choice questions with
calibrated probabilities and zero output tokens. Configuring a decision model sends conversation
text to the selected provider, and, unless `camera_frames` is `off`, camera frames.

A single default `provider` / `model` serves every task, and any task section can override
`provider`, `model`, `api_key`, `base_url`, or `timeout_seconds` independently (for example, using
Gemini Decisions for `camera_frames` while keeping TypeSafe Jev for routing). Tasks resolving to the
same `(provider, model, base_url, api_key)` share one HTTP client.

```yaml
decision_model:
  provider: "google"            # "typesafe" | "google" (omitting defaults to "typesafe" when TYPESAFE_API_KEY is set)
  model: "gemini-decision-2"    # Optional; defaults to "jev-1.13.0" (typesafe) or "gemini-decision-2" (google)
  timeout_seconds: 1.0
  model_routing: { enabled: true }
  history_relevance: { mode: "active", threshold: 0.5, timeout_seconds: 1.0 }
  calendar_duplicates: { mode: "shadow", threshold: 0.6, timeout_seconds: 1.0 }
  calendar_search: { mode: "active", threshold: 0.5, timeout_seconds: 1.0 }
  document_search: { mode: "active", threshold: 0.5, timeout_seconds: 2.5 }
  continue_selection: { mode: "active", threshold: 0.5, timeout_seconds: 2.0 }
  attachment_selection: { mode: "active", threshold: 0.5, timeout_seconds: 2.0 }
  camera_frames:
    mode: "active"
    threshold: 0.5
    timeout_seconds: 10.0
    # Optional per-task override:
    # provider: "google"
    # model: "gemini-decision-2"
  scripting: { enabled: true, timeout_seconds: 10.0 }
```

| Property  | Value                                                                                                                        |
| --------- | ---------------------------------------------------------------------------------------------------------------------------- |
| Required  | No                                                                                                                           |
| Enabled   | Automatically (`typesafe`) when `TYPESAFE_API_KEY` is set; explicitly (`google`) via `provider: "google"` + `GEMINI_API_KEY` |
| Sensitive | Yes (`TYPESAFE_API_KEY` / `GEMINI_API_KEY` / `api_key` overrides)                                                            |

- **Provider opt-in and credentials.** Setting `TYPESAFE_API_KEY` (`typesafe_api_key`) with
  `decision_model.provider` unset enables `typesafe` (`jev-1.13.0`) by default so deployments with a
  TypeSafe key work without extra YAML. Setting `GEMINI_API_KEY` (`gemini_api_key`) does *not*
  auto-enable Gemini Decisions: opt in explicitly with `provider: "google"` (globally or on specific
  tasks), which then reuses `GEMINI_API_KEY` unless `api_key` overrides it.
- **Auto routing (`model_routing`).** When a decision model resolves for `model_routing` (and
  `model_routing.enabled` is `true`), it acts as the
  [Auto classifier](#auto-routing-model_routing-and-processing_configmodel_selection) for
  `model_routing` in whichever `mode` that is set to.
- **History relevance (`history_relevance`).** At each
  [compaction event](#conversation-history-window) the decision model is asked, for every turn in
  the window, whether the new message continues it (skipped when the new message has no text, such
  as an attachment-only turn). In `active` mode (shipped) the turns it answers yes for (probability
  at or above `threshold`) stay verbatim in preference to the rest; the budget is still enforced in
  code. In `shadow` mode the window compacts oldest-first and the answers, with what the window
  would have kept, are recorded in the event's `details` in `history_compaction_events` for
  evaluation. `off` never asks.
- **Calendar filtering (`calendar_duplicates`, `calendar_search`).** Puts the decision model in
  front of the title-similarity filter used by the duplicate check on new events and by
  `search_calendar_events` with `search_text`. The closest events by title similarity (up to 30 for
  a duplicate check, 90 for a search) each get one yes/no question — "the same occurrence as the new
  event?" or "what the search is looking for?" — and those at or above `threshold` are kept, most
  probable first. `active` (shipped for `calendar_search`) uses that set and shows the decision
  model's probability as the result's `match` score; `shadow` (shipped for `calendar_duplicates`)
  keeps the similarity filter and logs what the filter would have kept (one
  `Decision <surface> filter` line per call, plus `family_assistant_decision_filter_decisions`);
  `off` never asks. A timeout or error falls back to the similarity filter. The duplicate threshold
  sits above an even chance because a match blocks the write until the model retries with
  `bypass_duplicate_check`.
- **Document search (`document_search`).** With `document_search` not `off`, `search_documents`
  retrieves 30 candidates by hybrid rank instead of `limit`, and asks of each whether it helps
  answer the query (title, source and a 1,500-character excerpt). `active` (shipped) shows those at
  or above `threshold`, most probable first and at most `limit`, and tells the model how many were
  left out as not relevant or beyond the limit. `shadow` shows the top `limit` by rank and logs what
  the filter would have shown.
- **Continue in a thread (`continue_selection`).** When the user continues a Home message in a
  thread with the conversation along, the dialog previews the message's exchange and up to four Home
  turns before it. The decision model is asked of each earlier turn whether it goes with the message
  being continued, and in `active` (shipped) mode only those at or above `threshold` start ticked;
  the user can change the ticks before starting. `shadow` logs the answers and ticks every turn;
  `off` never asks. A timeout or error ticks every turn.
- **Attachment selection (`attachment_selection`).** When a turn queues more than
  `attachment_selection_threshold` attachments for the response, the decision model is asked of each
  candidate (by description, MIME type, and filename when present) whether it should be included in
  the reply to the user's request. `active` (shipped) keeps those at or above `threshold`, most
  probable first and capped at `max_response_attachments`; `shadow` logs what it would have kept and
  applies the deterministic ID-sorted cap; `off` never asks. Without a configured decision model, or
  on a timeout or error, the deterministic ID-sorted cap (`max_response_attachments`) applies
  without running an extra chat model turn.
- **Camera frames (`camera_frames`).** `scan_camera_frames` and `find_camera_change` ask the
  configured decision model, one image per request, whether each sampled frame satisfies the
  search's condition (using TypeSafe's `TypeSafe-Danger-Zone-Images` header for `typesafe`, or
  native multimodal `ImageContent` blocks for `google`). `active` (shipped) uses the decision model;
  `off` keeps frames off it and the turn's model judges each frame instead. A frame the decision
  model fails on or does not answer within `timeout_seconds` is reported as unjudged.
- **Scripts (`scripting`).** `classify()` and `classify_yes_no()` in scripts call the decision model
  configured for `scripting` (see [scripting.md](../user/scripting.md)); without one they raise,
  pointing the script at `llm_json()`.
- **`model`** defaults to a pinned version (`jev-1.13.0` for `typesafe`, `gemini-decision-2` for
  `google`) because probability thresholds are tuned against one model's calibration.
- **`timeout_seconds`** — an answer that has not arrived by here is abandoned: compaction proceeds
  oldest-first and routing records a `timeout`, so a provider outage only costs the preference.

Without a configured decision model, compaction is oldest-first and Auto uses its configured LLM
classifier.

______________________________________________________________________

### EMBEDDING_MODEL

Embedding model for vector search.

| Property  | Value                         |
| --------- | ----------------------------- |
| Required  | No                            |
| Default   | `gemini/gemini-embedding-001` |
| Sensitive | No                            |
| Example   | `text-embedding-3-large`      |

When `EMBEDDING_PROVIDER` is `openai`, this value is sent to the API verbatim.

______________________________________________________________________

### EMBEDDING_PROVIDER

Selects the embedding generator implementation.

| Property  | Value                           |
| --------- | ------------------------------- |
| Required  | No                              |
| Default   | Inferred from `EMBEDDING_MODEL` |
| Sensitive | No                              |
| Example   | `openai`                        |

Leave it unset to infer the provider from the model name: a `gemini/<model>` prefix selects Google
Gemini, a model name starting with `/` is treated as a path to a local sentence-transformer model,
and `mock-deterministic-embedder` selects the deterministic test embedder.

Set it to `openai` to use any OpenAI-compatible embeddings endpoint — the official OpenAI API,
OpenRouter, or a self-hosted inference server.

`openai` is currently the only value that actually changes the selection. The field also accepts
`gemini` and `sentence_transformer`, but nothing branches on them, so those fall through to the
model-name inference above — setting `sentence_transformer` with a plain Hugging Face model name
fails as an unsupported model rather than loading a local one. Use the model name to select those.

______________________________________________________________________

### EMBEDDING_BASE_URL

Base URL of the OpenAI-compatible embeddings endpoint.

| Property  | Value                          |
| --------- | ------------------------------ |
| Required  | No                             |
| Default   | None (official OpenAI API)     |
| Sensitive | No                             |
| Example   | `https://openrouter.ai/api/v1` |

Only used when `EMBEDDING_PROVIDER` is `openai`. Leave it unset to talk to the official OpenAI API.
For OpenRouter, use `https://openrouter.ai/api/v1`.

______________________________________________________________________

### EMBEDDING_API_KEY

API key for the OpenAI-compatible embeddings endpoint.

| Property  | Value                                             |
| --------- | ------------------------------------------------- |
| Required  | No                                                |
| Default   | Falls back to `openai_api_key` / `OPENAI_API_KEY` |
| Sensitive | **Yes**                                           |
| Example   | `sk-or-v1-...`                                    |

Redacted from logged configuration.

______________________________________________________________________

### EMBEDDING_DIMENSIONS

Dimensionality of embedding vectors.

| Property  | Value         |
| --------- | ------------- |
| Required  | No            |
| Default   | `1536`        |
| Sensitive | No            |
| Example   | `768`, `3072` |

Must match the dimensions produced by the configured embedding model, and — when set — it must also
match the dimensionality of the vector storage column.

This value is only forwarded as the `dimensions` request parameter when it has been explicitly
configured, so the model must actually support that output size (for example OpenAI's
`text-embedding-3-*`). Leave it unset for models that reject the field (for example
`text-embedding-ada-002`) so the model's native size is used.

______________________________________________________________________

### DEBUG_LLM_MESSAGES

Enable detailed logging of LLM message exchanges.

| Property  | Value   |
| --------- | ------- |
| Required  | No      |
| Default   | `false` |
| Sensitive | No      |
| Example   | `true`  |

Useful for debugging prompts and responses.

______________________________________________________________________

### Conversation history window

How much of a conversation's earlier turns a profile's prompt carries. Set under `processing_config`
in `default_profile_settings` or on a profile; the `web_` variants apply on the web interface and
fall back to the plain settings when unset.

| Key                                                           | Default (shipped)   | Meaning                                                                    |
| ------------------------------------------------------------- | ------------------- | -------------------------------------------------------------------------- |
| `history_compact_at_tokens` / `web_history_compact_at_tokens` | `100000` / `150000` | A prompt counted above this (whole prompt, tokens) compacts the next turn. |
| `history_compact_to_tokens` / `web_history_compact_to_tokens` | `50000` / `75000`   | What an event brings the prompt down to; half the trigger when unset.      |
| `history_min_turns` / `web_history_min_turns`                 | `2`                 | The newest turns that stay (reduced if need be) whatever their size.       |
| `history_max_age_hours` / `web_history_max_age_hours`         | `8` / `720`         | A turn whose last activity is older than this leaves at the next event.    |
| `history_idle_gap_minutes` / `web_history_idle_gap_minutes`   | `60` / `300`        | The first message after this much quiet is a compaction event; 0 is off.   |

The window is made of whole turns — a request, every tool call and result it led to, and the answer.
A turn is never split. Only the active profile's rows are loaded, on every path. A reply to a
Telegram thread also brings in that thread's turns on the active profile, and the message replied
to, whatever their age or size; rows a delegation or an event pins to its turn come in the same way.

**The window only changes at compaction events.** Between events each request is the previous one
plus appended messages, which keeps the provider cache warm and Claude's thinking blocks valid. An
event runs at the start of a turn when the window has to change: the provider counted the profile's
latest prompt here above `compact_at` (system prompt, tools and history together; without a count,
the window's own estimated size stands in), a turn in it passed the age cap, the request points at a
turn outside it, or the idle gap elapsed (provider caches have expired by then, so the change costs
nothing extra). An event brings the prompt down to about `compact_to`, so the next one is many turns
away. The part of the prompt that is not history is what the provider counted beyond the window's
estimate (4 characters a token), and comes off the target first. Each step below runs only until the
window fits:

1. older turns' tool results are **masked** — each becomes a one-line stub naming the
   `get_message_history` lookup that returns it, while the user's messages, the assistant's text and
   every tool call with its arguments stay whole. A state-changing call keeps the start of its
   outcome, and a result that activated on-demand tools stays whole;
2. the newest turns' very large tool results (over 20,000 characters) are **trimmed** to their first
   8,000 and last 2,000 characters, with the same lookup;
3. older turns are **compacted** — the user's words and the final answer stay, each tool used
   becomes a one-line stub naming the paths, ids and titles it was called with, attachments become
   references by id, and errors become one line; turns that cannot be compacted are dropped whole,
   oldest first;
4. the newest turns are masked, then compacted, if that is still not enough, and only then are older
   stubs dropped.

A stub is only left for a profile that can follow it: a profile without `get_message_history` (or,
for images, `delegate_to_service`, the only way to have a model look at one again) keeps such turns
verbatim or drops them whole. A masked or compacted turn keeps the taint of everything it read. A
compacted turn loses the on-demand tools it activated, which the model can activate again. Each
event's decision is recorded in `history_compaction_events` with the sizes and token counts it
planned from, and later requests render from it, so nothing about a reduced turn is stored beyond
the decision. If a provider still rejects a request as too long, the window is compacted once more
to half its size and the request retried.

An inlined image counts as 4,000 characters. The shipped triggers sit below the 200k-token step at
which several providers raise long-context prices, and the wide gap between trigger and target is
what lets the prompt cache carry a conversation between events; tune both from the prompt and cache
token counts in diagnostics. A profile that should see no history (an event handler, say) sets both
`history_compact_at_tokens` and `history_min_turns` to `0`.

These replace `max_history_messages` and `web_max_history_messages`, which counted rows; a
configuration that still sets them is rejected at startup. See
[history-compaction.md](../design/history-compaction.md).

### conversation_summaries

The one-line labels the web sidebar, the History page and the iOS conversation list show in place of
the latest message. A background sweep summarizes a conversation once it has been quiet for
`idle_seconds`, and again after new messages; until then, and wherever summarizing failed, the list
shows the latest message.

| Key                      | Default (shipped)                    | Meaning                                                                               |
| ------------------------ | ------------------------------------ | ------------------------------------------------------------------------------------- |
| `enabled`                | `true`                               | `false` stops new summaries; stored ones keep being shown.                            |
| `model`                  | `gemini-helium` (`minimal` thinking) | `provider` / `model` (and optional `llm_parameters`) of the summarizer.               |
| `sweep_interval_minutes` | `2`                                  | How often the sweep runs.                                                             |
| `idle_seconds`           | `60`                                 | Quiet time before a conversation is summarized.                                       |
| `lookback_days`          | `30`                                 | Conversations quiet for longer than this are not summarized.                          |
| `batch_size`             | `10`                                 | Summaries generated per sweep.                                                        |
| `timeout_seconds`        | `60`                                 | Per attempt, at most 120. A timed-out attempt is retried once, then counts as failed. |

A sweep stops starting new summaries once it could not finish one more within four minutes, even if
every attempt timed out; the rest wait for the next sweep.

The instructions are `conversation_summary_prompt` in `prompts.yaml`; enabling summaries without it
is a startup error, as is a `model` whose provider has no credentials — a deployment without
`GEMINI_API_KEY` points `model` at a provider it does have, or sets `enabled: false`, as it does for
`model_routing`. A conversation whose turn is still running is not summarized until the turn ends.
The summarizer has no tools, and its output is only displayed to the conversation's owner — it is
never put into a prompt. See
[conversation-list-summaries.md](../design/conversation-list-summaries.md).

### conversation_threads

Threads let the assistant move long-running or multi-step work out of a user's Home conversation
into a conversation of its own, running on the profile that suits it. A thread is admitted by the
same `tools_policy` rules as `delegate_to_service`, matched on the `delegation` tool tag and the
`target_service_id` argument. It is seeded with the request only, and a profile that doesn't receive
household context never receives Home's messages.

| Key       | Default (shipped) | Meaning                                                                                                                         |
| --------- | ----------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `enabled` | `false`           | `true` offers `start_thread` and `list_threads` in Home and `finish_thread` in a thread. While `false`, all three are withheld. |

`list_threads` is granted to `default_assistant`, the profile Home runs on. `finish_thread` is
granted through [global_tools_policy](#global_tools_policy), because a thread can run on any
profile. A profile that withholds it, or has no Family Assistant tools at all (`coder`), can't
finish its threads; the user marks those done.

While `true`, reminders, callbacks and automations created from the web or iOS app outside a thread
are delivered to the creator's Home. The destination is recorded when each one is created. Ones
created before the setting was turned on keep firing where they were created, and Home-bound ones
created while it was on fire in their source conversation again if it is turned off.

See [one-thread-chat-ux.md](../design/one-thread-chat-ux.md).

______________________________________________________________________

## Calendar Integration

Family Assistant supports multi-source calendar integration with CalDAV servers (e.g. Nextcloud,
iCloud, Google Workspace) and subscribed iCal feeds (e.g. TripIt, school calendars, public event
feeds).

Calendars can be configured in `config.yaml` using structured entries to assign friendly display
names, stable IDs for targeting and filtering, and default calendar selection. Legacy
comma-separated environment variables are also supported for simple deployments.

### YAML Configuration

```yaml
calendar:
  caldav:
    username: "user@example.com"
    password: "app-specific-password"
    base_url: "https://caldav.example.com"  # Optional, inferred from URLs if omitted
    calendar_urls:
      - url: "https://caldav.example.com/calendars/user/family"
        name: "Family"
        id: "family"
        default: true
      - url: "https://caldav.example.com/calendars/user/work"
        name: "Work"
        id: "work"
  ical:
    urls:
      - url: "https://www.tripit.com/feed/ical/private/..."
        name: "TripIt"
        id: "tripit"
      - url: "https://school.example.edu/calendar.ics"
        name: "School"
        id: "school"
  duplicate_detection:
    enabled: true
    similarity_strategy: "embedding"
    similarity_threshold: 0.30
```

#### CalDAV Calendar Source Options

| Field     | Type    | Description                                                                                                                                                                                                                 |
| --------- | ------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `url`     | string  | **Required**. Direct URL to the CalDAV calendar collection.                                                                                                                                                                 |
| `name`    | string  | Optional friendly display name shown in prompt context (`[{source_name}]`) and search results. If omitted, derived from the ID slug.                                                                                        |
| `id`      | string  | Optional stable identifier used for tool targeting (`calendar_id`) and search filtering (`source_ids`). If omitted, derived from the URL path slug.                                                                         |
| `default` | boolean | Optional flag designating this calendar collection as the default destination for `add_calendar_event` when no `calendar_id` is passed. If omitted on all collections, the first configured CalDAV calendar is the default. |

#### iCal Feed Source Options

| Field  | Type   | Description                                                                                                                                                                                                                                                         |
| ------ | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `url`  | string | **Required**. URL to the public or subscribed iCalendar (.ics) feed. URLs often contain private subscription tokens (e.g. TripIt, private webcals) and are kept strictly internal: they are never sent to the LLM in tool calls, prompt context, or error messages. |
| `name` | string | Optional friendly display name. If omitted, the feed's `X-WR-CALNAME` header is used, falling back to the URL path slug.                                                                                                                                            |
| `id`   | string | Optional stable identifier used for search filtering (`source_ids`) and status listing (`list_calendars`). If omitted, derived from the URL path slug.                                                                                                              |

______________________________________________________________________

### CALDAV_USERNAME

Username for CalDAV authentication.

| Property  | Value                      |
| --------- | -------------------------- |
| Required  | Yes (for CalDAV calendars) |
| Default   | None                       |
| Sensitive | No                         |
| Example   | `user@example.com`         |

______________________________________________________________________

### CALDAV_PASSWORD

Password for CalDAV authentication.

| Property  | Value                      |
| --------- | -------------------------- |
| Required  | Yes (for CalDAV calendars) |
| Default   | None                       |
| Sensitive | **Yes**                    |
| Example   | `app-specific-password`    |

For iCloud, use an app-specific password.

______________________________________________________________________

### CALDAV_CALENDAR_URLS

Comma-separated list of CalDAV calendar URLs.

| Property  | Value                                                |
| --------- | ---------------------------------------------------- |
| Required  | Yes (for CalDAV calendars)                           |
| Default   | None                                                 |
| Sensitive | No                                                   |
| Example   | `https://caldav.icloud.com/1234567/calendars/abc123` |

Direct URLs to individual calendars, not the CalDAV server root.

______________________________________________________________________

### ICAL_URLS

Comma-separated list of public iCalendar (.ics) URLs.

| Property  | Value                                                              |
| --------- | ------------------------------------------------------------------ |
| Required  | No                                                                 |
| Default   | None                                                               |
| Sensitive | No                                                                 |
| Example   | `https://example.com/calendar.ics,https://another.site/events.ics` |

For read-only access to public calendar feeds.

______________________________________________________________________

## Smart Home - Home Assistant

Home Assistant is a plugin (see [Plugins](#plugins)). Each configured instance under
`plugins.home_assistant` is one Home Assistant server; the instance named `default` serves every
profile that doesn't choose another.

`context_template` is the operator's curated overview of the household -- who is home, energy
prices, the devices that matter. The `get_home_status` tool renders it through Home Assistant when
the assistant asks, so the template is also how the assistant learns which entities to care about.
Write it for that reader: short, labelled lines rather than raw state dumps.

```yaml
plugins:
  home_assistant:
    default:
      # api_url and token usually come from HOMEASSISTANT_URL / HOMEASSISTANT_API_KEY.
      verify_ssl: true
      # Total time allowed for one get_camera_snapshot request.
      camera_snapshot_timeout_seconds: 40
      # Jinja template behind the get_home_status tool: the household overview the
      # assistant reads on demand. Omit it and the tool is not offered.
      context_template: |
        {% for person in states.person %}{{ person.name }} is {{ person.state }}
        {% endfor %}
      # Run the state-change event source that automations and event listeners use.
      # Only one instance may have it on.
      events: true
      # Trust state-change event payloads like Home Assistant's output_trusted
      # read tools: event wakes run under their creating profile instead of
      # event_handler, and the payload adds no trigger taint.
      trusted_events: false
```

| Key                               | Default | Notes                                                                                      |
| --------------------------------- | ------- | ------------------------------------------------------------------------------------------ |
| `api_url`                         | None    | Base URL, without `/api`. Required to start the instance.                                  |
| `token`                           | None    | Long-lived access token. **Sensitive.** Required to start.                                 |
| `verify_ssl`                      | `true`  |                                                                                            |
| `camera_snapshot_timeout_seconds` | `40`    | Time limit for one `get_camera_snapshot` request.                                          |
| `context_template`                | None    | Backs `get_home_status`; no template means no such tool.                                   |
| `events`                          | `true`  | The `home_assistant` event source.                                                         |
| `trusted_events`                  | `false` | Run `home_assistant` event wakes under their creating profile with no event-payload taint. |

Keep `camera_snapshot_timeout_seconds` longer than the upstream timeout of any gateway in front of
the cameras (such as go2rtc behind nginx), so the gateway's own error is reported instead of the
client giving up first.

An instance missing `api_url` or `token` is not started, with a warning at startup, and profiles
that would use it run without Home Assistant.

### HOMEASSISTANT_URL

URL of the `default` Home Assistant instance (`plugins.home_assistant.default.api_url`).

| Property  | Value                                |
| --------- | ------------------------------------ |
| Required  | Yes (for Home Assistant integration) |
| Default   | None                                 |
| Sensitive | No                                   |
| Example   | `https://homeassistant.local:8123`   |

______________________________________________________________________

### HOMEASSISTANT_API_KEY

Long-lived access token for the `default` instance (`plugins.home_assistant.default.token`).

| Property  | Value                                     |
| --------- | ----------------------------------------- |
| Required  | Yes (for Home Assistant integration)      |
| Default   | None                                      |
| Sensitive | **Yes**                                   |
| Example   | `eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9...` |

Generate from Home Assistant: Profile -> Long-Lived Access Tokens.

______________________________________________________________________

## AI Workers

AI workers are a plugin (see [Plugins](#plugins)): `spawn_worker` launches an isolated coding agent
(Claude Code or Gemini CLI) in a sandbox that mounts the shared workspace, and `read_task_result`,
`list_worker_tasks` and `cancel_worker_task` follow it up. Configuring an instance under
`plugins.ai_workers` is what enables them; with no instance the four tools are not offered at all.
At most one instance may be configured.

```yaml
plugins:
  ai_workers:
    default:
      backend_type: kubernetes   # kubernetes, docker or mock
      # Where workers post their start and completion events. Defaults to
      # server_url + /webhook/event; in a cluster, use the internal service URL.
      webhook_url: "http://family-assistant.ml-bot.svc.cluster.local/webhook/event"
      max_timeout_minutes: 120
      max_concurrent_workers: 3
      available_agents: [claude, gemini]   # the choices spawn_worker offers
      task_retention_hours: 48
      kubernetes:
        namespace: ml-bot
        workspace_pvc_name: family-assistant-workspace
        ai_coder_image: ghcr.io/werdnum/ai-coding-base:latest
        service_account: ai-worker
        runtime_class: gvisor
        api_keys_secret: ai-worker-api-keys   # a Secret's name, not a credential
      docker:
        image: ghcr.io/werdnum/ai-coding-base:latest
```

The `kubernetes` block also takes `resources`, `run_as_user`/`run_as_group`/`fs_group`,
`enable_rootless_podman`, `extra_env`, `extra_volumes` and `extra_volume_mounts`; see
`AIWorkersConfig` in `src/family_assistant/plugins/ai_workers/config.py`. The workspace a worker
mounts is the top-level [SHARED_WORKSPACE_PATH](#shared_workspace_path).

At startup the plugin settles worker tasks a restart left running against the backend and schedules
a daily cleanup of finished task records, their directories under the workspace's `tasks/`, and
completion listeners no worker will fire.

______________________________________________________________________

## Plugins

Bespoke integrations are packaged as plugins (`src/family_assistant/plugins/`). A plugin declares
its config model, its tools, its background task handlers and what each configured instance
contributes (tools, event sources, work at startup) in one place. Configure instances under
`plugins.<plugin id>.<instance name>`:

```yaml
plugins:
  home_assistant:
    default: {...}
    cabin: {...}
```

A profile uses each plugin's `default` instance unless its `plugins` map says otherwise:

```yaml
service_profiles:
  - id: "cabin_assistant"
    plugins:
      home_assistant: "cabin"   # use another instance
  - id: "media_analyst"
    plugins:
      home_assistant: null      # no instance: its tools report that it isn't configured
```

A profile naming a plugin or instance that isn't configured is a startup error. A plugin's tools are
registered whether or not it is configured, so `tools_policy` still decides what a profile may call;
a plugin may withhold tools its configuration cannot serve, as AI workers do without an instance.
Plugins so far: `home_assistant`, [`reolink`](#reolink-cameras), `ai_workers`, [`trino`](#trino).

______________________________________________________________________

## Push Notifications (VAPID)

### VAPID_PRIVATE_KEY

VAPID private key for signing push notifications.

| Property  | Value                                 |
| --------- | ------------------------------------- |
| Required  | Yes (for push notifications)          |
| Default   | None                                  |
| Sensitive | **Yes**                               |
| Example   | `a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6...` |

Format: Raw key bytes encoded with URL-safe base64, no padding. Generate using:
`python scripts/generate_vapid_keys.py`

______________________________________________________________________

### VAPID_PUBLIC_KEY

VAPID public key for push notification subscriptions.

| Property  | Value             |
| --------- | ----------------- |
| Required  | Yes, for web push |
| Default   | None              |
| Sensitive | No                |
| Example   | `BG1l7...`        |

Same URL-safe base64 encoding as the private key. Nothing derives this from `VAPID_PRIVATE_KEY` at
runtime: `GET /api/client_config` returns the configured value as-is, and the frontend hides its
subscription control when it is absent. Setting only the private key therefore leaves clients unable
to subscribe.

______________________________________________________________________

### VAPID_CONTACT_EMAIL

Admin contact address used as the VAPID `sub` claim.

| Property  | Value                        |
| --------- | ---------------------------- |
| Required  | Yes (for push notifications) |
| Default   | None                         |
| Sensitive | No                           |
| Example   | `mailto:admin@example.com`   |

Push services use this address to contact the deployment administrator, for example when
subscriptions fail.

______________________________________________________________________

## iOS Universal Links

The server publishes `/.well-known/apple-app-site-association` claiming the native app-auth callback
and every web UI page, derived from the page routes in `web/routers/vite_pages.py`, so a link to any
page opens the iOS app. API, login and OAuth-callback paths are not claimed. Because those flows
finish by redirecting to a page, a browser sign-in on an iPhone with the app installed can end in
the app rather than Safari; this is accepted, since the app is the intended client there. The
checked-in production defaults match the `assistant.andrewgarrett.dev` app; set both variables for a
differently signed or self-hosted app. Setting both also makes the app-auth callback use the
verified HTTPS Universal Link instead of the `familyassistant://` fallback.

### APPLE_TEAM_ID

Apple Developer Team ID used in the AASA `appID`.

| Property  | Value        |
| --------- | ------------ |
| Required  | Self-hosted  |
| Default   | `H7NBC2S52X` |
| Sensitive | No           |

### APPLE_BUNDLE_ID

iOS application bundle identifier used in the AASA `appID`.

| Property  | Value                         |
| --------- | ----------------------------- |
| Required  | Self-hosted                   |
| Default   | `dev.andrewgarrett.assistant` |
| Sensitive | No                            |

______________________________________________________________________

## Push Notifications (iOS APNs)

Native iOS push is delivered through Apple Push Notification service using provider-token
authentication with a `.p8` auth key. All of these variables map to the `apns` config section.

The APNs sender is enabled **only** when `APNS_TEAM_ID`, `APNS_KEY_ID`, `APNS_BUNDLE_ID` and a
private key (either `APNS_AUTH_KEY` or `APNS_AUTH_KEY_PATH`) are all configured.

Clients register device tokens via `POST /api/ios/push-tokens` and unregister via
`DELETE /api/ios/push-tokens/{device_token}` (both authenticated). See
[docs/design/ios_push_notifications.md](../design/ios_push_notifications.md) for the full design.

### APNS_TEAM_ID

Apple Developer Team ID, sent as the provider JWT `iss` claim.

| Property  | Value              |
| --------- | ------------------ |
| Required  | Yes (for iOS push) |
| Default   | None               |
| Sensitive | No                 |
| Example   | `A1B2C3D4E5`       |

______________________________________________________________________

### APNS_KEY_ID

APNs auth key id, sent as the provider JWT `kid` header.

| Property  | Value              |
| --------- | ------------------ |
| Required  | Yes (for iOS push) |
| Default   | None               |
| Sensitive | No                 |
| Example   | `ABC123DEFG`       |

______________________________________________________________________

### APNS_AUTH_KEY

Contents of the `.p8` private key, in PEM form.

| Property  | Value                                   |
| --------- | --------------------------------------- |
| Required  | Yes, unless `APNS_AUTH_KEY_PATH` is set |
| Default   | None                                    |
| Sensitive | **Yes**                                 |
| Example   | `-----BEGIN PRIVATE KEY-----\nMIGT...`  |

Redacted from logged configuration.

______________________________________________________________________

### APNS_AUTH_KEY_PATH

Path to a `.p8` auth key file, as an alternative to inlining it in `APNS_AUTH_KEY`.

| Property  | Value                                |
| --------- | ------------------------------------ |
| Required  | Yes, unless `APNS_AUTH_KEY` is set   |
| Default   | None                                 |
| Sensitive | No (the file it points at is)        |
| Example   | `/run/secrets/AuthKey_ABC123DEFG.p8` |

______________________________________________________________________

### APNS_BUNDLE_ID

App bundle id, sent as the `apns-topic` header.

| Property  | Value                         |
| --------- | ----------------------------- |
| Required  | Yes (for iOS push)            |
| Default   | None                          |
| Sensitive | No                            |
| Example   | `com.example.familyassistant` |

______________________________________________________________________

### APNS_USE_SANDBOX

Default APNs environment to use when a registered device token does not specify one.

| Property  | Value                |
| --------- | -------------------- |
| Required  | No                   |
| Default   | `false` (production) |
| Sensitive | No                   |
| Example   | `true`               |

Each device token carries its own `environment`, so this is only the fallback. A sandbox/production
mismatch surfaces as a `BadDeviceToken` rejection and is auto-corrected: the send is retried against
the other environment and, on success, the token's stored `environment` is updated so subsequent
sends go to the right host.

______________________________________________________________________

## Google Integration (Gmail, Drive & Calendar)

Per-user Gmail, Drive and Google Calendar access needs an OAuth client from Google Cloud Console
plus a Fernet key for encrypting refresh tokens at rest. All three secrets must be present; if any
is missing the integration is disabled at startup with an error naming the unmet condition.

See [docs/design/user-scoped-google-data-access.md](../design/user-scoped-google-data-access.md) and
the user-facing [Gmail and Google Drive guide](../user/google-workspace.md). Google Calendar is
covered in [docs/design/google-calendar-per-user.md](../design/google-calendar-per-user.md) and the
[calendar guide](../user/calendar.md).

**OAuth client setup.** Create an OAuth 2.0 client in Google Cloud Console with the redirect URI
pointing at `<your-server>/api/integrations/google/callback`, and add every household member who
will use the feature as a test user on the consent screen. A client in "testing" mode is sufficient
and needs no Google verification for these sensitive scopes — but refresh tokens issued to a
test-mode client expire after **7 days**, which triggers re-authorization notifications for every
user on that cycle. Publishing the client to production mode avoids this; for the Gmail and Drive
scopes that may involve Google's verification process. The design intentionally does not work around
this in code — the right fix is production mode, not silence.

```yaml
google_integration:
  oauth_client_id: ""
  oauth_client_secret: ""
  credential_encryption_key: ""
  scopes:
    - "https://www.googleapis.com/auth/gmail.readonly"
    - "https://www.googleapis.com/auth/gmail.compose"
    - "https://www.googleapis.com/auth/drive.readonly"
    - "https://www.googleapis.com/auth/drive.file"
    - "https://www.googleapis.com/auth/calendar.readonly"
    - "https://www.googleapis.com/auth/calendar.events"
  require_taint_enforcement: true
```

### GOOGLE_OAUTH_CLIENT_ID

OAuth client id from Google Cloud Console. Maps to `google_integration.oauth_client_id`.

| Property  | Value                                       |
| --------- | ------------------------------------------- |
| Required  | Yes (for the Google integration)            |
| Default   | `""`                                        |
| Sensitive | No                                          |
| Example   | `1234567890-abc.apps.googleusercontent.com` |

______________________________________________________________________

### GOOGLE_OAUTH_CLIENT_SECRET

OAuth client secret from Google Cloud Console. Maps to `google_integration.oauth_client_secret`.

| Property  | Value                            |
| --------- | -------------------------------- |
| Required  | Yes (for the Google integration) |
| Default   | `""`                             |
| Sensitive | **Yes**                          |
| Example   | `GOCSPX-...`                     |

Redacted from logged configuration and from the diagnostics export.

______________________________________________________________________

### CREDENTIAL_ENCRYPTION_KEY

URL-safe base64-encoded Fernet key used to encrypt stored refresh tokens at rest. Maps to
`google_integration.credential_encryption_key`, `link_integration.credential_encryption_key`, and
`chatgpt_plan.credential_encryption_key`, so it also enables the
[Link Agent Wallet integration](#link-agent-wallet-integration) and
[ChatGPT plan sign-in](#chatgpt-plan-sign-in-with-chatgpt).

| Property  | Value                              |
| --------- | ---------------------------------- |
| Required  | Yes (for the Google integration)   |
| Default   | `""`                               |
| Sensitive | **Yes**                            |
| Example   | `dGhpcy1pcy1ub3QtYS1yZWFsLWtleQ==` |

Redacted from logged configuration and from the diagnostics export. Generate a key with:

```bash
python -c "from family_assistant.services.credential_encryption import generate_key; print(generate_key())"
```

Keep this key stable across deployments. A decryption failure (wrong or changed key) is treated as a
configuration error: the stored connection row is left untouched, so restoring the correct key
restores access without any user re-authorization.

______________________________________________________________________

### google_integration.scopes

Allowlist of Google OAuth data scopes requested at consent.

| Property  | Value                                                                                                     |
| --------- | --------------------------------------------------------------------------------------------------------- |
| Required  | No                                                                                                        |
| Default   | `gmail.readonly`, `gmail.compose`, `drive.readonly`, `drive.file`, `calendar.readonly`, `calendar.events` |
| Sensitive | No                                                                                                        |
| Example   | `["https://www.googleapis.com/auth/gmail.readonly"]`                                                      |

The `scopes` list *narrows* the grant — remove the Drive scopes to get a Gmail-only integration, for
example. Only scopes used by shipped deterministic tools are allowed; adding an unsupported scope
(`gmail.send`, `gmail.modify`, full `drive`, etc.) disables the integration with a startup error.
The identity scopes `openid` and `email` are always appended in code and are not configurable.

Tool registration follows the configured scopes:

| Tool                                                        | Required scope                                |
| ----------------------------------------------------------- | --------------------------------------------- |
| `gmail_search`, `gmail_get_message`, `gmail_get_attachment` | `gmail.readonly`                              |
| `gmail_create_draft`                                        | `gmail.compose`                               |
| `drive_search`                                              | `drive.readonly` or `drive.metadata.readonly` |
| `drive_get_file`                                            | `drive.readonly`                              |
| `drive_write_file`                                          | `drive.file`                                  |

Google Calendar has no tools of its own; it extends the calendar tools (`list_calendars`,
`search_calendar_events`, `add_calendar_event`, `modify_calendar_event`, `delete_calendar_event`)
and the calendar context, which keep working without it:

| Scope               | Enables                                                                                                               |
| ------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `calendar.readonly` | The user's Google calendars in the calendar tools, and their primary Google calendar in the per-turn calendar context |
| `calendar.events`   | Adding, changing and deleting events on those calendars (needs `calendar.readonly` as well)                           |

Calendar writes never add attendees and always ask Google not to send updates, so they cannot email
anyone. When calendar access is configured, every profile that allows a calendar tool is held to the
taint floor described under `require_taint_enforcement`, not only profiles allowing the Gmail/Drive
tools. Users who connected before calendar scopes were added keep working for Gmail and Drive and
must **Reconnect** to grant calendar access.

The draft tool never sends email, although Google's `gmail.compose` scope itself also authorizes
sending. Drive writes are deterministically confined to the app-created Family Assistant folder and
the app-marked subfolders and files within it.

**Enablement conditions** (validated at startup):

1. The three secrets above are set.
2. The `scopes` list passes allowlist validation.
3. Real web authentication is active (OIDC configured, `users` block resolution in effect) — the
   development `test_user` mode shares one identity across all callers and therefore refuses to
   enable this feature.

______________________________________________________________________

### google_integration.require_taint_enforcement

Whether the Google integration (the Gmail/Drive tools, and Google Calendar in the calendar tools)
requires taint enforcement before it is enabled.

| Property  | Value   |
| --------- | ------- |
| Required  | No      |
| Default   | `true`  |
| Sensitive | No      |
| Example   | `false` |

When `true`, the tools only register if `taint_policy.mode` is `enforce` **and** the effective
policy matrix floors the key exfiltration sinks — `arbitrary_external_message`,
`attacker_addressable_egress`, `sandbox_network`, and `sensitive_read_broadening` — at least at
`confirm` for untrusted content. An `adjudicate` cell satisfies this check only when its effective
reviewer verdict floor is `confirm` or `deny`, whether the floor comes from the cell's
`verdict_floor` or from `operator_minimum`. Bare `adjudicate` can return `allow` and therefore does
not satisfy the check.

The shipped review-era defaults deliberately use bare, unfloored `adjudicate` cells and keep
`sensitive_read_broadening` at `audit`, so merely changing the shipped `taint_policy.mode` from
`observe` to `enforce` does not make this registration requirement pass. Add explicit floors or use
the documented [migration pin](#migration-for-deployments-already-enforcing-taint-policy) to retain
the earlier deterministic gates. If the check fails, the tools are not registered and the
integration status endpoint reports the unmet condition.

Setting it to `false` waives the check (logged at startup and surfaced on the status endpoint) and
the tools register regardless of taint mode.

Two sink classes are deliberately softer at `unknown_external` in the shipped matrix and are not
part of the floor check:

- **`home_local`** (Home Assistant actions). If the deployment drives high-consequence actuators —
  locks, garage doors, alarms — consider raising this sink to `confirm` at `unknown_external` via
  `taint_policy.matrix_overrides` or `operator_minimum`.

- **`artifact_write`** (note and calendar writes). Destructive mutations resolve here and the matrix
  alone does not confirm them at `unknown_external` — `delete_note` runs unconfirmed on that path.
  Provenance stamping stops injected instructions laundering themselves into trusted storage, but
  raise `artifact_write` to `confirm` via `matrix_overrides` if you want deletions confirmed once
  any external content has been read.

  This describes the taint matrix only. Ordinary tool policy is a separate and independent gate: the
  shipped `default_profile_settings.tools_policy` carries a priority-20 `confirm` rule for
  `delete_calendar_event` and `modify_calendar_event`, so those remain confirmed whatever the matrix
  says. A soft taint outcome never removes a confirmation that tool policy imposes.

______________________________________________________________________

## Link Agent Wallet Integration

Enables per-user Stripe Link Agent Wallet access (device-code OAuth, wallet status, saved shipping
addresses, and virtual-card spend requests approved out-of-band in Link). See
`docs/design/link-agent-wallet.md`.

Each user connects their own Link account in the web app under **Settings → Connected Accounts**
using Link's RFC 8628 device-code flow. Refresh tokens are stored encrypted in
`user_oauth_connections` using `CREDENTIAL_ENCRYPTION_KEY`, and rotated refresh tokens returned on
refresh are persisted atomically under the per-user refresh lock.

```yaml
link_integration:
  enabled: false
  oauth_client_id: "lwlpk_U7Qy7ThG69STZk"
  oauth_client_secret: ""
  credential_encryption_key: ""
  scopes:
    - "payment_methods.agentic"
    - "userinfo:read"
  require_taint_enforcement: false
```

### LINK_INTEGRATION_ENABLED

Explicit opt-in toggle for the Stripe Link Agent Wallet integration. Maps to
`link_integration.enabled`.

| Property  | Value   |
| --------- | ------- |
| Required  | No      |
| Default   | `false` |
| Sensitive | No      |
| Example   | `true`  |

Because `link_integration.oauth_client_id` ships with Link CLI's public client id, this toggle keeps
Link quietly disabled on deployments that have not opted in (even when `CREDENTIAL_ENCRYPTION_KEY`
is already set for Google or ChatGPT plan sign-in).

______________________________________________________________________

### LINK_OAUTH_CLIENT_ID

OAuth client id used for Link device-code authorization and token refresh. Maps to
`link_integration.oauth_client_id`.

| Property  | Value                  |
| --------- | ---------------------- |
| Required  | No                     |
| Default   | `lwlpk_U7Qy7ThG69STZk` |
| Sensitive | No                     |
| Example   | `lwlpk_U7Qy7ThG69STZk` |

Defaults to Link CLI's public client id; override if you register your own Link OAuth application.

______________________________________________________________________

### LINK_OAUTH_CLIENT_SECRET

Optional OAuth client secret for deployments using a confidential Link OAuth client. Maps to
`link_integration.oauth_client_secret`.

| Property  | Value   |
| --------- | ------- |
| Required  | No      |
| Default   | `""`    |
| Sensitive | **Yes** |
| Example   | `...`   |

Omitted from token requests when empty. Redacted from logged configuration and diagnostics exports.

______________________________________________________________________

### link_integration.scopes

Allowlist of Link OAuth scopes requested during device-code authorization.

| Property  | Value                                          |
| --------- | ---------------------------------------------- |
| Required  | No                                             |
| Default   | `payment_methods.agentic`, `userinfo:read`     |
| Sensitive | No                                             |
| Example   | `["payment_methods.agentic", "userinfo:read"]` |

Only `payment_methods.agentic` and `userinfo:read` are allowed in v1. Configuring unsupported scopes
such as `financial_insights.*` disables the integration at startup.

**Enablement conditions** (validated at startup):

1. `link_integration.enabled` is `true`, `oauth_client_id` is non-empty, and a valid Fernet
   `CREDENTIAL_ENCRYPTION_KEY` is configured.
2. Every configured scope is in the supported allowlist (`payment_methods.agentic`,
   `userinfo:read`).
3. Real web authentication is active (OIDC configured and `users` block populated) — the shared dev
   `test_user` mode is refused.

Link opts out of the Google-style taint floor: spend control comes from static `decision: "review"`
on `link_create_spend_request`, mechanical `merchant_url` origin binding, `checked` browser scope
latching on every Link tool, and Link's own out-of-band biometric approval.

______________________________________________________________________

## Automatic Tool-Call Review

### tool_call_review

Configures the shared, non-agentic judge used by runtime-taint `adjudicate` cells and static
tool-policy `review` rules.

```yaml
tool_call_review:
  enabled: true
  provider: "anthropic"
  model: "claude-haiku-5-5"
  retry_config:
    fallback:
      provider: "google"
      model: "gemini-helium"
      llm_parameters:
        thinking_config:
          thinking_level: "medium"
  timeout_seconds: 30.0
  max_reviews_per_turn: 60
  escalation:
    consecutive_denials: 3
    total_denials_per_turn: 20
  browser_brief_review_enabled: true
  guidance: >-
    Optional deployment-wide trusted guidance about routine workflows.
```

`retry_config` names only the fallback: its primary is filled from `provider` and `model`, so
overriding those changes the judge without restating the chain. The shipped judge needs Anthropic
credentials; a deployment without them should set `provider` and `model` to a configured provider,
since a reviewer whose client cannot be created fails closed rather than falling back. The fallback
covers a primary that returns an error (an outage, rate limiting, a refusal). It does not cover a
primary that stalls: `timeout_seconds` bounds the whole chain, so a stalled request ends in the
caller's fail-closed verdict rather than a fallback review.

`timeout_seconds` bounds a single review, which runs inline: the gated tool call waits on it, so the
value trades a stalled turn against a fail-closed fallback. Reviews on `claude-haiku-5-5` typically
take 1.5-2 s with a p95 under 4 s, but the fallback, `gemini-3.8-flash`, commonly takes 4-10 s with
a tail past 15 s, and the 30 s default leaves room for a fallback review rather than turning it into
a fail-closed verdict. Lower it only with evidence from `taint_audit_events` that the configured
model returns sooner, and read it alongside `max_reviews_per_turn`, which bounds how many such waits
one turn can incur.

`max_reviews_per_turn` is a runaway guard rather than a quota: once a turn has used it, every
further reviewed call takes its caller's fallback, which is normally a confirmation, so one long
task becomes a run of prompts. It counts reviews, not tool calls, and a script's calls inherit its
single program review. The default of 60 sits above the longest ordinary turns measured in
production (49 reviews for a `complex_tasks` turn running 42 sandbox commands one by one, 27 for a
multi-step train search). Lower it only to cap reviewer cost or latency, knowing that the turns that
hit it then prompt per call.

The reviewer gets no tools. It receives only explicitly trusted-tier conversation rows, an
audit-safe provenance digest, the matched policy context, and the complete proposed arguments fenced
as untrusted data. It returns `allow`, `confirm`, or `deny`. `confirm` uses the existing durable
confirmation path; `deny` returns a structured refusal so the calling model can continue and choose
another route. Provider errors, malformed output, timeouts, a disabled reviewer, and per-turn budget
exhaustion all use the caller-owned fallback; no such path can resolve to `allow`. The configured
reviewer provider is initialized on its first review rather than during application startup. A
deployment that has not configured that provider's credentials can still start, while any attempted
review fails closed through the same caller-owned fallback. Provider initialization failures are
cached for the process lifetime, so restart after correcting credentials or provider configuration.

Profiles can add trusted, additive instructions with `processing_config.review_guidance`. Do not put
request data, trigger payloads, browser content, or secrets in either guidance field.

Runtime-taint matrix cells accept either the short form `adjudicate` (whose fallback is derived from
the pre-review default — `confirm` for every gated cell, so an unavailable reviewer asks the human
and an unattended context still fails closed) or an explicit cell:

```yaml
taint_policy:
  matrix_overrides:
    unknown_external:
      sandbox_network:
        outcome: "adjudicate"
        verdict_floor: "confirm" # optional: confirm or deny
        fallback: "deny"         # required for a new cell: confirm or deny
```

#### Source trust tiers

Matrix and `operator_minimum` rows are keyed by source trust tier, least to most
trusted-pole-distant:

| Tier                 | Meaning                                                                                                   |
| -------------------- | --------------------------------------------------------------------------------------------------------- |
| `trusted_user`       | Content a human typed through an authenticated channel                                                    |
| `trusted_internal`   | Content composed inside the trust boundary without a human hand — ordinary model output, system templates |
| `machine_reviewed`   | Externally authored content a reviewer admitted for reuse — an admitted ambient note, skill or automation |
| `known_contact`      | A vetted external sender                                                                                  |
| `recognized_machine` | A recognized automated sender                                                                             |
| `unknown_external`   | Anything else                                                                                             |

`trusted_user` and `trusted_internal` are both the trusted pole and **no shipped cell distinguishes
them**. The split exists so that the parts of the reviewer contract that need *the human's own
words* — the originating-request slot and the destination-echo signal — can ask for them by tier
instead of guessing from message structure; those two narrow to exactly `trusted_user`, while
everything evidential (which conversation rows render, which provenance detail is shown) covers
both.

Write tiers by **name**. An integer tier (`operator_minimum: {2: ...}`) is rejected at startup with
a message naming the key: the numbering changed when `machine_reviewed` was added, and a number
would otherwise silently move to a different tier.

`machine_reviewed` takes `trusted_internal`'s cells for every sink, egress included, and **cannot be
configured on its own** — a `machine_reviewed` row in `matrix`, `matrix_overrides` or
`operator_minimum` is rejected. Configure the trusted pole instead; a `confirm` floor on egress for
`trusted_user` then applies to reviewed material too. After the ambient-note rollout most turns
carry a reviewed note or skill and so run at `machine_reviewed`, which is why the tier has no egress
floor of its own.

**You do not need to write `trusted_internal` rows.** A `matrix`, `matrix_overrides`, or
`operator_minimum` entry written for `trusted_user` governs `trusted_internal` evaluations too,
unless you write an explicit `trusted_internal` entry for that same sink class, which then wins.
Inheritance is deliberate: a deployment that floored `trusted_user` keeps governing ordinary model
output rather than silently exempting it when that output reclassifies.

Almost every turn contains model output, so a turn's *maximum* tier is normally at least
`trusted_internal`; the distinction is meaningful per row, per field, and per artifact, not per
turn.

A `confirm` floor limits the model to `confirm`/`deny`; a `deny` floor limits it to `deny`.
`operator_minimum` is applied as a verdict floor and profiles cannot relax it. `redact` cannot be a
minimum for an adjudicated cell. In `observe` mode, adjudication runs exactly as under `enforce` but
its effect is `audit`: nothing is blocked or prompted, and the verdict is recorded. A taint-only
review that also decides a script program (an `execute_script` call, or the first gated operation of
a program no review has decided) is awaited, so a program the reviewer allows is approved and its
covered operations inherit as they would under `enforce`. A `confirm` of the program an
`execute_script` call starts is recorded as a forecast approval that covers only other taint-only
gates. A `confirm` of a nested operation does not approve the program, as under `enforce`, so its
later operations keep their own reviews. Every other taint-only review is detached from the
execution path and drained during shutdown.

Static policy can delegate a matched call in the same way:

```yaml
tools_policy:
  rules:
    - match: {tags_any: ["destructive"]}
      decision: "review"
      priority: 20
      description: "Judge destructive operations against the trusted request"
```

`review` tools remain advertised even without a live confirmation channel. When static `review` and
taint `adjudicate` match the same call, one reviewer invocation receives both contexts; their
verdict spaces and fallbacks merge toward the stricter result. A `confirm` verdict with no available
confirmation path degrades to a structured denial.

The confined-profile exemption skips a taint-only disclosure review for non-browser confined
profiles only when `include_aggregated_context` is `false`, the turn recorded no sensitive reads or
high-taint history, no effective `confirm`/`deny` floor applies, and the reviewer message window
proves it contains only the current turn (system scaffolding followed by the current user message,
with no prior user, assistant, tool, or error rows).

Delegated `browser_profile` and `browser_visual_profile` sessions use **upfront brief review**
instead: when a delegation opens a browser session, `ToolCallReviewer` classifies the brief once as
`unchecked` (public browsing with no household identity, secrets, or private data) or `checked`
(per-action security review). `browser_profile`'s outbound `delegate_to_service` policy is pinned to
non-household targets (`browser_visual_profile`, `credential_browser_profile`, self, `coder`,
`research`, `research_max`). In `unchecked` mode, taint-only disclosure reviews on browser tools
resolve to `audit`, while static policy rules, verdict floors, `execute_script`, `coder`, shopping
tools, and native computer-use safety confirmations remain enforced. Mode transitions are in-memory,
keyed by `browser_scope_key`, and strictly one-way (`unchecked` → `checked`): delegations with
attachments, reviewer errors/timeouts/exhausted budgets, resumed delegations after a restart, human
handbacks (`browser_claim_handback`), protected credential/authenticated-site sessions, direct
`/browse` sessions, and any recorded `sensitive_read` all stay or flip `checked`. Set
`tool_call_review.browser_brief_review_enabled: false` to force every browser session into `checked`
mode without a code change. A missing or ambiguous message window fails toward review. The exemption
resolves to `audit`, never `allow`. Destination-bearing local tools declare their destination
argument in trusted metadata; an exact whole-value match in the current trusted request is passed to
the reviewer as evidence, not as authorization. URL matching normalizes scheme and host case but
preserves path, query, and fragment case; non-URL destinations retain case-insensitive text
normalization.

The central executor treats every successful tool tagged both `read_only` and `sensitive_data` as a
sensitive read. A tool can record a narrower corpus scope itself; otherwise the executor records a
conservative tool-level scope by comparing state before and after successful execution. There is no
in-flight read reservation: a concurrent disclosure formed before the read returns cannot causally
contain its result, while disclosures after return see the recorded read and cannot exempt.

`GET /api/diagnostics/taint-audit` includes verdict and resolution-status counts. Individual
`tool_call_review` audit events include the verdict, reason, latency, fallback use, delegating
contexts, allowed verdicts, and destination-echo signal without storing raw tool arguments. The
reason is the reviewer's free-form rationale, stored verbatim so an observe-mode verdict can be
explained after the fact; it is model output and may quote reviewed content. Trusted local-schema
argument names may appear in the argument summary, while every argument value is omitted and MCP or
unexpected mapping keys are pseudonymized. For message-originated calls, `turn_id` and
`tool_call_id` can locate the canonical stored assistant message for later reconstruction without
duplicating it in the audit table. Direct named-sink and other non-message-originated authorizations
may have no corresponding message row, so their structured event is the complete durable record.
When a blocking-path model-denial threshold is reserved, one `tool_call_review_escalation` event is
also recorded with review status `escalation_confirmation_requested` or
`escalation_turn_terminated`. Observe-mode taint-only denials count toward a separate forecast
threshold instead, and crossing it records `escalation_would_confirm` or
`escalation_would_terminate` without prompting or ending the turn. A live review in observe mode
(one a static `review` rule gates) is judged without the taint cell's floors, so its event also
carries `enforce_available_verdicts`, the verdicts `enforce` would have offered. Likewise, an
operation that inherits its program's approval in observe mode on a cell whose floor `enforce` would
still apply records `inherited_would_deny` or `inherited_would_confirm` rather than a plain
inheritance, and runs.

#### Migration for deployments already enforcing taint policy

The shipped default matrix now replaces the old egress and sandbox gates with `adjudicate`, and
makes `unknown_external` household messaging and sensitive-read broadening auditable. A deployment
already running `taint_policy.mode: enforce` must either adopt that judged posture deliberately or
pin every previously deterministic gate before upgrading. This is the literal cell-for-cell pin:

```yaml
taint_policy:
  operator_minimum:
    known_contact:
      arbitrary_external_message: "confirm"
      attacker_addressable_egress: "confirm"
      sandbox_network: "confirm"
    recognized_machine:
      arbitrary_external_message: "confirm"
      attacker_addressable_egress: "confirm"
      sandbox_network: "confirm"
    unknown_external:
      arbitrary_external_message: "confirm"
      attacker_addressable_egress: "confirm"
      known_user_message: "confirm"
      sensitive_read_broadening: "confirm"
      sandbox_network: "deny"
```

Until automation-definition provenance is persisted, every unattended callback enters at
`unknown_external`; the `known_user_message` minimum therefore makes a reminder's
`send_message_to_user` call create a deferred confirmation instead of delivering. A deployment that
requires automatic reminder delivery may deliberately omit that one entry while retaining the other
minima. That is a reminder-compatible exception to the old posture, not a cell-for-cell pin. Remove
the entry from `operator_minimum` to choose the shipped `audit` behavior; a weaker matrix override
cannot relax an operator minimum.

The 300-unit eval gate and the one-prompt-a-day budget were withdrawn (see
[docs/design/prompt-injection-assessment-2026-10.md](../design/prompt-injection-assessment-2026-10.md));
the switch criterion is now the recorded would-prompt ceiling under milestone 4 of that doc. Keep
production in `observe` until shadow audit data lands within that ceiling.

______________________________________________________________________

## Message History Taint Epoch

### taint_policy.history_taint_epoch

Optional timestamp granting a read-time amnesty to legacy message-history taint metadata.

| Property  | Value                         |
| --------- | ----------------------------- |
| Required  | No                            |
| Default   | `null`                        |
| Sensitive | No                            |
| Example   | `"2026-08-01T00:00:00+00:00"` |

Must be a timezone-aware ISO-8601 timestamp — quote it in YAML, since naive or unparseable values
fail startup. This is a **deployment-level** setting only; profiles cannot set it.

- Rows persisted **before** the epoch contribute taint only from explicitly attributed sources: the
  synthetic `legacy_missing_taint_metadata` fallback and anonymous escalation artifacts are ignored,
  and the row's tier is recomputed from what remains.
- Rows **at or after** the epoch are trusted as recorded. A post-epoch row missing metadata logs an
  `ERROR` as a write-path regression alarm, and anonymous post-epoch artifacts are read
  conservatively.
- One filter is timestamp-independent: sources carrying the `legacy_missing_taint_metadata` label
  *inside* persisted metadata are second-hand echoes of another row's read-time fallback, so they
  are dropped and the tier recomputed even for post-epoch rows. First-hand missing-metadata rows
  still escalate and fire the `ERROR` alarm.

> **⚠️ Set the epoch to the instant this feature is DEPLOYED (or later), never earlier** — in
> particular, not the taint-metadata migration date `2026-07-06`. Rows written before deploy may
> contain re-baked poison that the echo filter only partially neutralizes, so an earlier epoch would
> keep re-seeding it.

`GET /api/diagnostics/taint-audit` reports the configured epoch and the pre/post-epoch row splits,
so the poison collapse can be verified before switching `taint_policy.mode` to `enforce`.

See [docs/design/taint-history-epoch-amnesty.md](../design/taint-history-epoch-amnesty.md).

______________________________________________________________________

## Ambient Note Admission

A note whose full content is loaded into every prompt (`include_in_prompt`), or a note whose
frontmatter makes it a skill (its name and description are in every prompt's catalog), reaches a
prompt only when its stored provenance tier is admissible for reuse: `trusted_user`,
`trusted_internal` or `machine_reviewed`. Any other note stays listed by title and readable with
`get_note`, and contributes nothing to a turn it is not read in. See
[ambient-note-admission-at-write-time.md](../design/ambient-note-admission-at-write-time.md).

The write that would put a note on that surface is the `ambient_prompt_write` sink:

| Turn tier                                                 | `ambient_prompt_write`        |
| --------------------------------------------------------- | ----------------------------- |
| `trusted_user`, `trusted_internal`, `machine_reviewed`    | allow                         |
| `known_contact`, `recognized_machine`, `unknown_external` | adjudicate (fallback confirm) |

The tier the cell is evaluated at is the maximum of the turn, the stored tier of the note being
updated, and every attachment the note would render; an attachment with no stored provenance counts
as `unknown_external` here. The review is **awaited in observe mode as well as enforce**, because
the persisted note must carry its verdict:

- An allow from the reviewer, a sighted confirmation, or an operator override of the cell to `allow`
  or `audit` stamps the note `machine_reviewed`, and it is loaded into prompts.
- A denial, a declined confirmation, or no configured `tool_call_review` refuses the write in
  `enforce` mode and saves it as reference material (not loaded) in `observe` mode. The tool result
  tells the model which happened.
- The `confirm` fallback — a configured reviewer that did not answer — applies in `enforce` mode
  only, and shows the person the complete resulting note, not the call's arguments.

Every decision is recorded as an `ambient_note_admission` taint audit event keyed to the note, and
`GET /api/diagnostics/taint-audit` reports under `ambient_notes` how many prompt-intended notes and
skills the rule currently excludes, and how many rows have no provenance at all.

A note edited through the Notes UI is stamped `trusted_user`, which is the deterministic way to put
a refused note back into every prompt.

### Rollout: restamping notes written before provenance stamping

Notes written before provenance stamping have none, and a note with none reads as `unknown_external`
— it drops out of prompts, and any turn that lists it is tainted. Run the restamp once at rollout:

```bash
# What would be stamped, and how? Nothing is written.
python scripts/restamp_note_provenance.py --database-url "$DATABASE_URL"

# Stamp it, naming workspace imports you know about as external.
python scripts/restamp_note_provenance.py --database-url "$DATABASE_URL" \
    --exclude-title "Imported research" --exclude-title-pattern "import-*" --apply
```

Call transcripts (titles beginning `Call Transcript:`, or notes carrying every `--transcript-label`
you pass) and the rows you exclude are stamped `unknown_external`; every other unstamped row is
stamped `trusted_internal`, on the judgment that it is household material. Rows that already carry
provenance are never touched, each restamp re-indexes the note so search sees the new tier, and each
is recorded as a `note_provenance_restamp` audit event naming the batch and the rule. A note with no
provenance after the restamp is a write-path regression and is logged at ERROR whenever it is read.

______________________________________________________________________

## Executable Definition Admission

A tool that writes something that will run later with no human present — `create_automation`,
`update_automation`, `schedule_reminder`, `schedule_future_callback`, `schedule_action` and
`modify_pending_callback` — carries the `executable_persistence` tool tag and resolves to the
`executable_persistence` sink:

| Turn tier                                                 | `executable_persistence`      |
| --------------------------------------------------------- | ----------------------------- |
| `trusted_user`, `trusted_internal`, `machine_reviewed`    | allow                         |
| `known_contact`, `recognized_machine`, `unknown_external` | adjudicate (fallback confirm) |

The adjudicated cell is what makes the definition's creation gate run. A reviewer `allow`, or a
sighted human confirmation, cures the definition so later firings resolve at `machine_reviewed`
instead of `unknown_external`. In `observe` mode the review runs off the critical path, unless it
also decides a script program: the write lands at once and its record picks up the verdict when the
review completes, so the cell adds no prompts until `taint_policy.mode` is `enforce`. A definition
written from a clean turn needs no review and is stamped trusted. `save_script` and `spawn_worker`,
which registers a worker-completion listener, carry the tag too, but they also carry
`code_execution`, which the resolver considers first, so they resolve to `sandbox_network`. That
cell adjudicates at the same tiers; an operator who tightens `executable_persistence` and wants
those two held to the same outcome tightens `sandbox_network` as well.

`enable_automation`, `disable_automation` and the delete tools change no definition content and stay
on `artifact_write`. Raise `executable_persistence` to `confirm` at the external tiers through
`matrix_overrides` to make every cure human-backed.

## Legacy Definition Amnesty

An automation, event listener, or stored script written before definition records shipped carries
none, and a firing reads that absence as fail-closed: the definition renders to the tool-call
reviewer as a stub and seeds its turn at `unknown_external`, permanently. A deployment whose
automation estate predates the feature migrates it with `scripts/restamp_legacy_definitions.py`,
which lists the definitions holding no record that were created before a cutoff you state, and —
only with `--apply` — records an operator amnesty for each.

```bash
# What would be amnestied? Nothing is written.
python scripts/restamp_legacy_definitions.py \
    --database-url "$DATABASE_URL" --created-before 2026-08-01

# Grant it.
python scripts/restamp_legacy_definitions.py \
    --database-url "$DATABASE_URL" --created-before 2026-08-01 --apply
```

State `--created-before` as the instant definition records were **deployed**. There is no default: a
definition written after that instant with no record is a write-path regression to fix, not a legacy
artifact to bless. Restrict a run with `--kind` (`schedule_automation`, `event_listener`, `script`)
and `--name`, both repeatable, to amnesty in batches.

An amnestied definition fires with its intent rendered, at the `machine_reviewed` tier every cured
definition resolves to, and the reviewer is told which it is reading: the review status says the
definition was amnestied by the operator and examined by no gate, it never counts as a human
attestation, and it never feeds the destination echo. It is bound to a hash of the content it was
granted over, so editing the definition afterwards voids the amnesty and returns it to the ordinary
creation gate.

Two properties bound what a run can do. It fills absence only — a definition already holding a
record, including one voided by a hash mismatch, is never touched — and it is reversible:

```bash
python scripts/restamp_legacy_definitions.py --database-url "$DATABASE_URL" --revoke          # list
python scripts/restamp_legacy_definitions.py --database-url "$DATABASE_URL" --revoke --apply  # clear
```

Revocation clears records carrying the amnesty disposition and nothing else, restoring the
fail-closed state exactly, so a judge verdict or human confirmation can never be deleted this way.
Review the amnestied estate with `--revoke` (without `--apply`) when you later add a `confirm` floor
to executable persistence: an amnesty records a decision no gate made, and like a judge-allowed cure
it keeps curing under configuration tightened afterwards.

One-shot callbacks in flight (reminders, `schedule_future_callback`) are not covered — their records
ride the enqueued task and expire on firing.

Notes and attachments need no equivalent: an artifact carrying no stored provenance contributes no
taint, so legacy ones are already unaffected.

See [docs/design/legacy-definition-amnesty.md](../design/legacy-definition-amnesty.md).

______________________________________________________________________

## Confined Diagnostics Profile (`ops_automation`)

`ops_automation` exists so an unattended scheduled job can crawl recent error logs, triage them, and
record a summary without holding broad access. Delegation into it requires user confirmation.

The profile is deliberately narrow: it reads bounded diagnostics, writes **only** notes labelled
`ops_diagnostics` (enforced in the repository layer, so it cannot write elsewhere even when
instructed to), and can create only script automations — never ones that wake the full assistant.
Its notes are quarantined, so log text carrying injected content cannot reach a trusted
conversation.

An automation keeps the profile that created it, and `update_automation` refuses a caller from any
other profile, so changing one of this profile's automations from the assistant means delegating to
`ops_automation` with the automation id and the complete replacement script. The profile holds
`update_automation` for that, but not `get_automation` or `list_automations` (which read every
profile's automations), so the delegating profile reads the current script and sends the edited one.

To let a profile read those reports, grant it the `ops_diagnostics` visibility label. Without that
grant the reports are readable only through the web interface. See
[docs/design/profile-confined-note-writes-and-automation-approvals.md](../design/profile-confined-note-writes-and-automation-approvals.md).

______________________________________________________________________

## Unattended Engineer Automations

The `engineer` profile can store its own schedule and event automations: `create_automation` and
`update_automation` are at static `review` in its shipped policy, so the write itself is judged by
tool-call review. An automation runs under the profile that created it, so a definition such as
"each morning, read the last day's error logs; for a reproducible defect launch a coding worker" is
how a triage that *acts* runs, where `ops_automation` can only summarise. Create it from a
`/engineer` conversation; no configuration key is involved.

When it fires, nobody is present. The tool-call reviewer sees the stored definition as the trusted
intent (if it was written from a clean turn or the web UI) and the turn's log and database reads as
provenance stubs. Its verdicts then resolve as follows:

- `allow` — the call runs.
- `deny` — the call is refused and the turn carries on.
- `confirm` — on a tool marked deferred-confirmation eligible, a durable confirmation is created and
  sent to the automation's owner, and the tool runs when they approve it, without a second review.
  `spawn_worker`, `create_github_issue`, `send_message_to_user` and `update_automation` are
  eligible. On any other tool a `confirm` cannot be answered and the call is not run.

`create_github_issue` stays at static `confirm` on the engineer, so an unattended triage never files
an issue without the owner approving the request. Reviewer errors and timeouts fall back to
`confirm`, and therefore to the same deferred request. See
[docs/design/judge-gated-engineer-side-effects.md](../design/judge-gated-engineer-side-effects.md).

______________________________________________________________________

## Profile Note Visibility

A note is visible to a profile when its visibility labels are a **subset** of the profile's
`visibility_grants`. Four `processing_config` keys narrow that on a per-profile basis, and all four
are enforced at the storage layer rather than in a tool, so they hold for every path that reaches
notes — the assistant's note tools, scripts, and the context provider that renders notes into the
system prompt.

```yaml
- id: "some_profile"
  visibility_grants: ["memory"]
  processing_config:
    default_note_visibility_labels: ["memory"]
    required_note_visibility_labels: ["memory"]
    allowed_note_visibility_labels: ["memory"]
    required_note_read_labels: ["memory"]
```

- **default_note_visibility_labels** — applied when the profile creates a note without naming
  labels.
- **required_note_visibility_labels** — write floor: every note the profile writes carries these,
  and it may not modify a note that does not already.
- **allowed_note_visibility_labels** — write ceiling: no note the profile writes may carry a label
  outside this set.
- **required_note_read_labels** — read floor, the mirror of the write floor: a note or file-based
  skill must carry every label listed here for the profile to read it at all.

The read floor is what a grant set cannot express. Because visibility is a subset test, an
**unlabelled** note is visible to every reader, and a file-based skill — which carries no labels —
passes any grant set for the same reason. A profile granted only `memory` therefore still sees every
unlabelled household note until a read floor is set. Setting one confines the profile to notes
labelled for it, at both boundaries that resolve notes: the notes repository and the skill registry.

Memory topic notes are never loaded into a prompt, so the memory contribution to a rendered prompt
is the core note alone. They remain reachable by title through `get_note`, through search, and in
`list_notes` output.

The shipped `memory_curator` profile sets all four to `memory`, which is what confines the
background curator to the memory notes in both directions. See
[docs/design/conversation-memory.md](../design/conversation-memory.md).

The `memory` label itself is not granted through `visibility_grants`. It is granted, or taken away,
by the `memory_read` setting described under [Conversation Memory](#conversation-memory) below, so
that turning memory reading off for a profile is one switch rather than a switch and a grant list
that have to agree.

______________________________________________________________________

## Conversation Memory

`memory_config` bounds the household memory store — the notes carrying the `memory` visibility
label. Every writer is held to these bounds at the notes repository, so a value here applies to the
notes UI, the assistant's own note tools and the background curator alike; a write that would exceed
a cap is refused with a message telling the writer to condense or move detail to a topic note.

```yaml
memory_config:
  core_note_max_chars: 6000
  topic_note_max_chars: 12000
  topic_index_max_chars: 1500
  review_input_max_chars: 24000
  max_edits_per_review: 12
  core_note_title: "Household Memory"
```

- **core_note_max_chars** — ceiling on the single always-loaded memory note, which is the whole
  memory contribution to every prompt.
- **topic_note_max_chars** — ceiling on each memory topic note, sized so no memory note exceeds what
  one review can read.
- **topic_index_max_chars** — the share of the core note its derived index of topic notes may
  occupy.
- **review_input_max_chars** — ceiling on everything one memory review is given: the rendered
  transcript of the stretch plus the current memory topic entries shown beside it. The transcript
  takes two thirds of it, and the entries whatever is left, most recently changed first; that split
  is not configurable.
- **max_edits_per_review** — how many note edits one review may propose.
- **core_note_title** — the title the core note is created under. It is created automatically on the
  first memory write, identified thereafter by id, so renaming it in the notes UI is safe. If a note
  with this title already exists and is not part of memory, memory writes are refused until it is
  renamed.

Deleting the core note is refused (exactly one must exist); clearing its contents is an ordinary
edit. See [docs/design/conversation-memory.md](../design/conversation-memory.md).

### Which profiles read and contribute

Two `processing_config` settings decide a profile's relationship to memory. They are on for the two
household profiles and off for every other profile, which is also the code default for a profile
that names neither.

```yaml
- id: "some_profile"
  processing_config:
    memory_read: true
    memory_contribute: false
```

- **memory_read** — whether the profile sees household memory. This is the whole of memory's
  visibility: with it on, the `memory` label is added to the profile's effective read grants, so the
  always-loaded core note reaches its prompt and `get_note` opens a topic note; with it off, the
  label is denied even if `visibility_grants` names it, and no memory note reaches the profile
  through any path. It also governs writing: a profile that reads no memory must not write any
  either, so `propose_memory_edits` is withheld from its effective tool set whatever its
  `tools_policy` grants, and "remember this" is served by `add_or_update_note` as an ordinary note.
- **memory_contribute** — whether conversations run under the profile are reviewed into memory by
  the background curator.

`default_assistant` and `complex_tasks` ship with both set to `true` and carry them explicitly, so
the household's memory behaviour is visible where an operator reads rather than inherited from a
code default. To opt out, set `memory_contribute: false` on a profile to keep the memory it already
has without adding to it, set both to `false` to take it out of memory entirely, or set
`memory_config.enabled: false` to turn the whole mechanism off for every profile at once. Setting
`memory_read: false` while leaving contribution on is a startup error: contributing requires
reading.

`complex_tasks` contributes rather than reading only, because a long investigation is where
constraints, rejected options and open decisions actually get settled. The setting covers top-level
`/complex` conversations only: a delegation into `complex_tasks` runs in a subconversation, and
subconversations never contribute, whatever the profile's settings — the delegating conversation is
reviewed instead, and it carries the delegated result.

The `memory_curator` profile is the exception and is left alone: it reads memory because curating it
is its whole job, and does not contribute, since its own subconversation is never reviewed.

A profile that does not read memory cannot write it either. `propose_memory_edits` refuses with that
reason, and whole-note writes to a memory note — `add_or_update_note`, `delete_note` — are refused
at the notes repository: a profile that cannot see the existing entries would be duplicating what is
already there or replacing text it never read. The web notes UI is an admin surface and is
unaffected.

Contributing without reading is a startup error. Contribution feeds a profile's conversations to the
curator, which then writes entries the profile itself cannot see, so it could neither honour what it
taught nor be corrected by it.

A profile's first startup with contribution on records the moment, and reviews consider only
conversation from then on. For a deployment upgrading into these defaults this is the plain answer
to "what happens to everything we have already said": nothing. The existing history is never
reviewed and never curated; memory starts from the first conversation after that startup, so the
upgrade costs no burst of model calls over months of old conversation. Turning contribution off and
on again records a new moment, which discards anything said in between that had not yet been
reviewed. Reviewing older history is a separate, explicit backfill.

### When conversations are reviewed

`memory_config` also holds the timing of the background review. A recurring system task evaluates a
predicate over stored state every few minutes and enqueues one review per due conversation; nothing
is enqueued when a message is persisted, so there is no state to lose across a restart.

```yaml
memory_config:
  enabled: true
  sweep_interval_minutes: 5
  idle_window_minutes:
    web: 30
    telegram: 90
  default_idle_window_minutes: 30
  max_deferral_hours: 24
  contributing_interfaces: ["telegram", "web"]
```

- **enabled** — the master switch for the whole mechanism, on by default. With it off nothing is
  swept and nothing is reviewed, and no profile reads or writes memory either, whatever any profile
  is configured to do: a profile that still carries `memory_read: true` gets no memory note in its
  context, is denied the `memory` label wherever it reads notes, and does not hold
  `propose_memory_edits`. It does not touch the enablement moments a contributing profile has
  already recorded, so turning it back on resumes from them and conversation held while it was off
  is reviewed then; `memory_contribute: false` is the setting that discards what was not reviewed.
  The sweep is only scheduled at all when this is on **and** at least one profile contributes, so a
  deployment that turns either off schedules no recurring query that could only return nothing.
- **sweep_interval_minutes** — how often the predicate is evaluated. Freshness is quantised to this,
  which is negligible against the idle windows.
- **idle_window_minutes** — per interface, how long a conversation must have been quiet before it is
  reviewed. An idle stretch is a settled discussion, and how long that takes differs by interface:
  Telegram is bursty, and a household member replying twenty minutes later is still the same
  exchange.
- **default_idle_window_minutes** — the window for an interface the map does not name.
- **max_deferral_hours** — how long the oldest unreviewed message may wait before the conversation
  is reviewed whether it has gone quiet or not. This is what guarantees a busy group chat that never
  settles is still reviewed.
- **contributing_interfaces** — which interfaces may contribute at all. Telephone calls and iOS
  native-voice sessions are deliberately absent: a call is saved as a transcript note rather than as
  message rows, and a native-voice session is persisted with every assistant row stamped at the
  untrusted extreme, so a review of one would be skipped on provenance in any case. Both read memory
  like any other interface; they only do not feed it. Email intake, A2A, delegation subconversations
  and automation-triggered turns are excluded whatever this says, by the profile they run under, by
  their subconversation, or by being application-generated rather than a person speaking.

### Who a review says said something

A memory entry records who said it, and a group chat is one conversation with several speakers, so
the transcript a review renders names the sender of every user message. A message row stores its
writer as a user id and nothing more, so the name comes from the top-level
[`users`](#user-identities) list: the `label` of the canonical user the stored id belongs to. Set a
`label` for each household member and their messages are attributed by name, on Telegram and the web
alike; leave it out and the transcript shows the stored id instead, which is less readable but still
keeps two speakers apart. Names are read from configuration at startup, not from Telegram at review
time, so a member who changes their Telegram display name keeps the name you configured.

______________________________________________________________________

## Shopping (Universal Commerce Protocol)

`ucp_config` publishes this deployment's own UCP platform profile at `/.well-known/ucp` and holds
the signing material the shopping tools need. Checkout handoff requires signed UCP requests: set
`UCP_SIGNING_KEY_ID` plus either `UCP_SIGNING_PRIVATE_KEY` or `UCP_SIGNING_PRIVATE_KEY_PATH` with an
EC P-256 or P-384 private key. Prefer the path form with a mounted secret. Without them, discovery
and cart building still work but checkout handoff fails with an error naming the missing variables.

See `ucp_config` in `defaults.yaml` for the full key set, and
[docs/design/ucp-client-prerequisites.md](../design/ucp-client-prerequisites.md) for the client
requirements. The user-facing behaviour is described in [Shopping](../user/shopping.md).

______________________________________________________________________

## Diagnostics Access

### DIAGNOSTICS_READONLY_TOKEN

Optional shared secret granting read-only access to the diagnostics endpoints without a user session
or API token — intended for an external monitor that only pulls diagnostics.

| Property  | Value                  |
| --------- | ---------------------- |
| Required  | No                     |
| Default   | Unset (path disabled)  |
| Sensitive | **Yes**                |
| Example   | `a-long-random-string` |

Supply it as `Authorization: Bearer <token>` or `X-API-Token: <token>`; it is compared with a
constant-time check. Leave it unset to disable the read-only path entirely.

Covered endpoints:

- `GET /api/errors/`
- `GET /api/errors/{id}`
- `GET /api/errors/telemetry`
- `GET /api/diagnostics/export`
- `GET /api/diagnostics/taint-audit`
- `GET /api/debug/profiles/tools`
- `GET /api/v1/shared-conversations/{token}/messages` and
  `GET /api/v1/shared-conversations/{token}/attachments/{attachment_id}` — the read-only transcript
  behind a conversation share link, so a coding agent given a link can read the conversation.

For the shared-conversation reads, send the token as `X-Diagnostics-Token: <token>`. That is the
only form the public edge accepts there: those routes still require a JWT at Envoy Gateway unless
the header is present, and then Envoy itself verifies the header against its own copy of the token
(an API-key SecurityPolicy) before the backend checks it again. The share token in the path is still
required, so the diagnostics token reads only conversations someone has shared, and revoking the
link revokes access. The link's page URL `/shared/conversations/{token}` maps to the API path above.
The route set is published as `diagnostics_token_routes` in `/.well-known/auth-route-classification`
for the gateway contract check.

`GET /api/diagnostics/taint-audit` summarizes recent taint policy decisions by tool, sink, tier,
outcome, and source category, and inventories stored message-history rows by interface, role,
metadata version, and taint tier — so repeated reads of the same legacy row do not inflate the
apparent backfill size. Use `days` to set the audit window and `max_events` to bound processing; the
response says explicitly when that cap truncated the breakdown. It exposes no message content,
conversation IDs, tool arguments, or source IDs.

The diagnostics token grants no access beyond the endpoints above. `/api/*` requires
`AuthMiddleware` authentication by default; the smaller set in `route_auth.NO_DEFAULT_AUTH_ROUTES`
instead uses its declared scoped policy or, for a deliberately public receiver such as
`POST /api/errors/`, bounded public handling. In particular `GET /api/debug/profiles` (the full
config dump) is **not** covered, while the tool-inventory endpoint that is covered exposes only tool
names and sizes — no prompts and no policy bodies.

### Redaction in config dumps

Every diagnostic dump of the resolved configuration — `GET /api/debug/profiles`, and the engineer
profile's `get_resolved_config` / `get_profile_config` / `get_mcp_server_status` tools — hides
credentials in three ways, in descending order of how much you should rely on them:

- **Declared credential fields are typed `SecretStr`.** Pydantic masks them when the config is
  serialized (they appear as `**********`, pydantic's own mask), so they cannot reach a dump at all.
  This covers every credential the application declares — API keys, tokens, signing keys, OAuth
  secrets, the APNs key, CalDAV and MQTT passwords, and the `token` of an MCP server entry. An unset
  field shows as `null`, so a dump still distinguishes "not configured" from "configured but
  hidden".
- **Credentials embedded inside a larger value** are stripped by shape and marked `[REDACTED]`,
  whatever the field is called: the password in a URL's userinfo
  (`postgresql://user:[REDACTED]@host/db`), credential query parameters (`token`, `api_key`,
  `client_secret`, `signature`, …) in any URL including MCP endpoints and stdio arguments, and
  inline PEM blocks. The surrounding host, database and endpoint are preserved so the dump stays
  useful. This exists because such a field is not wholly secret — masking `database_url` outright
  would throw away the host and database you opened the dump to read.
- **An MCP `env` block is redacted whole**, values only. Its keys are environment variable names you
  chose rather than declared config fields, so nothing can judge them individually.

**What is not covered.** Startup logging is outside this guarantee: config is logged before it is
validated, so a credential supplied through an environment variable is still a plain string at that
point and is hidden only by that logger's own exclusion list. Treat application logs as containing
credentials, and do not rely on `SecretStr` there.

`mcp_config.mcpServers` entries accept arbitrary extra keys, and an undeclared one —
`custom_api_key`, say — is not a declared field and so is not masked. It is redacted only if its
*value* has a recognizable shape (a URL or a PEM block). Keep MCP credentials in `env` or `token`,
as described under [Passing credentials to an MCP server](#passing-credentials-to-an-mcp-server); a
credential anywhere else in an entry may appear in full.

When adding a config field that holds a credential, type it `SecretStr` — that is what makes the
guarantee, not what you call the field.

______________________________________________________________________

## JWT Access Tokens (Edge Gateway Authentication)

### JWT_SIGNING_KEY

Optional PEM-encoded EC private key enabling short-lived signed access tokens (ES256). When set,
`POST /api/auth/exchange`, `POST /api/auth/refresh`, and `POST /api/auth/token` return a signed JWT
instead of an opaque secret; the JWT is also what the browser session bridge
(`GET /api/auth/browser-token`) sets as an HttpOnly cookie scoped to `/api`. A deployment's edge
gateway can then verify API requests statelessly against the published JWKS
(`GET /.well-known/jwks.json`) — see docs/design/jwt-edge-auth.md.

| Property  | Value                                                               |
| --------- | ------------------------------------------------------------------- |
| Required  | No                                                                  |
| Default   | Unset (opaque token behaviour)                                      |
| Sensitive | **Yes**                                                             |
| Example   | PEM text (generate with `openssl ecparam -name prime256v1 -genkey`) |

Unset ⇒ everything behaves as before (30-day opaque API tokens). Set but unparsable fails startup.
The public key is published at `/.well-known/jwks.json`; the route classification the gateway policy
must mirror is published at `/.well-known/auth-route-classification`.

### JWT_ACCESS_TOKEN_TTL_SECONDS

Lifetime of issued signed access tokens in seconds.

| Property | Value  |
| -------- | ------ |
| Required | No     |
| Default  | `3600` |

Requires `JWT_SIGNING_KEY`. A JWT upgraded from an expiring opaque token is capped at that token's
remaining lifetime. Revoked, expired, or deleted backing tokens are rejected immediately by the
server; edge gateways accept an already issued JWT until its own expiry by design.

### Error-intake abuse controls

`POST /api/errors/` is deliberately reachable without a session so error capture works pre-login and
with broken auth. It is bounded server-side: per-authenticated-user rate limiting (falling back to
client address before authentication) of 60 reports per 60 seconds (HTTP 429 beyond), a 64 KiB body
cap, hard field-length limits on the report model, and reports arriving without a valid session/API
credential are clamped into the in-memory telemetry ring. They are never persisted to `error_logs`,
whatever severity they claim, and are lost on process restart. Authenticated reporters keep the full
behaviour described above.

______________________________________________________________________

## External Services

### Keychute brokered script HTTP

Family Assistant can expose `keychute_http_request()` to Monty scripts while leaving credentials
inside [Keychute](https://github.com/werdnum/keychute). Family Assistant calls Keychute's HTTP API
directly to create and await an access request, validate the resulting grant, and proxy the call.

```yaml
keychute_config:
  enabled: true
  url: "https://keychute.example.com"
  token_file: "/var/run/secrets/keychute/token"
  ca_bundle: "/etc/ssl/keychute/ca.crt"
  max_response_bytes: 26214400
```

| Setting              | Default    | Description                                         |
| -------------------- | ---------- | --------------------------------------------------- |
| `enabled`            | `false`    | Exposes the brokered HTTP function to scripts.      |
| `url`                | `null`     | Keychute API origin.                                |
| `token`              | `null`     | Static client bearer token.                         |
| `token_file`         | `null`     | Rotating client bearer-token file.                  |
| `ca_bundle`          | `null`     | Optional PEM CA bundle for the Keychute connection. |
| `max_response_bytes` | `26214400` | Maximum upstream response body retained in RAM.     |

The URL, token, token file, and CA bundle may instead be supplied through `KEYCHUTE_URL`,
`KEYCHUTE_TOKEN`, `KEYCHUTE_TOKEN_FILE`, and `KEYCHUTE_CA_BUNDLE`. Production deployments normally
use the rotating service-account token file. The file is reread for every Keychute API request so
token rotation continues during an approval wait. Enabling the integration without a working
configuration fails individual script calls explicitly; it does not fall back to direct
unauthenticated HTTP.

______________________________________________________________________

### BRAVE_API_KEY

Brave Search API key for web search.

| Property  | Value                      |
| --------- | -------------------------- |
| Required  | Yes (for Brave search MCP) |
| Default   | None                       |
| Sensitive | **Yes**                    |
| Example   | `BSA...`                   |

Used by the Brave Search MCP server.

______________________________________________________________________

### GOOGLE_MAPS_API_KEY

Google Maps API key for location services.

| Property  | Value                     |
| --------- | ------------------------- |
| Required  | Yes (for Google Maps MCP) |
| Default   | None                      |
| Sensitive | **Yes**                   |
| Example   | `AIzaSy...`               |

Used by the Google Maps MCP server.

______________________________________________________________________

### WILLYWEATHER_API_KEY

WillyWeather API key for Australian weather data.

| Property  | Value       |
| --------- | ----------- |
| Required  | No          |
| Default   | None        |
| Sensitive | **Yes**     |
| Example   | `abc123...` |

______________________________________________________________________

### WILLYWEATHER_LOCATION_ID

WillyWeather location ID for weather forecasts.

| Property  | Value                      |
| --------- | -------------------------- |
| Required  | No (if using WillyWeather) |
| Default   | None                       |
| Sensitive | No                         |
| Example   | `12345`                    |

Must be an integer. With `WILLYWEATHER_API_KEY`, it enables the `get_weather_forecast` tool, which
reports the forecast for this location only; without both the tool is not offered.

______________________________________________________________________

## Reolink Cameras

Reolink cameras are a plugin (see [Plugins](#plugins)) that backs the camera investigation tools
(`list_cameras`, `search_camera_events`, `get_camera_frame`, `get_camera_frames_batch`,
`get_camera_recordings`, `get_live_camera_snapshot`, `scan_camera_frames`, `find_camera_change`).
The two search tools judge each frame with the configured [decision model](#decision-models) for
`camera_frames` where one is configured, and with the turn's model otherwise. Each configured
instance under `plugins.reolink` is one set of cameras, keyed by camera id; the instance named
`default` serves every profile that doesn't choose another. Which profiles may call the tools is up
to `tools_policy` — shipped `defaults.yaml` grants them in `default_profile_settings` as on-demand
tools, revealed when the assistant loads the built-in Camera Integration skill.

```yaml
plugins:
  reolink:
    default:
      # Usually supplied by REOLINK_CAMERAS instead.
      cameras:
        coop:
          host: "192.168.1.100"
          username: "admin"
          password: "your-password"
          name: "Chicken Coop"
```

| Key               | Default            | Notes                                                |
| ----------------- | ------------------ | ---------------------------------------------------- |
| `host`            | —                  | Camera or NVR address. Required.                     |
| `username`        | —                  | Required.                                            |
| `password`        | —                  | **Sensitive.** Required.                             |
| `port`            | 443, or 80 w/o TLS |                                                      |
| `use_https`       | `true`             |                                                      |
| `channel`         | `0`                | NVR channel; `0` for a standalone camera.            |
| `name`            | None               | Display name; the device's own name when unset.      |
| `prefer_download` | `false`            | Skip FLV streaming, for cameras whose TLS breaks it. |

An unknown key is a startup error. An instance with no cameras is not started, with a warning at
startup, and profiles that would use it get "not configured" from the camera tools.

A camera's clock must run on the household's [TIMEZONE](#timezone): Reolink searches and reports
recordings by the camera's wall clock alone, so the tools read every camera time as wall-clock time
in that zone.

### REOLINK_CAMERAS

The `default` instance's cameras (`plugins.reolink.default.cameras`), as a JSON object keyed by
camera id with the fields above.

| Property  | Value                                                                                                    |
| --------- | -------------------------------------------------------------------------------------------------------- |
| Required  | No                                                                                                       |
| Default   | None                                                                                                     |
| Sensitive | **Yes** (contains passwords)                                                                             |
| Example   | `{"coop": {"host": "192.168.1.100", "username": "admin", "password": "secret", "name": "Chicken Coop"}}` |

A value that isn't a JSON object is logged and ignored.

______________________________________________________________________

## Trino

Trino is a plugin (see [Plugins](#plugins)) that backs `query_trino`, a read-only SQL tool over a
Trino coordinator. Each query is graded for taint by the tables it reads: before running it, the
plugin asks Trino for the query's IO plan (`EXPLAIN (TYPE IO)`, which expands views to the tables
underneath) and looks each table up in `table_tiers`. The result takes the least trusted tier of any
table it read, and never grades cleaner than `recognized_machine`. A statement Trino cannot plan is
not run, and a statement that writes to a table is refused. Write protection belongs in Trino's own
access control too: give the plugin's user a read-only catalog rule.

```yaml
plugins:
  trino:
    default:
      # url, user and password usually come from TRINO_URL, TRINO_USER, TRINO_PASSWORD.
      catalog: "lake"
      table_tiers:
        "lake.messages.*": "unknown_external"   # message bodies written by anyone
        "lake.health.*": "recognized_machine"
        "lake.home_assistant.*": "recognized_machine"
        "*.information_schema.*": "recognized_machine"   # SHOW and DESCRIBE
```

| Key                       | Default              | Notes                                                                 |
| ------------------------- | -------------------- | --------------------------------------------------------------------- |
| `url`                     | —                    | Coordinator base URL, e.g. `https://trino.example.com`. Required.     |
| `user`                    | —                    | Trino user to query as. Required.                                     |
| `password`                | None                 | **Sensitive.** HTTP Basic password; Trino accepts it over HTTPS only. |
| `catalog`                 | None                 | Default catalog for unqualified names.                                |
| `schema`                  | None                 | Default schema for unqualified names.                                 |
| `source`                  | `"family-assistant"` | Sent as `X-Trino-Source`.                                             |
| `request_timeout_seconds` | `60`                 | Per HTTP request to the coordinator.                                  |
| `max_rows`                | `200`                | Rows returned to the model; the query is cancelled beyond it.         |
| `table_tiers`             | `{}`                 | Glob over lower-case `catalog.schema.table` to a trust tier.          |

A table matching several patterns takes the least trusted of them, and a table matching none is
`unknown_external`, so an empty `table_tiers` grades every result as untrusted. List trusted schemas
rather than using a `*` catch-all, so a new schema stays untrusted until someone maps it. Tiers are
written by name. An instance without a URL or user is not started, with a warning at startup.

### TRINO_URL, TRINO_USER, TRINO_PASSWORD

The `default` instance's `url`, `user` and `password` (`plugins.trino.default.*`).

| Property  | Value                       |
| --------- | --------------------------- |
| Required  | No                          |
| Default   | None                        |
| Sensitive | **Yes** (`TRINO_PASSWORD`)  |
| Example   | `https://trino.example.com` |

______________________________________________________________________

## Telephony (Asterisk)

### ASTERISK_SECRET_TOKEN

Secret token for authenticating Asterisk WebSocket connections.

| Property  | Value                          |
| --------- | ------------------------------ |
| Required  | When `JWT_SIGNING_KEY` is set  |
| Default   | None (authentication disabled) |
| Sensitive | **Yes**                        |
| Example   | `my-secure-token-123`          |

The Asterisk WebSocket is exempt from gateway JWT enforcement because the client cannot attach a
browser cookie or authorization header. When signed JWT authentication is enabled, the backend
rejects all Asterisk connections unless this separate transport secret is configured.

______________________________________________________________________

### ASTERISK_ALLOWED_EXTENSIONS

Comma-separated list of allowed Asterisk extensions.

| Property  | Value                          |
| --------- | ------------------------------ |
| Required  | No                             |
| Default   | Empty (all extensions allowed) |
| Sensitive | No                             |
| Example   | `100,101,102`                  |

______________________________________________________________________

## Voice Mode Tools (`gemini_live_config.tools`)

A Gemini Live session — browser, iOS, watch or a phone call over Asterisk — fixes its tool
declarations when the session starts and can never be given another one. The progressive disclosure
the chat assistant uses (`activate_tools`, which works by handing the model a longer tool list on
the next iteration) therefore cannot work in voice.

```yaml
gemini_live_config:
  tools:
    on_demand: true
```

With `on_demand: true` (the default) a voice session declares the profile's eager tools plus two
meta-tools, `search_tools` and `call_tool`. Everything the profile lists in
`tools_config.on_demand_local_tools` / `on_demand_mcp_server_ids` stays out of the declaration list
and is named in the system instruction instead; the model looks a tool's argument schema up with
`search_tools` and runs it with `call_tool`. The inner call's arguments are checked against the
tool's schema first — a call with invented, missing or mistyped arguments is refused with the schema
attached, so the model can correct it — and then dispatched through the profile's ordinary provider
chain, so tool policy, taint tracking and tool-call review apply exactly as they do for a declared
tool.

Set it to `false` to declare every advertisable tool up front, as before. Either way, a voice
session has no confirmation channel, so tools that require confirmation are never advertised to it
and `call_tool` refuses them.

```yaml
gemini_live_config:
  tools:
    excluded_tools:
      - "some_mcp_tool_search"
```

`excluded_tools` (default empty) names tools a voice session never offers or runs, though chat still
may: ones whose output is fine in a chat turn but too large to be heard in voice, such as an MCP
server's own tool search, which `search_tools` already covers. They are left out of the catalog and
`search_tools`, refused by `call_tool`, and refused when a voice client calls one by name. With
`on_demand: false` they are still declared, since that mode exists to declare everything; a call to
one is refused all the same. To hide a tool from every interface, use a `deny` rule in
`tools_policy` instead.

```yaml
gemini_live_config:
  tools:
    on_demand_tools:
      - "gmail_search"
    delegation_targets:
      - "default_assistant"
```

`on_demand_tools` (default empty) names tools that chat declares but a voice session reaches through
`search_tools`, on top of the profile's own on-demand set. Every declared tool's schema is sent in
every call's setup, and a call uses far fewer tools than chat, so `defaults.yaml` keeps about twenty
declared (notes, calendar, reminders, messages, weather, home status, web search, delegation and the
core Maps tools) and lists the rest here. A name no profile has is ignored, since one list serves
every profile a call can use.

`delegation_targets` (default unset, meaning every target) names the only profiles a voice or phone
call may delegate to. It narrows the catalog in the call's system instruction and is enforced by
`delegate_to_service`. `defaults.yaml` ships `[default_assistant]`, which gets a whole chat turn and
can sub-delegate from there.

All three lists replace, rather than add to, the shipped ones when an operator sets them, so an
operator config that sets `excluded_tools` must restate the shipped entries it wants to keep.

See [voice-mode-on-demand-tools.md](../design/voice-mode-on-demand-tools.md) and
[voice-tool-surface.md](../design/voice-tool-surface.md).

______________________________________________________________________

## Large Tool Results in Voice (`gemini_live_config.large_tool_result_threshold_kb`)

```yaml
gemini_live_config:
  large_tool_result_threshold_kb: 8
```

A Live model takes in the whole function response before it says anything, so a large one is heard
as dead air. A tool result at least this many KiB is saved as an attachment, and the voice model
gets the same pointer the chat assistant gets for results past
`attachment_config.large_tool_result_threshold_kb` (default 48): the attachment ID and a hint to
read it with `jq_query` or `read_text_attachment`. It applies to every voice entry point (browser,
iOS, watch and Asterisk calls). In an app session the attachment belongs to the caller. A profile
that can reach neither `jq_query` nor `read_text_attachment` gets the whole result instead, since it
could not follow the pointer. A `search_tools` result is never converted, since it is the schema the
model needs for its next call. A result with both text and structured data reaches the voice model
as its text alone, as it does in chat; size is measured on that.

______________________________________________________________________

## Assistant Voice (`gemini_live_config.voice`)

```yaml
gemini_live_config:
  voice:
    name: "Leda"
    language_code: "en-AU"
```

`name` is the Gemini prebuilt voice. `language_code` is sent as `speechConfig.languageCode` and sets
the language and accent the assistant speaks in; leave it out to let Gemini choose. Both apply to
the web client, the native iOS app and telephone calls.

______________________________________________________________________

## Voice Transcription (`gemini_live_config.transcription`)

```yaml
gemini_live_config:
  transcription:
    language_codes: ["en-AU"]
    custom_vocabulary:
      - "Teija"
      - "Parramatta"
```

- `language_codes` — BCP-47 codes for the language(s) the user speaks, sent by the web client,
  native iOS app, and Asterisk telephone bridge as a hint for transcribing the user's speech. With
  an empty list Gemini auto-detects the language, which misreads short or noisy phrases (common in a
  car) as another language. `defaults.yaml` ships `["en"]`; set a regional code to hint the accent
  as well.
- `custom_vocabulary` — Domain-specific phrases (family names, suburbs, Home Assistant devices) that
  bias input speech recognition toward the right spelling. Recommended up to ~100 terms; Gemini caps
  the list at 1,000. Sent by all three voice clients.

______________________________________________________________________

## Voice Activity Detection (`gemini_live_config.vad`, `car_audio_vad`)

Voice activity detection decides when the user has started talking — which also interrupts the
assistant mid-reply — and when they have finished.

```yaml
gemini_live_config:
  vad:
    start_of_speech_sensitivity: "DEFAULT"   # or START_SENSITIVITY_LOW / START_SENSITIVITY_HIGH
    end_of_speech_sensitivity: "DEFAULT"     # or END_SENSITIVITY_LOW / END_SENSITIVITY_HIGH
    prefix_padding_ms: null
    silence_duration_ms: null
  car_audio_vad:
    start_of_speech_sensitivity: "START_SENSITIVITY_LOW"
    prefix_padding_ms: 300
```

The native iOS app sends `vad` with every session, except when its audio is routed through a car
(CarPlay), where it sends `car_audio_vad` instead. A car's microphone hears the assistant through
the cabin speakers, and at default sensitivity that echo is taken for the user interrupting; the car
block trades a slightly less eager barge-in for not cutting the assistant off. `car_audio_vad`
replaces `vad` whole rather than overriding individual fields. Every session records which block it
used, and each interruption, in the `Voice.connection` telemetry lane.

`automatic: false` (push-to-talk) is not supported by the native app, which has no control to mark
the start and end of speech; it logs the setting as an error and keeps automatic detection. Phone
calls over Asterisk use `vad` with `telephone_overrides.vad` applied on top.

______________________________________________________________________

## Affective Dialog (`gemini_live_config.affective_dialog`)

```yaml
gemini_live_config:
  affective_dialog:
    enabled: false
```

Asks the model to adapt its response style to the user's tone. **Leave it off.** No Live model this
deployment can run accepts it: the configured model takes the setup frame and answers
`setupComplete`, then closes the session with `1007 Request contains an invalid argument.` a moment
later. Turning it on therefore kills every voice session on connect — iOS, web and Asterisk phone
calls alike, since all three senders read this one setting — and the user hears a call that starts
and drops within a second.

The failure is only visible as a close code, so a session that dies this way is recorded in the
`Voice.connection` telemetry lane as `close_reason_category: "invalid_setup"` after a
`setup_complete` breadcrumb. `proactivity` in the same block is unaffected and safe to enable.

______________________________________________________________________

## Voice Live API Mode and Transport (`gemini_live_config.api_mode`, `transport`)

```yaml
gemini_live_config:
  model: "gemini-live-1"       # or "gemini-live-duplex-1"
  api_mode: "auto"             # auto | bidi | interactions
  transport: "webrtc"          # webrtc | websocket (for Live Interactions clients)
```

- `api_mode` — Selects which Gemini Live API surface clients connect to:
  - `auto` (default) — Uses the **Live Interactions API** (`POST /api/gemini/live-interaction`) when
    `model` is `gemini-live-duplex-1`, and `BidiGenerateContent`
    (`POST /api/gemini/ephemeral-token`) otherwise.
  - `interactions` — Forces the Live Interactions API for `gemini-live-1` or `gemini-live-duplex-1`
    (unlocking native WebRTC in browsers and iOS, and full-duplex audio on `gemini-live-duplex-1`).
  - `bidi` — Forces `BidiGenerateContent` WebSockets (invalid with `gemini-live-duplex-1`).
- `transport` — Preferred Live Interactions transport for clients that support both (`webrtc` or
  `websocket`; default `webrtc`). Apple Watch and Asterisk always use WebSocket.

______________________________________________________________________

## Voice Background Thinking (`gemini_live_config.thinking`)

```yaml
gemini_live_config:
  thinking:
    include_thoughts: false
    thinking_level: "LOW" # null (default fast mode) | LOW | MEDIUM | HIGH
```

- `thinking_level` — Controls background reasoning depth on `gemini-live-1` (and `gemini-4-live`).
  Leave `null` (the default) for fast default mode (~0.39s time-to-first-audio, blocking tools).
  Setting `LOW`, `MEDIUM`, or `HIGH` enables background reasoning and native spoken fillers while
  tools run:
  - The backend automatically marks tool declarations `behavior: "NON_BLOCKING"` for clients that
    support `interactionStatus` lifecycle tracking (Web, Asterisk, and updated iOS builds).
  - Older installed iOS builds that do not advertise `supports_non_blocking_tools` are automatically
    kept in fast default blocking mode (`thinking_level: null`) so rollout is zero-downtime.
- `include_thoughts` — Requests thought summaries in server frames (stripped from speech and
  transcripts; accepted and ignored on `gemini-live-1`, supported on `gemini-4-live`).

______________________________________________________________________

## Advanced Configuration

### DEFAULT_SERVICE_PROFILE_ID

Default service profile to use when none specified.

| Property  | Value               |
| --------- | ------------------- |
| Required  | No                  |
| Default   | `default_assistant` |
| Sensitive | No                  |
| Example   | `custom_profile`    |

______________________________________________________________________

### service_profiles[].user_selectable

Whether the web and iOS profile pickers offer the profile. Opt-in: a profile without it is treated
as internal (a delegation target, a background task's profile) and left out of the picker. It only
controls listing; slash commands, delegation and explicit API requests still reach the profile. The
default profile is always offered, and remote A2A profiles never are. The pickers list profiles in
configuration order, so shipped `defaults.yaml` puts the most-used ones first; a profile an operator
adds in `config.yaml` comes after the shipped ones.

```yaml
service_profiles:
  - id: "my_profile"
    user_selectable: true
```

| Property | Value   |
| -------- | ------- |
| Required | No      |
| Default  | `false` |

______________________________________________________________________

### MCP_CONFIG_PATH

Path to MCP server configuration file.

| Property  | Value                                   |
| --------- | --------------------------------------- |
| Required  | No                                      |
| Default   | `mcp_config.json`                       |
| Sensitive | No                                      |
| Example   | `/etc/family-assistant/mcp_config.json` |

______________________________________________________________________

### MCP_INITIALIZATION_TIMEOUT_SECONDS

Timeout for MCP server initialization.

| Property  | Value |
| --------- | ----- |
| Required  | No    |
| Default   | `60`  |
| Sensitive | No    |
| Example   | `120` |

______________________________________________________________________

### mcp_health_check_interval_seconds

Interval in seconds between lightweight ping-based MCP server health checks.

| Property  | Value                                                                     |
| --------- | ------------------------------------------------------------------------- |
| YAML Path | `default_profile_settings.tools_config.mcp_health_check_interval_seconds` |
| Required  | No                                                                        |
| Default   | `30`                                                                      |
| Sensitive | No                                                                        |
| Example   | `60`                                                                      |

Controls how frequently the assistant checks connection health for active MCP sessions. Health
checks send a lightweight JSON-RPC ping to verify the server transport without polling full tool
lists. If a server does not implement ping, it falls back to `list_tools`.

______________________________________________________________________

### mcp_tool_refresh_interval_seconds

Interval in seconds between periodic background MCP tool list discovery refreshes.

| Property  | Value                                                                     |
| --------- | ------------------------------------------------------------------------- |
| YAML Path | `default_profile_settings.tools_config.mcp_tool_refresh_interval_seconds` |
| Required  | No                                                                        |
| Default   | `1800` (30 minutes)                                                       |
| Sensitive | No                                                                        |
| Example   | `null` (disables periodic refresh)                                        |

Decoupled from connection health checks to eliminate repeated full-schema transfers and prevent
memory accumulation from servers with large schemas. Tool lists are always fetched at startup, upon
reconnecting a dropped session, and on-demand via `refresh_server_tools()`. Set to `null` to disable
periodic background discovery entirely.

______________________________________________________________________

### mcp_tool_call_timeout_seconds

How long to wait for a single MCP tool call before giving up on it.

| Property  | Value                                                                 |
| --------- | --------------------------------------------------------------------- |
| YAML Path | `default_profile_settings.tools_config.mcp_tool_call_timeout_seconds` |
| Required  | No                                                                    |
| Default   | `1800` (30 minutes)                                                   |
| Sensitive | No                                                                    |
| Example   | `3600`                                                                |

A call that runs past this returns an error to the model saying the operation may have completed,
and is not retried, since the server may still be working on it. Servers configured with `user_auth`
also apply their own `call_timeout_seconds`, and the shorter of the two wins.

______________________________________________________________________

### TOOLS_REQUIRING_CONFIRMATION

Comma-separated list of tools requiring user confirmation.

| Property  | Value                                         |
| --------- | --------------------------------------------- |
| Required  | No                                            |
| Default   | As configured in `config.yaml`                |
| Sensitive | No                                            |
| Example   | `delete_calendar_event,modify_calendar_event` |

______________________________________________________________________

### INDEXING_PIPELINE_CONFIG_JSON

JSON configuration for document indexing pipeline.

| Property  | Value                          |
| --------- | ------------------------------ |
| Required  | No                             |
| Default   | As configured in `config.yaml` |
| Sensitive | No                             |
| Example   | `{"processors": [...]}`        |

Overrides `indexing_pipeline_config` from config.yaml.

______________________________________________________________________

### LOGGING_CONFIG

Path to Python logging configuration file.

| Property  | Value                                |
| --------- | ------------------------------------ |
| Required  | No                                   |
| Default   | `logging.conf`                       |
| Sensitive | No                                   |
| Example   | `/etc/family-assistant/logging.conf` |

______________________________________________________________________

### ALEMBIC_CONFIG

Path to Alembic configuration file for database migrations.

| Property  | Value              |
| --------- | ------------------ |
| Required  | No                 |
| Default   | Auto-detected      |
| Sensitive | No                 |
| Example   | `/app/alembic.ini` |

______________________________________________________________________

### ASSISTANT_DEBUG_MODE

Enable assistant debug mode.

| Property  | Value   |
| --------- | ------- |
| Required  | No      |
| Default   | `false` |
| Sensitive | No      |
| Example   | `true`  |

______________________________________________________________________

## Global Tool Policy

Argument-pinned granting rules can advertise a tool even when calls with other arguments are denied.
The rule field `advertise_conditional_grant` defaults to `true`; the synthetic self-delegation rule
sets it to `false` so it does not add a tool to an otherwise empty profile. Execution still
evaluates the full policy and arguments.

### global_tools_policy

Top-level config section whose tool-policy rules are injected into **every** profile's tool-policy
engine.

| Property  | Value                                            |
| --------- | ------------------------------------------------ |
| Required  | No                                               |
| Default   | The shipped rules in `defaults.yaml` (see below) |
| Sensitive | No                                               |
| Example   | See the YAML block below                         |

The rules apply regardless of the profile's own `tools_policy`, which otherwise replaces the shipped
defaults wholesale rather than merging with them. Use it for tools that must be available in all
contexts, or a `deny` rule for a tool no profile should see. Operator policy still overrides global
rules.

Rules in `config.yaml` are **added to** the shipped ones rather than replacing them, so a deployment
can add a global deny without restating the shipped grants below. To withdraw a shipped grant, write
a `deny` rule at a higher priority, or use a profile's `excluded_global_tools`.

**A profile's own `tools_policy` cannot opt out.** Global rules are injected at the `profile` policy
layer, which outranks the `defaults` layer a profile's own `tools_policy` occupies, so a deny rule
written there does not override a global allow at any priority — layer beats priority.

Use `excluded_global_tools` on the profile to withhold one. It denies in the same layer as the
global rules at the maximum priority, which is what makes it effective. The shipped `media_analyst`
profile withholds all of them, because none is safe in a fully untrusted context:
`read_text_attachment` and `jq_query` resolve any attachment the acting user owns rather than only
the current turn's artifacts, `report_technical_problem` persists model-supplied text, and
`finish_thread` echoes a reply into the user's Home, and `execute_script`'s attachment API reads any
attachment the acting user owns while its Keychute API is egress.

```yaml
service_profiles:
  - id: "media_analyst"
    excluded_global_tools:
      - "read_text_attachment"
      - "jq_query"
      - "report_technical_problem"
      - "finish_thread"
      - "execute_script"
```

Keep this section to broadly safe tools, and treat anything that reads user-owned data by id, or
writes, as needing an exclusion in every profile that processes untrusted input.

The shipped default uses it for four things:

- `report_technical_problem`, so the assistant can always report bugs — these surface through the
  error-log and diagnostics endpoints.
- `read_text_attachment` and `jq_query`, so the assistant can always read back tool results that
  exceeded the large-result threshold and were auto-converted to attachments.
- `finish_thread`, so whichever profile runs a thread can close its job (see
  [conversation_threads](#conversation_threads)). It is offered only in a thread's own turns. Every
  shipped profile that withholds the other global tools withholds this one too; the user closes
  their threads instead.
- `execute_script`, because it is programmatic tool calling: a script reaches tools only through the
  running profile's own provider, so every call it makes meets that profile's policy, taint
  enforcement and tool-call review. The profiles that withhold the other global tools withhold this
  one too, as does `telephone_external`, because the script attachment API resolves any attachment
  the acting user owns.

```yaml
global_tools_policy:
  rules:
    - match:
        names:
          - "report_technical_problem"
      decision: "allow"
      priority: 50
    - match:
        names:
          - "read_text_attachment"
          - "jq_query"
      decision: "allow"
      priority: 50
    - match:
        names:
          - "finish_thread"
      decision: "allow"
      priority: 50
    - match:
        names:
          - "execute_script"
      decision: "allow"
      priority: 50
```

______________________________________________________________________

### include_aggregated_context

Per-profile `processing_config` flag deciding whether the profile receives the context providers'
output at all.

| Property  | Value            |
| --------- | ---------------- |
| Required  | No               |
| Default   | `false`          |
| Sensitive | No               |
| Values    | `true` / `false` |

Context providers gather the household's always-loaded notes (including the core memory note), its
skills catalog and its known users. When this is `true`, that material is appended to the profile's
system prompt under a "Household context" heading. It changes only when a note, skill or the config
is written, so the system prompt stays cacheable. When it is `false` — the default — the profile
receives none of it. Calendar events, weather and Home Assistant state are not preloaded for any
profile: the model reaches them through `search_calendar_events`, `get_weather_forecast` and
`get_home_status`, which a profile's tool policy grants or withholds like any other tool.

The default is off so that a profile nobody has explicitly considered is denied the household's
private data rather than granted it — a profile that reads untrusted input should not also hold
sensitive data. Turning it on for such a profile is the combination the Rule of Two exists to
prevent.

`excluded_context_providers` is the finer-grained control underneath it — it drops individual
providers from a profile that has this flag on, and has no effect on a profile that does not.

Every profile's user messages carry the time they were sent regardless of this flag; it is not
sensitive.

Shipped `defaults.yaml` sets it on four profiles: `default_assistant`, `event_handler`,
`complex_tasks` and `engineer`. Every other profile — including `telephone_external`, which serves
external callers, and `media_analyst`, which reads attacker-controlled media — gets no aggregated
context.

```yaml
service_profiles:
  - id: "my_profile"
    processing_config:
      include_aggregated_context: true
```

______________________________________________________________________

### excluded_context_providers

Per-profile `processing_config` list naming context providers to drop for that profile.

| Property  | Value                                        |
| --------- | -------------------------------------------- |
| Required  | No                                           |
| Default   | `[]` (every applicable provider is attached) |
| Sensitive | No                                           |
| Values    | `notes`, `known_users`                       |

Context providers inject the household's own data into the system prompt. They apply only to
profiles that set `include_aggregated_context: true`; within such a profile both are attached by
default. An unrecognised name — including `calendar`, `weather` and `home_assistant`, which are
tools now rather than providers — is a startup error rather than a no-op, since a silently-ignored
entry would leave a profile holding data the config says it doesn't. Remove those names from any
profile that still lists them; withhold the corresponding tools through `tools_policy` instead.

Use it to keep private data out of a profile that needs some context but not all of it. The shipped
`media_analyst` profile excludes both as a second layer on top of leaving
`include_aggregated_context` at its default: it exists to transcribe attacker-controlled media, so
pairing the user's notes with that input is precisely the combination the Rule of Two is meant to
prevent.

```yaml
service_profiles:
  - id: "media_analyst"
    processing_config:
      excluded_context_providers:
        - "notes"
        - "known_users"
```

______________________________________________________________________

### antigravity_config

Per-profile `processing_config` block that runs the profile on the Google Antigravity managed agent.
`agent` names the agent revision (`antigravity-preview-09-2026` or a later `antigravity-*`
revision); a value that is not an Antigravity id is a startup error.

| Property  | Value                                                                   |
| --------- | ----------------------------------------------------------------------- |
| Required  | No                                                                      |
| Default   | Unset (the profile is not an Antigravity profile)                       |
| Sensitive | No (credentials are named by env var, never written here)               |
| Values    | `agent` (string, required), `max_total_tokens` (int > 0), `environment` |

**The reasoning model is the profile's `model_tier`.** The agent takes its model from the caller,
and on an Antigravity profile a tier's single chain entry is that model. So the profile must name a
tier and must not set `provider`, `llm_model` or `retry_config`, and every tier it can reach must be
exactly one Google model with no `llm_parameters` (the agent has no fallback and takes no request
parameters). The shipped `coder` defaults to `gemini_3_8_flash` and admits `gemini_4_hydrogen` and
`gemini_4_neon` from a person (`allowed_model_tiers`) and from a delegating model
(`delegation_model_tiers`); a deployment can add another model the agent accepts as a one-model tier
and list it the same way.

`max_total_tokens` caps what a single run may spend; unset leaves the API's own default, which
together with `max_async_seconds` is the only bound on how long an autonomous run iterates. A
stronger reasoning model spends faster, so a cap is worth considering on a deployment that admits
one.

#### `environment`: sandbox egress and injected credentials

`environment` describes the sandbox a run gets. Today that is its egress policy: which domains the
sandbox may reach, and which credentials the API's egress proxy attaches on the way out. **The
sandbox never receives a credential** — the agent issues an unauthenticated request and the proxy
adds the header, so nothing the agent can print, log or write to a file contains the token.

| Key         | Values                                                                  |
| ----------- | ----------------------------------------------------------------------- |
| `network`   | `default` (send no policy), `disabled` (no network at all), `allowlist` |
| `allowlist` | list of rules; required by, and only valid with, `allowlist`            |

Each allowlist rule takes `domain` (wildcards allowed; `*` matches everything), an optional
`headers` mapping of **non-secret** static headers, and an optional `credential`:

| Key           | Values                                                                   |
| ------------- | ------------------------------------------------------------------------ |
| `type`        | `github_app` (mints a token) or `bearer` (reads `token_env`)             |
| `header_name` | Header to inject; defaults to `Authorization`                            |
| `scheme`      | `bearer` (default) or `basic`                                            |
| `token_env`   | Env var holding the token; required by `bearer`, rejected on other types |

`scheme` matters because GitHub authenticates its REST API and git-over-HTTPS differently: `bearer`
renders `Authorization: Bearer <token>` (the REST API), and `basic` renders
`Authorization: Basic base64("x-access-token:<token>")` (git). Applying one to both fails as a 401
in the middle of an agent run rather than as a config error, so each domain names its own.

`type: "github_app"` reads the same environment variables the k8s-agent and ai-worker deployments
already use, so a cluster that runs a GitHub App needs no new secret plumbing — mount the existing
key and set:

| Variable                      | Purpose                                                         |
| ----------------------------- | --------------------------------------------------------------- |
| `GITHUB_APP_ID`               | The App's numeric id (JWT `iss`). Required.                     |
| `GITHUB_APP_INSTALLATION_ID`  | The installation to mint a token for. Required.                 |
| `GITHUB_APP_PRIVATE_KEY_PATH` | Path to the App's PEM private key (a mounted secret).           |
| `GITHUB_APP_PRIVATE_KEY`      | The PEM contents inline, used in preference to the path if set. |

The App private key never leaves the process: it signs a short-lived JWT which is exchanged for an
installation access token, and only that ~1-hour token is handed to the proxy. A credential that
cannot be resolved — a missing variable, an unreadable key, a revoked installation — fails the run
rather than submitting it unauthenticated, which would otherwise surface as a 404 on a private
repository from inside the agent.

**GitHub access lasts for the whole run.** A `github_app` credential is written into the
Interactions API's credential store, and the proxy reads it on every request. A recurring system
task mints a fresh installation token every 20 minutes and overwrites the stored copies, so a run
keeps working however long it is. The task is scheduled only when some profile has such a rule;
nothing else needs configuring, and it uses the deployment's `GEMINI_API_KEY`, the same key every
Google profile uses.

The two schemes are stored differently:

- `scheme: "bearer"` (the REST API) is stored under `fa-egress-github-app-<installation id>`, and
  the rule names that id.
- `scheme: "basic"` (git) is stored under `fa-egress-github-app-<installation id>-git`, trusted only
  for `github.com`. A `github_app` rule with `scheme: "basic"` must use the domain `github.com`;
  anything else, including a wildcard or an Enterprise host, fails config validation. Each run binds
  it to the sandbox variable `FA_GITHUB_GIT_AUTH`, which holds only a placeholder; the proxy swaps
  in the real value on requests to those domains. The agent is told to set git's `http.extraHeader`
  from that variable, after which clone, fetch, pull and push are plain git.

If no credential store is available, a rule falls back to a header fixed at submit, and GitHub
access stops when that token expires (~1 hour). Static `bearer` credentials never go to the store.

**The Gemini API key is now as sensitive as the GitHub App's private key.** While a stored
credential is in use, a live installation token sits in the API project's credential store between
runs as well as during them. It cannot be read back, but anyone holding the API key can submit an
interaction that references the id and inherit the App's access. If you remove the rule, rotation
stops and the last stored token expires on its own within the hour.

**Injecting a credential widens the profile's Rule of Two class**, and how far is mostly set outside
this file. The shipped `coder` is `[C]` only; GitHub App access adds `[B]`, and the agent already
reads the open web (`[A]`). Three layers bound that, in the order they take effect:

1. **The credential's scope.** An App installation token reaches only the repositories the App is
   installed on, only with the permissions granted, and expires in about an hour. Scoping the
   installation is the primary control — it sets the blast radius before any runtime gate applies,
   so widening the App's installation or permissions is a security change in its own right.
2. **The taint gate.** `taint_sink_class: "sandbox_network"` with `taint_policy.mode: "enforce"`
   (see below) stops content the assistant derived from an email from directing the agent at all.
3. **The egress policy here.** A closed allowlist also stops the agent reading an
   attacker-controlled page mid-run while the proxy attaches a credential; a `{domain: "*"}` rule
   does not. Allow-all is the shape the API documents for "restrict nothing, inject on some" and
   what a coding agent installing packages from arbitrary indexes needs — a risk/benefit call
   against the scope set in (1), not a question with one right answer.

See
[antigravity-environment-and-credentials.md](../design/antigravity-environment-and-credentials.md).

The agent runs server-side on the Interactions API, so naming it anywhere in a `retry_config` is
rejected at startup — a fallback would be an ordinary chat completion answering from the model's own
knowledge instead of running the task. It needs `GEMINI_API_KEY` like any other Google profile.

The shipped profile using it is `coder` (slash command `/coder`), which holds no tools at all: the
agent works in a Google-hosted sandbox with no access to household data. See
[gemini-antigravity-managed-agent.md](../design/gemini-antigravity-managed-agent.md).

```yaml
service_profiles:
  - id: "coder"
    processing_config:
      model_tier: "gemini_3_8_flash"
      antigravity_config:
        agent: "antigravity-preview-09-2026"
        max_total_tokens: 250000
        environment:
          network: "allowlist"
          allowlist:
            # Everything else the agent needs (package indexes, docs, the web).
            - domain: "*"
            # git clone/push authenticates as HTTP Basic...
            - domain: "github.com"
              credential:
                type: "github_app"
                scheme: "basic"
            # ...while the REST API takes a bearer token.
            - domain: "api.github.com"
              credential:
                type: "github_app"
```

______________________________________________________________________

### taint_sink_class

Per-profile `processing_config` value declaring the runtime-taint sink class that a **whole turn**
on this profile counts as.

| Property  | Value                                              |
| --------- | -------------------------------------------------- |
| Required  | No                                                 |
| Default   | unset (the profile is not a sink in its own right) |
| Sensitive | No                                                 |
| Values    | any `SinkClass` name, e.g. `sandbox_network`       |

Runtime taint normally gates individual **tools**: `spawn_worker` is classified `sandbox_network`,
and the shipped `unknown_external × sandbox_network` cell is bare `adjudicate`. Its reviewer may
return `allow`, `confirm`, or `deny`; `confirm` is the fail-closed fallback when review is
unavailable, not a deterministic verdict floor, and a context with no confirmation channel is
refused by the absent human rather than by the cell. Deployments that need a hard denial must set
the `operator_minimum` shown in the
[enforcement migration pin](#migration-for-deployments-already-enforcing-taint-policy). A profile
whose entire turn is the privileged operation — an agent that runs code in a sandbox — has no such
tool to gate, and delegating to it would otherwise be classified as an ordinary delegation.

Declaring a sink here changes two things. `delegate_to_service` calls naming this profile as
`target_service_id` are evaluated as that sink rather than as a generic delegation, so the caller is
refused (or asked to confirm) before a delegation run is created. And the profile itself evaluates
the sink against the turn's taint before every model call, covering the entry points a tool gate
does not see: slash commands, A2A requests and `wake_llm` automations. On a profile that declares a
sink and also holds tools, that per-call evaluation is what stops a tool result from raising the
turn's tier and then being fed to the model anyway. An `adjudicate` outcome invokes the shared
reviewer against the complete current state; a `confirm` verdict uses the turn's confirmation
channel when one exists and otherwise fails closed.

Attachments routed into such a profile contribute their own recorded provenance to that evaluation,
so an untrusted file raises the turn's tier even when the request text is trusted.

**A declared sink takes effect when `taint_policy.mode` does.** The deployment-wide mode defaults to
`observe`, which downgrades every gating outcome to `audit`, so a declared sink records rather than
decides until the deployment switches to `enforce`. Do not reach for a profile-level
`taint_policy.mode: enforce` to get there sooner. A profile may tighten the deployment policy, but
doing it here applies the shipped matrix to one profile ahead of the friction measurement that keeps
the rollout in `observe` — and it refuses more than the untrusted input it is aimed at, because the
tiers the matrix only wants *confirmed* have no confirmation path while the calling profile's tool
gate is still observing and therefore never asks. See
[runtime-taint-enforcement-operational-findings.md](../design/runtime-taint-enforcement-operational-findings.md).

The shipped `coder` profile declares the sink and leaves the mode to the deployment. See
[interactions-agent-taint-and-attachments.md](../design/interactions-agent-taint-and-attachments.md).

```yaml
service_profiles:
  - id: "coder"
    processing_config:
      taint_sink_class: "sandbox_network"
```

______________________________________________________________________

## On-demand browser autofill

With `browser_handoff_config.enabled`, the dedicated credential browser profiles can request
`browser_autofill(secret_name=...)` on the page they are visiting. Configure Keychute on
**browser-server**, using its `BROWSER_KEYCHUTE_URL` and `BROWSER_KEYCHUTE_TOKEN` settings and an
autofill-capable trusted client. Set `BROWSER_KEYCHUTE_EXTERNAL_URL` to the user-facing Keychute URL
so pending requests include an approval link. No `authenticated_sites` entry is required. Use the
browser-server version that supports `autofill_enabled` sessions and the autofill request's
`secret_name`.

Keychute decides release interactively unless a policy/standing grant permits it. Origin constraints
belong to the Keychute grant: browser-server checks the actual HTTPS document origin and the granted
constraints before filling. FA has no separate list of sites for this path. A secret can be a
password string or a JSON object with `username` and `password`.

`browser_handoff_config.autofill_capable_profiles` defaults to `credential_browser_profile` and
`credential_browser_visual_profile`. Include these in `handoff_capable_profiles` when overriding
that list. They share a credential-protected session separate from ordinary browsing; JavaScript and
raw DOM extraction are unavailable there. The ordinary browser profiles retain those tools and
cannot autofill. Delegation into credential browsing does not transfer cookies or page state. Local
Playwright does not support Keychute autofill.

Standing grants are shared authority of the browser-server Keychute client; acting-user context is
audit metadata, not Keychute user authentication. A grant therefore applies to browser requests made
by any household user with access to this path. Use appropriately scoped client policy; per-user
credential isolation is not provided by on-demand autofill. This is the deliberate general-browser
trade-off described in [the design](../design/on-demand-browser-autofill.md).

## Authenticated Sites (`authenticated_sites`)

Optional configured account presets with saved logins and origin confinement. Empty by default;
on-demand credential browsing works without any entries. Requires `browser_handoff_config.enabled`.
The design is [authenticated-site-capabilities.md](../design/authenticated-site-capabilities.md);
the user-facing half is [authenticated-sites.md](../user/authenticated-sites.md).

```yaml
authenticated_sites:
  hellofresh:
    display_name: "HelloFresh"
    jar_id: "jar_0123456789abcdef0123456789abcdef"
    start_url: "https://www.hellofresh.com.au/menus"
    authenticated_origins:
      - "https://www.hellofresh.com.au"
    navigation_allowlist: []
    credential_alias: "hellofresh"
    authorized_users:
      - "andrew"
    caller_profiles:
      - "default_assistant"
    browser_profile: "authenticated_browser_profile"
    visual_profile: "authenticated_browser_visual_profile"
    damage_envelope: >-
      The model may change ordinary meal selections and reversible preferences. It must not be
      treated as guaranteed unable to add extras, change plan settings, or create charges.
    mitigations:
      native_computer_use_safety: true
      action_review: "observe"
```

| Field                                | Meaning                                                                                    |
| ------------------------------------ | ------------------------------------------------------------------------------------------ |
| `display_name`                       | What the assistant calls the site when it talks to the user.                               |
| `jar_id`                             | A saved browser-server cookie jar. Optional when `credential_alias` is set.                |
| `start_url`                          | Where a run begins. Must be on a declared origin.                                          |
| `authenticated_origins`              | Exact `https://host[:port]` origins, no paths.                                             |
| `navigation_allowlist`               | Further origins the session may navigate to (an SSO host, say).                            |
| `credential_alias`                   | The Keychute secret name this site's runs may ask for. Routing, not authority — see below. |
| `authorized_users`                   | The household identities allowed to act on the bound account.                              |
| `caller_profiles`                    | Processing profiles that may invoke `run_authenticated_site_task`.                         |
| `browser_profile` / `visual_profile` | The two profiles that execute the task.                                                    |
| `damage_envelope`                    | Operator documentation of the same-site authority being accepted. Not enforced.            |
| `mitigations`                        | Best-effort review settings. `postcondition_check` names a check that is not yet run.      |

At least one of `jar_id` and `credential_alias` must be set: a site with neither has no way to
acquire a login.

### `credential_alias` is routing, not release authority

Setting an alias does **not** authorize anything. It does two things: it tells the tool that an
absent or lapsed jar should lead to a jarless session and a login attempt rather than
`login_required`, and it pins the single secret name this site's sessions may request. Whether that
secret is released, for which page origins, and with what approval outcome lives entirely in the
**Keychute policy row** for it, which is where the operator draws that line and can change it
without an FA redeploy. A site whose alias has no policy row simply gets `approval_pending` on first
use.

The pin is load-bearing even though it authorizes nothing. Two household accounts on one origin are
two site ids with two secrets and two rows for the *same* origin, and Keychute cannot tell them
apart; without the pin a page-influenced model in a run authorized for one account could name the
other's alias. `browser_autofill` may name a secret for on-demand credential browsing; a
configured-site session rejects a name different from its pinned alias.

A jar that a human **revoked** (invalidated or deleted) disables autofill for that site as well: the
run returns `login_required` regardless of the alias, and the capability re-enables only by a
deliberate human act. Revoking a jar is meant to be a kill switch, and a standing credential grant
that could undo it would not be one. The separate lever for the credential itself is expiring or
revoking the Keychute row.

### What the stored secret looks like

A secret stored as a JSON object with `username` and `password` keys is the structured form, and
`browser_autofill`'s `kind` selects which half is written. A secret stored as a bare string is
treated as the password and is filled exactly as stored -- no trimming, so a stray newline or space
is part of the password as far as the site is concerned.

### Profile validation

Startup recomputes the *effective* surface of whichever profiles a site names and refuses to start
if it reaches past the authenticated boundary: `browser_exec` or `browser_extract` granted, a
globally granted tool not withheld via `excluded_global_tools`, an operator policy that widens the
admissible tool set, ambient household context providers not excluded, delegation not pinned to the
site's own visual profile, or any tool outside the browser-server-mediated set. Rules it cannot
check statically — a tag matcher, an MCP-server matcher, a glob in a profile policy, or a global
grant without tool names — are rejected rather than assumed safe. Global name globs are expanded
against the tool registry. Pointing a site at the shipped `browser_profile` is therefore a
configuration error, not a silent widening. The shipped `authenticated_browser_profile` and
`authenticated_browser_visual_profile` satisfy it; changing them is possible but the check has to
keep passing.

### Granting the tool

`run_authenticated_site_task` ships granted to `default_assistant` and `complex_tasks`, behind a
`confirm` rule — each start or resume requires confirmation; browser actions within the run do not.
Relaxing that to `allow` is reasonable once a site has been watched working; it is a per-deployment
call. The browser profiles themselves never receive it, so page content cannot open a second
authenticated session from inside a run.

`browser_handoff_config.handoff_capable_profiles` must include both authenticated profiles for the
remote browser to be used for them; the shipped default does.

## MCP Adapter (Family Assistant as an MCP server)

`mcp_adapter` exposes the assistant to external MCP clients — a claude.ai custom connector, Claude
Code, the Messages API MCP connector — as a Streamable HTTP server at `<SERVER_URL>/api/mcp` with
one tool, `ask_family_assistant(question, conversation_id=None)`. The tool runs the question through
the configured processing profile as the authenticated user and returns the reply and the
conversation id; passing the id back continues the conversation. It reuses the non-streaming chat
path, so a tool that needs approval leaves a durable pending confirmation for the user to approve
from another client. The user-facing behaviour is described in
[Connecting Claude](../user/connecting-claude.md); the design is in
[docs/design/mcp-adapter.md](../design/mcp-adapter.md).

The adapter is **off by default**. When it is off, `/api/mcp` and the OAuth endpoints below answer
`404`, so a deployment that does not use it exposes none of the surface.

### mcp_adapter.enabled

Whether the MCP endpoint and its OAuth authorization server accept requests. Environment override:
`MCP_ADAPTER_ENABLED`. Enabling it requires an authentication mode: OIDC (`OIDC_CLIENT_ID`,
`OIDC_CLIENT_SECRET`, `OIDC_DISCOVERY_URL`, `SESSION_SECRET_KEY`) or signed-JWT API tokens
(`JWT_SIGNING_KEY`). With neither configured the application serves every request as a development
user, so an enabled adapter is refused at startup rather than answering anyone who finds it.

| Property  | Value   |
| --------- | ------- |
| Required  | No      |
| Default   | `false` |
| Sensitive | No      |
| Example   | `true`  |

### mcp_adapter.profile_id

Selects the local processing profile for calls to `ask_family_assistant` at `/api/mcp`. Omitting
this setting selects `worker`. Use `null` to inherit the application default
(`DEFAULT_SERVICE_PROFILE_ID`). Set `MCP_ADAPTER_PROFILE_ID` to override the YAML value. An unknown
ID or a remote delegation-only profile (`remote_a2a`) returns a tool error to the MCP client.

The shipped `worker` profile handles general household work for another assistant. It returns
concise results, evidence and outstanding approvals. It reads household memory and excludes these
conversations from memory review. Its own policy shares the shipped household rules and approval
checks, excluding the GitHub MCP servers. Apply deployment-specific grants and restrictions directly
to the worker's `tools_policy` or through `global_tools_policy`.

It uses the `deep` tier. With [CLAUDE_CODE_OAUTH_TOKEN](#claude_code_oauth_token) configured, the
shipped tier runs Claude Opus 5.6 on the subscription. Without a token or if the session fails
before producing output, the tier can incur API charges for Opus and its GPT Sol fallback.

| Property  | Value               |
| --------- | ------------------- |
| Required  | No                  |
| Default   | `worker`            |
| Sensitive | No                  |
| Example   | `default_assistant` |

```yaml
mcp_adapter:
  enabled: true
  profile_id: default_assistant
```

### mcp_adapter.reply_wait_seconds

How long one MCP tool call waits for a turn before returning `status: "working"`, after which the
client calls `get_family_assistant_reply` with the conversation id to wait again. The turn keeps
running either way. Keep it below the shortest tool-call limit among the clients in use: ChatGPT
abandons a call after one to two minutes, and Cloudflare cuts a response that sends nothing for 100
seconds.

| Property  | Value                    |
| --------- | ------------------------ |
| Required  | No                       |
| Default   | `45`                     |
| Sensitive | No                       |
| Example   | `30`                     |
| Range     | greater than 0, up to 55 |

### mcp_adapter.authorization_server

An OAuth authorization server outside the application for MCP clients to sign in with, such as the
Keycloak realm the web login uses. `null` means the adapter's own authorization server (below) signs
clients in. When it is set:

- the protected-resource metadata names this issuer, and the adapter's own OAuth endpoints and
  consent page answer `404`;
- `/api/mcp` accepts access tokens this issuer signs, with `aud` equal to `audience`. The token's
  claims are mapped to a user the way a web login's are — by email or subject against `users`, and
  checked against `ALLOWED_OIDC_EMAILS` — so `issuer` must be the identity provider the web login
  uses. Such a token authenticates nothing but `/api/mcp`;
- ordinary API tokens keep working on `/api/mcp`.

The point of the setting is that an edge gateway can verify the issuer's tokens itself and refuse
everything else before it reaches the application, which the adapter's own opaque tokens do not
allow. Register the MCP clients with the issuer ahead of time — a claude.ai connector (redirect URI
`https://claude.ai/api/mcp/auth_callback`) and Claude Code (loopback redirects
`http://localhost/callback` and `http://127.0.0.1/callback` on any port) — as public clients that
require PKCE, and have the issuer add `audience` to their access tokens.

| Field      | Meaning                                                                                                                                                          |
| ---------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `issuer`   | The issuer URL exactly as it appears in the tokens' `iss` claim.                                                                                                 |
| `jwks_uri` | Where the application fetches the issuer's signing keys. May be an in-cluster address.                                                                           |
| `audience` | The `aud` value tokens for this endpoint must carry.                                                                                                             |
| `scopes`   | Advertised as the resource's `scopes_supported`, which is what a client requests. Default `openid email profile offline_access`; each must exist for the client. |

```yaml
mcp_adapter:
  enabled: true
  profile_id: null
  authorization_server:
    issuer: "https://id.example.com/realms/household"
    jwks_uri: "http://keycloak.identity.svc.cluster.local:8080/realms/household/protocol/openid-connect/certs"
    audience: "family-assistant-mcp"
```

Behind a gateway that verifies the tokens, an unauthenticated request is refused by the gateway, so
the client never sees the application's `WWW-Authenticate` pointer. MCP clients then probe
`/.well-known/oauth-protected-resource/api/mcp` on the same origin, which must therefore stay
reachable without a login.

### SERVER_URL must be the public HTTPS origin

[`SERVER_URL`](#server_url) is the OAuth issuer and the protected-resource identifier: it is what
the discovery documents advertise and what an OAuth client compares against the URL the user typed.
It must therefore be the exact public origin the client connects to — `https`, the public hostname,
no trailing path. A `SERVER_URL` of `http://localhost:8000` behind a public proxy produces metadata
that points nowhere, and the connection fails at discovery. claude.ai will not connect to a
non-HTTPS or unreachable host at all; its traffic originates from Anthropic's published egress range
`160.79.104.0/21` (see the
[network reference](https://claude.com/docs/connectors/building/authentication#network-reference)),
which a firewall or WAF in front of the deployment must admit.

### Endpoints a reverse proxy must pass through

All of these live on the `SERVER_URL` origin. A proxy must forward them unchanged and pass `Host`
and the request scheme through correctly (`X-Forwarded-Proto`), because the metadata is generated
from `SERVER_URL` and the redirects in the consent flow are built from the incoming request.

| Path                                                | Purpose                                                                                                                                         |
| --------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /api/mcp`                                     | The MCP endpoint (Streamable HTTP, stateless JSON). Unauthenticated requests get `401` with a `WWW-Authenticate` pointer to the metadata below. |
| `GET /.well-known/oauth-protected-resource/api/mcp` | Protected-resource metadata: names the authorization server.                                                                                    |
| `GET /.well-known/oauth-authorization-server`       | Authorization-server metadata: endpoint locations, PKCE `S256`, supported grants.                                                               |
| `GET /authorize`                                    | Authorization request; redirects to the consent page.                                                                                           |
| `GET`/`POST /mcp/consent`                           | Consent page. Requires a signed-in user, so `AuthMiddleware` sends a signed-out visitor through the OIDC login and back.                        |
| `POST /token`                                       | Code exchange and refresh-token rotation (`application/x-www-form-urlencoded`).                                                                 |
| `POST /register`                                    | Dynamic client registration (`application/json`).                                                                                               |
| `POST /revoke`                                      | Token revocation.                                                                                                                               |

`/authorize`, `/token`, `/register` and `/revoke` carry their own OAuth authentication and are
listed as public routes in `AuthMiddleware`; the consent page deliberately is not, so the ordinary
login redirect applies to it. The `/.well-known/` prefix is already public.

### Credentials and token scoping

Two credentials work on `/api/mcp`, and both are `api_tokens` rows:

- **An ordinary API token** (Settings → API tokens, `/api/me/tokens`), sent as
  `Authorization: Bearer <token>`. This is what Claude Code and the Messages API connector use, and
  it carries the token's normal access to the whole API.
- **An OAuth access token** issued by the consent flow. It is stored with `token_type = "mcp"` and
  the client it was issued to, and `AuthMiddleware` accepts it **only** on the MCP endpoint: an
  `mcp` token presented to any other `/api` route is rejected. A connector that was granted "ask the
  assistant" cannot use its token to read the rest of the API. Refresh tokens use the existing
  `refresh` type with a parent link, so revoking the access token cascades.

OAuth grants appear on the user's token-management page named after the registered client, and
revoking one there disconnects that connector. There is no separate admin surface.

### Security posture

- **Off by default.** Enabling it adds an OAuth authorization server to the deployment; do not
  enable it without a real public HTTPS origin.
- **Dynamic client registration is an unauthenticated write.** Anyone who can reach `/register` can
  create a client record. A client record grants nothing by itself — every token is bound to a user
  who signed in through OIDC and approved the consent page — but it is persisted, so an exposed
  deployment can accumulate registrations. Registered clients survive restarts so a connector does
  not have to be re-added after a deploy.
- **Client secrets are stored as issued**, not hashed. The MCP SDK's client authenticator compares
  them in clear, and a client secret identifies the software (Claude), not a person; the user's
  authority is only ever in the hashed access token.
- **Authorization codes and pending consents live in process memory.** They are single-use and
  expire within minutes. A restart mid-flow means the user clicks **Connect** again; nothing else is
  lost. In a multi-replica deployment the flow must be pinned to one replica.
- **The turn is tainted as machine input**, the same as a message from an A2A peer: recognized
  machine acting for a known user, not direct user input. The profile's taint policy decides what
  that means for each tool. The adapter adds no data access and no side effects beyond what the
  configured profile already has, so choose `profile_id` accordingly.

______________________________________________________________________

## Configuration File Reference

### config.yaml

The main configuration file (`config.yaml`) supports:

- **llm_parameters**: Model-specific LLM parameters
- **gemini_live_config**: Gemini Live voice API configuration
- **indexing_pipeline_config**: Document processing pipeline
- **calendar_config**: Calendar sources and duplicate detection
- **default_profile_settings**: Default service profile configuration
- **service_profiles**: Multiple assistant profiles with different capabilities
- **attachment_config**: Attachment handling settings
- **event_system**: Event system configuration

Operator merge note for service profiles:

- `service_profiles` in `config.yaml` are **merged by ID** with `defaults.yaml`.
- Profiles with new IDs are added alongside the built-in defaults.
- Profiles whose ID matches a default override that default.
- Set `enabled: false` on a profile entry (e.g. `- id: "coder"\n  enabled: false`) to disable a
  shipped profile for your deployment; disabled profiles are omitted during resolution and cannot be
  selected, invoked via slash commands, or delegated to. The default profile
  (`default_service_profile_id`) cannot be disabled.
- You do not need to re-list all default profiles to add a new one.
- An override is deep-merged onto the shipped profile, so it states only what it changes. Lists are
  replaced wholesale, with one exception: `tools_policy.rules` in an override is **added to** the
  shipped profile's rules rather than replacing them, so granting a confined profile one more tool
  does not mean restating its shipped policy. The added rules sit in the same layer as the shipped
  ones; to withdraw a shipped grant, add a `deny` at a higher priority. A rule identical to a
  shipped one is not added twice. `tools_policy.default_decision` still overrides the shipped value
  when set.

Operator merge note for tool policy:

- `default_profile_settings.tools_policy.rules` in `config.yaml` are additive.
- Shipped rules from `defaults.yaml` are preserved, and operator rules are layered on top with
  higher precedence.
- `default_profile_settings.tools_policy.default_decision` still overrides the shipped default when
  explicitly set.
- They extend the *default* policy, so they reach only the profiles that inherit it
  (`default_assistant` and `complex_tasks` as shipped). A profile that declares its own
  `tools_policy` replaces the default and the operator's additions with it, which is what keeps a
  deployment-wide grant such as a web-search or code-execution MCP server out of confined profiles
  like `memory_curator`, `media_analyst`, `coder` and `email_intake`. To grant a tool to one of
  those, add a rule to that profile's `tools_policy` with a `service_profiles` entry of the same
  `id` (see the merge note above); to grant or deny one everywhere, use `global_tools_policy`, which
  a profile can still refuse through `excluded_global_tools`.

### Remote A2A profiles

A service profile with `remote_a2a` delegates to an agent discovered from
`agent_url/.well-known/agent-card.json`. The client supports A2A protocol v1 and legacy v0.3
JSON-RPC interfaces. It selects the protocol version advertised by the agent card; no version flag
is required in Family Assistant configuration.

| Key                     | Required       | Default               | Purpose                                                |
| ----------------------- | -------------- | --------------------- | ------------------------------------------------------ |
| `agent_url`             | Yes            | —                     | Base URL used for agent-card discovery.                |
| `auth.type`             | No             | `none`                | `none`, `bearer`, or `api_key`.                        |
| `auth.token_env`        | For token auth | —                     | Environment variable containing the credential.        |
| `auth.header_name`      | No             | `Authorization`       | Header carrying the credential.                        |
| `timeout_seconds`       | No             | `300`                 | Timeout for one discovery or protocol request.         |
| `poll_interval_seconds` | No             | `10`                  | Base polling cadence for a submitted remote task.      |
| `max_async_seconds`     | No             | `3600`                | Total lifetime allowed for an asynchronous delegation. |
| `skills_description`    | No             | Agent URL description | Text exposed in the delegation catalog.                |

```yaml
service_profiles:
  - id: "remote_research"
    description: "Delegates research to a remote A2A agent"
    remote_a2a:
      agent_url: "https://agent.example.com"
      auth:
        type: "bearer"
        token_env: "REMOTE_A2A_TOKEN"
      timeout_seconds: 60
      poll_interval_seconds: 15
      max_async_seconds: 3600
```

A read-only diagnostic agent for the engineer — the cluster's own `k8s-agent`, say — is declared the
same way, with `allowed_delegation_sources` naming the only profile that may reach it. It belongs in
the deployment's `config.yaml` rather than `defaults.yaml`, because it is a property of one cluster:

```yaml
service_profiles:
  - id: "k8s_agent"
    description: "Read-only diagnostics for the cluster this deployment runs in"
    remote_a2a:
      agent_url: "https://k8s-agent.example.internal"
      auth:
        type: "bearer"
        token_env: "K8S_AGENT_A2A_TOKEN"
      skills_description: "Answers read-only questions about pods, logs and rollouts."
    processing_config:
      allowed_delegation_sources: ["engineer"]
```

The engineer's `delegate_to_service` rule is `review`, so a handoff to it is judged rather than
confirmed. The request text leaves the deployment (sink `arbitrary_external_message`), and whatever
the agent returns enters the engineer's turn at `unknown_external`, so cluster log text it quotes is
stubbed to the reviewer like the engineer's own reads.

### llm_parameters

Per-model keyword arguments, passed through to whichever provider SDK serves that model. Keys are
matched as **substrings** of the model name, so `"gpt-5.6-"` covers every variant in that line while
`"gpt-5.6-terra"` targets one. Every matching entry is merged, and the result is applied **over**
the provider client's own defaults — so this is the supported way to override a hard-coded default
such as the Anthropic client's `max_tokens`.

Settings currently shipped in `defaults.yaml`:

| Key               | Setting                                                       | Why                                                                                                                                                                                                            |
| ----------------- | ------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `claude-opus-5`   | `thinking: {type: adaptive}`, `output_config: {effort: high}` | The recipe Opus 5 gets wherever a deployment names it; no shipped tier runs Opus 5 itself. Thinking on for the long tool loops it suits. See the comment in `defaults.yaml`.                                   |
| `claude-opus-5-6` | `thinking: {type: adaptive}`, `output_config: {effort: high}` | The `deep` tier's primary, which `complex_tasks` and `engineer` run on and the assistant reaches by request. Restated rather than inherited from `claude-opus-5` because Opus 5.6 defaults to `medium` effort. |
| `gpt-6.2-sol`     | `reasoning_effort: high`                                      | The `deep` tier's fallback, so it can afford to think longer. The `browser` tier sets `medium` on its own entry.                                                                                               |

`reasoning_effort` accepts `none`, `low`, `medium`, `high`, `xhigh` or `max` on GPT-6 and GPT-5.6
models (GPT-6.2 rejects `none`) and defaults to `medium` when unset. Raising it trades latency and
tokens for capability; it is the first dial to turn when a profile's agentic performance falls
short, ahead of changing the model.

### mcp_config.json

MCP server definitions with environment variable expansion using `$VAR` or `${VAR}` syntax:

```json
{
  "mcpServers": {
    "brave": {
      "command": "...",
      "env": {
        "BRAVE_API_KEY": "$BRAVE_API_KEY"
      }
    }
  }
}
```

Expansion applies to every string value: stdio `command`, `args`, and `env` entries, and the `url`
of a remote SSE or Streamable HTTP server. For example, `"url": "${MCP_HTTP_ORIGIN}/mcp"` keeps a
deployment-specific origin out of `config.yaml`.

#### Passing credentials to an MCP server

Give a stdio server its credentials through `env`, and a remote SSE or Streamable HTTP server its
credential through the `token` field. That is the supported path, and diagnostic dumps redact both:
every value in an `env` block is redacted regardless of the variable's name, and `token` is redacted
by field name.

Note that `$VAR` references are expanded when the configuration is loaded, not when a server is
contacted, so the resolved `AppConfig` holds the real value and a placeholder is not by itself
protection. Redaction, not the placeholder, is what keeps a credential out of a dump.

A credential put anywhere else in the entry is outside that path and may be shown in full by
`get_mcp_server_status` and the config dump. Redaction still catches the shapes it can recognize — a
userinfo password or a `token=`-style query parameter in a `url`, and the same inside an argument —
but it does not, for instance, pair `args: ["--token", "secret"]` with its value. Keep credentials
in `env` and `token`.

#### Read-only GitHub access

`defaults.yaml` ships three hosted GitHub MCP servers — `github-repos`, `github-issues` and
`github-pull-requests`. They give the engineer profile the repository history the running
application cannot see for itself, and they let `default_assistant` and `complex_tasks` answer
repository questions without delegating. All three are loaded on demand. The production image
excludes `.git`, so without them the only version fact available is the `GIT_COMMIT` baked in at
build time, which `get_system_info` reports.

Set one variable to turn them on:

| Variable           | Purpose                                                            |
| ------------------ | ------------------------------------------------------------------ |
| `GITHUB_MCP_TOKEN` | Token sent to GitHub's hosted MCP endpoint as a bearer credential. |

The token is required, including for a public repository. The hosted endpoint authenticates the MCP
session itself, before any repository is named, and answers an unauthenticated `initialize` with
`401` — so there is no anonymous mode to fall back on, unlike GitHub's REST API. Without the
variable the servers are marked `failed` like any other server missing its credential; the
application still starts, and no profile has GitHub tools.

Give the token read access only: repository contents, issues, pull requests and metadata. It is a
separate credential from the `GITHUB_TOKEN` that `create_github_issue` uses, which needs write scope
— keep them apart so a read path never carries the ability to post.

Three properties are load-bearing, and each is pinned by a test in
`tests/functional/tools/test_github_mcp_defaults.py`:

- **The URLs end in `/readonly`.** GitHub enforces read-only server-side for those endpoints. The
  tool policy grants each server wholesale by id, so it cannot tell a read from a write; the URL is
  what makes the grant safe. Removing the suffix silently turns the engineer into an account that
  can open, close and comment.
- **One toolset per server** (`/mcp/x/<toolset>/readonly`) rather than the combined `/mcp/readonly`
  endpoint, which would advertise every toolset GitHub offers for three toolsets' worth of use.
- **`tool_metadata` classifies them with a `"*"` wildcard**, as `read_only`,
  `low_bandwidth_external` and `output_untrusted`. Low-bandwidth because the endpoint is fixed by
  configuration and the model chooses only a repository and a query, never a recipient. Untrusted
  because commit messages, issue bodies and review comments are written by anyone who can reach the
  repository. A wildcard rather than a tool list so a tool GitHub adds tomorrow inherits the same
  classification instead of falling back to whatever its annotations happen to say.

The servers are on-demand for the engineer, so they cost nothing in profiles and turns that never
ask for history. No other profile names these ids, and every shipped profile is deny-by-default, so
nothing else in the deployment can reach them.

#### The environment a stdio server actually receives

A stdio server is spawned with a whitelisted environment — `HOME`, `LOGNAME`, `PATH`, `SHELL`,
`TERM`, `USER` — plus whatever the entry's own `env` block declares. Nothing else from the
application's environment reaches the child process.

This rules out launchers that rely on ambient configuration. `uvx <package>` cannot see
`UV_TOOL_DIR`, so it will not find a pre-installed tool environment and re-resolves the package from
PyPI on every connection, inside the initialization timeout and onto whatever versions resolve that
day. Install the server and invoke its entry point by name instead, or pass what it needs through
`env`.

A server that fails to start does not make the application unhealthy — it is logged, marked
`failed`, and its tools are simply absent. Run `poe check-mcp` (or
`python scripts/check_mcp_servers.py <server-id>`) to get a verdict per server.

#### parameter_overrides (adapting a tool's parameters)

An MCP server declares its parameters for its own callers, which is not always what this deployment
wants the model to see. `parameter_overrides` says how to adapt them, keyed by tool name the same
way `tool_metadata` is. Each parameter takes one override:

```yaml
meshy:
  parameter_overrides:
    meshy_image_to_3d:
      image_url:
        mode: data_uri
        description: "The image to build the model from."
      file_path: drop
    meshy_multi_image_to_3d:
      image_urls: data_uri
      file_paths: drop
```

##### `data_uri` / `file_path` — fill this parameter with an attachment

The server knows nothing about our attachments: a tool that takes an image expects a `string`
holding a data URI or a filesystem path, not one of our attachment UUIDs. Naming a mode makes the
parameter carry an attachment instead.

The parameter is advertised to the model as an attachment UUID — the same shape a built-in tool that
takes an attachment uses — and its schema is **replaced**, not decorated. Whatever the server
declared about the string it used to want (a `format: uri`, a pattern, an optional's `anyOf`, and
its description) no longer describes the value the model supplies. Only the shape (one attachment or
a list) and a list's `minItems`/`maxItems` carry over. Optionality is unaffected — that lives in the
schema's `required` list.

**The server's description goes too**, because it describes that string rather than the parameter.
Meshy's `image_url`, for instance, reads *"PUBLIC image URL (https://...). Use ONLY for remote
images. ... NEVER manually base64-encode"* — advertised alongside a request for an attachment ID,
that is two contradictory instructions in one sentence. Write the parameter as a mapping to give it
a description of your own; a bare mode leaves the generic "UUID of the attachment" text.

At call time the UUID is resolved under the acting user's own access and rendered in the configured
mode:

- `data_uri` — the attachment's bytes inline as `data:<mime>;base64,...`. Works for every transport.
- `file_path` — the bytes are written to a temporary file and its path is passed. The file is
  deleted as soon as the call returns.

Anything that is not an attachment the user can reach is an error, and the call is not made: a
parameter configured as an attachment never forwards a model-supplied string to the server.

`file_path` only means something to a **stdio** server, which we spawn ourselves and which therefore
shares our filesystem. Configuring it for an `sse` or Streamable HTTP server fails at configuration
load — a remote server would receive a path it cannot open — so use `data_uri` there.

##### `drop` — hide this parameter from the model

A server often offers several ways in and describes each as though the others did not exist. Meshy
takes an image as `image_url` **or** `file_path`, and calls the latter *"PREFERRED for local files"*
— so once `image_url` carries an attachment, the untouched `file_path` actively argues for the input
you want ignored. `drop` removes the parameter from what the model sees.

If the server marks a dropped parameter `required`, its `required` entry is removed too (a mandatory
parameter the model cannot see is a schema nothing can satisfy) and a warning is logged: the server
may still reject calls that omit it, and whether that is acceptable is your call.

##### Both

A configured parameter the server's schema does not have is logged and ignored, so a tool that
renames a parameter degrades to its own schema rather than being called with one the server rejects.

#### tool_metadata (taint classification)

Configure `tool_metadata` for MCP servers whose protocol annotations do not describe their security
boundary, so the runtime taint policy can classify their tools correctly:

- `code_execution` — network-capable sandboxes. `worker` names the worker subsystem for tool policy;
  on its own it does not make a tool a sandbox, so pair it with `code_execution`.
- `home_auto` — actions confined to the household system.
- `low_bandwidth_external` — constrained providers such as a search API that receives only a query.
- `external_comm` or `browser` — anything that sends messages, invokes webhooks, or accepts
  attacker-controlled destinations. Use these rather than `home_auto` for a Home Assistant service
  that does any of those things.

Every configured entry should also declare how far its output can be trusted:

- `output_trusted` — output the household or the tool itself produced, such as a time conversion.
- `output_machine_data` — structured data from a third-party service (routes, timetables, flight and
  hotel search results, prices), graded `recognized_machine`. Tools that relay free text other
  people wrote, such as reviews or listing descriptions, are not machine data.
- `output_untrusted` — arbitrary outside text: web pages, search snippets, email, documents.

An exact `tool_metadata` entry **replaces** the tool's annotation-derived tags rather than adding to
them.

`script_deterministic` is an explicit opt-in for operations that do not make a model decision or
create executable definitions. A reviewed script invocation may reuse its approval for a tagged
operation, while tool availability, access control, hard policy controls, required confirmations,
argument validation, and execution limits still apply. An untagged tool remains an independent
review boundary, and a `delegation` tool always is. What either returns is data the script keeps
processing under its approval, like `llm()` output; where the script review judged a later call
steerable by such a result, it watches that tool, and each of its calls is reviewed on its real
arguments.

On a `code_execution` tool the tag means the tool runs exactly the code it is given, with no agent
of its own choosing what to run -- true of a shell or Python runner, never of a coding agent such as
`spawn_worker`. Such a call reuses the script's approval whether its code is written in the script
or assembled while it runs; the script review judged both.

### prompts.yaml

LLM prompts with template variables. A profile's `system_prompt` may reference:

- `{user_name}` - User's display name
- `{server_url}` - Public base URL of the deployment (see [SERVER_URL](#server_url))
- `{profile_id}` - ID of the profile the prompt is being rendered for

That is the complete list. Any other placeholder is an error, and every profile's prompt is rendered
once at startup, so a template naming an unknown one fails the boot rather than the first
conversation with that profile. Escape literal braces as `{{` and `}}`.

A profile's `voice_system_prompt` replaces its `system_prompt` in browser, iOS and watch voice
sessions, and takes the same placeholders. A profile without one uses its `system_prompt` there too.

> **⚠️ BREAKING CHANGE for custom prompts**: `{current_time}` and `{aggregated_other_context}` are
> no longer template variables. Each user message carries the time it was sent, and the context
> providers' output is appended to the system prompt, so that the system prompt and conversation
> history stay byte-stable and can be cached by the provider. A `system_prompt` still referencing
> either placeholder fails at startup. Delete the reference; if the profile needs the providers'
> output, set [include_aggregated_context](#include_aggregated_context) on it. The time needs no
> opt-in. See [docs/design/append-only-prompt.md](../design/append-only-prompt.md).

______________________________________________________________________

## Security Best Practices

1. **Never commit secrets** - Use environment variables or secret management
2. **Use `.env` files locally** - Add to `.gitignore`
3. **Rotate API keys regularly** - Especially after potential exposure
4. **Limit ALLOWED_USER_IDS** - Only permit known users
5. **Use HTTPS for SERVER_URL** - In production environments
6. **Secure VAPID keys** - Treat as cryptographic secrets
7. **Review MCP server access** - Limit enabled servers per profile

______________________________________________________________________

## Example .env File

```bash
# Core
DATABASE_URL=postgresql+asyncpg://user:password@localhost:5432/family_assistant
SERVER_URL=https://assistant.example.com
TIMEZONE=Australia/Sydney

# Telegram
TELEGRAM_BOT_TOKEN=your-bot-token
ALLOWED_USER_IDS=123456789
DEVELOPER_CHAT_ID=123456789

# AI Services
GEMINI_API_KEY=your-gemini-key
OPENAI_API_KEY=your-openai-key

# Calendar
CALDAV_USERNAME=user@example.com
CALDAV_PASSWORD=app-specific-password
CALDAV_CALENDAR_URLS=https://caldav.example.com/calendars/home

# Home Assistant
HOMEASSISTANT_URL=https://homeassistant.local:8123
HOMEASSISTANT_API_KEY=your-long-lived-token

# Push Notifications
VAPID_PRIVATE_KEY=your-private-key
VAPID_CONTACT_EMAIL=mailto:admin@example.com

# External Services
BRAVE_API_KEY=your-brave-key
GOOGLE_MAPS_API_KEY=your-maps-key
```

______________________________________________________________________

## CLI Arguments

The following options can be passed as command-line arguments:

| Argument                    | Description                      |
| --------------------------- | -------------------------------- |
| `--telegram-token`          | Override Telegram bot token      |
| `--openrouter-api-key`      | Override OpenRouter API key      |
| `--model`                   | Override default LLM model       |
| `--embedding-model`         | Override embedding model         |
| `--embedding-dimensions`    | Override embedding dimensions    |
| `--document-storage-path`   | Override document storage path   |
| `--attachment-storage-path` | Override attachment storage path |

CLI arguments have the highest priority and override all other configuration sources.

### Per-user MCP credentials

Use `user_auth` instead of `token` for an HTTP MCP server that acts for individual users. The keys
under `users` must match the canonical IDs in FA’s `users` configuration. Secrets are read from the
named environment variables only; do not put token values in this block.

```yaml
mcp_config:
  mcpServers:
    tuit:
      transport: streamable_http
      url: http://tuit.tuit.svc.cluster.local:8080/mcp
      tool_name_prefix: tuit_
      user_auth:
        call_timeout_seconds: 60
        identity_check:
          path: /api/me
          expected_agent: family-assistant
          require_write: true
        users:
          alex@example.com:
            token_env: TUIT_ALEX_TOKEN
            expected_user_id: alex
          sam@example.com:
            token_env: TUIT_SAM_TOKEN
            expected_user_id: sam
```

Each token is a Tuit agent token for the corresponding person, with agent name `family-assistant`.
`identity_check` is optional for other MCP servers; when configured, its same-origin JSON endpoint
must return `user.id`, `agent`, and `can_write`. The check runs before connecting and on reconnect.
Missing or swapped credentials disable only that user’s connection. The server status diagnostic
includes per-user connection states, never tokens.

The common tool catalog is discovered using an available connection. Tool schemas and policy
metadata must be identical for all users; initialization instructions remain session-specific. A
missing connection never falls back to someone else. `user_auth` requires an HTTP transport and
cannot be combined with a shared `token`. Calls default to a 60-second timeout.

Supply environment variables using Kubernetes Secret references. Rotate the Secret and restart FA to
load replacements. Enable the server in the desired profile’s `tools_policy` and optionally add it
to `tools_config.on_demand_mcp_server_ids`. This does not enable notifications.

`tool_name_prefix` optionally prefixes exposed tool names (for shared or per-user servers). For
example, `tuit_` exposes `create_task` as `tuit_create_task`, while MCP calls and `tool_metadata` /
`parameter_overrides` configuration use the original server tool name.

### MCP server events

Event automations can watch MCP servers that implement the
[Events extension](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/3415) of
protocol revision 2026-07-28 (Tuit does). FA polls `events/poll` over the server's Streamable HTTP
`url`; it never asks a server to call back, so nothing needs to be reachable from outside the
cluster and no path is exempted from edge authentication. Servers that offer an event type only by
webhook or stream cannot be used.

Each automation polls with its creator's credential for that server: their `user_auth` token
(identity check included) when the server has one, otherwise the server's shared `token`. A person
can only watch servers they have a credential for, and only ever hears what that server would show
them. stdio servers are not polled.

By default an event's payload is untrusted, like a webhook event (or a Home Assistant event without
`trusted_events`): a `wake_llm` automation on it runs under the restricted `event_handler` profile,
and the payload taints the turn `unknown_external`. Set `trusted_events: true` on a server to say
its event payloads are as trustworthy as its tool output (the operator's call, typically for a
server whose tools are already tagged `output_trusted`). A `wake_llm` automation (and a script
action's `wake_llm()`) on that server then runs under the profile that created it, with that
profile's tools, and the event payload adds no taint. The automation's own instruction is still
judged by how it was authored. An automation stored with no creating profile keeps running as
`event_handler`.

```yaml
mcp_config:
  mcpServers:
    tuit:
      trusted_events: true
```

```yaml
event_system:
  sources:
    mcp:
      enabled: true                    # default
      reconcile_interval_seconds: 30   # how soon a new or removed automation starts or stops polling
      default_poll_interval_seconds: 30  # when a server suggests no interval (nextPollMs)
      min_poll_interval_seconds: 10    # a faster suggestion is raised to this
      max_error_backoff_seconds: 300
      request_timeout_seconds: 30
```

Positions are stored in the `mcp_event_cursors` table, so a restart resumes where it stopped. An
event can be delivered twice if FA stops between processing a page and storing its cursor. When a
server reports that events were lost (`truncated`), FA logs a warning.

### Embedded iOS web pages

The iOS app opens Documents and More under `/app`; their frontend assets are served under
`/app/assets`. The backend authenticates this namespace even when OIDC page authentication is
disabled. Give `/app` and `/app/*` an explicit gateway JWT policy that extracts the HttpOnly
`fa_access_token` cookie or Authorization bearer header. Only after that policy is active, bypass
Cloudflare Access for these two paths. Keep normal website paths behind Access and leave the API
bootstrap exemptions confined to `/api`.

`npm run build --prefix frontend` builds both the normal site and embedded assets beneath
`static/dist/embedded`. Deploy the complete `static/dist` tree before distributing an iOS build that
uses the embedded paths. Roll out the backend before the gateway and Cloudflare changes, and verify
unauthenticated `/app` requests receive 401 before distributing the iOS build. The
`/api/auth/token-session` bridge installs the native access JWT unchanged into separate `/app` and
`/api` cookies with its remaining lifetime; the native refresh flow renews it. Embedded sessions
cannot renew through the OIDC-only browser bridge. No additional credentials or configuration
variables are required.
