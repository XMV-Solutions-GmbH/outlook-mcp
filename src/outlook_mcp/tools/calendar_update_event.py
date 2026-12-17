# SPDX-License-Identifier: MIT OR Apache-2.0
# SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
# SPDX-FileContributor: David Koller <david.koller@xmv.de>
"""Update an event this profile created, before or after its invitations went out.

Two tools, split by whether the call reaches other people:

- `ol_calendar_update_event_draft` (drafts tier) edits an event whose
  invitations have not been sent. The event carries no attendees in
  Graph, so the PATCH reaches nobody; changes to the planned attendees
  stay local until `ol_calendar_send_invitations`.
- `ol_calendar_update_meeting` (invitations tier, sends) edits a meeting
  whose invitations were sent. Graph sends a meeting update to the
  attendees, an invitation to added ones and a cancellation to removed
  ones.

Both refuse a `body` change on a Teams meeting: the join information
lives in the body, and Graph's own guidance is that overwriting it
disables the online meeting. Edit the text in Outlook instead.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx

from outlook_mcp.auth import get_token
from outlook_mcp.draft_registry import DraftRegistry
from outlook_mcp.event_invitations import InvitationState, InvitationStore, PlannedAttendees
from outlook_mcp.tools._common import GRAPH_BASE, auth_headers
from outlook_mcp.tools._events import (
    EventStateError,
    attendee_payload,
    body_payload,
    fetch_event,
    graph_attendees,
    join_url,
    normalise_attendees,
    require_organiser,
)
from outlook_mcp.tools.email_update_draft import DraftNotOwnedError

_DRAFT_TOOL = "ol_calendar_update_event_draft"
_MEETING_TOOL = "ol_calendar_update_meeting"


def _field_patch(
    *,
    tool: str,
    event: dict[str, Any],
    planned_online: bool,
    subject: str | None,
    start: str | None,
    end: str | None,
    time_zone: str,
    body: str | None,
    body_html: str | None,
    location: str | None,
    online_meeting: bool | None,
) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    if subject is not None:
        if not subject.strip():
            raise ValueError(f"{tool}: subject must be non-empty when given")
        patch["subject"] = subject
    if start is not None:
        if not start.strip():
            raise ValueError(f"{tool}: start must be non-empty when given")
        patch["start"] = {"dateTime": start, "timeZone": time_zone}
    if end is not None:
        if not end.strip():
            raise ValueError(f"{tool}: end must be non-empty when given")
        patch["end"] = {"dateTime": end, "timeZone": time_zone}
    is_online = bool(event.get("isOnlineMeeting")) or planned_online
    body_json = body_payload(body, body_html, tool=tool)
    if body_json is not None:
        if is_online:
            raise EventStateError(
                f"{tool}: the event is a Teams meeting and its join link lives in the "
                "body; overwriting the body would disable the online meeting. Nothing "
                "was changed. Edit the text in Outlook instead."
            )
        patch["body"] = body_json
    if location is not None:
        patch["location"] = {"displayName": location}
    if online_meeting is not None:
        if online_meeting is False and is_online:
            raise EventStateError(
                f"{tool}: Graph cannot turn an online meeting back into an ordinary "
                "one. Nothing was changed."
            )
        if online_meeting and not is_online:
            patch["isOnlineMeeting"] = True
            patch["onlineMeetingProvider"] = "teamsForBusiness"
    return patch


def _replace_attendees(
    current: PlannedAttendees,
    *,
    tool: str,
    attendees: list[str] | None,
    optional_attendees: list[str] | None,
    resource_attendees: list[str] | None,
) -> PlannedAttendees | None:
    """Apply per-type replacements. None for a type keeps it; returns
    None when no type was given at all."""
    if attendees is None and optional_attendees is None and resource_attendees is None:
        return None
    return normalise_attendees(
        required=list(current.required) if attendees is None else attendees,
        optional=list(current.optional) if optional_attendees is None else optional_attendees,
        resources=list(current.resources) if resource_attendees is None else resource_attendees,
        tool=tool,
    )


def _owned(event_id: str, profile: str, tool: str) -> None:
    if not event_id or not event_id.strip():
        raise ValueError(f"{tool} requires a non-empty event_id")
    if DraftRegistry(profile=profile).get(event_id) is None:
        raise DraftNotOwnedError(event_id, profile)


def update_event_draft(
    event_id: str,
    *,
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
    profile: str = "default",
    http: httpx.Client | None = None,
) -> dict[str, Any]:
    """Edit an unsent event. Reaches nobody.

    Attendee lists: None keeps that type, a list replaces it, [] clears
    it. They change only the locally planned attendees.

    Returns `{event_id, web_url, changed, planned_attendees,
    invitations_sent}` with `invitations_sent` always False.

    Raises:
        DraftNotOwnedError: the event was not created by this profile.
        EventStateError: invitations were already sent, the event has
            attendees in Graph, or the change is not possible.
        EventGoneError: the event no longer exists.
    """
    _owned(event_id, profile, _DRAFT_TOOL)
    store = InvitationStore(profile=profile)
    state = store.get(event_id) or InvitationState(event_id=event_id)
    if state.sent:
        raise EventStateError(
            f"{_DRAFT_TOOL}: the invitations for event {event_id!r} were already sent, so "
            "any change reaches the attendees. Nothing was changed. Use "
            "ol_calendar_update_meeting with the operator's approval."
        )

    token = get_token(profile)
    headers = {**auth_headers(token), "Content-Type": "application/json"}
    client = http if http is not None else httpx.Client(timeout=30.0)
    try:
        event = fetch_event(client, headers, event_id)
        present = graph_attendees(event)
        if not present.is_empty():
            raise EventStateError(
                f"{_DRAFT_TOOL}: event {event_id!r} has attendees in Graph "
                f"({', '.join(present.all_addresses())}), so a change would send them an "
                "update. Nothing was changed."
            )
        patch = _field_patch(
            tool=_DRAFT_TOOL,
            event=event,
            planned_online=state.online_meeting,
            subject=subject,
            start=start,
            end=end,
            time_zone=time_zone,
            body=body,
            body_html=body_html,
            location=location,
            online_meeting=online_meeting,
        )
        planned = _replace_attendees(
            state.attendees,
            tool=_DRAFT_TOOL,
            attendees=attendees,
            optional_attendees=optional_attendees,
            resource_attendees=resource_attendees,
        )
        if planned is not None:
            patch["responseRequested"] = not planned.is_empty()
        if not patch:
            raise ValueError(f"{_DRAFT_TOOL}: nothing to change")
        # `attendees` is never part of this PATCH (_field_patch does not
        # produce it): putting attendees on the event is what sends.
        response = client.patch(f"{GRAPH_BASE}/me/events/{event_id}", headers=headers, json=patch)
        response.raise_for_status()
        updated = response.json() if response.content else {}
    finally:
        if http is None:
            client.close()

    new_state = InvitationState(
        event_id=event_id,
        attendees=planned if planned is not None else state.attendees,
        online_meeting=state.online_meeting or bool(patch.get("isOnlineMeeting")),
        sent_at=None,
    )
    store.put(new_state)
    changed = sorted(k for k in patch if k != "responseRequested")
    if planned is not None:
        changed.append("planned_attendees")
    return {
        "event_id": event_id,
        "web_url": (updated or {}).get("webLink") or event.get("webLink"),
        "changed": changed,
        "planned_attendees": new_state.attendees.as_dict(),
        "invitations_sent": False,
        "join_url": join_url(updated or {}) or join_url(event),
    }


def update_meeting(
    event_id: str,
    *,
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
    profile: str = "default",
    http: httpx.Client | None = None,
) -> dict[str, Any]:
    """Change a meeting whose invitations were sent. SENDS.

    Returns `{event_id, subject, changed, notified, attendees, sent_at}`.
    `notified` has `updated` (existing attendees sent an update),
    `invited` (added attendees sent an invitation) and `removed`
    (removed attendees sent a cancellation), following Graph's
    documented behaviour: a PATCH carrying only `attendees` notifies
    only the attendees that changed.

    Raises:
        DraftNotOwnedError: the event was not created by this profile.
        EventStateError: invitations not sent yet, not the organiser,
            cancelled, or the change is not possible.
        EventGoneError: the event no longer exists.
    """
    _owned(event_id, profile, _MEETING_TOOL)
    store = InvitationStore(profile=profile)
    state = store.get(event_id)
    if state is None or not state.sent:
        raise EventStateError(
            f"{_MEETING_TOOL}: the invitations for event {event_id!r} have not been sent, "
            "so there is nobody to update. Nothing was changed. Use "
            "ol_calendar_update_event_draft, which reaches nobody."
        )

    token = get_token(profile)
    headers = {**auth_headers(token), "Content-Type": "application/json"}
    client = http if http is not None else httpx.Client(timeout=30.0)
    try:
        event = fetch_event(client, headers, event_id)
        require_organiser(event, event_id, tool=_MEETING_TOOL)
        current = graph_attendees(event)
        patch = _field_patch(
            tool=_MEETING_TOOL,
            event=event,
            planned_online=state.online_meeting,
            subject=subject,
            start=start,
            end=end,
            time_zone=time_zone,
            body=body,
            body_html=body_html,
            location=location,
            online_meeting=None,
        )
        fields_changed = bool(patch)
        new_attendees = _replace_attendees(
            current,
            tool=_MEETING_TOOL,
            attendees=attendees,
            optional_attendees=optional_attendees,
            resource_attendees=resource_attendees,
        )
        if new_attendees is not None:
            if new_attendees.is_empty():
                raise EventStateError(
                    f"{_MEETING_TOOL}: removing every attendee is a cancellation. "
                    "Nothing was changed. Use ol_calendar_cancel_event."
                )
            patch["attendees"] = attendee_payload(new_attendees)
        if not patch:
            raise ValueError(f"{_MEETING_TOOL}: nothing to change")
        response = client.patch(f"{GRAPH_BASE}/me/events/{event_id}", headers=headers, json=patch)
        response.raise_for_status()
    finally:
        if http is None:
            client.close()

    after = new_attendees if new_attendees is not None else current
    before_keys = {a.lower() for a in current.all_addresses()}
    after_keys = {a.lower() for a in after.all_addresses()}
    invited = [a for a in after.all_addresses() if a.lower() not in before_keys]
    removed = [a for a in current.all_addresses() if a.lower() not in after_keys]
    kept = [a for a in after.all_addresses() if a.lower() in before_keys]
    if fields_changed:
        updated = kept
    else:
        # Only attendees changed: Graph notifies only those that
        # changed. A kept address whose type changed counts as changed.
        before_type = {a.lower(): t for t, lst in current.as_dict().items() for a in lst}
        updated = [
            a
            for t, lst in after.as_dict().items()
            for a in lst
            if a.lower() in before_type and before_type[a.lower()] != t
        ]

    store.put(
        InvitationState(
            event_id=event_id,
            attendees=after,
            online_meeting=state.online_meeting,
            sent_at=state.sent_at,
        )
    )
    return {
        "event_id": event_id,
        "subject": patch.get("subject") or event.get("subject"),
        "changed": sorted(patch),
        "notified": {"updated": updated, "invited": invited, "removed": removed},
        "attendees": after.as_dict(),
        "sent_at": datetime.now(UTC).isoformat(),
    }
