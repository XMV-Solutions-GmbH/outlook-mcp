# SPDX-License-Identifier: MIT OR Apache-2.0
# SPDX-FileCopyrightText: 2026 XMV Solutions GmbH
# SPDX-FileContributor: David Koller <david.koller@xmv.de>
"""Unit-layer fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_real_registry_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the per-profile draft registry and invitation store at a
    temporary directory, so no unit test can write into the operator's
    real `~/.cache/outlook-mcp`. Tests that patch `DraftRegistry` with
    their own `base_dir` keep doing so; this is the floor underneath."""
    base = tmp_path / "registry"
    monkeypatch.setattr("outlook_mcp.draft_registry.DEFAULT_REGISTRY_DIR", base)
    monkeypatch.setattr("outlook_mcp.event_invitations.DEFAULT_REGISTRY_DIR", base)
    return base
