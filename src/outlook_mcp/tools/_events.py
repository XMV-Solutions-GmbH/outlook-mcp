# SPDX-License-Identifier: MIT OR Apache-2.0
# SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
# SPDX-FileContributor: David Koller <david.koller@xmv.de>
"""Shared pieces of the calendar write tools.

What Graph does, in one place (sources and reasoning in
docs/proposals/0005-calendar-invitations.md):

- `POST /me/events` with attendees sends invitations at once. Not
  configurable; `responseRequested=false` does not stop it.
- `PATCH` that carries only `attendees` sends a meeting request or
  update to the attendees that changed, and only to them.
- `PATCH` of other fields on a meeting sends an update to attendees.
- `DELETE` of a meeting in the organiser's calendar sends a
  cancellation; `POST …/cancel` does too and carries a comment.

So the only safe way to hold a meeting unsent is to keep its attendees
off the event until the send step. Every tool here reads the event's
`attendees` from Graph before acting, so a decision about "will this
reach other people" rests on Graph's state and not only on ours.
"""

from __future__ import annotations

from typing import Any

import httpx

from outlook_mcp.event_invitations import PlannedAttendees
from outlook_mcp.markdown import markdown_to_html
from outlook_mcp.tools._common import GRAPH_BASE

# Graph's documented maximum number of attendees on one event.
MAX_ATTENDEES = 500

EVENT_SELECT = (
    "id,subject,start,end,attendees,isOrganizer,isOnlineMeeting,"
    "onlineMeeting,onlineMeetingProvider,isCancelled,webLink,location"
)


class EventStateError(RuntimeError):
    """The event is not in the state this tool acts on.

    Raised before any write, with a message that names the tool to use
    instead.
    """


class EventGoneError(RuntimeError):
    """The event no longer exists in Graph."""

    def __init__(self, event_id: str) -> None:
        super().__init__(
            f"Event {event_id!r} no longer exists in the calendar (Graph answered 404). "
            "Nothing was sent."
        )


def _clean(addresses: list[str] | None, *, label: str, tool: str) -> list[str]:
    out: list[str] = []
    for raw in addresses or []:
        if not isinstance(raw, str):
            raise ValueError(f"{tool}: every address in `{label}` must be a string")
        addr = raw.strip()
        if not addr or "@" not in addr or any(c.isspace() for c in addr):
            raise ValueError(f"{tool}: {raw!r} in `{label}` is not an email address")
        out.append(addr)
    return out


def normalise_attendees(
    *,
    required: list[str] | None,
    optional: list[str] | None,
    resources: list[str] | None,
    tool: str,
) -> PlannedAttendees:
    """Validate and de-duplicate attendee addresses.

    An address may appear in only one of the three lists (Graph keeps
    one attendee per address), compared case-insensitively.
    """
    lists = {
        "required": _clean(required, label="attendees", tool=tool),
        "optional": _clean(optional, label="optional_attendees", tool=tool),
        "resources": _clean(resources, label="resource_attendees", tool=tool),
    }
    seen: dict[str, str] = {}
    deduped: dict[str, list[str]] = {}
    for kind, addrs in lists.items():
        deduped[kind] = []
        for addr in addrs:
            key = addr.lower()
            if key in seen:
                if seen[key] != kind:
                    raise ValueError(
                        f"{tool}: {addr!r} is listed as both {seen[key]} and {kind}; "
                        "an attendee can have only one type"
                    )
                continue
            seen[key] = kind
            deduped[kind].append(addr)
    total = sum(len(v) for v in deduped.values())
    if total > MAX_ATTENDEES:
        raise ValueError(f"{tool}: {total} attendees exceed Graph's limit of {MAX_ATTENDEES}")
    return PlannedAttendees(
        required=tuple(deduped["required"]),
        optional=tuple(deduped["optional"]),
        resources=tuple(deduped["resources"]),
    )


def attendee_payload(planned: PlannedAttendees) -> list[dict[str, Any]]:
    """Graph `attendees` collection for `planned`."""
    out: list[dict[str, Any]] = []
    for kind, addrs in (
        ("required", planned.required),
        ("optional", planned.optional),
        ("resource", planned.resources),
    ):
        out.extend({"emailAddress": {"address": a}, "type": kind} for a in addrs)
    return out


def graph_attendees(event: dict[str, Any]) -> PlannedAttendees:
    """Read the attendees Graph holds on `event`, grouped by type."""
    groups: dict[str, list[str]] = {"required": [], "optional": [], "resource": []}
    for att in event.get("attendees") or []:
        if not isinstance(att, dict):
            continue
        addr = ((att.get("emailAddress") or {}).get("address") or "").strip()
        if not addr:
            continue
        kind = str(att.get("type") or "required").lower()
        groups.setdefault(kind, []).append(addr)
    return PlannedAttendees(
        required=tuple(groups.get("required", [])),
        optional=tuple(groups.get("optional", [])),
        resources=tuple(groups.get("resource", [])),
    )


def body_payload(body: str | None, body_html: str | None, *, tool: str) -> dict[str, str] | None:
    if body is not None and body_html is not None:
        raise ValueError(f"{tool}: pass `body` (Markdown) OR `body_html`, not both")
    if body_html is not None:
        return {"contentType": "html", "content": body_html}
    if body is not None:
        return {"contentType": "html", "content": markdown_to_html(body)}
    return None


def fetch_event(client: httpx.Client, headers: dict[str, str], event_id: str) -> dict[str, Any]:
    """GET the event with the fields the write tools decide on.

    Raises `EventGoneError` on 404 and `httpx.HTTPStatusError` on any
    other non-2xx.
    """
    response = client.get(
        f"{GRAPH_BASE}/me/events/{event_id}",
        headers=headers,
        params={"$select": EVENT_SELECT},
    )
    if response.status_code == 404:
        raise EventGoneError(event_id)
    response.raise_for_status()
    data = response.json()
    return data if isinstance(data, dict) else {}


def join_url(event: dict[str, Any]) -> str | None:
    meeting = event.get("onlineMeeting") or {}
    url = meeting.get("joinUrl") if isinstance(meeting, dict) else None
    return str(url) if url else None


def require_organiser(event: dict[str, Any], event_id: str, *, tool: str) -> None:
    # Graph reports isOrganizer on every event; a missing value is
    # treated as "yes" because every event reaching here was created by
    # this profile in its own calendar.
    if event.get("isOrganizer") is False:
        raise EventStateError(
            f"{tool}: the signed-in user is not the organiser of event {event_id!r}; "
            "only the organiser can send, update or cancel a meeting."
        )
    if event.get("isCancelled") is True:
        raise EventStateError(f"{tool}: event {event_id!r} is already cancelled.")


__all__ = [
    "EVENT_SELECT",
    "MAX_ATTENDEES",
    "EventGoneError",
    "EventStateError",
    "attendee_payload",
    "body_payload",
    "fetch_event",
    "graph_attendees",
    "join_url",
    "normalise_attendees",
    "require_organiser",
]
