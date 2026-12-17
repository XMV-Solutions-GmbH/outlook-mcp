# SPDX-License-Identifier: MIT OR Apache-2.0
# SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
# SPDX-FileContributor: David Koller <david.koller@xmv.de>
"""ol_calendar_send_invitations — send the invitations of an event this profile created.

**Reaches other people.** Only registered when `OUTLOOK_ALLOW_DRAFTS=true`
and `OUTLOOK_ALLOW_INVITATIONS=true`.

`ol_calendar_create_event_draft` creates the event without attendees and
records the planned ones locally. This tool adds them with one
`PATCH /me/events/{id}` whose body is `{"attendees": [...]}` and nothing
else. Graph documents that an update carrying only `attendees` sends a
meeting request to the attendees that changed, which here is all of
them. That PATCH is the send. Calendars.ReadWrite covers it; Mail.Send
is not involved.

Refuses when the event was not created by this profile, was already
sent, has no planned attendees, already carries attendees in Graph (so
someone sent it from Outlook), is cancelled, or the signed-in user is
not its organiser.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx

from outlook_mcp.auth import get_token
from outlook_mcp.draft_registry import DraftRegistry
from outlook_mcp.event_invitations import InvitationState, InvitationStore
from outlook_mcp.tools._common import GRAPH_BASE, auth_headers
from outlook_mcp.tools._events import (
    EventStateError,
    attendee_payload,
    fetch_event,
    graph_attendees,
    join_url,
    require_organiser,
)
from outlook_mcp.tools.email_update_draft import DraftNotOwnedError

_TOOL = "ol_calendar_send_invitations"


def send_invitations(
    event_id: str,
    *,
    profile: str = "default",
    http: httpx.Client | None = None,
) -> dict[str, Any]:
    """Add the planned attendees to the event, which makes Graph send.

    Returns `{event_id, subject, start, end, sent_to, sent_at, web_url,
    join_url}`; `sent_to` holds `required`, `optional` and `resources`.

    Raises:
        ValueError: empty event_id.
        DraftNotOwnedError: the event was not created by this profile.
        EventStateError: see the module docstring.
        EventGoneError: the event no longer exists.
        httpx.HTTPStatusError: non-2xx Graph response.
    """
    if not event_id or not event_id.strip():
        raise ValueError(f"{_TOOL} requires a non-empty event_id")
    if DraftRegistry(profile=profile).get(event_id) is None:
        raise DraftNotOwnedError(event_id, profile)
    store = InvitationStore(profile=profile)
    state = store.get(event_id)
    if state is not None and state.sent:
        raise EventStateError(
            f"{_TOOL}: the invitations for event {event_id!r} were already sent. "
            "Nothing was sent again. Use ol_calendar_update_meeting to change the meeting."
        )
    if state is None or state.attendees.is_empty():
        raise EventStateError(
            f"{_TOOL}: event {event_id!r} has no planned attendees, so there is nobody "
            "to invite. Add them with ol_calendar_update_event_draft first."
        )

    token = get_token(profile)
    headers = {**auth_headers(token), "Content-Type": "application/json"}
    client = http if http is not None else httpx.Client(timeout=30.0)
    try:
        event = fetch_event(client, headers, event_id)
        require_organiser(event, event_id, tool=_TOOL)
        present = graph_attendees(event)
        if not present.is_empty():
            raise EventStateError(
                f"{_TOOL}: event {event_id!r} already has attendees in Graph "
                f"({', '.join(present.all_addresses())}); it was sent from elsewhere, "
                "for example Outlook. Nothing was sent."
            )
        response = client.patch(
            f"{GRAPH_BASE}/me/events/{event_id}",
            headers=headers,
            json={"attendees": attendee_payload(state.attendees)},
        )
        response.raise_for_status()
        updated = response.json() if response.content else {}
    finally:
        if http is None:
            client.close()

    sent_at = datetime.now(UTC)
    store.put(
        InvitationState(
            event_id=event_id,
            attendees=state.attendees,
            online_meeting=state.online_meeting,
            sent_at=sent_at.timestamp(),
        )
    )
    return {
        "event_id": event_id,
        "subject": event.get("subject"),
        "start": event.get("start"),
        "end": event.get("end"),
        "sent_to": state.attendees.as_dict(),
        "sent_at": sent_at.isoformat(),
        "web_url": event.get("webLink"),
        "join_url": join_url(updated if isinstance(updated, dict) else {}) or join_url(event),
    }
