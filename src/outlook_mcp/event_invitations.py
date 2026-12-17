# SPDX-License-Identifier: MIT OR Apache-2.0
# SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
# SPDX-FileContributor: David Koller <david.koller@xmv.de>
"""Per-profile record of the attendees planned for events this server created.

Microsoft Graph sends invitations as soon as an event with attendees
exists in the organiser's calendar, and that cannot be switched off
(see docs/proposals/0005-calendar-invitations.md). So
`ol_calendar_create_event_draft` creates the event *without* attendees
and keeps the planned list here. `ol_calendar_send_invitations` later
adds them with a single PATCH, which is the moment Graph sends.

Layout: `<base_dir>/<profile>/event_invitations.json`, mode 0o600,
atomic write. Deliberately a separate file from `drafts.json`: older
releases read each `drafts.json` row as `DraftEntry(**row)` and would
fail on an unknown key, and both versions can share one cache
directory while an operator switches between them.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

from outlook_mcp.draft_registry import DEFAULT_REGISTRY_DIR

_LOCK = threading.Lock()


@dataclass(frozen=True)
class PlannedAttendees:
    """Addresses by Graph attendee type."""

    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    resources: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        return not (self.required or self.optional or self.resources)

    def all_addresses(self) -> list[str]:
        return [*self.required, *self.optional, *self.resources]

    def as_dict(self) -> dict[str, list[str]]:
        return {
            "required": list(self.required),
            "optional": list(self.optional),
            "resources": list(self.resources),
        }


@dataclass(frozen=True)
class InvitationState:
    """Planned attendees of one event, and whether they were sent.

    `sent_at` is epoch seconds of the PATCH that added the attendees,
    or None while the event is still an unsent draft.
    """

    event_id: str
    attendees: PlannedAttendees = field(default_factory=PlannedAttendees)
    online_meeting: bool = False
    sent_at: float | None = None

    @property
    def sent(self) -> bool:
        return self.sent_at is not None


class InvitationStore:
    """File-backed `event_id -> InvitationState`, scoped to one profile."""

    def __init__(self, profile: str, base_dir: Path | None = None) -> None:
        self._dir = (base_dir if base_dir is not None else DEFAULT_REGISTRY_DIR) / profile
        self._file = self._dir / "event_invitations.json"

    def get(self, event_id: str) -> InvitationState | None:
        return self._read().get(event_id)

    def put(self, state: InvitationState) -> None:
        with _LOCK:
            rows = self._read()
            rows[state.event_id] = state
            self._write(rows)

    def remove(self, event_id: str) -> None:
        with _LOCK:
            rows = self._read()
            if rows.pop(event_id, None) is not None:
                self._write(rows)

    def _read(self) -> dict[str, InvitationState]:
        if not self._file.exists():
            return {}
        try:
            raw = json.loads(self._file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
        out: dict[str, InvitationState] = {}
        if not isinstance(raw, dict):
            return out
        for event_id, row in raw.items():
            if not isinstance(row, dict):
                continue
            att = row.get("attendees") or {}
            out[event_id] = InvitationState(
                event_id=event_id,
                attendees=PlannedAttendees(
                    required=tuple(att.get("required") or ()),
                    optional=tuple(att.get("optional") or ()),
                    resources=tuple(att.get("resources") or ()),
                ),
                online_meeting=bool(row.get("online_meeting", False)),
                sent_at=row.get("sent_at"),
            )
        return out

    def _write(self, rows: dict[str, InvitationState]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        payload = {
            event_id: {
                "attendees": state.attendees.as_dict(),
                "online_meeting": state.online_meeting,
                "sent_at": state.sent_at,
            }
            for event_id, state in rows.items()
        }
        fd, tmp_path = tempfile.mkstemp(prefix="invitations-", suffix=".json.tmp", dir=self._dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self._file)
        except OSError:
            try:
                Path(tmp_path).unlink()
            except FileNotFoundError:
                pass
            raise


__all__ = ["InvitationState", "InvitationStore", "PlannedAttendees"]
