# SPDX-License-Identifier: MIT OR Apache-2.0
# SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
# SPDX-FileContributor: David Koller <david.koller@xmv.de>
"""Unit tests for ol_calendar_create_event_draft.

Pins the load-bearing properties:

1. No `attendees` key on the POST payload, ever. Graph sends
   invitations on create whenever an event carries attendees, and
   that cannot be configured; the planned attendees go to the local
   invitation store instead.
2. Conflict detection runs after create and reports overlaps as
   structured warnings, but does NOT abort the create.
3. Registry side effect: the new event is recorded as kind="event".
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from outlook_mcp.auth import get_token
from outlook_mcp.auth.tokens import CachedToken
from outlook_mcp.draft_registry import DraftRegistry
from outlook_mcp.event_invitations import InvitationStore
from outlook_mcp.tools.calendar_create_event_draft import create_event_draft

EVENTS_URL = "https://graph.microsoft.com/v1.0/me/events"
CAL_VIEW_URL = "https://graph.microsoft.com/v1.0/me/calendarView"


class _MemStore:
    def __init__(self) -> None:
        self._d: dict[str, bytes] = {
            "default": CachedToken(
                access_token="AT",
                refresh_token="RT",
                expires_at=time.time() + 3600,
                scope="",
            )
            .to_json()
            .encode()
        }

    def get(self, profile: str) -> bytes | None:
        return self._d.get(profile)

    def set(self, profile: str, value: bytes) -> None:
        self._d[profile] = value

    def delete(self, profile: str) -> None:
        self._d.pop(profile, None)


@pytest.fixture
def fresh_token(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _MemStore()
    monkeypatch.setattr(
        "outlook_mcp.tools.calendar_create_event_draft.get_token",
        lambda profile="default": get_token(profile=profile, store=store),
    )


@pytest.fixture
def isolated_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(
        "outlook_mcp.tools.calendar_create_event_draft.DraftRegistry",
        lambda profile: DraftRegistry(profile=profile, base_dir=tmp_path),
    )
    return tmp_path


# ---------------------------------------------------------------------
# The defining never-auto-invite invariant
# ---------------------------------------------------------------------


@respx.mock
def test_create_event_draft_never_puts_attendees_on_the_event(
    fresh_token: None, isolated_registry: Path
) -> None:
    """If this regresses, every attendee receives an invitation the
    moment the agent "creates a draft"."""
    del fresh_token, isolated_registry
    create_route = respx.post(EVENTS_URL).respond(json={"id": "ev-1", "webLink": "x"})
    respx.get(CAL_VIEW_URL).respond(json={"value": []})
    result = create_event_draft(
        subject="Quick chat",
        start="2026-05-09T14:00:00",
        end="2026-05-09T14:30:00",
        attendees=["anna@example.com"],
        optional_attendees=["bob@example.com"],
        resource_attendees=["room-1@example.com"],
    )
    sent = json.loads(create_route.calls.last.request.read())
    assert "attendees" not in sent
    assert result["invitations_sent"] is False
    assert result["planned_attendees"] == {
        "required": ["anna@example.com"],
        "optional": ["bob@example.com"],
        "resources": ["room-1@example.com"],
    }


@respx.mock
def test_create_event_draft_records_planned_attendees_locally(
    fresh_token: None, isolated_registry: Path
) -> None:
    del fresh_token, isolated_registry
    respx.post(EVENTS_URL).respond(json={"id": "ev-1", "webLink": "x"})
    respx.get(CAL_VIEW_URL).respond(json={"value": []})
    create_event_draft(
        subject="Quick chat",
        start="2026-05-09T14:00:00",
        end="2026-05-09T14:30:00",
        attendees=["anna@example.com"],
        optional_attendees=["bob@example.com"],
        online_meeting=True,
    )
    state = InvitationStore(profile="default").get("ev-1")
    assert state is not None
    assert state.sent is False
    assert state.online_meeting is True
    assert state.attendees.required == ("anna@example.com",)
    assert state.attendees.optional == ("bob@example.com",)


@respx.mock
def test_create_event_draft_response_requested_follows_planned_attendees(
    fresh_token: None, isolated_registry: Path
) -> None:
    """A meeting asks invitees to respond once it is sent; an
    appointment without attendees asks nobody anything."""
    del fresh_token, isolated_registry
    route = respx.post(EVENTS_URL).respond(json={"id": "ev-1", "webLink": "x"})
    respx.get(CAL_VIEW_URL).respond(json={"value": []})
    create_event_draft(subject="a", start="2026-05-09T14:00:00", end="2026-05-09T14:30:00")
    assert json.loads(route.calls.last.request.read())["responseRequested"] is False
    create_event_draft(
        subject="b",
        start="2026-05-09T14:00:00",
        end="2026-05-09T14:30:00",
        attendees=["anna@example.com"],
    )
    assert json.loads(route.calls.last.request.read())["responseRequested"] is True


@respx.mock
def test_create_event_draft_online_meeting_requests_teams(
    fresh_token: None, isolated_registry: Path
) -> None:
    del fresh_token, isolated_registry
    route = respx.post(EVENTS_URL).respond(
        json={
            "id": "ev-1",
            "webLink": "x",
            "isOnlineMeeting": True,
            "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup-join/abc"},
        }
    )
    respx.get(CAL_VIEW_URL).respond(json={"value": []})
    result = create_event_draft(
        subject="Teams",
        start="2026-05-09T14:00:00",
        end="2026-05-09T14:30:00",
        online_meeting=True,
    )
    sent = json.loads(route.calls.last.request.read())
    assert sent["isOnlineMeeting"] is True
    assert sent["onlineMeetingProvider"] == "teamsForBusiness"
    assert result["join_url"] == "https://teams.microsoft.com/l/meetup-join/abc"
    assert result["online_meeting"] is True


@respx.mock
def test_create_event_draft_without_online_meeting_sends_no_teams_keys(
    fresh_token: None, isolated_registry: Path
) -> None:
    del fresh_token, isolated_registry
    route = respx.post(EVENTS_URL).respond(json={"id": "ev-1", "webLink": "x"})
    respx.get(CAL_VIEW_URL).respond(json={"value": []})
    result = create_event_draft(subject="a", start="2026-05-09T14:00:00", end="2026-05-09T14:30:00")
    sent = json.loads(route.calls.last.request.read())
    assert "isOnlineMeeting" not in sent
    assert "onlineMeetingProvider" not in sent
    assert result["join_url"] is None


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"attendees": ["not-an-address"]}, "not an email address"),
        ({"attendees": ["a@example.com"], "optional_attendees": ["A@example.com"]}, "both"),
        ({"attendees": ["a b@example.com"]}, "not an email address"),
    ],
)
def test_create_event_draft_rejects_bad_attendees_before_any_call(
    fresh_token: None, isolated_registry: Path, kwargs: dict[str, Any], match: str
) -> None:
    del fresh_token, isolated_registry
    with respx.mock(base_url="https://graph.microsoft.com") as router:
        with pytest.raises(ValueError, match=match):
            create_event_draft(
                subject="x", start="2026-05-09T14:00:00", end="2026-05-09T14:30:00", **kwargs
            )
        assert not router.calls


@respx.mock
def test_create_event_draft_deduplicates_within_a_list(
    fresh_token: None, isolated_registry: Path
) -> None:
    del fresh_token, isolated_registry
    respx.post(EVENTS_URL).respond(json={"id": "ev-1", "webLink": "x"})
    respx.get(CAL_VIEW_URL).respond(json={"value": []})
    result = create_event_draft(
        subject="x",
        start="2026-05-09T14:00:00",
        end="2026-05-09T14:30:00",
        attendees=["anna@example.com", " Anna@example.com "],
    )
    assert result["planned_attendees"]["required"] == ["anna@example.com"]


# ---------------------------------------------------------------------
# Payload shape
# ---------------------------------------------------------------------


@respx.mock
def test_create_event_draft_payload_shape(fresh_token: None, isolated_registry: Path) -> None:
    del fresh_token, isolated_registry
    create_route = respx.post(EVENTS_URL).respond(json={"id": "ev-1", "webLink": "x"})
    respx.get(CAL_VIEW_URL).respond(json={"value": []})
    create_event_draft(
        subject="Q1 planning",
        start="2026-05-09T09:00:00",
        end="2026-05-09T10:00:00",
        time_zone="Europe/Berlin",
        attendees=["anna@example.com", "bob@example.com"],
        body="**agenda**",
        location="Office",
    )
    sent = json.loads(create_route.calls.last.request.read())
    assert sent["subject"] == "Q1 planning"
    assert sent["start"] == {"dateTime": "2026-05-09T09:00:00", "timeZone": "Europe/Berlin"}
    assert sent["end"] == {"dateTime": "2026-05-09T10:00:00", "timeZone": "Europe/Berlin"}
    assert "attendees" not in sent
    assert sent["body"]["contentType"] == "html"
    assert "<strong>agenda</strong>" in sent["body"]["content"]
    assert sent["location"]["displayName"] == "Office"


@respx.mock
def test_create_event_draft_minimal_payload(fresh_token: None, isolated_registry: Path) -> None:
    """No attendees / body / location: those keys should be absent
    from the payload (don't send empty arrays)."""
    del fresh_token, isolated_registry
    create_route = respx.post(EVENTS_URL).respond(json={"id": "ev-1", "webLink": "x"})
    respx.get(CAL_VIEW_URL).respond(json={"value": []})
    create_event_draft(
        subject="Solo block",
        start="2026-05-09T14:00:00",
        end="2026-05-09T15:00:00",
    )
    sent = json.loads(create_route.calls.last.request.read())
    assert "attendees" not in sent
    assert "body" not in sent
    assert "location" not in sent


# ---------------------------------------------------------------------
# Conflict detection
# ---------------------------------------------------------------------


@respx.mock
def test_create_event_draft_no_overlap_returns_empty_warnings(
    fresh_token: None, isolated_registry: Path
) -> None:
    del fresh_token, isolated_registry
    respx.post(EVENTS_URL).respond(json={"id": "ev-new", "webLink": "x"})
    # calendarView returns only the just-created event itself — no
    # overlap.
    respx.get(CAL_VIEW_URL).respond(
        json={
            "value": [
                {
                    "id": "ev-new",
                    "subject": "Solo block",
                    "start": {"dateTime": "2026-05-09T14:00:00"},
                    "end": {"dateTime": "2026-05-09T15:00:00"},
                    "organizer": {"emailAddress": {"address": "me@example.com"}},
                }
            ]
        }
    )
    result = create_event_draft(
        subject="Solo block",
        start="2026-05-09T14:00:00",
        end="2026-05-09T15:00:00",
    )
    assert result["warnings"] == []


@respx.mock
def test_create_event_draft_overlap_emits_warning_but_creates(
    fresh_token: None, isolated_registry: Path
) -> None:
    """Spike resolution: warn-and-create. The draft IS created even
    when an overlap exists; the agent gets a structured warning to
    decide what to do."""
    del fresh_token, isolated_registry
    respx.post(EVENTS_URL).respond(
        json={"id": "ev-new", "webLink": "https://outlook.office.com/calendar/ev-new"}
    )
    respx.get(CAL_VIEW_URL).respond(
        json={
            "value": [
                {
                    "id": "ev-existing",
                    "subject": "Customer review",
                    "start": {"dateTime": "2026-05-09T14:30:00"},
                    "end": {"dateTime": "2026-05-09T15:30:00"},
                    "organizer": {"emailAddress": {"address": "boss@example.com"}},
                },
                {
                    "id": "ev-new",
                    "subject": "Quick chat",
                    "start": {"dateTime": "2026-05-09T14:00:00"},
                    "end": {"dateTime": "2026-05-09T14:30:00"},
                    "organizer": {"emailAddress": {"address": "me@example.com"}},
                },
            ]
        }
    )
    result = create_event_draft(
        subject="Quick chat",
        start="2026-05-09T14:00:00",
        end="2026-05-09T14:30:00",
    )
    assert result["event_id"] == "ev-new"
    assert result["web_url"] == "https://outlook.office.com/calendar/ev-new"
    assert len(result["warnings"]) == 1
    warning = result["warnings"][0]
    assert warning["type"] == "overlap"
    assert warning["with"]["subject"] == "Customer review"
    assert warning["with"]["organizer"] == "boss@example.com"


@respx.mock
def test_create_event_draft_overlap_check_failure_does_not_abort(
    fresh_token: None, isolated_registry: Path
) -> None:
    """If the overlap-detection round-trip fails for any reason, the
    just-created draft must still be returned. Warnings list is empty
    in that case (we couldn't determine; treat as no overlap)."""
    del fresh_token, isolated_registry
    respx.post(EVENTS_URL).respond(json={"id": "ev-new", "webLink": "x"})
    respx.get(CAL_VIEW_URL).respond(500)
    result = create_event_draft(
        subject="x",
        start="2026-05-09T14:00:00",
        end="2026-05-09T14:30:00",
    )
    assert result["event_id"] == "ev-new"
    assert result["warnings"] == []


# ---------------------------------------------------------------------
# Registry side effect
# ---------------------------------------------------------------------


@respx.mock
def test_create_event_draft_records_event_kind(fresh_token: None, isolated_registry: Path) -> None:
    del fresh_token
    respx.post(EVENTS_URL).respond(
        json={"id": "ev-1", "webLink": "https://outlook.office.com/c/ev-1"}
    )
    respx.get(CAL_VIEW_URL).respond(json={"value": []})
    create_event_draft(
        subject="Meeting",
        start="2026-05-09T14:00:00",
        end="2026-05-09T14:30:00",
    )
    entry = DraftRegistry(profile="default", base_dir=isolated_registry).get("ev-1")
    assert entry is not None
    assert entry.kind == "event"
    assert entry.subject == "Meeting"


# ---------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------


def test_create_event_draft_rejects_blank_subject(
    fresh_token: None, isolated_registry: Path
) -> None:
    del fresh_token, isolated_registry
    with pytest.raises(ValueError, match="subject"):
        create_event_draft(subject="  ", start="2026-05-09T14:00:00", end="2026-05-09T14:30:00")


def test_create_event_draft_rejects_blank_start(fresh_token: None, isolated_registry: Path) -> None:
    del fresh_token, isolated_registry
    with pytest.raises(ValueError, match="start"):
        create_event_draft(subject="x", start="", end="2026-05-09T14:30:00")


def test_create_event_draft_rejects_both_body_kinds(
    fresh_token: None, isolated_registry: Path
) -> None:
    del fresh_token, isolated_registry
    with pytest.raises(ValueError, match="not both"):
        create_event_draft(
            subject="x",
            start="2026-05-09T14:00:00",
            end="2026-05-09T14:30:00",
            body="md",
            body_html="<p>html</p>",
        )


# ---------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------


@respx.mock
def test_create_event_draft_sends_user_agent(fresh_token: None, isolated_registry: Path) -> None:
    del fresh_token, isolated_registry
    create_route = respx.post(EVENTS_URL).respond(json={"id": "ev-1", "webLink": "x"})
    respx.get(CAL_VIEW_URL).respond(json={"value": []})
    create_event_draft(subject="x", start="2026-05-09T14:00:00", end="2026-05-09T14:30:00")
    headers = create_route.calls.last.request.headers
    assert headers["Authorization"] == "Bearer AT"
    assert headers["User-Agent"].startswith("mcp-server-outlook/")


# ---------------------------------------------------------------------
# HTTP error propagation
# ---------------------------------------------------------------------


@respx.mock
def test_create_event_draft_propagates_403(fresh_token: None, isolated_registry: Path) -> None:
    del fresh_token, isolated_registry
    respx.post(EVENTS_URL).respond(403)
    with pytest.raises(httpx.HTTPStatusError):
        create_event_draft(subject="x", start="2026-05-09T14:00:00", end="2026-05-09T14:30:00")
