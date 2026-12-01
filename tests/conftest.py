"""Shared test setup."""

import pytest


@pytest.fixture(autouse=True)
def _no_network_wait(monkeypatch):
    """The scheduled job waits for the API host before its steps. In tests it
    is there at once, so no test opens a connection or sleeps for it; the
    tests of the wait itself pass their own `reachable`."""
    from jobradar.schedule import job

    monkeypatch.setattr(job, "_reachable", lambda address: True)


@pytest.fixture(autouse=True)
def _no_scheduler(monkeypatch):
    """The doctor asks this machine's scheduler about the job's entry. Tests
    never do: here there is none. The tests of the asking use a fake System."""
    from jobradar.schedule import install

    monkeypatch.setattr(
        install, "current_status", lambda machine=None: install.Status("a scheduler", installed=False)
    )


@pytest.fixture(autouse=True)
def _no_monthly_discovery(monkeypatch):
    """In a test's empty folder the monthly discovery is always due (no
    suggestions file), and the job would run the real one after the steps a
    test gives it. It is due only where a test says so; the tests of the
    due-check itself call jobradar.schedule.job's original, imported before
    this patch."""
    from jobradar.schedule import job

    monkeypatch.setattr(job, "discovery_due", lambda root, today: False)
