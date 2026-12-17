# SPDX-License-Identifier: MIT OR Apache-2.0
# SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
# SPDX-FileContributor: David Koller <david.koller@xmv.de>
"""ol_calendar_cancel_event — withdraw an event this profile created.

**Reaches other people** when the event has attendees. Only registered
when `OUTLOOK_ALLOW_DRAFTS=true` and `OUTLOOK_ALLOW_INVITATIONS=true`.

The tool reads the event's attendees from Graph and then:

- attendees present: `POST /me/events/{id}/cancel` with the optional
  `comment`. Graph sends the cancellation, with the comment, to every
  attendee and moves the event to Deleted Items. Organiser only.
- no attendees: `DELETE /me/events/{id}`. Reaches nobody.
- already gone (404): nothing to do; local records are cleaned up.

Both outcomes return whom Graph notified.
"""

from __future__ import annotations

from typing import Any

import httpx

from outlook_mcp.auth import get_token
from outlook_mcp.draft_registry import DraftRegistry
from outlook_mcp.event_invitations import InvitationStore
from outlook_mcp.tools._common import GRAPH_BASE, auth_headers
from outlook_mcp.tools._events import (
    EventGoneError,
    fetch_event,
    graph_attendees,
    require_organiser,
)
from outlook_mcp.tools.email_update_draft import DraftNotOwnedError

_TOOL = "ol_calendar_cancel_event"


def cancel_event(
    event_id: str,
    *,
    comment: str | None = None,
    profile: str = "default",
    http: httpx.Client | None = None,
) -> dict[str, Any]:
    """Cancel (with attendees) or delete (without) an event this profile created.

    Returns `{event_id, subject, action, notified, comment}` where
    `action` is `cancelled`, `deleted` or `already_gone` and `notified`
    lists the addresses Graph sent the cancellation to (empty unless
    `cancelled`).

    Raises:
        ValueError: empty event_id.
        DraftNotOwnedError: the event was not created by this profile.
        EventStateError: not the organiser, or already cancelled.
        httpx.HTTPStatusError: non-2xx Graph response.
    """
    if not event_id or not event_id.strip():
        raise ValueError(f"{_TOOL} requires a non-empty event_id")
    registry = DraftRegistry(profile=profile)
    if registry.get(event_id) is None:
        raise DraftNotOwnedError(event_id, profile)

    token = get_token(profile)
    headers = {**auth_headers(token), "Content-Type": "application/json"}
    client = http if http is not None else httpx.Client(timeout=30.0)
    notified: list[str] = []
    subject: str | None = None
    try:
        try:
            event = fetch_event(client, headers, event_id)
        except EventGoneError:
            event = None
        if event is None:
            action = "already_gone"
        else:
            subject = event.get("subject")
            present = graph_attendees(event)
            if present.is_empty():
                response = client.delete(f"{GRAPH_BASE}/me/events/{event_id}", headers=headers)
                if response.status_code != 404:
                    response.raise_for_status()
                action = "deleted"
            else:
                require_organiser(event, event_id, tool=_TOOL)
                payload: dict[str, Any] = {}
                if comment:
                    payload["comment"] = comment
                response = client.post(
                    f"{GRAPH_BASE}/me/events/{event_id}/cancel",
                    headers=headers,
                    json=payload,
                )
                response.raise_for_status()
                action = "cancelled"
                notified = present.all_addresses()
    finally:
        if http is None:
            client.close()

    registry.remove(event_id)
    InvitationStore(profile=profile).remove(event_id)
    return {
        "event_id": event_id,
        "subject": subject,
        "action": action,
        "notified": notified,
        "comment": comment if action == "cancelled" else None,
    }
