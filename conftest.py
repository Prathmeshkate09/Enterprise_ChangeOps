"""Firestore emulator requirements shared by the integration suites."""

from __future__ import annotations

import os
import re
import socket
from collections.abc import Generator

import pytest
from pytest import TestReport


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--require-firestore",
        action="store_true",
        help="Require a reachable loopback emulator and run all selected Firestore tests.",
    )


def _emulator_address(value: str) -> tuple[str, int]:
    match = re.fullmatch(r"(127\.0\.0\.1|localhost):([0-9]{1,5})", value)
    if match is None or not 1 <= int(match[2]) <= 65535:
        raise pytest.UsageError("Set FIRESTORE_EMULATOR_HOST to a loopback host and port.")
    return match[1], int(match[2])


def pytest_sessionstart(session: pytest.Session) -> None:
    if session.config.getoption("--require-firestore"):
        address = _emulator_address(os.environ.get("FIRESTORE_EMULATOR_HOST", ""))
        try:
            with socket.create_connection(address, timeout=3):
                pass
        except OSError as error:
            raise pytest.UsageError(
                f"Required Firestore emulator is unreachable at {address[0]}:{address[1]}."
            ) from error


def pytest_collection_finish(session: pytest.Session) -> None:
    if session.config.getoption("--require-firestore") and not any(
        item.get_closest_marker("firestore") for item in session.items
    ):
        raise pytest.UsageError("--require-firestore selected no Firestore integration tests.")


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    if item.get_closest_marker("firestore") is None:
        return
    host = os.environ.get("FIRESTORE_EMULATOR_HOST")
    if not host and not item.config.getoption("--require-firestore"):
        pytest.skip("FIRESTORE_EMULATOR_HOST is not configured")
    _emulator_address(host or "")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Generator[None, TestReport, TestReport]:
    report = yield
    if (
        item.config.getoption("--require-firestore")
        and item.get_closest_marker("firestore") is not None
        and (report.skipped or hasattr(report, "wasxfail"))
    ):
        report.outcome = "failed"
        report.longrepr = f"Required Firestore test did not pass: {item.nodeid}"
        if hasattr(report, "wasxfail"):
            del report.wasxfail
    return report
