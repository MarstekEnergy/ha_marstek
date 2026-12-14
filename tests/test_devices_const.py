"""Tests for the integration's UI option lists.

The device model tables (supported types, per-model power versions) live in
aiomarstek and are tested there; this only checks the option order the
integration exposes to Home Assistant. const.py imports only aiomarstek and the
standard library, so it is loaded from its file without triggering the package
``__init__`` (which pulls in Home Assistant).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

CONST = (
    Path(__file__).resolve().parents[1] / "custom_components" / "marstek" / "const.py"
)

_spec = importlib.util.spec_from_file_location("marstek_const", CONST)
assert _spec is not None and _spec.loader is not None
const = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(const)


def test_selectable_modes_are_auto_manual_and_ups() -> None:
    """The select offers the writable work modes; AI and Passive stay read-only."""
    assert set(const.SELECTABLE_MODE_OPTIONS) == {"auto", "manual", "ups"}
    assert "ai" not in const.SELECTABLE_MODE_OPTIONS
    assert "passive" not in const.SELECTABLE_MODE_OPTIONS
