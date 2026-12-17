# SPDX-License-Identifier: MIT OR Apache-2.0
# SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
# SPDX-FileContributor: David Koller <david.koller@xmv.de>
"""Pins the fences of the operator-run `scripts/live_check_invitations.py`.

The script reaches a real person, so its limits must not drift: one
attendee, one fixed subject, and a guard that stops before any
call when the event is not one this run created or carries anyone else.
No network here; the Graph read is replaced.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "live_check_invitations.py"


@pytest.fixture
def script() -> ModuleType:
    # The script sets consent flags in os.environ at import; keep them
    # out of every other test.
    saved = dict(os.environ)
    try:
        spec = importlib.util.spec_from_file_location("live_check_invitations", _SCRIPT)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules["live_check_invitations"] = module
        spec.loader.exec_module(module)
        return module
    finally:
        os.environ.clear()
        os.environ.update(saved)
        sys.modules.pop("live_check_invitations", None)


ATTENDEE = "colleague@example.com"


def test_fixed_subject(script: ModuleType) -> None:
    assert script.SUBJECT == "MCP-Server-Test"


@pytest.mark.parametrize(
    ("attendee", "allowed"),
    [
        ("Colleague@Example.com", True),
        ("me@example.com", False),
        ("someone@elsewhere.example", False),
        ("a@example.com,b@example.com", False),
        ("", False),
    ],
)
def test_attendee_must_be_one_colleague(script: ModuleType, attendee: str, allowed: bool) -> None:
    assert script.attendee_allowed("me@example.com", attendee) is allowed


def test_unknown_account_is_refused(script: ModuleType) -> None:
    assert script.attendee_allowed("", ATTENDEE) is False


def _run_with(script: ModuleType, event: dict[str, Any] | None) -> Any:
    run = script.Run("work", ATTENDEE)
    run.created.append("ev-1")
    run._event = lambda event_id: event
    return run


def test_guard_refuses_ids_not_created_by_the_run(script: ModuleType) -> None:
    run = _run_with(script, {"subject": script.SUBJECT, "attendees": []})
    with pytest.raises(script.CheckFailedError, match="not created by this run"):
        run.guard("someone-elses", allowed=set())


def test_guard_refuses_changed_subject(script: ModuleType) -> None:
    run = _run_with(script, {"subject": "Board meeting", "attendees": []})
    with pytest.raises(script.CheckFailedError, match="subject changed"):
        run.guard("ev-1", allowed={ATTENDEE})


def test_guard_refuses_unexpected_attendee(script: ModuleType) -> None:
    run = _run_with(
        script,
        {
            "subject": script.SUBJECT,
            "attendees": [{"emailAddress": {"address": "someone@example.com"}, "type": "required"}],
        },
    )
    with pytest.raises(script.CheckFailedError, match="unexpected attendees"):
        run.guard("ev-1", allowed={ATTENDEE})


def test_guard_accepts_the_expected_state(script: ModuleType) -> None:
    event = {
        "subject": script.SUBJECT,
        "attendees": [{"emailAddress": {"address": "Colleague@Example.com"}, "type": "required"}],
    }
    run = _run_with(script, event)
    assert run.guard("ev-1", allowed={ATTENDEE}) is event
