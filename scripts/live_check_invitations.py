# SPDX-License-Identifier: MIT OR Apache-2.0
# SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
# SPDX-FileContributor: David Koller <david.koller@xmv.de>
"""Operator-run live check of the calendar invitation flow.

THIS SCRIPT TALKS TO THE REAL MICROSOFT 365 CALENDAR OF THE SIGNED-IN
PROFILE AND SENDS MEETING MAIL TO ONE FIXED PERSON. It is not part of
any test layer and no automation runs it. Run it yourself, once, after
agreeing it with the attendee.

Fixed limits, deliberately not configurable:

- the only attendee ever added is the one address given as --attendee;
- every event it creates has exactly the subject SUBJECT;
- it acts only on events it created in this run, and before every call
  that can reach somebody it re-reads the event from Graph and stops
  unless subject and attendees are still exactly what it set;
- the attendee must be a colleague: same mail domain as the signed-in
  account, and not that account itself.

What it does, in order:

  A  create a Teams event without attendees, attendee planned
     -> checks Graph holds no attendees (proves "created unsent")
     -> pauses so you can look at it in Outlook
  B  send the invitation           -> ATTENDEE gets 1 meeting request
  C  move the meeting by 30 min    -> ATTENDEE gets 1 meeting update
  D  cancel with a comment         -> ATTENDEE gets 1 cancellation
  E  create a second event without attendees and withdraw it with
     ol_calendar_cancel_event      -> plain delete, nobody contacted
  F  create a third one and remove it with
     ol_calendar_discard_event_draft -> plain delete, nobody contacted

Whatever happens (error, Ctrl-C), a final clean-up withdraws every event
it created that still exists: cancelled if it has attendees, deleted if
not.

Left behind by design: the cancelled event from D in your Deleted Items,
the request / update / cancellation in your Sent Items, and the three
mails in the attendee's inbox.

Usage (from the repository root):

    uv run --frozen python scripts/live_check_invitations.py \
        --profile work --attendee colleague@example.com
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

SUBJECT = "MCP-Server-Test"
LOCAL_TZ = ZoneInfo("Europe/Berlin")
CANCEL_COMMENT = "MCP-Server-Test is over. This cancellation is part of the test."
BODY = (
    "Automated test of mcp-server-outlook, run by the organiser. "
    "Please ignore it; it is updated and cancelled within minutes."
)

# The tools read their consent flags from the environment when they
# fetch a token. Set them for this process only. SEND stays false: this
# check sends no ordinary mail and needs no Mail.Send.
os.environ["OUTLOOK_ALLOW_DRAFTS"] = "true"
os.environ["OUTLOOK_ALLOW_SEND"] = "false"
os.environ["OUTLOOK_ALLOW_INVITATIONS"] = "true"

import httpx  # noqa: E402

from outlook_mcp.auth import get_token  # noqa: E402
from outlook_mcp.auth.identity import upn_from_access_token  # noqa: E402
from outlook_mcp.tools._common import auth_headers  # noqa: E402
from outlook_mcp.tools._events import (  # noqa: E402
    EventGoneError,
    fetch_event,
    graph_attendees,
    join_url,
)
from outlook_mcp.tools.calendar_cancel_event import cancel_event  # noqa: E402
from outlook_mcp.tools.calendar_create_event_draft import create_event_draft  # noqa: E402
from outlook_mcp.tools.calendar_discard_event_draft import discard_event_draft  # noqa: E402
from outlook_mcp.tools.calendar_send_invitations import send_invitations  # noqa: E402
from outlook_mcp.tools.calendar_update_event import update_meeting  # noqa: E402


class CheckFailedError(RuntimeError):
    pass


def _say(msg: str) -> None:
    print(msg, flush=True)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")


def _default_slot() -> datetime:
    """Next working day, 16:00 local time."""
    day = date.today() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return datetime.combine(day, time(16, 0), tzinfo=LOCAL_TZ)


class Run:
    def __init__(self, profile: str, attendee: str) -> None:
        self.profile = profile
        self.attendee = attendee
        self.created: list[str] = []

    def _event(self, event_id: str) -> dict[str, Any] | None:
        headers = auth_headers(get_token(self.profile))
        with httpx.Client(timeout=30.0) as client:
            try:
                return fetch_event(client, headers, event_id)
            except EventGoneError:
                return None

    def guard(self, event_id: str, *, allowed: set[str]) -> dict[str, Any]:
        """Stop unless the event is ours, has SUBJECT, and its attendees
        are a subset of `allowed`."""
        if event_id not in self.created:
            raise CheckFailedError(f"refusing to touch {event_id!r}: not created by this run")
        event = self._event(event_id)
        if event is None:
            raise CheckFailedError(f"event {event_id!r} vanished")
        if event.get("subject") != SUBJECT:
            raise CheckFailedError(f"subject changed to {event.get('subject')!r}; stopping")
        present = {a.lower() for a in graph_attendees(event).all_addresses()}
        if not present <= {a.lower() for a in allowed}:
            raise CheckFailedError(f"unexpected attendees {sorted(present)}; stopping")
        return event

    def create(self, start: datetime, *, with_attendee: bool) -> str:
        result = create_event_draft(
            subject=SUBJECT,
            start=_iso_utc(start),
            end=_iso_utc(start + timedelta(minutes=30)),
            time_zone="UTC",
            attendees=[self.attendee] if with_attendee else None,
            online_meeting=with_attendee,
            body=BODY,
            profile=self.profile,
        )
        event_id = str(result["event_id"])
        self.created.append(event_id)
        return event_id

    def done(self, event_id: str) -> None:
        """The event was withdrawn by a step; clean-up must not touch it."""
        self.created.remove(event_id)

    def clean_up(self) -> None:
        for event_id in list(self.created):
            try:
                self._clean_one(event_id)
            except Exception as exc:  # keep going; report what is left
                _say(
                    f"  ! clean-up of {event_id} failed ({type(exc).__name__}: {exc}); "
                    "check your calendar for an event named MCP-Server-Test"
                )

    def _clean_one(self, event_id: str) -> None:
        event = self._event(event_id)
        if event is None or event.get("isCancelled"):
            return
        present = graph_attendees(event).all_addresses()
        if event.get("subject") != SUBJECT or not {a.lower() for a in present} <= {
            self.attendee.lower()
        }:
            _say(f"  ! clean-up skipped {event_id}: not in the expected state; remove by hand")
            return
        result = cancel_event(event_id, comment=CANCEL_COMMENT, profile=self.profile)
        _say(f"  clean-up: {result['action']} {event_id} notified={result['notified']}")


def attendee_allowed(upn: str, attendee: str) -> bool:
    """One plain address in the signed-in account's domain, not that account."""
    upn, attendee = upn.lower(), attendee.lower()
    if upn.count("@") != 1 or attendee.count("@") != 1 or "," in attendee or ";" in attendee:
        return False
    return attendee != upn and attendee.split("@")[1] == upn.split("@")[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--profile", required=True, help="OUTLOOK_PROFILE to use, e.g. work")
    parser.add_argument(
        "--start",
        help="local start time Europe/Berlin, YYYY-MM-DDTHH:MM (default: next working day 16:00)",
    )
    parser.add_argument(
        "--attendee", required=True, help="the one colleague who agreed to get the test mails"
    )
    args = parser.parse_args()
    attendee = str(args.attendee).strip()
    start = (
        datetime.strptime(args.start, "%Y-%m-%dT%H:%M").replace(tzinfo=LOCAL_TZ)
        if args.start
        else _default_slot()
    )
    if start <= datetime.now(LOCAL_TZ):
        _say("start must be in the future")
        return 2

    upn = upn_from_access_token(get_token(args.profile)) or ""
    if not attendee_allowed(upn, attendee):
        _say(
            f"{attendee!r} must be a colleague of the signed-in account "
            f"{upn or '(unknown)'}; stopping"
        )
        return 2

    _say(f"Organiser (signed in): {upn}")
    _say(f"Attendee:              {attendee}")
    _say(f"Subject:               {SUBJECT}")
    _say(f"Slot:                  {start:%a %d.%m.%Y %H:%M} Europe/Berlin, 30 min, Teams")
    _say(f"{attendee} will receive one invitation, one update and one cancellation.")
    if input("Type 'yes' to start: ").strip().lower() != "yes":
        _say("Not started.")
        return 1

    run = Run(args.profile, attendee)
    ok = False
    try:
        _say("A  create event, attendee only planned")
        ev = run.create(start, with_attendee=True)
        event = run.guard(ev, allowed=set())
        if graph_attendees(event).all_addresses():
            raise CheckFailedError("Graph shows attendees right after create")
        _say(f"   ok: no attendees in Graph; Teams link: {join_url(event) or 'NOT PRESENT'}")
        _say(f"   look at it in Outlook: {event.get('webLink')}")
        input(f"   Press Enter to send the invitation to {attendee} (Ctrl-C stops and deletes it) ")

        _say("B  send invitation")
        run.guard(ev, allowed=set())
        sent = send_invitations(ev, profile=args.profile)
        if sent["sent_to"] != {"required": [attendee], "optional": [], "resources": []}:
            raise CheckFailedError(f"unexpected sent_to {sent['sent_to']}")
        event = run.guard(ev, allowed={attendee})
        _say(
            f"   ok: sent_to={sent['sent_to']}; Graph attendees now "
            f"{graph_attendees(event).all_addresses()}"
        )

        _say("C  move the meeting by 30 minutes (sends an update)")
        run.guard(ev, allowed={attendee})
        moved = start + timedelta(minutes=30)
        upd = update_meeting(
            ev,
            start=_iso_utc(moved),
            end=_iso_utc(moved + timedelta(minutes=30)),
            time_zone="UTC",
            profile=args.profile,
        )
        _say(f"   ok: notified={upd['notified']}")

        _say("D  cancel with comment")
        run.guard(ev, allowed={attendee})
        res = cancel_event(ev, comment=CANCEL_COMMENT, profile=args.profile)
        if res["action"] != "cancelled":
            raise CheckFailedError(f"expected 'cancelled', got {res['action']!r}")
        run.done(ev)
        _say(f"   ok: notified={res['notified']}")

        _say("E  event without attendees, withdrawn with ol_calendar_cancel_event")
        ev2 = run.create(start, with_attendee=False)
        run.guard(ev2, allowed=set())
        res = cancel_event(ev2, comment="unused", profile=args.profile)
        run.done(ev2)
        if res["action"] != "deleted" or res["notified"]:
            raise CheckFailedError(f"expected a silent delete, got {res}")
        _say("   ok: deleted, nobody notified")

        _say("F  event without attendees, removed with ol_calendar_discard_event_draft")
        ev3 = run.create(start, with_attendee=False)
        run.guard(ev3, allowed=set())
        discard_event_draft(ev3, profile=args.profile)
        run.done(ev3)
        if run._event(ev3) is not None:
            raise CheckFailedError("event still present after discard")
        _say("   ok: deleted")
        ok = True
    except KeyboardInterrupt:
        _say("\nStopped by operator.")
    except CheckFailedError as exc:
        _say(f"\nCHECK FAILED: {exc}")
    except Exception as exc:  # report and still clean up
        _say(f"\nERROR: {type(exc).__name__}: {exc}")
    finally:
        _say("Clean-up")
        run.clean_up()

    _say("PASSED" if ok else "NOT PASSED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
