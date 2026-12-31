"""Regression: dedupe registry must not mute recurrences of CLOSED tickets.

A stale `.wup/planfile-tickets.json` entry whose ticket was already
done/canceled used to suppress every future ticket for the same
failure fingerprint — a regression of an old outage became silently
invisible (found live: `docker stop connect-scenario` produced no ticket
because PLF-1950 from a month earlier still held the fingerprint).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from wup import planfile_reporter as reporter_mod
from wup.models.config import PlanfileConfig
from wup.planfile_reporter import PlanfileReporter


def _reporter(tmp_path: Path) -> PlanfileReporter:
    cfg = PlanfileConfig(enabled=True, command="planfile")
    return PlanfileReporter(tmp_path, cfg)


def _seed_dedupe(rep: PlanfileReporter, fingerprint_kwargs: dict, ticket_id: str) -> None:
    fingerprint = rep._fingerprint(**fingerprint_kwargs)
    rep.dedupe_path.parent.mkdir(parents=True, exist_ok=True)
    rep.dedupe_path.write_text(
        json.dumps({fingerprint: {"ticket_id": ticket_id, "service": fingerprint_kwargs["service"], "stage": fingerprint_kwargs["stage"]}}),
        encoding="utf-8",
    )


FAIL = {"service": "svc", "status": "down", "stage": "probe", "message": "connection refused"}


def test_parse_ticket_id_supports_project_specific_prefixes(tmp_path):
    rep = _reporter(tmp_path)

    assert rep._parse_ticket_id("✓ Created STARTER-074: intent failure") == "STARTER-074"
    assert rep._parse_ticket_id("Created PLF-2") == "PLF-2"


def test_open_ticket_still_mutes_recurrence(tmp_path, monkeypatch):
    rep = _reporter(tmp_path)
    _seed_dedupe(rep, FAIL, "PLF-1")

    def fake_run(cmd, **kwargs):
        assert "show" in cmd
        return SimpleNamespace(returncode=0, stdout=json.dumps({"id": "PLF-1", "status": "open"}), stderr="")

    monkeypatch.setattr(reporter_mod.subprocess, "run", fake_run)
    assert rep.report_failure(**FAIL) == "PLF-1"


def test_closed_ticket_refiles_fresh_ticket(tmp_path, monkeypatch):
    rep = _reporter(tmp_path)
    _seed_dedupe(rep, FAIL, "PLF-1")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if "show" in cmd:
            # Closed long ago — beyond the default refile cooldown.
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"id": "PLF-1", "status": "done", "updated_at": "2020-01-01T00:00:00Z"}),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="✓ Created PLF-2: [AUTO-DIAG] wup-svc probe down", stderr="")

    monkeypatch.setattr(reporter_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(rep, "_wait_for_planfile_store_ready", lambda timeout_s=30.0: True)

    assert rep.report_failure(**FAIL) == "PLF-2"
    # registry now points at the fresh ticket
    dedupe = json.loads(rep.dedupe_path.read_text(encoding="utf-8"))
    assert [v["ticket_id"] for v in dedupe.values()] == ["PLF-2"]


def test_build_ticket_command_marks_configured_integrations(tmp_path):
    rep = PlanfileReporter(
        tmp_path,
        PlanfileConfig(enabled=True, integrations=["github"], labels=["wup"]),
    )

    cmd = rep._build_ticket_cmd("test", "description", "")

    assert cmd.count("--integration") == 1
    assert cmd[cmd.index("--integration") + 1] == "github"
    assert "--sync" not in cmd


NAME = "[AUTO-DIAG] wup-svc probe down"


def _synced_reporter(tmp_path: Path, monkeypatch, tickets: list, *, create_times_out=False, sync_times_out=False):
    """A reporter on a fake Planfile store that is slow to create or to synchronise."""
    rep = PlanfileReporter(
        tmp_path,
        PlanfileConfig(enabled=True, integrations=["github"], sync_on_change=True, complete_on_recovery=True),
    )
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if "list" in cmd:
            return SimpleNamespace(returncode=0, stdout=json.dumps(tickets), stderr="")
        if "show" in cmd:
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                next(t for t in tickets if t["id"] == cmd[3])), stderr="")
        if "create" in cmd:
            tickets.append({"id": f"PLF-{len(tickets) + 10}", "name": cmd[3], "status": "open"})
            if create_times_out:
                raise subprocess.TimeoutExpired(cmd, 30)
            return SimpleNamespace(returncode=0, stdout=f"✓ Created {tickets[-1]['id']}", stderr="")
        if "sync" in cmd and sync_times_out:
            raise subprocess.TimeoutExpired(cmd, 30)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(reporter_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(rep, "_wait_for_planfile_store_ready", lambda timeout_s=30.0: True)
    return rep, calls


def _created(calls):
    return [cmd for cmd in calls if "create" in cmd]


@pytest.mark.parametrize("slow", ["create_times_out", "sync_times_out"])
def test_slow_planfile_does_not_lose_the_ticket_number(tmp_path, monkeypatch, slow):
    rep, calls = _synced_reporter(tmp_path, monkeypatch, [], **{slow: True})

    first = rep.report_failure(**FAIL)
    second = rep.report_failure(**{**FAIL, "message": "another message"})

    assert first == second == "PLF-10"
    assert len(_created(calls)) == 1
    rep.clear_service_stage(service="svc", stage="probe")
    assert ["planfile", "ticket", "complete", "PLF-10"] in [cmd[:4] for cmd in calls]


def test_ticket_is_stored_before_it_is_synchronised(tmp_path, monkeypatch):
    rep, calls = _synced_reporter(tmp_path, monkeypatch, [])
    stored = []
    monkeypatch.setattr(rep, "_sync_configured_integrations", lambda ticket_id: stored.append(
        (ticket_id, [v["ticket_id"] for v in rep._load_dedupe().values()])))

    rep.report_failure(**FAIL)

    assert stored == [("PLF-10", ["PLF-10"])]
    assert "--sync" not in _created(calls)[0]


def test_unrecorded_open_ticket_is_reused(tmp_path, monkeypatch):
    rep, calls = _synced_reporter(tmp_path, monkeypatch, [
        {"id": "PLF-9", "name": NAME, "status": "open"},
        {"id": "PLF-10", "name": NAME, "status": "in_progress"},
        {"id": "PLF-11", "name": NAME, "status": "done"},
        {"id": "PLF-12", "name": "[AUTO-DIAG] wup-other probe down", "status": "open"},
    ])

    assert rep.report_failure(**FAIL) == "PLF-10"
    assert not _created(calls)


def test_recovery_completes_open_ticket_when_enabled(tmp_path, monkeypatch):
    rep = PlanfileReporter(
        tmp_path,
        PlanfileConfig(enabled=True, integrations=["github"], sync_on_change=True, complete_on_recovery=True),
    )
    _seed_dedupe(rep, FAIL, "PLF-1")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if "show" in cmd:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"id": "PLF-1", "status": "open"}), stderr="")
        return SimpleNamespace(returncode=0, stdout="Completed PLF-1", stderr="")

    monkeypatch.setattr(reporter_mod.subprocess, "run", fake_run)
    rep.clear_service_stage(service="svc", stage="probe")

    assert json.loads(rep.dedupe_path.read_text(encoding="utf-8")) == {}
    assert ["planfile", "ticket", "complete", "PLF-1"] == calls[-2][:4]
    assert calls[-1] == ["planfile", "sync", "github", ".", "--direction", "to", "--ticket", "PLF-1"]


def test_recovery_keeps_dedupe_entry_when_completion_fails(tmp_path, monkeypatch):
    rep = PlanfileReporter(
        tmp_path,
        PlanfileConfig(enabled=True, complete_on_recovery=True),
    )
    _seed_dedupe(rep, FAIL, "PLF-1")

    def fake_run(cmd, **kwargs):
        if "show" in cmd:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"id": "PLF-1", "status": "open"}), stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="store unavailable")

    monkeypatch.setattr(reporter_mod.subprocess, "run", fake_run)
    rep.clear_service_stage(service="svc", stage="probe")

    assert [value["ticket_id"] for value in json.loads(rep.dedupe_path.read_text(encoding="utf-8")).values()] == ["PLF-1"]


def test_open_sibling_mutes_when_message_differs(tmp_path, monkeypatch):
    """A different failure message must not spawn a sibling ticket while an
    open ticket for the same (service, stage, status) signature exists —
    volatile message details otherwise defeat the fingerprint."""
    rep = _reporter(tmp_path)
    # Seed under a DIFFERENT message fingerprint but the same signature.
    seed = dict(FAIL, message="latency 812 ms > 500 ms")
    fingerprint = rep._fingerprint(**seed)
    rep.dedupe_path.parent.mkdir(parents=True, exist_ok=True)
    rep.dedupe_path.write_text(
        json.dumps({fingerprint: {"ticket_id": "PLF-7", "service": "svc", "stage": "probe", "status": "down"}}),
        encoding="utf-8",
    )

    def fake_run(cmd, **kwargs):
        assert "show" in cmd
        return SimpleNamespace(returncode=0, stdout=json.dumps({"id": "PLF-7", "status": "open"}), stderr="")

    monkeypatch.setattr(reporter_mod.subprocess, "run", fake_run)
    assert rep.report_failure(**dict(FAIL, message="latency 904 ms > 500 ms")) == "PLF-7"


def test_recently_closed_ticket_mutes_within_cooldown(tmp_path, monkeypatch):
    """A flapping probe whose ticket just closed stays muted for the
    cooldown window instead of re-filing on the next event."""
    rep = _reporter(tmp_path)
    _seed_dedupe(rep, FAIL, "PLF-1")

    def fake_run(cmd, **kwargs):
        assert "show" in cmd
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"id": "PLF-1", "status": "done", "updated_at": "2099-01-01T00:00:00Z"}),
            stderr="",
        )

    monkeypatch.setattr(reporter_mod.subprocess, "run", fake_run)
    assert rep.report_failure(**FAIL) == "PLF-1"


def test_observed_close_is_cached_and_skips_later_lookup(tmp_path, monkeypatch):
    """A recorded closed_at is terminal truth: no `ticket show` is needed to
    keep muting within the cooldown."""
    rep = _reporter(tmp_path)
    fingerprint = rep._fingerprint(**FAIL)
    rep.dedupe_path.parent.mkdir(parents=True, exist_ok=True)
    rep.dedupe_path.write_text(
        json.dumps({
            fingerprint: {
                "ticket_id": "PLF-9",
                "service": "svc",
                "stage": "probe",
                "status": "down",
                "closed_at": "2099-01-01T00:00:00+00:00",
            }
        }),
        encoding="utf-8",
    )

    def fake_run(cmd, **kwargs):
        raise AssertionError("no planfile call expected for a cached close")

    monkeypatch.setattr(reporter_mod.subprocess, "run", fake_run)
    assert rep.report_failure(**FAIL) == "PLF-9"


def test_zero_cooldown_refiles_immediately_after_close(tmp_path, monkeypatch):
    """refile_cooldown_seconds=0 restores the pre-throttle semantics: a closed
    ticket re-files on the next failure event."""
    rep = PlanfileReporter(tmp_path, PlanfileConfig(enabled=True, command="planfile", refile_cooldown_seconds=0))
    _seed_dedupe(rep, FAIL, "PLF-1")

    def fake_run(cmd, **kwargs):
        if "show" in cmd:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"id": "PLF-1", "status": "done"}), stderr="")
        return SimpleNamespace(returncode=0, stdout="✓ Created PLF-2: [AUTO-DIAG] wup-svc probe down", stderr="")

    monkeypatch.setattr(reporter_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(rep, "_wait_for_planfile_store_ready", lambda timeout_s=30.0: True)
    assert rep.report_failure(**FAIL) == "PLF-2"


def test_show_error_keeps_muting_conservatively(tmp_path, monkeypatch):
    rep = _reporter(tmp_path)
    _seed_dedupe(rep, FAIL, "PLF-1")

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="boom")

    monkeypatch.setattr(reporter_mod.subprocess, "run", fake_run)
    assert rep.report_failure(**FAIL) == "PLF-1"


@pytest.mark.parametrize("status", ["blocked", "failed"])
def test_mutable_terminal_status_is_not_cached_as_irreversibly_closed(tmp_path, monkeypatch, status):
    """Planfile permits retrying blocked/failed; only done/canceled cannot reopen."""
    rep = _reporter(tmp_path)
    _seed_dedupe(rep, FAIL, "PLF-1")
    observed = []
    def fake_run(cmd, **kwargs):
        assert "show" in cmd, "must not create a sibling for a retryable incident"
        observed.append(cmd)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"id": "PLF-1", "status": status,
                              "updated_at": "2020-01-01T00:00:00Z"}), stderr="")
    monkeypatch.setattr(reporter_mod.subprocess, "run", fake_run)
    assert rep.report_failure(**FAIL) == "PLF-1"
    assert rep.report_failure(**FAIL) == "PLF-1"
    assert len(observed) == 2
    assert all("closed_at" not in entry for entry in json.loads(rep.dedupe_path.read_text()).values())
