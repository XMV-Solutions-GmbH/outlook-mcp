# SPDX-License-Identifier: MIT OR Apache-2.0
# SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
# SPDX-FileContributor: David Koller <david.koller@xmv.de>
"""ol_calendar_create_event_draft — create an event in the user's calendar, unsent.

Wraps `POST /me/events`. Microsoft Graph sends invitations the moment an
event with attendees exists in the organiser's calendar; that cannot be
configured, and `responseRequested=false` does not prevent it. So this
tool **never puts attendees on the event**. The planned required,
optional and resource attendees are kept in this profile's invitation
store (`event_invitations.py`) and returned to the caller. Nobody
receives anything.

What happens next is up to the operator:

- With `OUTLOOK_ALLOW_INVITATIONS=true`, `ol_calendar_send_invitations`
  adds the planned attendees with one PATCH, which is when Graph sends.
- Without it, the event stays a plain appointment; the human adds the
  attendees in Outlook and sends from there.

`online_meeting=True` sets `isOnlineMeeting` with provider
`teamsForBusiness`, so Graph creates the Teams meeting and its join link
on the event straight away. That happens without attendees too.

Per docs/spikes/2026-05-08-v02-drafts-spikes.md § 3, this tool
**warns and creates** on overlap rather than refusing — matches
Outlook's own UX. The response carries a `warnings` array.

Body shape mirrors `ol_email_create_draft`: `body=` is Markdown
(rendered safe), `body_html=` is raw HTML, mutually exclusive.
"""

from __future__ import annotations

from typing import Any

import httpx

from outlook_mcp.auth import get_token
from outlook_mcp.draft_registry import DraftEntry, DraftRegistry, now
from outlook_mcp.event_invitations import InvitationState, InvitationStore
from outlook_mcp.tools._common import GRAPH_BASE, auth_headers
from outlook_mcp.tools._events import body_payload, join_url, normalise_attendees

_TOOL = "ol_calendar_create_event_draft"


def create_event_draft(
    *,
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
    profile: str = "default",
    http: httpx.Client | None = None,
) -> dict[str, Any]:
    """Create an event without attendees and record the planned ones.

    Returns `{event_id, web_url, warnings, planned_attendees,
    invitations_sent, online_meeting, join_url}`. `invitations_sent`
    is always False here. `join_url` is the Teams link when
    `online_meeting=True` and Graph returned it in the create response.

    `attendees` are required attendees, `optional_attendees` optional
    ones, `resource_attendees` rooms or equipment (Graph type
    `resource`). `start` / `end` are ISO 8601 datetimes in `time_zone`.

    Raises:
        ValueError: empty subject / start / end, both body kinds set,
            an invalid or duplicated address.
        httpx.HTTPStatusError: non-2xx Graph response.
        outlook_mcp.auth.AuthRequiredError: no usable cached token.
    """
    if not subject or not subject.strip():
        raise ValueError(f"{_TOOL}: subject must be non-empty")
    if not start or not start.strip():
        raise ValueError(f"{_TOOL}: start must be non-empty")
    if not end or not end.strip():
        raise ValueError(f"{_TOOL}: end must be non-empty")
    body_json = body_payload(body, body_html, tool=_TOOL)
    planned = normalise_attendees(
        required=attendees,
        optional=optional_attendees,
        resources=resource_attendees,
        tool=_TOOL,
    )

    payload: dict[str, Any] = {
        "subject": subject,
        "start": {"dateTime": start, "timeZone": time_zone},
        "end": {"dateTime": end, "timeZone": time_zone},
        # Only meaningful once attendees are added by the send step:
        # a meeting should ask its invitees to respond. With no
        # attendees planned the event is an appointment and nobody is
        # asked anything.
        "responseRequested": not planned.is_empty(),
    }
    # The defining property of this tool: no `attendees` key, ever.
    # Graph would send invitations on create, unconditionally.
    if body_json is not None:
        payload["body"] = body_json
    if location:
        payload["location"] = {"displayName": location}
    if online_meeting:
        payload["isOnlineMeeting"] = True
        payload["onlineMeetingProvider"] = "teamsForBusiness"

    token = get_token(profile)
    headers = {**auth_headers(token), "Content-Type": "application/json"}
    client = http if http is not None else httpx.Client(timeout=30.0)
    try:
        create_response = client.post(
            f"{GRAPH_BASE}/me/events",
            headers=headers,
            json=payload,
        )
        create_response.raise_for_status()
        event = create_response.json()
        event_id = str(event["id"])
        web_url_raw = event.get("webLink")

        # Conflict detection round-trip. Anything overlapping the
        # window that ISN'T this just-created event becomes a warning.
        warnings = _detect_overlaps(
            client,
            headers={
                "Authorization": headers["Authorization"],
                "User-Agent": headers["User-Agent"],
            },
            start=start,
            end=end,
            self_id=event_id,
        )
    finally:
        if http is None:
            client.close()

    web_url = str(web_url_raw) if web_url_raw else None

    DraftRegistry(profile=profile).add(
        DraftEntry(
            kind="event",
            graph_id=event_id,
            web_url=web_url,
            subject=subject,
            created_at=now(),
        )
    )
    InvitationStore(profile=profile).put(
        InvitationState(event_id=event_id, attendees=planned, online_meeting=online_meeting)
    )

    return {
        "event_id": event_id,
        "web_url": web_url,
        "warnings": warnings,
        "planned_attendees": planned.as_dict(),
        "invitations_sent": False,
        "online_meeting": online_meeting,
        "join_url": join_url(event) if isinstance(event, dict) else None,
    }


def _detect_overlaps(
    client: httpx.Client,
    *,
    headers: dict[str, str],
    start: str,
    end: str,
    self_id: str,
) -> list[dict[str, Any]]:
    """Query /me/calendarView for the [start, end] window and report
    any events that aren't `self_id` as overlap warnings.

    Failures are non-fatal — if Graph returns an error here we still
    return the empty warnings list rather than blow up the just-created
    draft. The user sees the draft on their calendar regardless.
    """
    try:
        response = client.get(
            f"{GRAPH_BASE}/me/calendarView",
            headers=headers,
            params={
                "startDateTime": start,
                "endDateTime": end,
                "$select": "id,subject,start,end,organizer",
            },
        )
        response.raise_for_status()
        raw = response.json().get("value", []) or []
    except httpx.HTTPError:
        return []

    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for event in raw:
        if not isinstance(event, dict):
            continue
        if event.get("id") == self_id:
            continue
        organizer = (event.get("organizer") or {}).get("emailAddress") or {}
        out.append(
            {
                "type": "overlap",
                "with": {
                    "subject": event.get("subject"),
                    "start": (event.get("start") or {}).get("dateTime"),
                    "end": (event.get("end") or {}).get("dateTime"),
                    "organizer": organizer.get("address") or organizer.get("name"),
                },
            }
        )
    return out
