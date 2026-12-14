"""Regression tests for the 16-bit request id the firmware echoes back.

A Marstek device answers ``{"id": 68951}`` with ``{"id": 3415}`` (the id modulo
65536), and the client library drops any reply whose id it is not waiting for.
Once the library's process-wide counter passed 65535 every poll timed out with
the device alive, which is what these tests pin down.
"""

from __future__ import annotations

import json

import pytest
from aiomarstek import command_builder

from custom_components.marstek import helpers


@pytest.fixture(autouse=True)
def _restore_library_generator() -> None:
    """Undo the module-level replacement so tests cannot leak into each other."""
    original = command_builder.get_next_request_id
    yield
    command_builder.get_next_request_id = original


def test_ids_stay_inside_the_16_bit_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The counter wraps to 1 after the last id the device can echo."""
    monkeypatch.setattr(
        command_builder, "_request_id", helpers.DEVICE_REQUEST_ID_LIMIT - 1
    )

    assert [helpers._next_request_id() for _ in range(4)] == [
        helpers.DEVICE_REQUEST_ID_LIMIT,
        1,
        2,
        3,
    ]


def test_wrap_recovers_a_counter_that_already_overflowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Installing the wrap fixes a client that is already past the limit.

    This is the field state: the counter stood at 68951 and the device answered
    3415, so the next id must land back inside the echoed range.
    """
    monkeypatch.setattr(command_builder, "_request_id", 68960)

    helpers.install_request_id_wrap()

    assert json.loads(command_builder.get_es_status(0))["id"] == 3426


def test_install_is_idempotent() -> None:
    """Every client creation calls it; the wrapper must not stack."""
    helpers.install_request_id_wrap()
    installed = command_builder.get_next_request_id
    helpers.install_request_id_wrap()

    assert command_builder.get_next_request_id is installed
