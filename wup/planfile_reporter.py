"""Planfile ticket sink for WUP failure signals."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import yaml
from rich.console import Console

from .models.config import PlanfileConfig


class PlanfileReporter:
    """Create deduplicated planfile tickets for WUP-detected failures."""

    def __init__(self, project_root: Path, config: PlanfileConfig, console: Optional[Console] = None):
        self.project_root = Path(project_root)
        self.config = config
        self.console = console or Console()
        self.dedupe_path = self.project_root / config.dedupe_file

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    def report_failure(
        self,
        *,
        service: str,
        status: str,
        stage: str,
        message: str,
        track_file: str = "",
    ) -> Optional[str]:
        """Create a ticket for a failure transition, returning its id when created."""
        if not self.enabled:
            return None

        fingerprint = self._fingerprint(service=service, status=status, stage=stage, message=message)
        dedupe = self._load_dedupe()
        muted_ticket = self._signature_mute(
            dedupe,
            fingerprint=fingerprint,
            service=service,
            stage=stage,
            status=status,
        )
        if muted_ticket:
            return muted_ticket

        name = self._ticket_name(service=service, stage=stage, status=status)
        description = self._ticket_description(
            service=service,
            status=status,
            stage=stage,
            message=message,
            track_file=track_file,
        )
        # The registry can miss a ticket that exists: an interrupted create, or a
        # lost registry file. Use that ticket instead of filing the same one again.
        adopted = self._find_open_ticket(name)
        result = (adopted, "") if adopted else self._create_ticket(
            name=name, description=description, track_file=track_file
        )
        if result is None:
            # A create that timed out may still have stored its ticket.
            adopted = self._find_open_ticket(name)
            if adopted is None:
                return None
            result = (adopted, "")

        ticket_id, stdout = result
        dedupe[fingerprint] = {
            "ticket_id": ticket_id,
            "service": service,
            "status": status,
            "stage": stage,
            "track_file": track_file,
            "stdout": stdout,
        }
        self._save_dedupe(dedupe)
        verb = "reuses" if adopted else "created"
        self.console.print(f"[yellow]🧾 WUP {verb} planfile ticket {ticket_id}: {name}[/yellow]")
        # Only after the number is stored: the network must not decide whether
        # WUP remembers the ticket.
        self._sync_configured_integrations(ticket_id)
        return ticket_id

    def _find_open_ticket(self, name: str) -> Optional[str]:
        """Return the newest unfinished ticket with this exact name, or None."""
        outcome = self._run_planfile([
            self.config.command, "ticket", "list", "--sprint", self.config.sprint,
            "--status", "all", "--format", "json",
        ])
        if outcome is None or outcome[0] != 0:
            return None
        try:
            tickets = json.loads(outcome[1])
        except ValueError:
            return None
        if not isinstance(tickets, list):
            return None
        found = [
            ticket["id"] for ticket in tickets
            if isinstance(ticket, dict) and ticket.get("name") == name
            and self._parse_ticket_id(str(ticket.get("id") or "")) == ticket.get("id")
            and not self._status_is_closed(ticket.get("status"))
        ]
        return max(found, key=lambda ticket_id: int(ticket_id.rsplit("-", 1)[1]), default=None)

    # Only IMMUTABLE_TERMINAL_STATUSES may be cached forever. Planfile's
    # broader TERMINAL_STATUSES includes blocked/failed, which may be retried.
    _CLOSED_STATUSES = {"done", "canceled", "cancelled", "closed"}

    @classmethod
    def _status_is_closed(cls, status: Any) -> bool:
        return str(status or "").strip().lower() in cls._CLOSED_STATUSES

    def _lookup_ticket(self, ticket_id: str) -> Optional[dict[str, Any]]:
        """Return the ticket payload from `planfile ticket show`, or None on any error."""
        try:
            result = subprocess.run(
                [self.config.command, "ticket", "show", ticket_id, "--format", "json"],
                cwd=str(self.project_root),
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        try:
            payload = json.loads(result.stdout or "{}")
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        ticket = payload.get("ticket", payload)
        return ticket if isinstance(ticket, dict) else None

    def _ticket_is_closed(self, ticket_id: str) -> bool:
        """True when the deduped ticket is done/canceled (regression may re-file).

        Conservative on any error (planfile missing, ticket gone, bad JSON):
        treat the ticket as still open so dedupe keeps muting — a wrong True
        would spam duplicate tickets, a wrong False only delays a re-file.
        """
        ticket = self._lookup_ticket(ticket_id)
        if ticket is None:
            return False
        return self._status_is_closed(ticket.get("status"))

    @staticmethod
    def _parse_instant(value: Any) -> Optional[float]:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()

    def _signature_mute(
        self,
        dedupe: dict[str, dict[str, Any]],
        *,
        fingerprint: str,
        service: str,
        stage: str,
        status: str,
    ) -> Optional[str]:
        """Return an existing ticket id that should mute this failure, or None.

        The registry keys dedupe on the exact failure fingerprint
        (service+status+stage+message), but the message carries volatile
        details (latency values, timestamps), so the same incident used to
        file sibling tickets under fresh fingerprints. Two mute rules apply to
        every entry sharing the ``(service, stage, status)`` signature:

        - an entry whose ticket is still open (or unreadable) always mutes;
        - an entry whose ticket reached a terminal status mutes until
          ``refile_cooldown_seconds`` have elapsed since the close, so a
          chronically flapping probe does not open a ticket per event.

        Once a ticket is observed closed its ``closed_at`` is cached in the
        entry — terminal planfile statuses are immutable, so the observation
        never goes stale and future events skip the ``ticket show`` call.
        """
        now = time.time()
        cooldown = float(getattr(self.config, "refile_cooldown_seconds", 0.0) or 0.0)
        changed = False
        latest_closed: tuple[float, str] | None = None
        entries = sorted(dedupe.items(), key=lambda item: item[0] != fingerprint)
        for fp, value in entries:
            if not isinstance(value, dict):
                continue
            same_signature = (
                value.get("service") == service
                and value.get("stage") == stage
                and value.get("status") == status
            )
            if not same_signature and fp != fingerprint:
                continue
            ticket_id = str(value.get("ticket_id") or "").strip()
            if not ticket_id:
                continue
            closed_at = self._parse_instant(value.get("closed_at"))
            if closed_at is None:
                ticket = self._lookup_ticket(ticket_id)
                if ticket is None or not self._status_is_closed(ticket.get("status")):
                    # Open (or conservatively unreadable) ticket still mutes.
                    return ticket_id
                closed_at = self._parse_instant(ticket.get("updated_at")) or now
                value["closed_at"] = datetime.fromtimestamp(
                    closed_at, tz=timezone.utc
                ).isoformat()
                changed = True
            if latest_closed is None or closed_at > latest_closed[0]:
                latest_closed = (closed_at, ticket_id)
        if changed:
            self._save_dedupe(dedupe)
        if latest_closed is not None and now - latest_closed[0] < cooldown:
            return latest_closed[1]
        return None

    def clear_service_stage(
        self, *, service: str, stage: str,
        latency_recovery: Optional[Callable[[str, float], bool]] = None,
    ) -> None:
        """Resolve the ticket and allow a later recurrence to create a new one."""
        if not self.enabled or not self.dedupe_path.exists():
            return
        dedupe = self._load_dedupe()
        matched = {
            key: value for key, value in dedupe.items()
            if value.get("service") == service and value.get("stage") == stage
        }
        if latency_recovery is not None:
            # A passing quick scenario says nothing about the original latency
            # incident. Bind recovery to every URL/baseline in its own evidence.
            if stage != "probe-latency":
                return
            matched = {
                key: value for key, value in matched.items()
                if self._latency_incident_recovered(
                    str(value.get("ticket_id") or ""), latency_recovery
                )
            }
        if not matched:
            return

        removable = set(matched)
        if self.config.complete_on_recovery:
            removable = set()
            for fingerprint, value in matched.items():
                ticket_id = str(value.get("ticket_id") or "").strip()
                if not ticket_id or self._ticket_is_closed(ticket_id):
                    removable.add(fingerprint)
                elif self._complete_recovered_ticket(ticket_id, service, stage):
                    removable.add(fingerprint)

        if removable:
            self._save_dedupe({key: value for key, value in dedupe.items() if key not in removable})

    def _latency_incident_recovered(
        self, ticket_id: str, recovery: Callable[[str, float], bool],
    ) -> bool:
        if not ticket_id:
            return False
        outcome = self._run_planfile([
            self.config.command, "ticket", "show", ticket_id, "--format", "json",
        ])
        if outcome is None or outcome[0] != 0:
            return False
        try:
            payload = json.loads(outcome[1])
            ticket = payload.get("ticket", payload)
            description = ticket["description"]
            summary = description.split("Failure summary:\n", 1)[1].split("\n", 1)[0]
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            return False
        for part in summary.split("; "):
            match = re.fullmatch(
                r"(https?://\S+) \d+(?:\.\d+)? ms vs baseline "
                r"(\d+(?:\.\d+)?) ms \(×\d+(?:\.\d+)?\)", part,
            )
            if match is None or not recovery(match[1], float(match[2])):
                return False
        return True

    def _complete_recovered_ticket(self, ticket_id: str, service: str, stage: str) -> bool:
        """Close the incident ticket once its exact health signal recovers."""
        note = f"WUP recovered: service={service}, stage={stage}."
        outcome = self._run_planfile([
            self.config.command, "ticket", "complete", ticket_id, "--note", note,
        ])
        if outcome is None:
            return False
        returncode, _stdout, stderr = outcome
        if returncode != 0:
            self.console.print(
                f"[yellow]planfile ticket recovery completion failed for {ticket_id}: {stderr or f'rc={returncode}'}[/yellow]"
            )
            return False
        self._sync_configured_integrations(ticket_id)
        return True

    def _sync_configured_integrations(self, ticket_id: str) -> None:
        """Publish one ticket to the configured integrations."""
        if not self.config.sync_on_change:
            return
        for integration in self.config.integrations:
            outcome = self._run_planfile([
                self.config.command, "sync", integration, ".", "--direction", "to",
                "--ticket", ticket_id,
            ])
            if outcome is None:
                continue
            returncode, _stdout, stderr = outcome
            if returncode != 0:
                self.console.print(
                    f"[yellow]planfile {integration} sync failed: {stderr or f'rc={returncode}'}[/yellow]"
                )

    def _build_ticket_cmd(self, name: str, description: str, track_file: str) -> list[str]:
        """Assemble the `planfile ticket create` argv."""
        cmd = [
            self.config.command,
            "ticket",
            "create",
            name,
            "--priority",
            self.config.priority,
            "--sprint",
            self.config.sprint,
            "--source",
            self.config.source,
            "--description",
            description,
        ]
        for label in self.config.labels:
            cmd.extend(["--label", label])
        for integration in self.config.integrations:
            cmd.extend(["--integration", integration])
        # Koru treats Planfile ``files`` as the agent's allowed edit scope.
        # WUP runtime evidence under .wup/.intent is not source code and must
        # remain a description link rather than constraining the agent to edit
        # diagnostics.json or a generated track file.
        if track_file and not self._is_runtime_artifact(track_file):
            cmd.extend(["--files", track_file])
        return cmd

    def _is_runtime_artifact(self, track_file: str) -> bool:
        path = Path(track_file)
        if path.is_absolute():
            try:
                path = path.resolve().relative_to(self.project_root.resolve())
            except ValueError:
                return False
        return bool(path.parts and path.parts[0] in {".wup", ".intent"})

    def _run_planfile(self, cmd: list[str]) -> Optional[tuple[int, str, str]]:
        """Run a planfile command; return (returncode, stdout, stderr) or None on OS/timeout error."""
        try:
            result = subprocess.run(
                cmd,
                cwd=str(self.project_root),
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            action = " ".join(cmd[1:3])
            self.console.print(f"[yellow]planfile {action} did not finish: {type(exc).__name__}[/yellow]")
            return None
        return result.returncode, (result.stdout or "").strip(), (result.stderr or "").strip()

    def _retry_without_files(self, cmd: list[str]) -> Optional[tuple[int, str, str]]:
        """Re-run a ticket command with the `--files <val>` option stripped."""
        stripped = [
            part
            for index, part in enumerate(cmd)
            if not (part == "--files" or (index > 0 and cmd[index - 1] == "--files"))
        ]
        return self._run_planfile(stripped)

    def _create_ticket(self, *, name: str, description: str, track_file: str = "") -> Optional[tuple[str, str]]:
        if not self._wait_for_planfile_store_ready():
            return None

        cmd = self._build_ticket_cmd(name, description, track_file)
        outcome = self._run_planfile(cmd)
        if outcome is None:
            return None
        returncode, stdout, stderr = outcome

        # Older planfile builds reject --files; retry once without it.
        if returncode != 0 and track_file and self._files_option_unsupported(stderr or stdout):
            outcome = self._retry_without_files(cmd)
            if outcome is None:
                return None
            returncode, stdout, stderr = outcome

        if returncode != 0:
            detail = stderr or stdout or f"rc={returncode}"
            self.console.print(f"[yellow]planfile ticket creation failed: {detail}[/yellow]")
            return None

        if not self._wait_for_planfile_store_ready(timeout_s=10.0):
            self.console.print("[yellow]planfile ticket created, but sprint YAML did not become readable[/yellow]")
            return None

        ticket_id = self._parse_ticket_id(stdout) or self._parse_ticket_id(stderr) or "unknown"
        return ticket_id, stdout

    def _wait_for_planfile_store_ready(self, timeout_s: float = 30.0) -> bool:
        """Wait until the current sprint YAML is readable and not mid-write."""
        sprint_path = self.project_root / ".planfile" / "sprints" / f"{self.config.sprint}.yaml"
        if not sprint_path.exists():
            return True

        deadline = time.time() + timeout_s
        last_signature: tuple[int, int] | None = None
        while time.time() < deadline:
            try:
                stat = sprint_path.stat()
                signature = (stat.st_size, stat.st_mtime_ns)
                yaml.safe_load(sprint_path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                time.sleep(0.25)
                last_signature = None
                continue

            if signature == last_signature:
                return True
            last_signature = signature
            time.sleep(0.25)

        self.console.print(
            f"[yellow]planfile ticket creation skipped: {sprint_path} is not stable/readable[/yellow]"
        )
        return False

    def _load_dedupe(self) -> dict[str, dict[str, Any]]:
        if not self.dedupe_path.exists():
            return {}
        try:
            payload = json.loads(self.dedupe_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _save_dedupe(self, payload: dict[str, dict[str, Any]]) -> None:
        self.dedupe_path.parent.mkdir(parents=True, exist_ok=True)
        self.dedupe_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    @staticmethod
    def _fingerprint(*, service: str, status: str, stage: str, message: str) -> str:
        normalized_message = " ".join(message.split())[:500]
        raw = "\0".join([service, status, stage, normalized_message])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _parse_ticket_id(text: str) -> Optional[str]:
        # Planfile projects choose their own ticket prefix (for example PLF,
        # STARTER or API). Do not hard-code the default prefix: otherwise the
        # ticket is created successfully but WUP persists it as ``unknown`` and
        # can no longer inspect its lifecycle for recurrence deduplication.
        match = re.search(r"\b[A-Z][A-Z0-9_]*-\d+\b", text, re.IGNORECASE)
        return match.group(0) if match else None

    @staticmethod
    def _files_option_unsupported(text: str) -> bool:
        lowered = text.lower()
        return "--files" in lowered and ("no such option" in lowered or "unknown option" in lowered)

    @staticmethod
    def _ticket_name(*, service: str, stage: str, status: str) -> str:
        return f"[AUTO-DIAG] wup-{service} {stage} {status}"

    @staticmethod
    def _ticket_description(*, service: str, status: str, stage: str, message: str, track_file: str) -> str:
        track_line = f"\nTrack file: `{track_file}`" if track_file else ""
        return (
            f"WUP detected a `{status}` state for service `{service}` during `{stage}`.\n\n"
            f"Failure summary:\n{message[:4000] or 'No diagnostic message was provided.'}"
            f"{track_line}\n\n"
            "Investigate and fix the failing probe, TestQL scenario, visual diff, or stale diagnostic gate. "
            "After the fix, rerun the relevant WUP/TestQL check and mark this Planfile ticket done."
        )
