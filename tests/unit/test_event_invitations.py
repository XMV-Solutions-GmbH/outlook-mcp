# SPDX-License-Identifier: MIT OR Apache-2.0
# SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
# SPDX-FileContributor: David Koller <david.koller@xmv.de>
"""Unit tests for the per-profile invitation store."""

from __future__ import annotations

import json
import stat
from pathlib import Path

from outlook_mcp.draft_registry import DraftEntry, DraftRegistry
from outlook_mcp.event_invitations import InvitationState, InvitationStore, PlannedAttendees


def test_round_trip_and_remove(tmp_path: Path) -> None:
    store = InvitationStore(profile="p", base_dir=tmp_path)
    state = InvitationState(
        event_id="ev-1",
        attendees=PlannedAttendees(required=("a@x.de",), optional=("b@x.de",)),
        online_meeting=True,
        sent_at=12.5,
    )
    store.put(state)
    assert InvitationStore(profile="p", base_dir=tmp_path).get("ev-1") == state
    store.remove("ev-1")
    assert store.get("ev-1") is None


def test_file_is_private(tmp_path: Path) -> None:
    InvitationStore(profile="p", base_dir=tmp_path).put(InvitationState(event_id="ev-1"))
    mode = (tmp_path / "p" / "event_invitations.json").stat().st_mode
    assert stat.S_IMODE(mode) == 0o600


def test_corrupt_file_reads_as_empty(tmp_path: Path) -> None:
    (tmp_path / "p").mkdir()
    (tmp_path / "p" / "event_invitations.json").write_text("{not json", encoding="utf-8")
    assert InvitationStore(profile="p", base_dir=tmp_path).get("ev-1") is None


def test_does_not_touch_drafts_json(tmp_path: Path) -> None:
    """Older releases read every drafts.json row as DraftEntry(**row);
    an extra key there would break them. The invitation state lives in
    its own file."""
    DraftRegistry(profile="p", base_dir=tmp_path).add(
        DraftEntry(kind="event", graph_id="ev-1", web_url=None, subject="s", created_at=0.0)
    )
    InvitationStore(profile="p", base_dir=tmp_path).put(
        InvitationState(event_id="ev-1", attendees=PlannedAttendees(required=("a@x.de",)))
    )
    rows = json.loads((tmp_path / "p" / "drafts.json").read_text(encoding="utf-8"))
    assert set(rows[0]) == {"kind", "graph_id", "web_url", "subject", "created_at"}
