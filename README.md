<!-- SPDX-License-Identifier: MIT OR Apache-2.0 -->

# mcp-server-outlook

[![PyPI version](https://img.shields.io/pypi/v/mcp-server-outlook?color=0E7EE0)](https://pypi.org/project/mcp-server-outlook/)
[![Python versions](https://img.shields.io/pypi/pyversions/mcp-server-outlook?color=0E7EE0)](https://pypi.org/project/mcp-server-outlook/)
[![Downloads](https://img.shields.io/pypi/dm/mcp-server-outlook?label=downloads%2Fmonth&color=0E7EE0)](https://pypi.org/project/mcp-server-outlook/)
[![Licence](https://img.shields.io/badge/licence-MIT%20OR%20Apache--2.0-blue.svg)](https://github.com/XMV-Solutions-GmbH/outlook-mcp/blob/main/LICENSE)
[![CI](https://github.com/XMV-Solutions-GmbH/outlook-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/XMV-Solutions-GmbH/outlook-mcp/actions/workflows/ci.yml)
[![Coverage](https://img.shields.io/codecov/c/github/XMV-Solutions-GmbH/outlook-mcp/main)](https://codecov.io/gh/XMV-Solutions-GmbH/outlook-mcp)
[![Contributions welcome](https://img.shields.io/badge/contributions-welcome-brightgreen.svg)](https://github.com/XMV-Solutions-GmbH/outlook-mcp/issues)

> **In one sentence:** an [MCP](https://modelcontextprotocol.io) server that lets AI coding agents like Claude Code read your Microsoft 365 inbox and calendar — and **draft** emails and meetings on your behalf — **without ever auto-sending and without breaking audit attribution**.

## What is this for?

You're a consultant, contractor, or operator working across multiple Microsoft 365 tenants. You'd love to let AI agents triage your inbox, summarise calendar conflicts, and draft replies — but every existing option is bad:

- **Account-bound claude.ai connectors** force one tenant per connector — useless if you're in three tenants at once with the same Claude account.
- **IMAP/SMTP scrapers** lose calendar context, lose attribution (mail appears as "anonymous client"), bypass modern auth.
- **Auto-sending agents** are scary in regulated environments — one wrong tool call and you've sent an email "as you" that you never wrote.

**`mcp-server-outlook` fixes all three:**

- **Local process per tenant, multi-profile** — run one MCP entry per customer / mailbox; tokens are namespaced.
- **Microsoft Graph for full attribution** — drafts and reads carry the signed-in user's identity in the audit log.
- **Drafts only, send is human-only** — there is no `send_email` tool, anywhere. The agent's reach ends at "draft saved".

Concretely, the agent gets these tools:

| Tool | What the agent does | What ends up in Outlook |
|---|---|---|
| `ol_email_search`, `ol_email_list_unread`, `ol_email_read`, `ol_email_get_attachment` | finds and reads inbox, downloads attachments | nothing changes |
| `ol_calendar_search`, `ol_calendar_list_events` | reads calendar | nothing changes |
| `ol_status` | shows pending drafts created by this profile | nothing changes |
| *(v0.2)* `ol_email_create_draft`, `ol_email_update_draft` | creates drafts in your Drafts folder | a draft appears — **you** review and click Send |
| `ol_calendar_create_event_draft`, `ol_calendar_update_event_draft` | creates or edits an event **without attendees**, keeps the planned ones aside | an event without attendees sits on your calendar; nobody is invited |
| `ol_calendar_send_invitations`, `ol_calendar_update_meeting`, `ol_calendar_cancel_event` *(only with `OUTLOOK_ALLOW_INVITATIONS=true`)* | sends, updates or cancels a meeting it created, after you approve | invitations, updates or cancellations go to the attendees |

Every action is attributed to the human who signed in once via Microsoft's standard Device Code login. No service-account "robot" identity. **The default install does not request `Mail.Send`**, and registers no tool that could send: there is no `ol_email_send_draft` to call. At a *first* sign-in the consent prompt does not include "this app can send mail as you", which is the line tenant admins (and your auditor) actually care about. Sending is opt-in via `OUTLOOK_ALLOW_SEND=true` (v0.3+) — see [Sending: opt-in](#sending-opt-in-via-outlook_allow_send) — and even when enabled, the agent never auto-sends; the human reviews each draft before any send tool call.

One boundary to be precise about, because it is easy to assume otherwise: these flags govern **what this server asks for and what it exposes**, not the scope of a consent that has already been granted. See [What the flags do and do not control](#what-the-flags-do-and-do-not-control).

### What the flags do and do not control

`OUTLOOK_ALLOW_SEND`, `OUTLOOK_ALLOW_SHARED_MAILBOXES` and `OUTLOOK_ALLOW_GROUP_MAILBOXES` control three things, and there is a fourth they cannot.

They **do** control:

- **Which tools exist.** With `OUTLOOK_ALLOW_SEND=false` there is no `ol_email_send_draft` tool registered, so nothing — no agent, no prompt injection, no mistake — can send. This is the guarantee that holds unconditionally, and it is the one the never-auto-send rule actually rests on.
- **Which scopes are requested.** The `scope` sent to Microsoft Identity, on the device-code request and on every token refresh, is the computed, gated list — never `.default`. Pinned by `tests/unit/auth/test_requested_scopes_on_the_wire.py`.
- **What a first consent prompt shows.** A user or tenant that has not yet consented to this app sees only the requested scopes.

They **cannot** control:

- **What an already-consented token carries.** Microsoft Entra issues every scope recorded as consented for the app registration on that resource, regardless of the narrower set a request names. If any earlier sign-in — yours, a colleague's, or a tenant-wide admin consent — approved `Mail.Send`, then later tokens carry `Mail.Send` in their `scp` claim even with `OUTLOOK_ALLOW_SEND=false`. This is Entra behaviour; no OAuth client can opt out of it.

So a wide `scp` claim on your token is not a bug in this server, and it does not mean the server can send: the tool is not there. What it does mean is that the *credential* is broader than your configuration.

`ol_login_status` reports the gap when there is one, as `granted_scopes_not_requested`. To actually withhold a scope you have to act on the grant, not on the request:

- **Revoke the application's consent** in Entra (Enterprise applications → mcp-server-outlook → Permissions), then sign in again. The next consent prompt covers only what the flags request.
- **Or point `OUTLOOK_CLIENT_ID` at your own app registration** whose permission list contains only what you want. Nothing broader can then be consented to in the first place.

## Installation

```bash
pip install mcp-server-outlook
# or, with uv (recommended):
uv tool install mcp-server-outlook
# or, on the fly without installing globally:
uvx mcp-server-outlook --help
```

Requires Python 3.11+. Works on Linux, macOS, Windows.

## Quickstart

### 1. Sign in once (out of band)

```bash
uvx mcp-server-outlook login
```

Output looks like:

```text
Sign in to mcp-server-outlook via the Device Code flow:
Open the URL in a browser and type the code.

     URL:   https://login.microsoft.com/device
     Code:  D2LKUY4AV

Waiting for sign-in...
```

Open the URL in any browser, type the code, sign in with your M365 account. Your refresh token is cached locally — see [Token storage](#token-storage). The MCP server itself never blocks for human interaction afterwards.

> Prefer to log in **inside the MCP client** without leaving your agent's chat? Use the [Login from an MCP client](#login-from-an-mcp-client) flow below — same end result, no separate terminal needed.

### 2. Wire it into Claude Code

In your project's `.mcp.json`:

```json
{
  "mcpServers": {
    "outlook": {
      "command": "uvx",
      "args": ["mcp-server-outlook"]
    }
  }
}
```

Restart Claude Code. The agent now has the `ol_*` read tools available — **read-only by default**.

### 3. Try it

```text
You:    What unread mails do I have today that look actionable?
Agent:  [calls ol_email_list_unread → reads recent ones with ol_email_read]
        Three threads need a reply:
        - Anna (XMV) — asking about your availability for a Friday call
        - Markus (Customer Y) — needs sign-off on the SLA addendum
        - Calendar Bot — confirms tomorrow's standup at 10:00

You:    Read Anna's mail and check my Friday calendar.
Agent:  [calls ol_email_read + ol_calendar_list_events]
        Anna proposes Fri 14:00–15:00. You have a hard conflict 14:30–15:30
        with the Customer Y review. Suggest 13:00 or after 16:00.
```

In v0.2, draft tools become available so the agent can write the reply email or the counter-proposal event for you. **You always click Send.**

## What it can do, in detail

### Read tools (always available)

| Tool | Purpose |
|---|---|
| `ol_email_search(query, folder?, from?, modified_after?, has_attachment?)` | Free-text search over the user's mailbox using Microsoft Graph `$search`. Returns hits with id, subject, from, received-at, snippet, web URL. |
| `ol_email_list_unread(folder="Inbox", limit=50)` | Unread mails in the named folder, newest first. |
| `ol_email_read(id, include_attachments=False)` | Full body (text + html) + headers + attachments-list for a single mail. |
| `ol_email_get_attachment(message_id, attachment_id, save_dir?, filename?, overwrite=False)` | Downloads one **file** attachment to a local file. Returns its `path` + metadata (`name`, `content_type`, `size` = bytes written, `graph_size` = Graph's stored size, `is_inline`). Get the `attachment_id` from `ol_email_read(include_attachments=True)`. `save_dir` defaults to a fresh temp directory; the on-disk filename is sanitised so a hostile sender-chosen name can't escape it; `overwrite=False` refuses to clobber. Embedded-item and cloud-reference attachments are rejected (no bytes to download). |
| `ol_calendar_search(query, calendar?, from_date?, to_date?)` | Events matching a free-text query. |
| `ol_calendar_list_events(from_date, to_date, calendar="primary")` | Events in a date range with attendees and location. |
| `ol_status()` | Pending drafts created by this MCP profile (empty in v0.1; populated once draft tools land in v0.2). |

### Reading a Microsoft 365 group mailbox

A group mailbox is **not** a shared mailbox. Exchange refuses the `/users/{upn}/`
path for one outright (`ErrorGroupIsUsedInNonGroupURI`), so it gets its own
opt-in and its own address form:

```jsonc
"env": {
  "OUTLOOK_ALLOW_DRAFTS": "false",
  "OUTLOOK_ALLOW_GROUP_MAILBOXES": "true"   // adds Group-Conversation.Read.All
}
```

```python
ol_email_search("verify", mailbox="group:cdf5cd73-94c4-4c56-bdd1-0467dba73667")
ol_email_read(thread_id,  mailbox="group:cdf5cd73-94c4-4c56-bdd1-0467dba73667")
```

Four things to know:

- **The group id is required, not its address.** Resolving an address to an id
  needs a directory-read permission this server deliberately does not request.
  Find the id in the Microsoft 365 admin center, or via
  `GET /me/memberOf/microsoft.graph.group`.
- **Search is subject-level.** Graph has no `$search` over group conversations,
  so `topic` / `preview` / sender names are matched client-side. Bodies are not
  searched.
- **`id` is a conversation-thread id.** `ol_email_read` accepts it with the same
  `mailbox=` value and additionally returns `posts`, since a thread can hold
  several.
- **`to` and `to_address` work for plus addresses.** The delivered recipient is
  recovered from the MAPI property `PidTagDisplayTo` — the only place it
  survives on a group post. Being a *display* field, it holds the display name
  when the address resolves to a directory object, and the raw address when it
  does not (which is every `box+case@example.com` form). That makes
  `to_address=` a dependable filter for plus-addressed conventions, and not a
  general recipient filter.

Group access is **read-only**; write paths refuse a `group:` mailbox before
reaching Graph.

### Write tools — **deferred to v0.2** (opt-in via `OUTLOOK_ALLOW_DRAFTS=true`)

| Tool | Purpose |
|---|---|
| `ol_email_create_draft(to, subject, body, in_reply_to?, cc?, bcc?, attachments?)` | Creates a draft in the user's Drafts folder. Returns `draft_id` + `web_url`. |
| `ol_email_update_draft(draft_id, …)` | Updates a draft created by this profile. |
| `ol_email_list_drafts(profile_only=True)` | Lists drafts created by this profile. |
| `ol_email_discard_draft(draft_id)` | Deletes a draft created by this profile. |
| `ol_calendar_create_event_draft(subject, start, end, time_zone?, attendees?, optional_attendees?, resource_attendees?, online_meeting?, body?, location?)` | Creates the event **without attendees**, so nobody is invited; the planned attendees are kept by this server and returned. `online_meeting=true` makes it a Teams meeting. See [Calendar invitations](#calendar-invitations-opt-in-via-outlook_allow_invitations). |
| `ol_calendar_update_event_draft(event_id, …)` | Edits an event whose invitations have not been sent. Reaches nobody. |
| `ol_calendar_discard_event_draft(event_id)` | Removes an event created by this profile. Refuses one that has attendees, because deleting a meeting sends a cancellation. |

### Explicitly NOT exposed (by design)

- Autonomous sending of any kind. Mail goes out only through `ol_email_send_draft` (`OUTLOOK_ALLOW_SEND=true`), meeting mail only through the three invitation tools (`OUTLOOK_ALLOW_INVITATIONS=true`), each called with the id of an item this profile created.
- `delete_email` / `archive_email` — read-only on inbox; user manages their own mailbox state.
- Bulk operations on mails the user did not author or did not create as drafts via this MCP — defensive against fat-finger mass changes.

### Authentication

- **OAuth 2.0 Device Code flow** against Microsoft Identity (default). You sign in once; the refresh token is cached locally and silently renewed (~60–90 days until full re-login).
- **Bring-your-own-app or use ours.** XMV publishes a multi-tenant Entra app registration that's baked in as the default — same pattern as Azure CLI / GitHub CLI. Tenants with strict app-allowlisting can override via `OUTLOOK_CLIENT_ID` and `OUTLOOK_TENANT_ID` env vars.
- **Token storage** is auto-detected at first use: OS keyring (macOS Keychain / Windows Credential Locker / Linux Secret Service) when available, mode-0600 plain JSON file as fallback (same convention as `gh auth`, `aws configure`). Optional encryption with `OUTLOOK_TOKEN_PASSPHRASE` for paranoid setups or CI.
- **Multi-customer / multi-tenant**: separate `OUTLOOK_PROFILE` per tenant, each with its own token cache.

#### Supported account types

Both **Microsoft 365 work / school accounts** AND **personal Microsoft accounts** (outlook.com / hotmail.com / live.com / msn.com) are supported. The sign-in flow takes an explicit `account_type` choice:

- **CLI:** `mcp-server-outlook login --account-type {personal|work_or_school}` — required unless `OUTLOOK_TENANT_ID` is set as a power-user override.
- **MCP tool:** `ol_login_begin(account_type=...)` — the tool description tells the agent to ask the user. Calling without `account_type` returns a structured `LoginAccountTypeRequiredError` with the elicit-the-user instruction.

Internally, `"personal"` routes via Microsoft Identity's `/consumers` authority (Device Code landing page `https://www.microsoft.com/link`); `"work_or_school"` routes via `/organizations` (landing page `https://login.microsoft.com/device`). The previous default `/common` is intentionally avoided — it returns the work/school landing page even for personal-capable apps, which then rejects personal MSA sign-ins.

Most tool surface is identical across the two account types — `/me/messages`, `/me/events`, `/me/mailFolders/...` work everywhere. One platform-level difference:

| Feature | Work / school | Personal |
|---|---|---|
| Mail + Calendar read / search / draft / send | ✅ | ✅ |
| `ol_email_delete` (incl. permanentDelete) | ✅ | ✅ |
| `mailbox=` parameter on email tools (shared mailbox via FullAccess-Delegate) | ✅ (with `OUTLOOK_ALLOW_SHARED_MAILBOXES=true`) | ❌ — Microsoft doesn't expose shared mailboxes on consumer identities |
| `mailbox="group:<id>"` on email read tools (Microsoft 365 group conversations) | ✅ (with `OUTLOOK_ALLOW_GROUP_MAILBOXES=true`) | ❌ — group mailboxes are a work/school construct |

When a personal-account agent calls a tool with a non-None `mailbox=`, the MCP server refuses client-side with a clear message instead of letting Microsoft return a confusing 403.

#### Required Microsoft Graph scopes (delegated)

- `Mail.Read` — read inbox + folders
- `Mail.ReadWrite` — create / update / discard drafts (v0.2)
- `Mail.Send` — send a draft (v0.3+). Only requested when `OUTLOOK_ALLOW_SEND=true` is set. The default install never requests this scope; the consent screen stays drafts-only.
- `Calendars.Read` — read events
- `Calendars.ReadWrite` — create / update / discard events; with `OUTLOOK_ALLOW_INVITATIONS=true` also send, update and cancel meeting invitations (Graph needs no other scope for meeting mail)
- `User.Read` — basic profile (signed-in user identification)
- `offline_access` — refresh tokens

**The default install never requests `Mail.Send`.** Sending is opt-in via `OUTLOOK_ALLOW_SEND=true` (v0.3+); see the section below. Even with the opt-in active, the agent never auto-sends — every send requires an explicit `ol_email_send_draft(draft_id)` tool call referencing a draft the human has already reviewed in Outlook.

#### Sending: opt-in via `OUTLOOK_ALLOW_SEND`

For agent-driven workflows that close the loop ("draft, review, send" all in one MCP session), v0.3 adds an opt-in send tool. To enable it:

```json
{
  "mcpServers": {
    "outlook": {
      "command": "uvx",
      "args": ["mcp-server-outlook"],
      "env": {
        "OUTLOOK_ALLOW_DRAFTS": "true",
        "OUTLOOK_ALLOW_SEND": "true"
      }
    }
  }
}
```

What this changes:

1. The next `mcp-server-outlook login` request additionally asks for `Mail.Send` consent. Microsoft's consent screen will explicitly include "send mail as you" — you have to click Approve.
2. The MCP server registers an additional tool: `ol_email_send_draft(draft_id)`. It refuses to send any draft that's not in the per-profile registry (i.e. only sends drafts the agent itself created), refuses a draft without recipients, and returns `sent_to` (to / cc / bcc) read from the draft just before sending.
3. **Still no autonomous send.** The agent must explicitly call `ol_email_send_draft(draft_id)` with a specific draft id. Human-in-the-loop on every send: the user reviews the draft body and recipients in Outlook between `ol_email_create_draft` and `ol_email_send_draft`.

If you're unsure whether you want this, leave the flag out. The default drafts-only mode is sufficient for the most common operator workflows.

#### Calendar invitations: opt-in via `OUTLOOK_ALLOW_INVITATIONS`

Microsoft Graph sends invitations the moment an event with attendees exists in the organiser's calendar, and that cannot be switched off (`responseRequested=false` does not stop it). So this server keeps "created" and "sent" apart:

1. `ol_calendar_create_event_draft` creates the event **without attendees** and keeps the planned required, optional and resource attendees in `~/.cache/outlook-mcp/<profile>/event_invitations.json`. With `online_meeting=true` the Teams meeting and its join link are created straight away.
2. You review subject, time, body and the returned `planned_attendees`. `ol_calendar_update_event_draft` changes any of them and still reaches nobody.
3. `ol_calendar_send_invitations(event_id)` adds the planned attendees in a single PATCH. That is the moment Graph sends the meeting requests.
4. `ol_calendar_update_meeting` changes a sent meeting (Graph sends updates; added attendees get an invitation, removed ones a cancellation). `ol_calendar_cancel_event` cancels with a comment when there are attendees, and deletes plainly when there are none.

Enable it next to the drafts flag:

```json
"env": {
  "OUTLOOK_ALLOW_DRAFTS": "true",
  "OUTLOOK_ALLOW_SEND": "false",
  "OUTLOOK_ALLOW_INVITATIONS": "true"
}
```

- **No new consent.** Meeting mail goes out under `Calendars.ReadWrite`, which every install already requests. `Mail.Send` is not needed and the flag does not request it.
- **Independent of `OUTLOOK_ALLOW_SEND`.** Allowing meeting requests does not allow arbitrary mail, and the reverse.
- **Requires `OUTLOOK_ALLOW_DRAFTS=true`**; the server refuses to start otherwise.
- **Only events this profile created**, and every tool reads the event's attendees from Graph before acting, so a meeting that was sent from Outlook is never sent twice or deleted silently.
- Body changes on a Teams meeting are refused: the join information lives in the body and overwriting it disables the meeting. Edit the text in Outlook.
- Every sending tool tells the agent that it reaches other people and needs your approval of recipients and content, and returns whom it reached.

Without the flag, an event created by this server stays a plain appointment; add the attendees in Outlook and send from there. The full reasoning, with what Graph does for each call, is in [`docs/proposals/0005-calendar-invitations.md`](docs/proposals/0005-calendar-invitations.md).

#### Service-principal mode (unattended automation)

For CI / scheduled jobs where no human is in the loop, run with `OUTLOOK_AUTH_MODE=service-principal` (or just set `OUTLOOK_CLIENT_SECRET` — auto-detected). Required env vars: `OUTLOOK_CLIENT_ID`, `OUTLOOK_CLIENT_SECRET`, `OUTLOOK_TENANT_ID`. The app registration must have **Application** Microsoft Graph permissions with admin consent recorded.

Tradeoff: every action is attributed to the *application* principal, NOT a real user. The compliance-friendly default stays delegated user auth — only switch when no human is in the loop.

### Login from an MCP client

Two MCP tools — `ol_login_begin` and `ol_login_status` — let an agent drive the OAuth Device Code flow without leaving the chat. This is the recommended path for any client where shelling out to a terminal is awkward (web UIs, mobile, locked-down sandboxes). The CLI `mcp-server-outlook login` path stays — same token cache, fully interoperable. Use whichever fits the moment.

**The two tools:**

| Tool | What it does |
|---|---|
| `ol_login_begin(force=False)` | Initiates the Device Code flow, returns `user_code` + `verification_url`, polls Microsoft Identity in the background, blocks until terminal (success / expired / failed). Streams progress notifications during the wait when the client supports them. Idempotent: a non-expired pending session for the profile is joined, not duplicated. `force=True` cancels any in-flight session and starts fresh. |
| `ol_login_status()` | Returns one of three states: `signed_in` (a usable token exists for this profile, regardless of how it got there — CLI login hours ago, tool login just now), `pending` (a Device Code flow is in flight; response carries `user_code` + `verification_url` so the agent can re-display the prompt), or `none` (no token, no flow — call `ol_login_begin`). Read-only. |

**Crucial property of `ol_login_status`:** it actively probes the token store. A user who logged in via the CLI three days ago shows as `signed_in`, NOT `none`. The two paths don't fight; they cooperate via the shared token cache.

**Typical flow as the agent sees it:**

```text
You:    Help me triage my unread mail.
Agent:  [ol_login_status() → "none"]
        I need to sign in to your Microsoft 365 account first.
        [ol_login_begin() → returns pending session]
        ABCD-EFGH

        https://login.microsoftonline.com/common/oauth2/deviceauth

        Tap-and-hold the code to copy, then click the link.
        I'm waiting…
You:    [signs in in browser]
Agent:  [ol_login_begin() returns success]
        Signed in as anna@xmv.de.
        [ol_email_list_unread() → ...]
        You have 3 unread mails. The first is from …
```

**Pending sessions are in-process state.** If the MCP server restarts before the user completes the Device Code prompt (Claude Code session ends, container redeployed, …), the in-flight session is lost. The agent calls `ol_login_begin` again — the Microsoft side cleans up the abandoned device code automatically. Persisting pending sessions to disk is non-trivial (the asyncio polling task can't be serialised; resuming from a fresh process would need to start a new poll against the original device code) and is deferred to a later release. In practice this rarely matters — Device Code flows take 30–60 seconds when the user is active.

**No `ol_logout` MCP tool.** Logout stays CLI-only (`mcp-server-outlook logout --profile <name>`). An agent proactively logging users out is a footgun — the kind of "agent decided to be helpful" surprise that causes incident reports. Human-initiated logout is the expected path.

**File-lock caveat (rare).** If you run the CLI `mcp-server-outlook login --profile foo` *concurrently* with `ol_login_begin(profile="foo")` from a running MCP server, the two writes to the token cache file are not protected by a file lock at the library level. The result on collision is "last writer wins" — typically harmless because both paths produce a valid token, just one of them ends up on disk. If you care about strict correctness here, run only one of the two paths at a time.

### Safety model

Eight layers of "don't accidentally do something irreversible":

1. **Your MCP client (Claude Code) prompts before each tool call by default.** Read tools are flagged read-only; draft tools are flagged "creates draft (no send)"; send + delete tools are flagged destructive — you see the difference at the prompt.
2. **Drafts opt-in via env (v0.2).** Without `OUTLOOK_ALLOW_DRAFTS=true`, the draft-creation tools aren't even registered. The agent literally can't draft.
3. **Send opt-in via a separate env (v0.3).** Without `OUTLOOK_ALLOW_SEND=true`, the send tool is not registered AND `Mail.Send` is not in the OAuth scope request. The default consent screen stays drafts-only.
4. **Shared-mailbox opt-in via a separate env (v0.5).** Without `OUTLOOK_ALLOW_SHARED_MAILBOXES=true`, the email tools' `mailbox` parameter is refused with a clear error AND `Mail.ReadWrite.Shared` is not in the OAuth scope request. Default-install agents can only see / modify the signed-in user's mailbox.
5. **Group-mailbox opt-in via a separate env.** Without `OUTLOOK_ALLOW_GROUP_MAILBOXES=true`, `mailbox="group:<id>"` is refused AND `Group-Conversation.Read.All` is not in the OAuth scope request. Deliberately separate from the shared-mailbox flag: opting into one Sekretariats-Postfach should not also grant reading conversations across every group you belong to. Group access is read-only — write paths refuse it before reaching Graph.
6. **Invitations opt-in via a separate env.** Without `OUTLOOK_ALLOW_INVITATIONS=true`, no tool can put attendees on an event, so no meeting request, update or cancellation can be sent. Adds no scope.
7. **Delete opt-in via a separate env (v0.5).** Without `OUTLOOK_ALLOW_DELETE=true`, `ol_email_delete` is not registered. Independent of the drafts/send chain — enabling drafts doesn't enable delete and vice versa.
8. **Never autonomous send.** Even with the send, invitation and delete opt-ins active, the agent must explicitly call `ol_email_send_draft(draft_id)`, `ol_calendar_send_invitations(event_id)` / `ol_calendar_update_meeting` / `ol_calendar_cancel_event`, or `ol_email_delete(message_id)` with the specific id. There is no path where an agent's tool call results in a sent email, a sent invitation or a deleted message without the human first being able to review the target: in Outlook, and for an invitation in the `planned_attendees` the create tool returned.

The threat model is "your local OS account is trusted" — same as `~/.ssh/id_rsa`, `gh` tokens, `aws` config. The tool isn't designed to defend against host compromise; it's designed to keep audit trails honest under normal use.

## Roadmap

| Version | Status | Theme | Highlights |
|---|---|---|---|
| **v0.1** | 🛠️ in progress | Read-only inbox + calendar | The six `ol_*` read tools, three-layer test harness, Trusted-Publisher PyPI release pipeline, branch-protected `main`. |
| **v0.2** | 📋 planned | Drafts | `ol_email_create_draft` / `ol_email_update_draft` / `ol_email_list_drafts` / `ol_email_discard_draft`, `ol_calendar_create_event_draft` / `ol_calendar_discard_event_draft`, attachment access, per-profile draft registry. |
| **v1.0** | 🎯 stability lock-in | "API stable, production-tested" | After v0.x has been used in real customer environments for ~3–6 months without breaking changes. |

The full ticket-by-ticket plan lives at the [issues page](https://github.com/XMV-Solutions-GmbH/outlook-mcp/issues).

## Multi-profile pattern

For consultancy workflows with multiple Microsoft 365 tenants, give each its own profile so the token caches don't collide:

```json
{
  "mcpServers": {
    "outlook-acme": {
      "command": "uvx",
      "args": ["mcp-server-outlook"],
      "env": { "OUTLOOK_PROFILE": "acme" }
    },
    "outlook-globex": {
      "command": "uvx",
      "args": ["mcp-server-outlook"],
      "env": { "OUTLOOK_PROFILE": "globex" }
    }
  }
}
```

Sign each one in separately:

```bash
uvx mcp-server-outlook login --profile acme
uvx mcp-server-outlook login --profile globex
```

Tools appear in Claude as `mcp__outlook-acme__ol_email_search` etc. Cross-tenant accidents don't happen because the tokens are namespaced.

## BYO Entra app registration

Tenants with strict app-allowlisting can override the bundled multi-tenant default:

```json
{
  "mcpServers": {
    "outlook": {
      "command": "uvx",
      "args": ["mcp-server-outlook"],
      "env": {
        "OUTLOOK_TENANT_ID": "<your-tenant-guid>",
        "OUTLOOK_CLIENT_ID": "<your-app-registration-guid>"
      }
    }
  }
}
```

The app registration must be: multi-tenant or single-tenant, public client (no secret), Device Code flow allowed, with delegated permissions `Mail.Read`, `Mail.ReadWrite`, `Calendars.Read`, `Calendars.ReadWrite`, `User.Read`, `offline_access`. Optionally add `Mail.Send` if you intend to enable `OUTLOOK_ALLOW_SEND=true` for an opt-in send tool — the runtime auth flow only requests this scope when that env var is truthy.

## Token storage

Three backends, auto-detected at first use:

| Tier | Backend | When | Setup |
|---|---|---|---|
| 1 | OS keyring | macOS Keychain / Windows Credential Locker / Linux with Secret Service | none |
| 2 | Plain file `~/.cache/outlook-mcp/<profile>/token.json` mode 0600 | Headless Linux default | none |
| 3 | Encrypted file (Fernet, Scrypt KDF) | When `OUTLOOK_TOKEN_PASSPHRASE` is set | env var |

Force a specific backend with `OUTLOOK_TOKEN_STORE=keyring|file|encrypted-file`.

## Troubleshooting

### "No usable credentials"

The cached token expired (refresh tokens last ~60–90 days) or never existed. Run:

```bash
uvx mcp-server-outlook login --profile <name>
```

### Linux: keyring fails / "Secret Service unavailable"

The plain-file backend kicks in automatically — no action needed. If you'd rather have encryption at rest:

```bash
export OUTLOOK_TOKEN_PASSPHRASE='<some-strong-passphrase>'
uvx mcp-server-outlook login --profile <name>
```

## Development

```bash
git clone https://github.com/XMV-Solutions-GmbH/outlook-mcp.git
cd outlook-mcp
uv sync --extra dev

# Unit + integration (no real Microsoft Graph), with coverage reporting
./tests/run_tests.sh

# Harness (real Microsoft 365 sandbox; requires harness-profile login)
./tests/run_tests.sh harness
```

The invitation flow sends real meeting mail, so it has no automated harness. `scripts/live_check_invitations.py` checks it by hand against your own calendar: one attendee (`--attendee`, a colleague in your own mail domain), one fixed subject, a confirmation prompt, and a clean-up that withdraws whatever it created. Read its docstring before running it.

| Document | What's in it |
|---|---|
| [`docs/app-concept.md`](https://github.com/XMV-Solutions-GmbH/outlook-mcp/blob/main/docs/app-concept.md) | Vision, MVP scope, MCP tool surface, auth, safety model |
| [`docs/testconcept.md`](https://github.com/XMV-Solutions-GmbH/outlook-mcp/blob/main/docs/testconcept.md) | Three-layer test strategy (unit / integration / harness) |
| [`ENGINEERING_PRINCIPLES.md`](https://github.com/XMV-Solutions-GmbH/outlook-mcp/blob/main/ENGINEERING_PRINCIPLES.md) | Project-agnostic engineering baseline |
| [`CLAUDE.md`](https://github.com/XMV-Solutions-GmbH/outlook-mcp/blob/main/CLAUDE.md) | Project-specific overrides |

## Sister project

- [`mcp-server-sharepoint`](https://github.com/XMV-Solutions-GmbH/sharepoint-mcp) — same authorship pattern, audit-preserving SharePoint document edits with checkout/checkin.

## Contributing

Contributions are welcome. Please read [CONTRIBUTING.md](https://github.com/XMV-Solutions-GmbH/outlook-mcp/blob/main/CONTRIBUTING.md) and the [Code of Conduct](https://github.com/XMV-Solutions-GmbH/outlook-mcp/blob/main/CODE_OF_CONDUCT.md) first.

Bug reports and feature requests go to [GitHub Issues](https://github.com/XMV-Solutions-GmbH/outlook-mcp/issues).

## Licence

Dual-licensed under either of:

- Apache License, Version 2.0 ([LICENSE-APACHE](https://github.com/XMV-Solutions-GmbH/outlook-mcp/blob/main/LICENSE-APACHE) or <http://www.apache.org/licenses/LICENSE-2.0>)
- MIT licence ([LICENSE-MIT](https://github.com/XMV-Solutions-GmbH/outlook-mcp/blob/main/LICENSE-MIT) or <http://opensource.org/licenses/MIT>)

at your option.

Unless you explicitly state otherwise, any contribution intentionally submitted for inclusion in this project by you, as defined in the Apache-2.0 license, shall be dual licensed as above, without any additional terms or conditions.

## Contact

- **Organisation**: XMV Solutions GmbH
- **Email**: <oss@xmv.de>
- **Website**: <https://xmv.de/en/oss/>
- **GitHub**: [@XMV-Solutions-GmbH](https://github.com/XMV-Solutions-GmbH)
