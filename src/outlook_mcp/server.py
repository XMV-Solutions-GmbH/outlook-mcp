# SPDX-License-Identifier: MIT OR Apache-2.0
# SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
# SPDX-FileContributor: David Koller <david.koller@xmv.de>
"""MCP server: registers the `ol_*` tools with the high-level server and runs on stdio.

Uses the ``mcp`` SDK's high-level ``MCPServer`` (the FastMCP successor,
importable from ``mcp.server`` since ``mcp`` 2.x). The decorator surface
(``@server.tool(...)``), ``list_tools()`` and ``run()`` are the same shape
FastMCP exposed, so the registration logic below is unchanged bar the
import and the type name. See ``docs/proposals/0001-mcp-2x-server-api.md``
for the migration decision.

Each tool is wrapped with explicit `ToolAnnotations` so MCP clients
(notably Claude Code's permission system) can render the right
prompt — read-only tools get a different treatment from draft-creating
ones. The annotations are part of our security story: if we lie
here, the client can't make sensible safety decisions.

**Read-only by default.** Draft tools register only with
`OUTLOOK_ALLOW_DRAFTS=true`.

**Sending is opt-in, per kind, and never autonomous.** Mail goes out
only through `ol_email_send_draft` (`OUTLOOK_ALLOW_SEND=true`), meeting
mail only through `ol_calendar_send_invitations`,
`ol_calendar_update_meeting` and `ol_calendar_cancel_event`
(`OUTLOOK_ALLOW_INVITATIONS=true`). Each needs an explicit call naming
an item this profile created, its description tells the agent that it
reaches other people and needs the operator's approval of recipients
and content, and it returns whom it reached. No other tool reaches
anybody: in particular `ol_calendar_create_event_draft` never puts
attendees on an event, because Graph would send the invitations at
once.
"""

from __future__ import annotations

import os
import sys
from typing import Any, cast

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool
from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase, FuncMetadata
from mcp.types import ToolAnnotations
from pydantic import ConfigDict

from outlook_mcp.auth import get_token, is_personal_account
from outlook_mcp.auth.flow import (
    ALLOW_DRAFTS_ENV as _AUTH_FLOW_ALLOW_DRAFTS_ENV,
)
from outlook_mcp.auth.flow import (
    OutlookConsentNotConfiguredError,
    validate_consent_config,
)
from outlook_mcp.tools._common import is_group_mailbox
from outlook_mcp.tools.calendar_cancel_event import cancel_event as _do_calendar_cancel_event
from outlook_mcp.tools.calendar_create_event_draft import (
    create_event_draft as _do_calendar_create_event_draft,
)
from outlook_mcp.tools.calendar_discard_event_draft import (
    discard_event_draft as _do_calendar_discard_event_draft,
)
from outlook_mcp.tools.calendar_list_events import list_events as _do_calendar_list_events
from outlook_mcp.tools.calendar_search import search as _do_calendar_search
from outlook_mcp.tools.calendar_send_invitations import (
    send_invitations as _do_calendar_send_invitations,
)
from outlook_mcp.tools.calendar_update_event import (
    update_event_draft as _do_calendar_update_event_draft,
)
from outlook_mcp.tools.calendar_update_event import (
    update_meeting as _do_calendar_update_meeting,
)
from outlook_mcp.tools.email_create_draft import create_draft as _do_email_create_draft
from outlook_mcp.tools.email_delete import delete_message as _do_email_delete
from outlook_mcp.tools.email_discard_draft import discard_draft as _do_email_discard_draft
from outlook_mcp.tools.email_get_attachment import get_attachment as _do_email_get_attachment
from outlook_mcp.tools.email_list_drafts import list_drafts as _do_email_list_drafts
from outlook_mcp.tools.email_list_unread import list_unread as _do_email_list_unread
from outlook_mcp.tools.email_read import read_email as _do_email_read
from outlook_mcp.tools.email_search import search as _do_email_search
from outlook_mcp.tools.email_send_draft import send_draft as _do_email_send_draft
from outlook_mcp.tools.email_update_draft import update_draft as _do_email_update_draft
from outlook_mcp.tools.login_begin import login_begin as _do_login_begin
from outlook_mcp.tools.login_status import login_status as _do_login_status
from outlook_mcp.tools.status import status as _do_status

PROFILE_ENV = "OUTLOOK_PROFILE"
DEFAULT_PROFILE = "default"
# Re-exported here for backwards-compat with v0.3.x importers.
ALLOW_DRAFTS_ENV = _AUTH_FLOW_ALLOW_DRAFTS_ENV

# Opening sentence of every tool description that reaches other people.
# Kept in one place so all of them say the same thing; a unit test pins
# that each sending tool starts with it.
_REACHES_OTHERS = (
    "REACHES OTHER PEOPLE: this call sends mail from the signed-in user's "
    "account to other people. Call it only after the operator has "
    "approved the recipients and the content in this conversation, and "
    "report afterwards whom it was sent to. "
)


def _get_profile() -> str:
    return os.environ.get(PROFILE_ENV, DEFAULT_PROFILE)


def drafts_enabled() -> bool:
    """True iff `OUTLOOK_ALLOW_DRAFTS` is set to exactly `"true"`.

    Strict parser since v0.4 — raises `OutlookConsentNotConfiguredError`
    if the env var is unset, empty, or has a value other than `true`
    or `false`. There is no implicit default; the operator must
    consciously decide. See issue #37 for the user-side rationale.
    """
    return validate_consent_config().drafts


def shared_mailboxes_enabled() -> bool:
    """True iff `OUTLOOK_ALLOW_SHARED_MAILBOXES=true`.

    Optional flag (v0.5, #45): unset/empty = False; existing installs
    keep their /me-only behaviour. When True, the email read tools
    accept an optional `mailbox` argument that routes calls to
    `/users/{upn}/...`, and the OAuth scope adds Mail.ReadWrite.Shared.
    """
    return validate_consent_config().shared_mailboxes


def delete_enabled() -> bool:
    """True iff `OUTLOOK_ALLOW_DELETE=true`.

    Optional flag (v0.5, #45): unset/empty = False. When True, the
    `ol_email_delete` tool is registered. Independent of the other
    three consent flags — an operator can enable delete on the
    signed-in mailbox without shared-mailbox access, or read shared
    mailboxes without enabling delete.
    """
    return validate_consent_config().delete


def group_mailboxes_enabled() -> bool:
    """True iff `OUTLOOK_ALLOW_GROUP_MAILBOXES=true`.

    Optional flag: unset/empty = False. When True, the email read tools
    accept `mailbox="group:<group-id>"`, routing to
    `/groups/{id}/threads`, and the OAuth scope adds
    Group-Conversation.Read.All.
    """
    return validate_consent_config().group_mailboxes


def _guard_mailbox(mailbox: str | None, *, profile: str, write: bool = False) -> None:
    """Refuse a non-None `mailbox` arg when it cannot work.

    A group mailbox (`group:<id>`) is checked first and separately: it
    is a different Graph surface with its own consent flag and its own
    scope, so an operator who enabled shared mailboxes has NOT thereby
    enabled group access. Neither flag implies the other.

    For the shared-mailbox form, two distinct reasons to reject:

    1. **XMV policy**: `OUTLOOK_ALLOW_SHARED_MAILBOXES` is not enabled
       in the operator's `.mcp.json`. This is a config decision — the
       operator can flip the flag if they want shared-mailbox access.

    2. **Microsoft platform restriction**: the signed-in account is a
       personal Microsoft account (outlook.com / hotmail.com / live.com).
       Personal MSAs have no FullAccess-Delegate semantic — Exchange's
       `Add-MailboxPermission` is an Exchange-Online-only construct, not
       a Microsoft-Identity-platform one. Even if the operator opted
       into shared mailboxes, Microsoft would 403 every `/users/{upn}/`
       call from a consumer token. We refuse client-side with a clearer
       message that names the actual constraint.

    Checked in that order so the operator's own config decision (case 1)
    wins regardless of account type, and the platform-restriction
    message (case 2) only surfaces when XMV policy already permits the
    operation. Each tool wrapper calls this; the MCP schema still
    advertises the `mailbox` parameter, the guard runs at call-time.
    """
    if mailbox is None:
        return

    if is_group_mailbox(mailbox):
        if write:
            raise PermissionError(
                "Group mailboxes are read-only through this server. "
                "Group-Conversation.Read.All grants no write access, and a "
                "group conversation is shared by every member — deleting a "
                "post removes it for all of them. Use the group's own "
                "Outlook UI if that is genuinely intended.",
            )
        if not group_mailboxes_enabled():
            raise PermissionError(
                'Addressing a Microsoft 365 group (`mailbox="group:<id>"`) '
                "is only available when OUTLOOK_ALLOW_GROUP_MAILBOXES=true. "
                "Set the flag in your .mcp.json env block and re-sign-in to "
                "grant Group-Conversation.Read.All on the consent screen. "
                "Note this is a separate decision from "
                "OUTLOOK_ALLOW_SHARED_MAILBOXES: group mail is a different "
                "Graph surface, not a shared mailbox.",
            )
        # Group conversations are a work-or-school-only construct, so the
        # personal-account check below would be redundant: a consumer
        # token has no groups to read.
        return

    if not shared_mailboxes_enabled():
        raise PermissionError(
            "The `mailbox` parameter is only available when "
            "OUTLOOK_ALLOW_SHARED_MAILBOXES=true. Set the flag in your "
            ".mcp.json env block (and re-sign-in to grant "
            "Mail.ReadWrite.Shared on the consent screen) to enable "
            "shared-mailbox access.",
        )

    access_token = get_token(profile=profile)
    if is_personal_account(access_token):
        raise PermissionError(
            "The `mailbox` parameter targets another mailbox via Exchange "
            "Online's FullAccess-Delegate mechanism, which only exists for "
            "Microsoft 365 work or school accounts. The signed-in account "
            "is a personal Microsoft account (outlook.com / hotmail.com / "
            "live.com) and has no shared-mailbox concept. Sign in with a "
            "work or school account if you need to use this feature."
        )


def register_read_tools(mcp_instance: MCPServer) -> None:
    """Register the unconditionally-available read tools on `mcp_instance`."""

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Search Outlook Email",
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Search a mailbox via Microsoft Graph $search. Returns "
            "matching mails with id, subject, from, received-at, "
            "snippet, web URL, has-attachments. Read-only. Filter args: "
            "folder (well-known name like 'Inbox'/'Drafts' or folder id), "
            "from_address (sender email), to_address (delivered-to "
            "email), modified_after (ISO date), has_attachment (bool). "
            "`mailbox` (optional, default None) targets a shared mailbox "
            "via its UPN (e.g. 'sekretariat@xmv.de'). Only usable when "
            "OUTLOOK_ALLOW_SHARED_MAILBOXES=true; otherwise raises. The "
            "signed-in user must have FullAccess on the target mailbox "
            "(typically granted via Exchange Add-MailboxPermission).\n\n"
            "`mailbox='group:<group-id>'` searches a Microsoft 365 GROUP "
            "mailbox instead, gated on OUTLOOK_ALLOW_GROUP_MAILBOXES=true. "
            "Two behavioural differences to expect: matching is "
            "subject-level only (Graph has no $search over group "
            "conversations, so topic/preview/sender names are matched "
            "client-side — bodies are NOT searched), and `id` is a "
            "conversation-thread id, which ol_email_read accepts with the "
            "same `mailbox` value. The group id is required: an address "
            "cannot be resolved to an id without a directory-read "
            "permission this server does not request."
        ),
    )
    def ol_email_search(
        query: str,
        folder: str | None = None,
        from_address: str | None = None,
        modified_after: str | None = None,
        has_attachment: bool | None = None,
        limit: int = 25,
        mailbox: str | None = None,
        to_address: str | None = None,
    ) -> list[dict[str, Any]]:
        _guard_mailbox(mailbox, profile=_get_profile())
        return _do_email_search(
            query,
            folder=folder,
            from_address=from_address,
            modified_after=modified_after,
            has_attachment=has_attachment,
            limit=limit,
            mailbox=mailbox,
            to_address=to_address,
            profile=_get_profile(),
        )

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="List Unread Outlook Email",
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "List unread mails in `folder` (default 'Inbox'), newest "
            "first, up to `limit`. Returns each mail with id, subject, "
            "from, received-at, snippet, web URL, has-attachments. "
            "Read-only — does NOT mark any mail read; the user does that "
            "in Outlook. "
            "`mailbox` (optional, default None) targets a shared mailbox "
            "via its UPN. Only usable when "
            "OUTLOOK_ALLOW_SHARED_MAILBOXES=true; otherwise raises."
        ),
    )
    def ol_email_list_unread(
        folder: str = "Inbox",
        limit: int = 50,
        mailbox: str | None = None,
    ) -> list[dict[str, Any]]:
        _guard_mailbox(mailbox, profile=_get_profile())
        return _do_email_list_unread(
            folder=folder,
            limit=limit,
            mailbox=mailbox,
            profile=_get_profile(),
        )

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Read Outlook Email",
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Fetch a single mail by Graph id with full body (text + "
            "html), all headers (to/cc/bcc/from/replyTo/conversationId/"
            "internetMessageId), and attachment list. Read-only — does "
            "NOT mark the mail read. Pass `include_attachments=True` "
            "to include attachment metadata (id, name, content_type, "
            "size, is_inline); attachment bytes are NOT downloaded here "
            "— use ol_email_get_attachment to download a file attachment. "
            "`mailbox` (optional, default None) targets a shared mailbox "
            "via its UPN. Only usable when "
            "OUTLOOK_ALLOW_SHARED_MAILBOXES=true; otherwise raises."
        ),
    )
    def ol_email_read(
        message_id: str,
        include_attachments: bool = False,
        mailbox: str | None = None,
    ) -> dict[str, Any]:
        _guard_mailbox(mailbox, profile=_get_profile())
        return _do_email_read(
            message_id,
            include_attachments=include_attachments,
            mailbox=mailbox,
            profile=_get_profile(),
        )

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Download Outlook Email Attachment",
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Download a single file attachment of a mail to a local "
            "file and return its path + metadata. Read-only — does NOT "
            "mark the mail read. Give the `message_id` and the "
            "`attachment_id` (obtained from ol_email_read with "
            "include_attachments=True, which lists each attachment's "
            "id/name/content_type/size/is_inline). Returns {path, name, "
            "content_type, size, graph_size, attachment_id, message_id, "
            "mailbox, is_inline}: `size` is the bytes actually written, "
            "`graph_size` is Graph's stored size (they differ — Graph's "
            "includes encoding overhead). "
            "`save_dir` (optional): directory to write into — default is "
            "a fresh OS temp directory. `filename` (optional): override "
            "the on-disk name — default is the attachment's own name, "
            "sanitised to a bare filename. `overwrite` (default False): "
            "refuse to clobber an existing file unless True. "
            "Only FILE attachments can be downloaded; embedded Outlook "
            "items and reference (cloud-file) attachments raise — a "
            "reference attachment points at a OneDrive/SharePoint file, "
            "reachable via the SharePoint MCP server. "
            "`mailbox` (optional, default None) targets a shared mailbox "
            "via its UPN. Only usable when "
            "OUTLOOK_ALLOW_SHARED_MAILBOXES=true; otherwise raises."
        ),
    )
    def ol_email_get_attachment(
        message_id: str,
        attachment_id: str,
        save_dir: str | None = None,
        filename: str | None = None,
        overwrite: bool = False,
        mailbox: str | None = None,
    ) -> dict[str, Any]:
        _guard_mailbox(mailbox, profile=_get_profile())
        return _do_email_get_attachment(
            message_id,
            attachment_id,
            save_dir=save_dir,
            filename=filename,
            overwrite=overwrite,
            mailbox=mailbox,
            profile=_get_profile(),
        )

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Search Outlook Calendar",
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Search calendar events by free-text query against the "
            "signed-in user's calendar. Returns matching events with "
            "id, subject, organizer, start, end, location, attendees, "
            "web URL, is_all_day, is_cancelled. Read-only. Optional "
            "`calendar` (well-known or id, default primary), "
            "`from_date` / `to_date` (ISO 8601). For windowed listing "
            "ordered by start time, prefer ol_calendar_list_events."
        ),
    )
    def ol_calendar_search(
        query: str,
        calendar: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        return _do_calendar_search(
            query,
            calendar=calendar,
            from_date=from_date,
            to_date=to_date,
            limit=limit,
            profile=_get_profile(),
        )

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="List Outlook Calendar Events",
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "List events on `calendar` (default 'primary') between "
            "`from_date` and `to_date` (ISO 8601 datetimes), sorted by "
            "start ascending. Recurring events are expanded into their "
            "individual occurrences within the window. Returns each "
            "event with id, subject, organizer, start, end, location, "
            "attendees, web URL, is_all_day, is_cancelled. Read-only."
        ),
    )
    def ol_calendar_list_events(
        from_date: str,
        to_date: str,
        calendar: str = "primary",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return _do_calendar_list_events(
            from_date=from_date,
            to_date=to_date,
            calendar=calendar,
            limit=limit,
            profile=_get_profile(),
        )

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="List Outlook Drafts Created by this Profile",
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "List drafts (mails + calendar events) this MCP profile has "
            "created. Each entry has kind ('email' or 'event'), "
            "graph_id, web_url, subject, created_at. Read-only. "
            "In v0.1 this is always an empty list — the draft-creating "
            "tools land in v0.2 (gated by OUTLOOK_ALLOW_DRAFTS=true)."
        ),
    )
    def ol_status() -> list[dict[str, Any]]:
        return _do_status(profile=_get_profile())

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="List Outlook Email Drafts",
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "List drafts in the user's Drafts folder. With "
            "`profile_only=True` (default): only drafts this MCP "
            "profile created (sourced from the local registry, no "
            "Graph call). With `profile_only=False`: all drafts in "
            "the Drafts folder via Graph, including hand-typed ones; "
            "each entry's `created_by_this_profile` flag tells the "
            "agent whether it owns that draft (i.e. whether "
            "ol_email_update_draft / ol_email_discard_draft will "
            "accept the id). Read-only."
        ),
    )
    def ol_email_list_drafts(
        profile_only: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return _do_email_list_drafts(
            profile_only=profile_only,
            limit=limit,
            profile=_get_profile(),
        )

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Outlook Login Status",
            read_only_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Return the current Microsoft 365 sign-in status for "
            "this profile. Three states: `signed_in` (a usable token "
            "exists, regardless of how it got there — CLI login, "
            "ol_login_begin tool, even days ago), `pending` (a "
            "Device Code flow is in flight from a recent "
            "ol_login_begin call; the response carries `user_code` + "
            "`verification_url` so the agent can re-display the "
            "prompt), or `none` (no token, no flow — the agent "
            "should call ol_login_begin). Read-only: actively probes "
            "the token store + does at most one `/me` round-trip on "
            "a fresh signed_in to learn the UPN. "
            "AGENT_INSTRUCTIONS: When status='pending', present the verification "
            "code to the user inside a fenced code block (so it can be copied "
            "with one click) and present the verification URL as a plain "
            "markdown link on its own line. Do not paraphrase, do not embed "
            "the code inside prose, do not wrap the URL in bold. Same format "
            "as ol_login_begin."
        ),
    )
    def ol_login_status() -> dict[str, Any]:
        return _do_login_status(profile=_get_profile())

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Outlook Login Begin",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Drive the OAuth Device Code flow as an MCP tool. "
            "Surfaces `user_code` + `verification_url` to the agent "
            "(and via the agent to the user) and polls Microsoft "
            "Identity in the background until the user completes "
            "sign-in OR the device code expires (~15 min cap). "
            "REQUIRED parameter `account_type`: pass 'personal' for "
            "outlook.com / hotmail.com / live.com / msn.com, or "
            "'work_or_school' for any Microsoft 365 tenant account "
            "(including B2B guests). The choice determines which "
            "Microsoft Device Code landing page the user is sent to "
            "(`https://www.microsoft.com/link` vs "
            "`https://login.microsoft.com/device`) — there is no "
            "auto-detection before sign-in. If you don't know, ASK "
            "THE USER first. Calling without `account_type` returns "
            "a structured error explicitly instructing you to elicit "
            "the choice. "
            "Idempotent: a non-expired pending session for the "
            "profile is returned as-is unless `force=True`. "
            "`force=True` cancels the in-flight session and starts a "
            "fresh flow. On the way, the tool streams progress "
            "notifications (time-remaining countdown) when the MCP "
            "client advertises the progress capability — bonus "
            "channel; clients without skip silently. Returns the "
            "session's public view: `session_id`, `user_code`, "
            "`verification_url`, `verification_url_complete`, "
            "`expires_at`, `time_remaining_s`, `status`, "
            "`signed_in_user_upn`, `error`. "
            "AGENT_INSTRUCTIONS: Present the verification code to the user "
            "inside a fenced code block (so it can be copied with one click) "
            "and present the verification URL as a plain markdown link on "
            "its own line. Do not paraphrase, do not embed the code inside "
            "prose, do not wrap the URL in bold. Example:\n\n"
            "    Code:\n"
            "    ```\n"
            "    ABCD-1234\n"
            "    ```\n\n"
            "    Sign-in URL: https://www.microsoft.com/link\n\n"
            "Rationale: in a chat UI, a code inside a fenced block gets a "
            "one-click copy button; a bare URL becomes clickable; bold-wrapped "
            "links and inline codes do not."
        ),
    )
    async def ol_login_begin(
        account_type: str | None = None,
        force: bool = False,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        return await _do_login_begin(
            account_type=account_type,
            profile=_get_profile(),
            force=force,
            ctx=ctx,
        )


def register_write_tools(mcp_instance: MCPServer) -> None:
    """Register the gated draft-creating tools on `mcp_instance`.

    Only invoked when `OUTLOOK_ALLOW_DRAFTS` is truthy. The functions
    themselves are real implementations; the gating is purely about
    whether the agent is offered them at tools/list time.

    None of these tools sends mail or a calendar invitation, and none
    reaches anybody but the signed-in user. The sending tools are
    registered separately: `register_send_tools` and
    `register_invitation_tools`.
    """

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Create Outlook Email Draft",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        description=(
            "Create a new mail draft in the user's Drafts folder. The "
            "draft is NOT sent — the human reviews it in Outlook and "
            "clicks Send manually. Returns {draft_id, web_url, "
            "attachments?}. "
            "Body input: pass `body` (Markdown, rendered to HTML "
            "server-side via a safe-mode renderer that strips "
            "javascript: links and inline HTML) OR `body_html` (raw "
            "HTML used as-is). The two are mutually exclusive. "
            "Recipients: `to` is required (non-empty list of email "
            "addresses); `cc` and `bcc` are optional. Attachments "
            "(optional): list of dicts, each with `name` (filename in "
            "mail) and exactly one of `content_path` (local file path), "
            "`content_bytes_b64` (already-base64-encoded raw bytes), "
            "or `content_url` (http/https URL — server downloads). "
            "Optional `content_type` (MIME) on each; inferred from "
            "filename extension if absent. Files >3 MiB use Graph's "
            "resumable upload session automatically. The draft is "
            "tracked in this profile's draft registry — visible via "
            "ol_status."
        ),
    )
    def ol_email_create_draft(
        to: list[str],
        subject: str,
        body: str | None = None,
        body_html: str | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return _do_email_create_draft(
            to=to,
            subject=subject,
            body=body,
            body_html=body_html,
            cc=cc,
            bcc=bcc,
            attachments=attachments,
            profile=_get_profile(),
        )

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Update Outlook Email Draft",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Patch fields on a draft this MCP profile created. Only "
            "drafts whose draft_id is in this profile's draft registry "
            "can be updated — hand-typed drafts in Outlook are off-limits. "
            "Field semantics: pass `subject` / `body` / `body_html` to "
            "set; pass None or omit to leave unchanged. `to` / `cc` / "
            "`bcc`: None = unchanged, [] = clear, non-empty list = set. "
            "`body` and `body_html` are mutually exclusive per call. "
            "`add_attachments` (optional): same shape as the "
            "ol_email_create_draft `attachments` parameter — additive, "
            "doesn't replace existing attachments. `remove_attachment_ids` "
            "(optional): list of attachment ids to delete (ids come back "
            "from create / from the result of an earlier "
            "ol_email_update_draft). Returns {draft_id, web_url, "
            "added_attachments?, removed_attachment_ids?}. Marked "
            "destructive because the PATCH overwrites the previous "
            "draft state on Graph."
        ),
    )
    def ol_email_update_draft(
        draft_id: str,
        subject: str | None = None,
        body: str | None = None,
        body_html: str | None = None,
        to: list[str] | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        add_attachments: list[dict[str, Any]] | None = None,
        remove_attachment_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return _do_email_update_draft(
            draft_id,
            subject=subject,
            body=body,
            body_html=body_html,
            to=to,
            cc=cc,
            bcc=bcc,
            add_attachments=add_attachments,
            remove_attachment_ids=remove_attachment_ids,
            profile=_get_profile(),
        )

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Discard Outlook Email Draft",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Delete a draft this MCP profile created. Refuses to "
            "delete drafts not in this profile's draft registry — "
            "hand-typed drafts in Outlook are off-limits. Idempotent: "
            "re-deleting a draft already gone server-side is a "
            "silent no-op (the registry entry is cleaned up either "
            "way). Returns no value on success."
        ),
    )
    def ol_email_discard_draft(draft_id: str) -> None:
        _do_email_discard_draft(draft_id, profile=_get_profile())

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Create Outlook Calendar Event Draft",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        description=(
            "Create an event on the user's calendar WITHOUT sending "
            "anything. Microsoft Graph sends invitations as soon as an "
            "event carries attendees, so this tool never puts attendees "
            "on the event: the planned `attendees` (required), "
            "`optional_attendees` and `resource_attendees` (rooms, "
            "equipment) are only recorded by this server and returned as "
            "`planned_attendees`. Nobody is contacted. To invite them "
            "later, use ol_calendar_send_invitations (only present when "
            "the operator enabled OUTLOOK_ALLOW_INVITATIONS); otherwise "
            "the human adds attendees in Outlook. `online_meeting=true` "
            "makes it a Teams meeting; the join link is created at once "
            "and returned as `join_url` when Graph supplies it. "
            "Returns {event_id, web_url, warnings, planned_attendees, "
            "invitations_sent (always false), online_meeting, join_url}. "
            "`warnings` lists events already on the calendar that "
            "intersect [start, end]; the event is created regardless. "
            "Body input mirrors ol_email_create_draft (Markdown via "
            "`body` or raw HTML via `body_html`, mutually exclusive)."
        ),
    )
    def ol_calendar_create_event_draft(
        subject: str,
        start: str,
        end: str,
        time_zone: str = "UTC",
        attendees: list[str] | None = None,
        optional_attendees: list[str] | None = None,
        resource_attendees: list[str] | None = None,
        online_meeting: bool = False,
        body: str | None = None,
        body_html: str | None = None,
        location: str | None = None,
    ) -> dict[str, Any]:
        return _do_calendar_create_event_draft(
            subject=subject,
            start=start,
            end=end,
            time_zone=time_zone,
            attendees=attendees,
            optional_attendees=optional_attendees,
            resource_attendees=resource_attendees,
            online_meeting=online_meeting,
            body=body,
            body_html=body_html,
            location=location,
            profile=_get_profile(),
        )

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Update Outlook Calendar Event Draft",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Change an event this MCP profile created whose invitations "
            "have NOT been sent. Reaches nobody. Pass only what changes: "
            "`subject`, `start` / `end` (in `time_zone`), `location`, "
            "`body` or `body_html`, `online_meeting=true`. The attendee "
            "lists `attendees`, `optional_attendees`, "
            "`resource_attendees` change only the planned attendees "
            "kept by this server (None = unchanged, [] = clear, list = "
            "replace). Refuses once invitations were sent (use "
            "ol_calendar_update_meeting), refuses a body change on a "
            "Teams meeting (it would remove the join link), and "
            "refuses events it did not create. Returns {event_id, "
            "web_url, changed, planned_attendees, invitations_sent, "
            "join_url}."
        ),
    )
    def ol_calendar_update_event_draft(
        event_id: str,
        subject: str | None = None,
        start: str | None = None,
        end: str | None = None,
        time_zone: str = "UTC",
        body: str | None = None,
        body_html: str | None = None,
        location: str | None = None,
        attendees: list[str] | None = None,
        optional_attendees: list[str] | None = None,
        resource_attendees: list[str] | None = None,
        online_meeting: bool | None = None,
    ) -> dict[str, Any]:
        return _do_calendar_update_event_draft(
            event_id,
            subject=subject,
            start=start,
            end=end,
            time_zone=time_zone,
            body=body,
            body_html=body_html,
            location=location,
            attendees=attendees,
            optional_attendees=optional_attendees,
            resource_attendees=resource_attendees,
            online_meeting=online_meeting,
            profile=_get_profile(),
        )

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Discard Outlook Calendar Event Draft",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Delete a calendar event this MCP profile created. Reaches "
            "nobody: refuses when the event has attendees in Graph, "
            "because deleting a meeting sends them a cancellation (use "
            "ol_calendar_cancel_event for that). "
            "Refuses to delete events not in this profile's draft "
            "registry — hand-created events in Outlook are off-limits. "
            "Idempotent: re-deleting an event already gone "
            "server-side is a silent no-op (the registry entry is "
            "cleaned up either way). Returns no value on success."
        ),
    )
    def ol_calendar_discard_event_draft(event_id: str) -> None:
        _do_calendar_discard_event_draft(event_id, profile=_get_profile())


def register_send_tools(mcp_instance: MCPServer) -> None:
    """Register the send tool. Only invoked when both
    `OUTLOOK_ALLOW_DRAFTS` AND `OUTLOOK_ALLOW_SEND` are truthy.

    Send is opt-in. The default install does NOT register this tool
    and does NOT request `Mail.Send` at OAuth time. See
    `auth/flow.py:resolve_scopes` for the lazy-scope semantic and
    `docs/spikes/2026-05-08-v02-drafts-spikes.md` § 1 (revised) for
    the design discussion.

    Even with the opt-in active, the agent never auto-sends. The
    tool requires a `draft_id` from this profile's DraftRegistry —
    a draft the human can review in Outlook between the
    create-draft call and this send call.
    """

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Send Outlook Email Draft",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
        description=(
            _REACHES_OTHERS + "Send a draft this MCP profile created. Refuses to send "
            "drafts not in this profile's draft registry. Sending is "
            "irreversible — the draft moves from Drafts to Sent Items "
            "and is delivered to recipients. Only registered when the "
            "MCP client config sets OUTLOOK_ALLOW_SEND=true (in "
            "addition to OUTLOOK_ALLOW_DRAFTS=true). The agent does "
            "NOT send autonomously: the human reviews the draft in "
            "Outlook after ol_email_create_draft / "
            "ol_email_update_draft, then asks the agent to call this "
            "tool with the specific draft_id. Refuses a draft without "
            "recipients. Returns {draft_id, subject, sent_to: {to, cc, "
            "bcc}, sent_at}; tell the operator whom it was sent to."
        ),
    )
    def ol_email_send_draft(draft_id: str) -> dict[str, Any]:
        return _do_email_send_draft(draft_id, profile=_get_profile())


def register_invitation_tools(mcp_instance: MCPServer) -> None:
    """Register the meeting tools that send. Only invoked when both
    `OUTLOOK_ALLOW_DRAFTS` AND `OUTLOOK_ALLOW_INVITATIONS` are true.

    They act only on events this profile created. Graph sends meeting
    mail under Calendars.ReadWrite, so no scope is added. See
    docs/proposals/0005-calendar-invitations.md.
    """

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Send Outlook Meeting Invitations",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
        description=(
            _REACHES_OTHERS + "Send the invitations of an event this MCP profile created "
            "with ol_calendar_create_event_draft: adds the planned "
            "attendees to the event, which makes Microsoft Graph send "
            "the meeting request to each of them from the signed-in "
            "user. Irreversible; a sent invitation can only be "
            "followed by an update or a cancellation. Refuses events "
            "it did not create, events already sent, events without "
            "planned attendees and events that already carry attendees. "
            "Returns {event_id, subject, start, end, sent_to: "
            "{required, optional, resources}, sent_at, web_url, "
            "join_url}; tell the operator whom it was sent to."
        ),
    )
    def ol_calendar_send_invitations(event_id: str) -> dict[str, Any]:
        return _do_calendar_send_invitations(event_id, profile=_get_profile())

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Update Outlook Meeting (sends updates)",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
        description=(
            _REACHES_OTHERS + "Change a meeting this MCP profile created and whose "
            "invitations were sent. Microsoft Graph sends a meeting "
            "update to the attendees, an invitation to added attendees "
            "and a cancellation to removed ones. Pass only what "
            "changes: `subject`, `start` / `end` (in `time_zone`), "
            "`location`, `body` or `body_html` (refused on a Teams "
            "meeting, it would remove the join link), and the attendee "
            "lists `attendees`, `optional_attendees`, "
            "`resource_attendees` (None = unchanged, list = replace "
            "that type). Refuses unsent events (use "
            "ol_calendar_update_event_draft) and removing every "
            "attendee (use ol_calendar_cancel_event). Returns "
            "{event_id, subject, changed, notified: {updated, invited, "
            "removed}, attendees, sent_at}; tell the operator whom it "
            "reached."
        ),
    )
    def ol_calendar_update_meeting(
        event_id: str,
        subject: str | None = None,
        start: str | None = None,
        end: str | None = None,
        time_zone: str = "UTC",
        body: str | None = None,
        body_html: str | None = None,
        location: str | None = None,
        attendees: list[str] | None = None,
        optional_attendees: list[str] | None = None,
        resource_attendees: list[str] | None = None,
    ) -> dict[str, Any]:
        return _do_calendar_update_meeting(
            event_id,
            subject=subject,
            start=start,
            end=end,
            time_zone=time_zone,
            body=body,
            body_html=body_html,
            location=location,
            attendees=attendees,
            optional_attendees=optional_attendees,
            resource_attendees=resource_attendees,
            profile=_get_profile(),
        )

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Cancel Outlook Meeting or Delete Event",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        description=(
            _REACHES_OTHERS + "Withdraw an event this MCP profile created. When the "
            "event has attendees, Microsoft Graph sends each of them a "
            "cancellation carrying `comment` and the event moves to "
            "Deleted Items. Without attendees the event is simply "
            "deleted and nobody is contacted. Refuses events it did not "
            "create. Returns {event_id, subject, action ('cancelled', "
            "'deleted' or 'already_gone'), notified, comment}; tell the "
            "operator whom it reached."
        ),
    )
    def ol_calendar_cancel_event(event_id: str, comment: str | None = None) -> dict[str, Any]:
        return _do_calendar_cancel_event(event_id, comment=comment, profile=_get_profile())


def register_delete_tools(mcp_instance: MCPServer) -> None:
    """Register `ol_email_delete`. Only invoked when `OUTLOOK_ALLOW_DELETE=true`.

    Independent of the drafts/send chain (closes outlook-mcp #45): an
    operator might want to delete received messages without enabling
    drafts at all, or vice versa. The `mailbox` parameter inside the
    tool has its own guard (`OUTLOOK_ALLOW_SHARED_MAILBOXES`), so the
    four flags combine cleanly:

      DRAFTS  SEND  SHARED_MAILBOXES  DELETE   → what registers
      ------- ----- ----------------- -------- --------------------
      false   *     *                 *        read tools only
      true    false *                 *        + drafts (no send)
      true    true  *                 *        + send
      (DRAFTS=true and INVITATIONS=true)          + meeting tools that send
      *       *     true              *        read tools accept mailbox=
      *       *     *                 true     + ol_email_delete
    """

    @mcp_instance.tool(
        annotations=ToolAnnotations(
            title="Delete Outlook Email",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Delete a message by Graph id. Destructive — moves the "
            "message to Deleted Items by default, or to Recoverable "
            "Items (purges) when `permanent=true`. The user (or admin) "
            "can restore from Deleted Items via the Outlook web UI "
            "within the tenant's retention window; permanent=true "
            "skips that and goes straight to the purges subfolder.\n\n"
            "Only registered when OUTLOOK_ALLOW_DELETE=true. The "
            "`mailbox` parameter additionally requires "
            "OUTLOOK_ALLOW_SHARED_MAILBOXES=true. Idempotent: "
            "re-deleting an already-deleted message is a no-op "
            "(Graph 404 swallowed).\n\n"
            "Returns `{message_id, mailbox, permanent}` for "
            "audit-trail correlation.\n\n"
            "Tip: to discard a draft you created via "
            "ol_email_create_draft, use ol_email_discard_draft "
            "instead — it enforces per-profile draft ownership."
        ),
    )
    def ol_email_delete(
        message_id: str,
        mailbox: str | None = None,
        permanent: bool = False,
    ) -> dict[str, Any]:
        _guard_mailbox(mailbox, profile=_get_profile(), write=True)
        return _do_email_delete(
            message_id,
            mailbox=mailbox,
            permanent=permanent,
            profile=_get_profile(),
        )


def _forbid_unknown_arguments(server: MCPServer) -> None:
    """Make every registered tool reject arguments it does not declare.

    The SDK derives each tool's argument model from the handler's
    signature, and that model inherits pydantic's default
    `extra="ignore"` — so an argument the caller invented is dropped
    before the handler ever sees it, and the call succeeds with the
    caller's intent silently discarded. That is how a
    `body_type="html"` that is not a parameter of
    `ol_email_create_draft` (the real ones are `body` for Markdown and
    `body_html` for raw HTML) produced drafts with visible `<p>` tags:
    the argument vanished, the body went through the safe-mode
    Markdown renderer, and nothing was reported.

    The caller here is a language model reading a tool description, so
    a wrong parameter name is an ordinary event and the only safe
    handling is to fail loudly. Each tool's argument model is replaced
    with a subclass that forbids extras and whose error names both the
    rejected argument and the parameters that do exist; `parameters`
    is regenerated so the advertised JSON schema carries
    `additionalProperties: false` and a well-behaved client refuses
    the call before it reaches us.
    """
    for tool in server._tool_manager.list_tools():
        _make_tool_strict(tool)


class _StrictFuncMetadata(FuncMetadata):
    """`FuncMetadata` that refuses arguments the tool does not declare.

    The rejection lives here rather than in the argument model so the
    error can name the parameters that DO exist: the caller is a
    language model that just guessed a name, and "extra inputs are not
    permitted" leaves it guessing again.
    """

    accepted_arguments: tuple[str, ...]
    tool_name: str

    def validate_arguments(self, arguments_to_validate: dict[str, Any]) -> dict[str, Any]:
        unknown = sorted(set(arguments_to_validate) - set(self.accepted_arguments))
        if unknown:
            raise ValueError(
                f"unknown argument(s) {', '.join(unknown)} for tool {self.tool_name}. "
                f"Accepted parameters: {', '.join(self.accepted_arguments) or '(none)'}. "
                "The call was refused rather than run with the argument dropped."
            )
        return super().validate_arguments(arguments_to_validate)


def _make_tool_strict(tool: Tool) -> None:
    """Tighten one tool: forbid extras in its argument model, and
    swap in the metadata that explains a rejection."""
    arg_model = tool.fn_metadata.arg_model
    accepted = tuple(sorted(field.alias or name for name, field in arg_model.model_fields.items()))
    strict_model = cast(
        "type[ArgModelBase]",
        type(
            arg_model.__name__,
            (arg_model,),
            {
                "model_config": ConfigDict(extra="forbid"),
                "__module__": arg_model.__module__,
            },
        ),
    )
    tool.fn_metadata = _StrictFuncMetadata(
        arg_model=strict_model,
        output_schema=tool.fn_metadata.output_schema,
        output_model=tool.fn_metadata.output_model,
        wrap_output=tool.fn_metadata.wrap_output,
        accepted_arguments=accepted,
        tool_name=tool.name,
    )
    tool.parameters = strict_model.model_json_schema(by_alias=True)


def _build_server() -> MCPServer:
    """Build and return an MCPServer with the right tools registered.

    Every registered tool is then made to reject arguments it does
    not declare — see `_forbid_unknown_arguments`.

    Validates all four consent env vars up-front via
    `validate_consent_config()` — if any strictly-required one is
    invalid (DRAFTS, SEND-when-DRAFTS=true) or any optional one has a
    typo (SHARED_MAILBOXES, DELETE), the function raises
    `OutlookConsentNotConfiguredError` with a clear onboarding-help
    message. The exception is allowed to propagate so the operator
    sees it on stderr; no silent read-only fallback.
    """
    cfg = validate_consent_config()
    server = MCPServer("mcp-server-outlook")
    register_read_tools(server)
    if cfg.drafts:
        register_write_tools(server)
        if cfg.send:
            register_send_tools(server)
        if cfg.invitations:
            register_invitation_tools(server)
    if cfg.delete:
        register_delete_tools(server)
    _forbid_unknown_arguments(server)
    return server


# Build at module-import time so MCP-client launchers (uvx, etc.)
# get the consent-validation error immediately on startup rather
# than mid-protocol-handshake.
try:
    mcp: MCPServer = _build_server()
except OutlookConsentNotConfiguredError as err:
    # Print the help text to stderr so MCP-client log windows show
    # it verbatim — the message IS the onboarding doc. Then re-raise
    # so the process exits non-zero.
    sys.stderr.write(str(err) + "\n")
    sys.stderr.flush()
    raise


def run() -> None:
    """Start the MCP server on stdio.

    Blocks until stdin closes.
    """
    mcp.run()


# Suppress the "imported but unused" hint for the sys import — it's
# kept for future stderr-printing use that we may need cross-module.
_ = sys
