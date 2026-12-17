# SPDX-License-Identifier: MIT OR Apache-2.0
# SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
# SPDX-FileContributor: David Koller <david.koller@xmv.de>
"""Unit tests for the meeting tools: send invitations, update, cancel.

Graph is faked with respx; nothing leaves the process. The properties
pinned here:

- Only events this profile created are touched; a foreign id fails
  before any Graph call.
- `ol_calendar_send_invitations` sends with one PATCH whose body is
  `{"attendees": [...]}` and nothing else, and returns whom it sent to.
- Nothing is sent twice, and nothing is sent to an event that already
  carries attendees in Graph.
- `ol_calendar_update_event_draft` never puts attendees on the event;
  `ol_calendar_update_meeting` reports whom Graph notified.
- `ol_calendar_cancel_event` cancels with the comment when there are
  attendees and deletes plainly when there are none.
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
import respx

from outlook_mcp.auth import get_token
from outlook_mcp.auth.tokens import CachedToken
from outlook_mcp.draft_registry import DraftEntry, DraftRegistry
from outlook_mcp.event_invitations import InvitationState, InvitationStore, PlannedAttendees
from outlook_mcp.tools._events import EventGoneError, EventStateError
from outlook_mcp.tools.calendar_cancel_event import cancel_event
from outlook_mcp.tools.calendar_send_invitations import send_invitations
from outlook_mcp.tools.calendar_update_event import update_event_draft, update_meeting
from outlook_mcp.tools.email_update_draft import DraftNotOwnedError

EVENT_URL = "https://graph.microsoft.com/v1.0/me/events/ev-1"
CANCEL_URL = EVENT_URL + "/cancel"

ANNA = "anna@example.com"
BOB = "bob@example.com"
ROOM = "room-1@example.com"


class _MemStore:
    def __init__(self) -> None:
        self._d: dict[str, bytes] = {
            "default": CachedToken(
                access_token="AT", refresh_token="RT", expires_at=time.time() + 3600, scope=""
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


@pytest.fixture(autouse=True)
def fresh_token(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _MemStore()
    for module in (
        "calendar_send_invitations",
        "calendar_update_event",
        "calendar_cancel_event",
    ):
        monkeypatch.setattr(
            f"outlook_mcp.tools.{module}.get_token",
            lambda profile="default": get_token(profile=profile, store=store),
        )


@pytest.fixture(autouse=True)
def owned_event() -> None:
    """`ev-1` was created by this profile (registry entry exists)."""
    DraftRegistry(profile="default").add(
        DraftEntry(kind="event", graph_id="ev-1", web_url=None, subject="Sync", created_at=0.0)
    )


def _plan(*, sent: bool = False, online: bool = False) -> InvitationStore:
    store = InvitationStore(profile="default")
    store.put(
        InvitationState(
            event_id="ev-1",
            attendees=PlannedAttendees(required=(ANNA,), optional=(BOB,), resources=(ROOM,)),
            online_meeting=online,
            sent_at=1.0 if sent else None,
        )
    )
    return store


def _att(addr: str, kind: str = "required") -> dict[str, Any]:
    return {"emailAddress": {"address": addr}, "type": kind}


def _graph_event(**overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "id": "ev-1",
        "subject": "Sync",
        "start": {"dateTime": "2026-12-18T10:00:00", "timeZone": "Europe/Berlin"},
        "end": {"dateTime": "2026-12-18T10:30:00", "timeZone": "Europe/Berlin"},
        "attendees": [],
        "isOrganizer": True,
        "isCancelled": False,
        "isOnlineMeeting": False,
        "webLink": "https://outlook.office365.com/owa/?itemid=ev-1",
    }
    event.update(overrides)
    return event


def _mock_get(**overrides: Any) -> respx.Route:
    return respx.get(url__startswith=EVENT_URL).respond(json=_graph_event(**overrides))


# ---------------------------------------------------------------------
# Ownership: foreign ids never reach Graph
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda: send_invitations("not-ours"),
        lambda: update_event_draft("not-ours", subject="x"),
        lambda: update_meeting("not-ours", subject="x"),
        lambda: cancel_event("not-ours", comment="x"),
    ],
)
def test_foreign_event_is_refused_without_a_graph_call(call: Any) -> None:
    with respx.mock(base_url="https://graph.microsoft.com") as router:
        with pytest.raises(DraftNotOwnedError):
            call()
        assert not router.calls


# ---------------------------------------------------------------------
# ol_calendar_send_invitations
# ---------------------------------------------------------------------


@respx.mock
def test_send_invitations_patches_only_attendees_and_reports_recipients() -> None:
    store = _plan(online=True)
    _mock_get(onlineMeeting={"joinUrl": "https://teams.example/join"}, isOnlineMeeting=True)
    patch = respx.patch(EVENT_URL).respond(json=_graph_event())
    result = send_invitations("ev-1")

    body = json.loads(patch.calls.last.request.read())
    assert body == {
        "attendees": [_att(ANNA, "required"), _att(BOB, "optional"), _att(ROOM, "resource")]
    }
    assert result["sent_to"] == {"required": [ANNA], "optional": [BOB], "resources": [ROOM]}
    assert result["subject"] == "Sync"
    assert result["join_url"] == "https://teams.example/join"
    state = store.get("ev-1")
    assert state is not None and state.sent


@respx.mock
def test_send_invitations_twice_is_refused() -> None:
    _plan(sent=True)
    patch = respx.patch(EVENT_URL).respond(json={})
    with pytest.raises(EventStateError, match="already sent"):
        send_invitations("ev-1")
    assert not patch.called


@respx.mock
def test_send_invitations_without_planned_attendees_is_refused() -> None:
    InvitationStore(profile="default").put(InvitationState(event_id="ev-1"))
    patch = respx.patch(EVENT_URL).respond(json={})
    with pytest.raises(EventStateError, match="no planned attendees"):
        send_invitations("ev-1")
    assert not patch.called


@respx.mock
def test_send_invitations_refuses_when_graph_already_has_attendees() -> None:
    """Someone sent it from Outlook in between. Do not send again."""
    _plan()
    _mock_get(attendees=[_att("carol@example.com")])
    patch = respx.patch(EVENT_URL).respond(json={})
    with pytest.raises(EventStateError, match="already has attendees"):
        send_invitations("ev-1")
    assert not patch.called


@respx.mock
def test_send_invitations_refuses_when_not_organiser() -> None:
    _plan()
    _mock_get(isOrganizer=False)
    patch = respx.patch(EVENT_URL).respond(json={})
    with pytest.raises(EventStateError, match="not the organiser"):
        send_invitations("ev-1")
    assert not patch.called


@respx.mock
def test_send_invitations_event_gone() -> None:
    _plan()
    respx.get(url__startswith=EVENT_URL).respond(404)
    with pytest.raises(EventGoneError):
        send_invitations("ev-1")


@respx.mock
def test_send_invitations_failed_patch_keeps_unsent_state() -> None:
    import httpx

    store = _plan()
    _mock_get()
    respx.patch(EVENT_URL).respond(500)
    with pytest.raises(httpx.HTTPStatusError):
        send_invitations("ev-1")
    state = store.get("ev-1")
    assert state is not None and not state.sent


# ---------------------------------------------------------------------
# ol_calendar_update_event_draft
# ---------------------------------------------------------------------


@respx.mock
def test_update_event_draft_changes_fields_and_planned_attendees_without_sending() -> None:
    store = _plan()
    _mock_get()
    patch = respx.patch(EVENT_URL).respond(json=_graph_event(subject="New"))
    result = update_event_draft(
        "ev-1",
        subject="New",
        start="2026-12-18T11:00:00",
        time_zone="Europe/Berlin",
        optional_attendees=[],
        attendees=[ANNA, "carol@example.com"],
    )
    body = json.loads(patch.calls.last.request.read())
    assert "attendees" not in body
    assert body["subject"] == "New"
    assert body["start"] == {"dateTime": "2026-12-18T11:00:00", "timeZone": "Europe/Berlin"}
    assert body["responseRequested"] is True
    assert result["invitations_sent"] is False
    assert result["planned_attendees"] == {
        "required": [ANNA, "carol@example.com"],
        "optional": [],
        "resources": [ROOM],
    }
    state = store.get("ev-1")
    assert state is not None and state.attendees.optional == () and not state.sent


@respx.mock
def test_update_event_draft_refuses_after_send() -> None:
    _plan(sent=True)
    with pytest.raises(EventStateError, match="ol_calendar_update_meeting"):
        update_event_draft("ev-1", subject="x")


@respx.mock
def test_update_event_draft_refuses_when_graph_has_attendees() -> None:
    _plan()
    _mock_get(attendees=[_att(ANNA)])
    patch = respx.patch(EVENT_URL).respond(json={})
    with pytest.raises(EventStateError, match="send them an update"):
        update_event_draft("ev-1", subject="x")
    assert not patch.called


@respx.mock
def test_update_event_draft_refuses_body_on_teams_meeting() -> None:
    _plan(online=True)
    _mock_get(isOnlineMeeting=True)
    patch = respx.patch(EVENT_URL).respond(json={})
    with pytest.raises(EventStateError, match="join link"):
        update_event_draft("ev-1", body="new text")
    assert not patch.called


@respx.mock
def test_update_event_draft_can_turn_on_teams_but_not_off() -> None:
    _plan()
    _mock_get()
    patch = respx.patch(EVENT_URL).respond(json=_graph_event())
    update_event_draft("ev-1", online_meeting=True)
    body = json.loads(patch.calls.last.request.read())
    assert body == {"isOnlineMeeting": True, "onlineMeetingProvider": "teamsForBusiness"}

    _mock_get(isOnlineMeeting=True)
    with pytest.raises(EventStateError, match="cannot turn"):
        update_event_draft("ev-1", online_meeting=False)


@respx.mock
def test_update_event_draft_with_nothing_to_change() -> None:
    _plan()
    _mock_get()
    with pytest.raises(ValueError, match="nothing to change"):
        update_event_draft("ev-1")


# ---------------------------------------------------------------------
# ol_calendar_update_meeting
# ---------------------------------------------------------------------


def _sent_event(**overrides: Any) -> respx.Route:
    return _mock_get(
        attendees=[_att(ANNA), _att(BOB, "optional"), _att(ROOM, "resource")], **overrides
    )


@respx.mock
def test_update_meeting_refuses_unsent_event() -> None:
    _plan()
    with pytest.raises(EventStateError, match="ol_calendar_update_event_draft"):
        update_meeting("ev-1", subject="x")


@respx.mock
def test_update_meeting_field_change_notifies_all_attendees() -> None:
    _plan(sent=True)
    _sent_event()
    patch = respx.patch(EVENT_URL).respond(json=_graph_event())
    result = update_meeting("ev-1", start="2026-12-18T11:00:00", end="2026-12-18T11:30:00")
    body = json.loads(patch.calls.last.request.read())
    assert "attendees" not in body
    assert result["notified"] == {"updated": [ANNA, BOB, ROOM], "invited": [], "removed": []}
    assert result["changed"] == ["end", "start"]


@respx.mock
def test_update_meeting_attendee_only_change_notifies_only_the_changed() -> None:
    store = _plan(sent=True)
    _sent_event()
    patch = respx.patch(EVENT_URL).respond(json=_graph_event())
    result = update_meeting("ev-1", optional_attendees=["carol@example.com"])
    body = json.loads(patch.calls.last.request.read())
    assert body == {
        "attendees": [
            _att(ANNA, "required"),
            _att("carol@example.com", "optional"),
            _att(ROOM, "resource"),
        ]
    }
    assert result["notified"] == {
        "updated": [],
        "invited": ["carol@example.com"],
        "removed": [BOB],
    }
    state = store.get("ev-1")
    assert state is not None and state.attendees.optional == ("carol@example.com",)


@respx.mock
def test_update_meeting_refuses_to_remove_everyone() -> None:
    _plan(sent=True)
    _sent_event()
    patch = respx.patch(EVENT_URL).respond(json={})
    with pytest.raises(EventStateError, match="ol_calendar_cancel_event"):
        update_meeting("ev-1", attendees=[], optional_attendees=[], resource_attendees=[])
    assert not patch.called


@respx.mock
def test_update_meeting_refuses_body_on_teams_meeting() -> None:
    _plan(sent=True, online=True)
    _sent_event(isOnlineMeeting=True)
    patch = respx.patch(EVENT_URL).respond(json={})
    with pytest.raises(EventStateError, match="join link"):
        update_meeting("ev-1", body_html="<p>x</p>")
    assert not patch.called


@respx.mock
def test_update_meeting_refuses_cancelled_event() -> None:
    _plan(sent=True)
    _sent_event(isCancelled=True)
    with pytest.raises(EventStateError, match="already cancelled"):
        update_meeting("ev-1", subject="x")


# ---------------------------------------------------------------------
# ol_calendar_cancel_event
# ---------------------------------------------------------------------


@respx.mock
def test_cancel_meeting_with_attendees_posts_cancel_with_comment() -> None:
    store = _plan(sent=True)
    _sent_event()
    cancel = respx.post(CANCEL_URL).respond(202)
    delete = respx.delete(EVENT_URL).respond(204)
    result = cancel_event("ev-1", comment="Sorry, moved to January.")
    assert json.loads(cancel.calls.last.request.read()) == {"comment": "Sorry, moved to January."}
    assert not delete.called
    assert result["action"] == "cancelled"
    assert result["notified"] == [ANNA, BOB, ROOM]
    assert result["comment"] == "Sorry, moved to January."
    assert DraftRegistry(profile="default").get("ev-1") is None
    assert store.get("ev-1") is None


@respx.mock
def test_cancel_event_without_attendees_deletes_and_notifies_nobody() -> None:
    _plan()
    _mock_get()
    cancel = respx.post(CANCEL_URL).respond(202)
    delete = respx.delete(EVENT_URL).respond(204)
    result = cancel_event("ev-1", comment="ignored")
    assert delete.called and not cancel.called
    assert result["action"] == "deleted"
    assert result["notified"] == []
    assert result["comment"] is None


@respx.mock
def test_cancel_event_already_gone_cleans_up() -> None:
    _plan()
    respx.get(url__startswith=EVENT_URL).respond(404)
    result = cancel_event("ev-1")
    assert result["action"] == "already_gone"
    assert DraftRegistry(profile="default").get("ev-1") is None


@respx.mock
def test_cancel_refuses_when_not_organiser() -> None:
    _plan(sent=True)
    _sent_event(isOrganizer=False)
    cancel = respx.post(CANCEL_URL).respond(202)
    with pytest.raises(EventStateError, match="not the organiser"):
        cancel_event("ev-1", comment="x")
    assert not cancel.called
    assert DraftRegistry(profile="default").get("ev-1") is not None
