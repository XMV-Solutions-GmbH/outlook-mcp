<!--
SPDX-License-Identifier: MIT OR Apache-2.0
SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
SPDX-FileContributor: David Koller <david.koller@xmv.de>
-->

# 0005 — Calendar invitations: create unsent, send on request

- **Status:** Implemented (branch `feat/calendar-invitations`), not yet verified against a live tenant.
- **Date:** 2026-12-17

## Context

The operator wants an agent to set up a Teams meeting in their calendar with required and optional attendees, and to send, update and cancel it, always after approving recipients and content. Until now the project said that `ol_calendar_create_event_draft` creates an event with `responseRequested=false` "so Microsoft Graph never auto-emails attendees", and that the human sends invitations in Outlook.

## What Graph actually does

From the Microsoft Graph v1.0 reference (create event, update event, delete event, `event: cancel`, event resource), checked on 2026-12-17:

| Call | Effect on attendees |
|---|---|
| `POST /me/events` with `attendees` | "When you create an event that includes attendees, the server sends invitations to all attendees. This ensures consistency between the organizer's and attendees' views of the event and can't be configured." |
| `responseRequested=false` | Only says the organiser does not want responses. It does **not** stop the invitation. |
| `PATCH /me/events/{id}` with only `attendees` | "sends a meeting update to only the attendees that have changed". |
| `PATCH` of other fields on a meeting | Sends a meeting update to the attendees. |
| `DELETE /me/events/{id}` on a meeting | "deleting the event on the organizer's calendar sends a cancellation message to the meeting attendees". |
| `POST /me/events/{id}/cancel` with `comment` | Organiser only. Sends the cancellation with the comment and moves the event to Deleted Items. 202. |
| `isDraft` | Read-only signal that Outlook holds unsent *changes*. Graph cannot create an unsent meeting. |
| `isOnlineMeeting` + `onlineMeetingProvider=teamsForBusiness` | Graph creates the Teams meeting and fills `onlineMeeting.joinUrl`. Cannot be turned off again. The join information sits in the body; overwriting the body disables it. |

All of these need only **Calendars.ReadWrite** (delegated). None needs Mail.Send.

**Consequence: the old tool was wrong.** `ol_calendar_create_event_draft` with `attendees` sent invitations at once, despite its description. This record fixes that.

## What was decided

1. **Create without attendees, send with one PATCH.** `ol_calendar_create_event_draft` never puts an `attendees` key on the event. The planned required, optional and resource attendees go into a per-profile store (`<cache>/<profile>/event_invitations.json`) and are returned to the caller. `ol_calendar_send_invitations` adds them with a PATCH whose body is exactly `{"attendees": [...]}`; that is the send. Graph's own rule ("only the attendees that have changed") means each planned attendee gets one meeting request.
2. **A separate switch, `OUTLOOK_ALLOW_INVITATIONS`**, optional, default off, requires `OUTLOOK_ALLOW_DRAFTS=true`. It registers `ol_calendar_send_invitations`, `ol_calendar_update_meeting` and `ol_calendar_cancel_event`. It adds no scope.
3. **Split by whether a call reaches anybody.** The drafts tier keeps tools that reach nobody: create, `ol_calendar_update_event_draft` (unsent events only; changes planned attendees locally) and `ol_calendar_discard_event_draft` (now refuses when Graph shows attendees, because a delete would send cancellations). Everything that sends lives in the invitations tier.
4. **Graph state decides, not only ours.** Every write tool reads the event's `attendees` from Graph first. An event that gained attendees elsewhere (Outlook) is never sent again, never "draft-updated" and never deleted silently.
5. **Every sending tool** opens its description with the same sentence (it reaches other people, needs the operator's approval of recipients and content, report whom it reached), is annotated destructive and open-world, and returns the recipients. `ol_email_send_draft` was brought in line: it reads the draft's recipients before sending and returns them.
6. **Body edits on Teams meetings are refused** in both update tools, because Graph's guidance is that overwriting the body removes the join information. Edit the text in Outlook.

## Why this way

- **Alternatives considered:** a Graph draft meeting (does not exist; `isDraft` is not settable); creating in a secondary calendar and moving (Graph has no move for events, and a copy with attendees sends); creating with attendees and `responseRequested=false` (sends anyway). Create-then-PATCH is the only documented path that keeps "created" and "sent" as two separate, reviewable steps.
- **Cost accepted:** between create and send, Outlook shows the event without attendees, so the human reviews the planned attendees in the tool result rather than in Outlook. If invitations stay off, the human adds attendees in Outlook by hand.
- **Own switch rather than `OUTLOOK_ALLOW_SEND`:** the two govern different things. `OUTLOOK_ALLOW_SEND` also controls whether Mail.Send is requested at sign-in; invitations need no extra scope. An operator can want "agent may send meeting requests" without "agent may send arbitrary mail", or the reverse, and a single switch would force both.
- **Separate state file:** releases up to 0.10.0 read each `drafts.json` row as `DraftEntry(**row)` and fail on unknown keys. The operator may switch between the installed release and this branch on one cache directory.

## Consequences for future maintainers

- Never add `attendees` to a create payload, or to the PATCH of `ol_calendar_update_event_draft`. Unit tests pin both.
- The `notified` field of `ol_calendar_update_meeting` follows the documented Graph behaviour; it is computed, not read back from Exchange. Distribution lists are a known exception (removing a member of a list notifies everyone, per Graph) and are not modelled.
- Recurring meetings are not supported by these tools.
- The live behaviour (one request per attendee on the send PATCH, Teams link present before attendees exist) is verified only by the operator-run `scripts/live_check_invitations.py`. It passed on 2026-12-17: no attendees and a Teams link right after create, then one request, one update and one cancellation in Sent Items. What arrives in the attendee's mailbox was not checked.
