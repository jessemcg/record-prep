#!/usr/bin/env python3
"""Run one RecordPrep PI skill in PI's native interactive terminal UI."""

from __future__ import annotations

import json
import os
import select
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence


MINIMUM_PI_VERSION = (0, 80)
SUMMARY_RESOURCE_MINIMUM_PI_VERSION = (0, 85)
AUTO_EXIT_EXTENSION_NAME = "recordprep-auto-exit.ts"
SUMMARY_EXTENSION_NAME = "recordprep-summary-tools.ts"
SYNTHESIS_EXTENSION_NAME = "recordprep-summary-synthesis-tools.ts"
MINUTE_EXTENSION_NAME = "recordprep-minute-tools.ts"
PROFILE_MINUTE_EXTENSION_NAME = "recordprep-profile-minute-tools.ts"
PROFILE_NATIVE_EXTENSION_NAME = "recordprep-profile-native-tools.ts"
CASE_NAME_EXTENSION_NAME = "recordprep-case-name-tools.ts"
CLASSIFICATION_REVIEW_EXTENSION_NAME = "recordprep-classification-review-tools.ts"
MINUTE_SKILL_NAME = "recordprep-summarize-minutes"
MINUTE_STEP_ID = "create_minute_order_summaries"

SUMMARY_STAGE_KINDS = {
    "create_hearing_summaries": "hearings",
    "create_report_summaries": "reports",
    "create_motion_summaries": "motions",
}
SUMMARY_SKILL_NAMES = {
    "hearings": {
        "extract": "recordprep-extract-hearing",
        "synthesize": "recordprep-synthesize-hearings",
    },
    "reports": {
        "extract": "recordprep-extract-report",
        "synthesize": "recordprep-synthesize-reports",
    },
    "motions": {
        "extract": "recordprep-extract-motion",
        "synthesize": "recordprep-synthesize-motions",
    },
}
SUMMARY_TOOL_ALLOWLISTS = {
    "extract": "recordprep_get_source,recordprep_submit_extraction",
    "synthesize": (
        "recordprep_get_facts,recordprep_submit_summary_section,"
        "recordprep_finish_summary,recordprep_synthesis_scratchpad"
    ),
}

STAGE_STATUS_ARTIFACT = "recordprep-pi-stage-status"
STAGE_STATUS_RELATIVE = Path("temp") / ".pi_stage_status.json"

DEFAULT_POLL_INTERVAL_SECONDS = 1.0
DEFAULT_STALL_TIMEOUT_SECONDS = 300.0
DEFAULT_STALL_CPU_PER_CORE = 0.25
DEFAULT_STALL_CPU_WINDOW_SECONDS = 30.0
DEFAULT_FORCE_KILL_AFTER_SECONDS = 3.0
try:
    USER_HZ = float(os.sysconf("SC_CLK_TCK"))
except (OSError, TypeError, ValueError):
    USER_HZ = 100.0
STATUS_WRITE_INTERVAL_SECONDS = 10.0
ACTIVITY_RESCAN_SECONDS = 5.0
SESSION_TAIL_BYTES = 65_536


@dataclass(frozen=True, slots=True)
class SkillStage:
    step_id: str
    title: str
    skill_name: str
    tools: str


STAGES = {
    stage.step_id: stage
    for stage in (
        SkillStage("infer_case", "Infer case", "recordprep-infer-case", "read,write,edit"),
        SkillStage("correct_classification_agent", "Correct classification with agent", "recordprep-correct-classification", "read,write,edit"),
        SkillStage(
            "detect_transcript_layout",
            "Detect transcript layout",
            "recordprep-detect-transcript-layout",
            "read,bash,grep,find,ls,write,edit",
        ),
        SkillStage(
            "number_transcript_pages",
            "Number transcript pages",
            "recordprep-number-transcript-pages",
            "read,bash,grep,find,ls,write,edit",
        ),
        SkillStage(
            "build_participant_index",
            "Build participant and witness index",
            "recordprep-build-participant-index",
            "read,bash,grep,find,ls,write,edit",
        ),
        SkillStage(
            "create_case_overview",
            "Create case overview",
            "recordprep-create-case-overview",
            "read,bash,grep,find,ls,write,edit",
        ),
        SkillStage(
            "build_source_map",
            "Build source map",
            "recordprep-build-source-map",
            "read,bash,grep,find,ls",
        ),
    )
}

_active_process: subprocess.Popen[str] | None = None
_stopped = False


def _write(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


def _line(text: str = "") -> None:
    _write(text.rstrip("\n") + "\n")


def _float_env(name: str, default: float) -> float:
    raw = str(os.environ.get(name, "") or "").strip()
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _project_dir() -> Path:
    configured = str(os.environ.get("RECORDPREP_PI_PROJECT_DIR", "") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve(strict=False)
    return Path(__file__).resolve().parents[1]


def _ensure_project_importable(project_dir: Path) -> None:
    """Make the recordprep package importable from the runner subprocess.

    The parent of the staged/project `.pi` directory is the RecordPrep project
    root. Native stages patched sys.path lazily inside their validators; the
    summary stages import recordprep directly, so bootstrap it up front. When
    the configured project directory is a staged copy (tests, private
    workspaces), fall back to the runner's own project root, which always
    carries the recordprep package.
    """
    candidates = [project_dir.parent, Path(__file__).resolve().parents[2]]
    for candidate in candidates:
        if (candidate / "recordprep" / "__init__.py").is_file():
            if str(candidate) not in sys.path:
                sys.path.insert(0, str(candidate))
            return


def _case_bundle() -> Path:
    configured = str(os.environ.get("RECORDPREP_CASE_BUNDLE", "") or "").strip()
    if not configured:
        raise ValueError("RECORDPREP_CASE_BUNDLE is not set.")
    root = Path(configured).expanduser().resolve(strict=False)
    if not (root / "text_pages").is_dir():
        raise ValueError(f"RecordPrep case bundle is missing or invalid: {root}")
    return root


def _pi_command() -> list[str]:
    raw_count = str(os.environ.get("RECORDPREP_PI_COMMAND_ARGC", "0") or "0")
    try:
        count = int(raw_count)
    except ValueError:
        count = 0
    command = [
        str(os.environ.get(f"RECORDPREP_PI_COMMAND_ARG_{index}", "") or "")
        for index in range(max(0, count))
    ]
    command = [value for value in command if value]
    return command or ["pi"]


def _resource_issues(project_dir: Path) -> list[str]:
    issues: list[str] = []
    system_prompt_path = project_dir / "SYSTEM.md"
    try:
        system_prompt = system_prompt_path.read_text(encoding="utf-8")
    except OSError:
        system_prompt = ""
    if not system_prompt.strip():
        issues.append("SYSTEM.md is missing or empty.")
    from recordprep.paths import effective_pi_settings
    try:
        effective_pi_settings(project_dir)
    except (OSError, ValueError) as exc:
        issues.append(f"PI preferences are invalid: {type(exc).__name__}.")
    for stage in STAGES.values():
        skill = project_dir / "skills" / stage.skill_name / "SKILL.md"
        if not skill.is_file():
            issues.append(f"{stage.skill_name}/SKILL.md is missing.")
    for kind_skills in SUMMARY_SKILL_NAMES.values():
        for skill_name in kind_skills.values():
            skill = project_dir / "skills" / skill_name / "SKILL.md"
            if not skill.is_file():
                issues.append(f"{skill_name}/SKILL.md is missing.")
    if not (project_dir / 'skills/recordprep-identify-page-furniture/SKILL.md').is_file():
        issues.append('Page furniture skill missing.')
    if not (project_dir / "skills" / MINUTE_SKILL_NAME / "SKILL.md").is_file():
        issues.append(f"{MINUTE_SKILL_NAME}/SKILL.md is missing.")
    if not (project_dir / "extensions" / MINUTE_EXTENSION_NAME).is_file():
        issues.append(f"extensions/{MINUTE_EXTENSION_NAME} is missing.")
    for name in (PROFILE_MINUTE_EXTENSION_NAME, PROFILE_NATIVE_EXTENSION_NAME, CASE_NAME_EXTENSION_NAME, CLASSIFICATION_REVIEW_EXTENSION_NAME):
        if not (project_dir / "extensions" / name).is_file():
            issues.append(f"extensions/{name} is missing.")
    for name in ("profile-summary-extract.md", "profile-summary-synthesize.md", "profile-participants.md", "profile-overview.md"):
        if not (project_dir / "resources" / name).is_file():
            issues.append(f"resources/{name} is missing.")
    extension_dir = project_dir / "extensions"
    auto_exit_extension = extension_dir / AUTO_EXIT_EXTENSION_NAME
    if not auto_exit_extension.is_file():
        issues.append(f"extensions/{AUTO_EXIT_EXTENSION_NAME} is missing.")
    elif {
        path.name
        for path in extension_dir.iterdir()
        if path.is_file() or path.is_dir()
    } != {AUTO_EXIT_EXTENSION_NAME, SUMMARY_EXTENSION_NAME, SYNTHESIS_EXTENSION_NAME, MINUTE_EXTENSION_NAME, PROFILE_MINUTE_EXTENSION_NAME, PROFILE_NATIVE_EXTENSION_NAME, CASE_NAME_EXTENSION_NAME, CLASSIFICATION_REVIEW_EXTENSION_NAME, 'recordprep-page-furniture-tools.ts'}:
        issues.append(
            "unexpected project-local PI extension resources are present."
        )
    summary_extension = extension_dir / SUMMARY_EXTENSION_NAME
    if not summary_extension.is_file():
        issues.append(f"extensions/{SUMMARY_EXTENSION_NAME} is missing.")
    # Category-guidance resources must parse strictly before any paid work.
    from recordprep import summary_categories

    for kind in summary_categories.CATEGORY_CONTRACTS:
        try:
            summary_categories.load_category_descriptions(kind)
        except summary_categories.SummaryResourceError as exc:
            issues.append(str(exc))
    for obsolete in ("agents", "workflows"):
        if (project_dir / obsolete).exists():
            issues.append(f"obsolete .pi/{obsolete}/ resources are still present.")
    return issues


def _check_pi_version(
    command: Sequence[str],
    *,
    minimum: tuple[int, int] = MINIMUM_PI_VERSION,
) -> None:
    result = subprocess.run(
        [*command, "--version"],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    version = (result.stdout or result.stderr).splitlines()
    first_line = version[0].strip() if version else ""
    match = re.search(r"(?:^|\b)(\d+)\.(\d+)(?:\.\d+)*\b", first_line)
    if (
        result.returncode != 0
        or match is None
        or (int(match.group(1)), int(match.group(2))) < minimum
    ):
        minimum_text = ".".join(str(part) for part in minimum)
        requirement = (
            "The summary stages require"
            if minimum == SUMMARY_RESOURCE_MINIMUM_PI_VERSION
            else "RecordPrep requires"
        )
        raise ValueError(
            f"{requirement} PI {minimum_text} or newer; "
            f"found {first_line or 'unknown'}."
        )


def _resolve_pi_command() -> list[str]:
    """Harden executable resolution before any --version or agent spawn.

    A nonexistent configured path is never attempted. Only `pi` or a known
    legacy default location triggers rediscovery; an arbitrary missing custom
    command fails early with the discovered alternative named.
    """
    command = _pi_command()
    if not command or not command[0]:
        raise ValueError("PI command is empty. Set the PI command in Settings.")
    executable = Path(command[0]).expanduser()
    if str(executable) == "pi":
        from recordprep.pi_runtime import discover_pi_agent_command

        discovered = discover_pi_agent_command(path_env=os.environ.get("PATH"))
        resolved = shutil.which("pi", path=os.environ.get("PATH"))
        command[0] = resolved or discovered
        executable = Path(command[0])
    if os.path.sep in str(executable) or executable.is_absolute():
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError(
                f"PI executable not found at the configured path: {executable}. "
                "Install PI or set the PI command in Settings."
            )
    elif shutil.which(str(executable)) is None:
        from recordprep.pi_runtime import discover_pi_agent_command

        discovered = discover_pi_agent_command(path_env=os.environ.get("PATH"))
        if Path(discovered).is_file():
            raise ValueError(
                f"PI executable {executable!r} was not found on PATH, but the "
                f"discovered PI installation at {discovered} is available; "
                "set the PI command in Settings to that path."
            )
        raise ValueError(
            f"PI executable not found: {executable}. Install PI or set the PI "
            "command in Settings."
        )
    command[0] = str(executable)
    return command


def _stage_prompt(stage: SkillStage, root: Path, project_dir: Path) -> str:
    project_root = project_dir.parent
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from recordprep.skill_commands import skill_launch
    instruction = skill_launch(stage.skill_name,
        f"Run the loaded {stage.skill_name} skill now against the absolute case "
        f"bundle in RECORDPREP_CASE_BUNDLE ({root}). Follow the skill completely, "
        "validate its outputs, and finish with a concise result."
    )
    if stage.step_id == "build_participant_index":
        instruction += (
            "\nProcess one hearing at a time. Use the temporary evidence worklist "
            f"({root / 'temp' / '.participant_worklist.json'}) and read only the "
            "original pages it scopes. Keep each read to a single page file and "
            "never concatenate the complete RT or request large multi-hundred-page "
            "reads. Persist completed hearings incrementally and validate every "
            "batch of up to 5 hearings with --partial before continuing. Preserve "
            "explicit uncertainty as unknown or conflict with hearing-specific "
            "warnings rather than exhaustively loading the record; never infer "
            "testimony from Q/A alone."
        )
    elif stage.step_id == "create_case_overview":
        instruction += (
            f"\nThe exact required output path is: {root / 'artifacts' / 'case_overview.md'}"
            "\nCreate only a concise nonauthoritative orientation aid. Do not "
            "modify manifest.json. Read artifacts/transcript_layout.json first: "
            "when its resolved mode is ct_only, do not read or require "
            "artifacts/participant_index.json — describe roles only as "
            "supported by the available summaries (using the report and minute "
            "summaries and the valid empty hearing summary), and state in "
            "Record Scope that reporter-transcript attribution is unavailable. "
            "Do not infer attendance, sworn testimony, or the absence of "
            "participants from the missing indexing."
        )
    elif stage.step_id == "detect_transcript_layout":
        instruction += (
            "\nSearch text pages first and open only targeted page images as "
            "needed. Publish needs_review instead of guessing when the record "
            "structure is ambiguous. Only the detect skill may write "
            "artifacts/transcript_layout.json."
        )
    elif stage.step_id == "build_source_map":
        instruction += (
            "\nDo not proceed unless transcript numbering, the source summaries, "
            "the transcript layout, and the case overview already validate, plus "
            "participant indexing whenever it applies to the resolved layout "
            "(a clerk's-transcript-only record skips participant indexing). "
            "This is the final Agent Search preparation step."
        )
    return instruction


def _terminate_active_process() -> bool:
    """Terminate the PI process group; report PIDs when it cannot be done."""
    process = _active_process
    if process is None or process.poll() is not None:
        return True
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (OSError, ProcessLookupError) as exc:
        _line(f"[stop] failed to signal PI process group {process.pid}: {exc}")
        try:
            process.terminate()
        except OSError as terminate_exc:
            _line(
                "[stop] PI pid {} (runner pid {}) did not terminate: {}; "
                "the active row stays Pending.".format(
                    process.pid, os.getpid(), terminate_exc
                )
            )
        else:
            _line(
                "[stop] signaled PI pid {} directly, but complete process-group "
                "termination could not be guaranteed; runner pid {} and the "
                "active row stays Pending.".format(process.pid, os.getpid())
            )
        return False
    return True


def _handle_stop(_signum: int, _frame: object) -> None:
    global _stopped
    _stopped = True
    if not _terminate_active_process():
        if _active_process is not None:
            _line(
                "[stop] report these PIDs: runner {} and PI {}.".format(
                    os.getpid(), _active_process.pid
                )
            )


def _set_terminal_foreground_process_group(process_group: int) -> None:
    if not sys.stdin.isatty():
        return
    previous_handler = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    try:
        os.tcsetpgrp(sys.stdin.fileno(), process_group)
    finally:
        signal.signal(signal.SIGTTOU, previous_handler)


def _proc_group_ticks(process_group: int) -> int:
    """Total CPU ticks for every process in PI's process group."""
    total = 0
    found = False
    try:
        stat_paths = Path("/proc").glob("[0-9]*/stat")
        for stat_path in stat_paths:
            try:
                data = stat_path.read_text(encoding="ascii", errors="ignore")
                fields = data.rsplit(")", 1)[1].split()
                if len(fields) < 13 or int(fields[2]) != process_group:
                    continue
                found = True
                total += int(fields[11]) + int(fields[12])
            except (OSError, IndexError, ValueError):
                continue
    except OSError:
        return -1
    return total if found else -1


def _proc_state(pid: int) -> str:
    try:
        data = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="ignore")
        return data.rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return ""


def _session_snapshot(session_dir: Path) -> tuple[float, int]:
    """Return (latest mtime, total size) of session files; (0, 0) when absent."""
    latest = 0.0
    total = 0
    try:
        for path in session_dir.rglob("*"):
            if not path.is_file():
                continue
            try:
                size = path.stat().st_size
                total += size
                latest = max(latest, path.stat().st_mtime)
            except OSError:
                continue
    except OSError:
        pass
    return latest, total


def _event_text(obj: Any) -> str:
    if not isinstance(obj, dict):
        return ""
    for key in ("content", "text", "output", "message", "summary"):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            inner = _event_text(value)
            if inner:
                return inner
    for key in ("type", "event", "role", "name"):
        label = obj.get(key)
        if isinstance(label, str) and label.strip():
            return f"<{label}>"
    return ""


def _summarize_session_line(line: str) -> str:
    try:
        obj = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return line.strip()[:200]
    text = _event_text(obj)
    return (text if text else line.strip())[:300]


def _last_session_activity(session_dir: Path) -> str:
    newest: Path | None = None
    newest_mtime = 0.0
    try:
        for path in session_dir.rglob("*"):
            if not path.is_file():
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime > newest_mtime:
                newest, newest_mtime = path, mtime
    except OSError:
        return ""
    if newest is None:
        return ""
    try:
        with newest.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - SESSION_TAIL_BYTES))
            tail = handle.read(SESSION_TAIL_BYTES)
        lines = tail.decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        if line.strip():
            return _summarize_session_line(line)
    return ""


@dataclass(slots=True)
class StageMonitor:
    """Watch the embedded PI for sustained CPU spin with no session progress.

    The monitor never kills the child; it reports a stalled state once so the
    user can decide. Stop remains the only termination path.
    """

    stage: SkillStage
    root: Path
    session_dir: Path
    pi_pid: int
    runner_pid: int
    poll_interval: float
    stall_timeout: float
    cpu_per_core: float
    cpu_window_seconds: float
    force_kill_after: float
    status_path: Path = field(init=False)
    _last_progress: tuple[float, int] | None = field(default=None, init=False)
    _last_progress_time: float = field(default=0.0, init=False)
    _cpu_window: deque[tuple[float, int]] = field(default_factory=deque, init=False)
    _stall_reported: bool = field(default=False, init=False)
    _stall_message: str | None = field(default=None, init=False)
    _last_activity: str = field(default="started", init=False)
    _last_session_scan: float = field(default=0.0, init=False)
    _last_status_write: float = field(default=0.0, init=False)
    _started_at: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        self.status_path = self.root / STAGE_STATUS_RELATIVE

    def start(self) -> None:
        self._started_at = time.monotonic()
        self._last_progress_time = self._started_at
        self._write_status("running")

    def _write_status(self, state: str, message: str | None = None) -> None:
        payload = {
            "artifact": STAGE_STATUS_ARTIFACT,
            "schema_version": 1,
            "stage": self.stage.step_id,
            "stage_title": self.stage.title,
            "state": state,
            "runner_pid": self.runner_pid,
            "pi_pid": self.pi_pid,
            "last_activity": self._last_activity,
        }
        if message is not None:
            payload["message"] = message
        try:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.status_path.with_name(
                f".{self.status_path.name}.{os.getpid()}.tmp"
            )
            temp.write_text(
                json.dumps(payload, indent=2) + "\n", encoding="utf-8"
            )
            os.replace(temp, self.status_path)
            self._last_status_write = time.monotonic()
        except OSError:
            pass

    def _cpu_rate(self) -> float:
        now = time.monotonic()
        while self._cpu_window and now - self._cpu_window[0][0] > self.cpu_window_seconds:
            self._cpu_window.popleft()
        if len(self._cpu_window) < 2:
            return 0.0
        elapsed = self._cpu_window[-1][0] - self._cpu_window[0][0]
        if elapsed <= 0:
            return 0.0
        return (self._cpu_window[-1][1] - self._cpu_window[0][1]) / elapsed

    def tick(self) -> None:
        now = time.monotonic()
        session = _session_snapshot(self.session_dir)
        if session != self._last_progress and session[0] > 0:
            self._last_progress = session
            self._last_progress_time = now
            if now - self._last_session_scan >= ACTIVITY_RESCAN_SECONDS:
                self._last_session_scan = now
                activity = _last_session_activity(self.session_dir)
                if activity:
                    self._last_activity = activity
        self._cpu_window.append((now, _proc_group_ticks(self.pi_pid)))
        idle_seconds = now - self._last_progress_time
        cpu_rate = self._cpu_rate()
        spin = cpu_rate >= self.cpu_per_core * USER_HZ
        hang = cpu_rate <= 0.0 and idle_seconds >= self.stall_timeout * 2
        if (spin or hang) and idle_seconds >= self.stall_timeout and not self._stall_reported:
            self._stall_reported = True
            state = _proc_state(self.pi_pid)
            message = (
                f"No session activity for {idle_seconds:.0f}s while PI pid "
                f"{self.pi_pid} (state {state or 'unknown'}, CPU {cpu_rate:.0f} "
                f"ticks/s) is not making progress."
            )
            self._stall_message = message
            self._write_status("stalled", message)
            _line()
            _line(
                "\033[33m[stalled]\033[0m " + self.stage.title
                + f"; PI pid {self.pi_pid} is not making progress. "
                + f"Last recorded action: {self._last_activity!r}"
            )
            _line(
                "[stalled] RecordPrep is waiting for you: use the Stop button "
                "to terminate PI; RecordPrep will not kill potentially valid "
                "work automatically."
            )
        elif now - self._last_status_write >= STATUS_WRITE_INTERVAL_SECONDS:
            self._write_status(
                "stalled" if self._stall_reported else "running",
                self._stall_message if self._stall_reported else None,
            )

    def finish(self) -> None:
        try:
            self.status_path.unlink(missing_ok=True)
        except OSError:
            pass


def _validate_stage(stage: SkillStage, root: Path, project_dir: Path) -> list[str]:
    project_root = project_dir.parent
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from recordprep.pi_bundle import validate_pi_step_outputs

    return validate_pi_step_outputs(stage.step_id, root, project_dir=project_dir)


# --- Two-stage summary pipeline ---


def _summary_stage_settings(project_dir: Path, kind: str) -> dict[str, Any]:
    """Custom summary guidance with empty overrides (shared PI preferences)."""
    from recordprep import summary_agents as sa

    return sa.summary_stage_settings(project_dir, kind)


def _extraction_config(
    project_dir: Path,
    kind: str,
    settings: dict[str, Any],
) -> Any:
    """Shared effective-guidance composition (summary_agents)."""
    from recordprep import summary_agents as sa

    return sa.effective_extraction_config(project_dir, kind)


def _model_override_flags(phase: str, settings: dict[str, Any]) -> list[str]:
    flags: list[str] = []
    provider = str(settings.get(f"{phase}_provider") or "")
    model = str(settings.get(f"{phase}_model") or "")
    thinking = str(settings.get(f"{phase}_thinking") or "")
    if provider:
        flags.extend(["--provider", provider])
    if model:
        flags.extend(["--model", model])
    if thinking:
        flags.extend(["--thinking", thinking])
    return flags


def _citation_map(root: Path) -> dict[int, str]:
    path = root / "artifacts" / "transcript_page_numbers.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    mapping: dict[int, str] = {}
    for item in payload.get("entries", []):
        if not isinstance(item, dict):
            continue
        page = item.get("file_page")
        try:
            page_number = int(page)
        except (TypeError, ValueError):
            continue
        mapping[page_number] = str(item.get("citation_label") or "")
    return mapping


class _SummaryChildRunner:
    """Run one JSON-mode PI child with sanitized event reporting."""

    def __init__(
        self,
        command: Sequence[str],
        label: str,
        workspace: Path,
        poll_interval: float,
        stall_timeout: float,
        env_overrides: dict[str, str] | None = None,
        metrics_workflow: str | None = None,
        metrics_prefix: Sequence[str] | None = None,
    ) -> None:
        self.metrics_workflow = metrics_workflow
        self.metrics_prefix = metrics_prefix
        self.command = list(command)
        self.label = label
        self.workspace = workspace
        self.poll_interval = poll_interval
        self.stall_timeout = stall_timeout
        self.env_overrides = env_overrides or {}
        self.process: subprocess.Popen[str] | None = None
        self._stall_reported = False
        # Sanitized aggregate telemetry (counts and supplied usage numbers
        # only — never model text, tool arguments/results, notes, or error
        # bodies).
        self._telemetry_usage: dict[str, float] = {}
        self._furniture_turns = 0
        self._furniture_tokens = 0
        self._largest_furniture_turn = 0
        self._furniture_tools = {'inspect_furniture': 0, 'submit_furniture': 0}
        self._furniture_errors = 0
        self._furniture_stop = 'not reported'
        self._peak_reported_context = 0
        self._compaction_count = 0
        self._tool_call_count = 0

    def run(self) -> int:
        global _active_process
        env = os.environ.copy()
        env["TMPDIR"] = str(self.workspace / "tmp")
        env["PI_CODING_AGENT_SESSION_DIR"] = str(self.workspace / "sessions")
        env.update(self.env_overrides)
        (self.workspace / "sessions").mkdir(parents=True, exist_ok=True)
        (self.workspace / "tmp").mkdir(parents=True, exist_ok=True)
        command = self.command
        if self.metrics_workflow is not None and self.metrics_prefix is not None:
            _ensure_project_importable(Path(__file__).resolve().parents[1])
            from recordprep.run_metrics import instrument
            command, env = instrument(command, env, self.metrics_workflow, self.metrics_prefix)
        started = time.monotonic()
        self.process = subprocess.Popen(
            command,
            cwd=self.workspace,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            process_group=0,
        )
        _active_process = self.process
        assert self.process.stdout is not None
        # Timed polling on the raw descriptor instead of a blocking
        # readline(): a silently hanging child must still trigger stall
        # warnings and keep Stop responsive.
        fd = self.process.stdout.fileno()
        os.set_blocking(fd, False)
        buffer = b""
        last_activity = time.monotonic()
        while True:
            ready, _, _ = select.select([fd], [], [], self.poll_interval)
            if ready:
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    chunk = b""
                if chunk:
                    last_activity = time.monotonic()
                    buffer += chunk
                    while True:
                        newline = buffer.find(b"\n")
                        if newline == -1:
                            break
                        line = buffer[:newline]
                        buffer = buffer[newline + 1 :]
                        self._handle_event(line.decode("utf-8", errors="ignore"))
                elif self.process.poll() is not None:
                    break
            if self.process.poll() is not None and not ready:
                break
            if (
                not self._stall_reported
                and time.monotonic() - last_activity >= self.stall_timeout
            ):
                self._stall_reported = True
                _line(
                    "\033[33m[stalled]\033[0m "
                    f"{self.label}: no PI event activity for "
                    f"{time.monotonic() - last_activity:.0f}s. Use the Stop "
                    "button to terminate it; RecordPrep will not kill "
                    "potentially valid work automatically."
                )
            if _stopped and self.process.poll() is None:
                _terminate_active_process()
        if buffer:
            self._handle_event(buffer.decode("utf-8", errors="ignore"))
        return_code = self.process.wait()
        elapsed = time.monotonic() - started
        _line(
            f"[{self.label}] child exited with code {return_code} after "
            f"{elapsed:.0f}s."
        )
        self._report_telemetry(elapsed)
        _active_process = None
        if _stopped:
            return 130
        return return_code

    def _report_telemetry(self, elapsed: float) -> None:
        """Sanitized aggregate telemetry: counts and supplied usage only.

        Never prints model text, tool arguments/results, scratchpad notes,
        or provider error bodies.
        """
        parts = [f"elapsed {elapsed:.0f}s"]
        if self._furniture_turns:
            parts.append(f'{self._furniture_turns} reported turns, {self._furniture_tokens} tokens summed, '
                         f'largest turn {self._largest_furniture_turn} tokens')
        elif self._telemetry_usage:
            usage_parts = [
                f"{key} {value}"
                for key, value in sorted(self._telemetry_usage.items())
                if isinstance(value, (int, float))
            ]
            if usage_parts:
                parts.append("usage " + ", ".join(usage_parts))
        elif self.label.startswith('page furniture '):
            parts.append('token usage unavailable')
        if self._peak_reported_context:
            parts.append(f"peak reported context {self._peak_reported_context}")
        if self._compaction_count:
            parts.append(f"compactions {self._compaction_count}")
        if self._tool_call_count:
            parts.append(f"tool calls {self._tool_call_count}")
        _line(f"[{self.label}] " + "; ".join(parts) + ".")

    def _handle_event(self, line: str) -> None:
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(event, dict):
            return
        event_type = str(event.get("type") or "")
        furniture = self.label.startswith('page furniture ')
        if furniture and event_type == 'message_end':
            message = event.get('message')
            if isinstance(message, dict) and message.get('role') == 'assistant':
                reason = message.get('stopReason')
                self._furniture_stop = reason if reason in ('stop', 'length', 'error', 'aborted', 'toolUse') else 'other'
                usage = message.get('usage')
                if getattr(self, 'stage_usage', None) is not None:
                    self.stage_usage.record(usage)
                tokens = usage.get('totalTokens') if isinstance(usage, dict) else None
                if type(tokens) is int and tokens > 0:
                    self._furniture_tokens += tokens
                    self._furniture_turns += 1
                    self._largest_furniture_turn = max(self._largest_furniture_turn, tokens)
        if event_type == "tool_execution_start":
            self._tool_call_count += 1
            name = event.get('toolName', 'unknown')
            if furniture and name not in ('inspect_furniture', 'submit_furniture'):
                name = 'unknown'
            _line(f'[{self.label}] tool call: {name}')
        elif furniture and event_type == 'tool_execution_end':
            name = event.get('toolName')
            if name in ('inspect_furniture', 'submit_furniture'):
                self._furniture_tools[name] += 1
                if event.get('isError') is True:
                    self._furniture_errors += 1
                    stage = ('during execution' if 'durationMs' in event else 'before execution or timing unavailable')
                    _line(f'[{self.label}] {name} failed ({stage}).')
        elif event_type in {"agent_start", "turn_end", "agent_end"}:
            _line(f"[{self.label}] {event_type}")
        if "compaction" in event_type:
            self._compaction_count += 1
        self._record_usage(event)

    def _record_usage(self, event: dict) -> None:
        """Fold supplied usage numbers into sanitized aggregate telemetry.

        Only well-typed numbers under known keys are recorded; authoritative
        final-message usage replaces streamed totals instead of
        double-counting, and unknown metadata is simply absent.
        """
        usage = event.get("usage")
        if not isinstance(usage, dict):
            return
        event_type = str(event.get("type") or "")
        final = event_type in {"agent_end", "result"}
        for key in (
            "inputTokens",
            "outputTokens",
            "totalTokens",
            "contextWindow",
        ):
            value = usage.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            if key == "contextWindow":
                self._peak_reported_context = max(
                    self._peak_reported_context, int(value)
                )
                continue
            label = "final_" + key if final else key
            if final:
                # Authoritative final-message usage replaces streamed totals.
                self._telemetry_usage[label] = value
            else:
                self._telemetry_usage[label] = (
                    self._telemetry_usage.get(label, 0) + value
                )


def _check_stop() -> None:
    if _stopped:
        raise _StopRequested()


class _StopRequested(Exception):
    pass


def _staged_workspace(
    project_dir: Path,
    skill_name: str,
    workspace_parent: Path,
    extension_name: str = SUMMARY_EXTENSION_NAME,
) -> tuple[Path, Path, Path]:
    """Stage SYSTEM.md, one skill, and the summary extension into a workspace."""
    workspace = Path(tempfile.mkdtemp(prefix="summary.", dir=workspace_parent))
    staged_pi = workspace / ".pi"
    staged_skill = staged_pi / "skills" / skill_name
    staged_skill.parent.mkdir(parents=True)
    (staged_pi / "extensions").mkdir(parents=True)
    from recordprep.paths import stage_pi_settings
    stage_pi_settings(project_dir, staged_pi / "settings.json")
    shutil.copy2(project_dir / "SYSTEM.md", staged_pi / "SYSTEM.md")
    shutil.copytree(project_dir / "skills" / skill_name, staged_skill)
    shutil.copy2(
        project_dir / "extensions" / extension_name,
        staged_pi / "extensions" / extension_name,
    )
    if extension_name == SYNTHESIS_EXTENSION_NAME:
        shutil.copy2(project_dir / "extensions" / SUMMARY_EXTENSION_NAME,
                     staged_pi / "extensions" / SUMMARY_EXTENSION_NAME)
    return workspace, staged_pi, staged_skill


def _base_child_command(
    pi_command: Sequence[str],
    staged_pi: Path,
    staged_skill: Path,
    tools: str,
    prompt: str,
    settings: dict[str, Any],
    phase: str,
    extension_name: str = SUMMARY_EXTENSION_NAME,
) -> list[str]:
    return [
        *pi_command,
        "--mode",
        "json",
        "--no-session",
        "--approve",
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--no-context-files",
        "--system-prompt",
        str(staged_pi / "SYSTEM.md"),
        "--extension",
        str(staged_pi / "extensions" / extension_name),
        "--skill",
        str(staged_skill / "SKILL.md"),
        "--tools",
        tools,
        *_model_override_flags(phase, settings),
        prompt,
    ]


def _report_capacity_decision(decision: Any, label: str) -> None:
    from recordprep import summary_preflight as preflight

    if decision.level == "ok":
        return
    if decision.level == "fail":
        # check_individual_request raises instead; this is a defensive path.
        raise preflight.PreflightError(decision.message)
    _line(f"\033[33m[warn]\033[0m {decision.message}")


# Placeholder used when capacity could not be resolved at all; every check
# reports its estimate as explicitly unknown instead of pretending capacity.
_UNRESOLVED_CAPACITY = None


def _stage_capacity(
    phase: str,
    kind: str,
    settings: dict[str, Any],
    project_dir: Path,
    models: Sequence[Any] | None,
) -> Any:
    """Resolve one phase's capacity once per stage (single discovery).

    Discovery results are reused across every kind/phase identity match;
    matching is provider-qualified on the full model id. Unknown metadata
    stays visibly unknown instead of being treated as verified capacity.
    """
    from recordprep import summary_preflight as preflight

    from recordprep.paths import pi_settings_path
    return preflight.resolve_stage_capacity(
        settings,
        phase,
        pi_settings_path(project_dir),
        models=models,
    )


def _report_capacity(capacity: Any, phase: str) -> None:
    from recordprep import summary_preflight as preflight

    identity = capacity.identity
    _line(
        f"[{phase}] model: {identity.provider}/{identity.model_id} "
        f"({identity.model_source}; thinking {identity.thinking or 'default'} "
        f"from {identity.thinking_source})"
    )
    if not capacity.known:
        detail = capacity.discovery_error or "no metadata available"
        _line(
            f"\033[33m[warn]\033[0m [{phase}] model capacity metadata is "
            f"unknown ({detail}); PI will enforce its own limit."
        )


def _load_summary_candidate(path: Path, phase: str) -> tuple[dict[str, Any], list[str]]:
    """Treat absent/malformed model output as advisory, not a stage failure.

    Extraction normalizes an unusable candidate to a flagged empty row while
    other documents continue; synthesis falls back to saved digest prose.
    Do not catch execution, Stop, source, or publication failures here.
    """
    code = None
    try:
        candidate = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        code = f"{phase}_candidate_missing"
    except (json.JSONDecodeError, UnicodeDecodeError):
        code = f"{phase}_candidate_malformed"
    else:
        if isinstance(candidate, dict):
            return candidate, []
        code = f"{phase}_candidate_nonobject"
    _line(f"\033[33m[warn]\033[0m {code}; continuing with best-effort output.")
    return {}, [code]


def _run_extraction_child(
    root: Path,
    project_dir: Path,
    pi_command: Sequence[str],
    item: Any,
    extraction_config: Any,
    settings: dict[str, Any],
    workspace_parent: Path,
    cache_candidate: Path,
    extract_capacity: Any | None = None,
) -> dict[str, Any]:
    from recordprep import summary_agents as sa

    kind = extraction_config.kind
    skill_name = SUMMARY_SKILL_NAMES[kind]["extract"]
    workspace, staged_pi, staged_skill = _staged_workspace(
        project_dir, skill_name, workspace_parent
    )
    try:
        if extraction_config.profile is not None:
            from recordprep.summary_profiles import profile_skill_text
            (staged_skill / "SKILL.md").write_text(profile_skill_text(project_dir, skill_name, "extract"), encoding="utf-8")
        spec = sa.build_work_spec(
            item, extraction_config, root, cache_candidate, citation_by_page=_citation_map(root)
        )
        spec_path = workspace / "work_spec.json"
        spec_path.write_text(json.dumps(spec, ensure_ascii=True), encoding="utf-8")
        from recordprep.summary_prompts import extraction_document
        prompt = extraction_document(skill_name, item, extraction_config, cache_candidate).render()
        command = _base_child_command(
            pi_command,
            staged_pi,
            staged_skill,
            SUMMARY_TOOL_ALLOWLISTS["extract"],
            prompt,
            settings,
            "extract",
        )
        # Capacity policy: a known oversized individual source request fails
        # before its paid call; unknown metadata is visibly reported and PI
        # enforces its own limit.
        from recordprep import summary_preflight as preflight

        static = preflight.stage_static_components(project_dir, skill_name,
            **({"profile_phase": "extract"} if extraction_config.profile is not None else {}))
        request_chars = preflight.extraction_request_chars(
            static,
            source_payload_chars=len(spec["source"]),
            prompt_chars=len(prompt),
        )
        decision = preflight.check_individual_request(
            extract_capacity or _UNRESOLVED_CAPACITY,
            request_chars,
            label=f"{item.item_id} extraction",
        )
        _report_capacity_decision(decision, f"{item.item_id} extraction")
        child = _SummaryChildRunner(
            command=command,
            label=f"{kind} extract {item.ordinal}",
            metrics_workflow=skill_name,
            metrics_prefix=pi_command,
            workspace=workspace,
            poll_interval=_float_env(
                "RECORDPREP_PI_STALL_POLL_INTERVAL", DEFAULT_POLL_INTERVAL_SECONDS
            ),
            stall_timeout=_float_env(
                "RECORDPREP_PI_STALL_TIMEOUT_SECONDS", DEFAULT_STALL_TIMEOUT_SECONDS
            ),
            env_overrides={
                "RECORDPREP_SUMMARY_MODE": "extract",
                "RECORDPREP_SUMMARY_WORK_SPEC": str(spec_path),
            },
        )
        return_code = child.run()
        if _stopped:
            raise _StopRequested()
        if return_code != 0:
            raise ValueError(
                f"Extraction for {item.item_id} failed (exit code {return_code}); "
                "the canonical row is unchanged."
            )
        candidate, _flags = _load_summary_candidate(cache_candidate, "extraction")
        return candidate
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def _run_synthesis_child(
    root: Path,
    project_dir: Path,
    pi_command: Sequence[str],
    rows: list[dict[str, Any]],
    synthesis_config: dict[str, Any],
    settings: dict[str, Any],
    kind: str,
    workspace_parent: Path,
    cache_candidate: Path,
    synthesize_capacity: Any | None = None,
) -> tuple[list[Any], list[str]]:
    from recordprep import summary_agents as sa

    skill_name = SUMMARY_SKILL_NAMES[kind]["synthesize"]
    workspace, staged_pi, staged_skill = _staged_workspace(
        project_dir, skill_name, workspace_parent, extension_name=SYNTHESIS_EXTENSION_NAME
    )
    try:
        if "profile_component" in synthesis_config:
            from recordprep.summary_profiles import profile_skill_text
            (staged_skill / "SKILL.md").write_text(profile_skill_text(project_dir, skill_name, "synthesize"), encoding="utf-8")
        dataset = {
            "artifact": "recordprep-summary-digest-dataset",
            "total_rows": len(rows),
            "rows": rows,
            "documents": [sa.document_markdown_block(row) for row in rows],
            "candidate_path": str(cache_candidate),
            "kind": kind,
        }
        dataset_path = workspace / "dataset.json"
        dataset_path.write_text(json.dumps(dataset, ensure_ascii=True), encoding="utf-8")
        from recordprep.summary_prompts import synthesis_document
        prompt = synthesis_document(skill_name, len(rows), synthesis_config, cache_candidate).render()
        command = _base_child_command(
            pi_command,
            staged_pi,
            staged_skill,
            SUMMARY_TOOL_ALLOWLISTS["synthesize"],
            prompt,
            settings,
            "synthesize",
            extension_name=SYNTHESIS_EXTENSION_NAME,
        )
        # Capacity policy: the aggregate synthesis-history estimate counts
        # model-visible components (overview + Markdown blocks, not the
        # internal JSON rows) plus explicit generated/tool-exchange/reasoning
        # allowances. Above the safety margin it warns and proceeds with
        # agent-managed incremental work — never batching or rejection.
        from recordprep import summary_preflight as preflight

        static = preflight.stage_static_components(project_dir, skill_name,
            **({"profile_phase": "synthesize"} if "profile_component" in synthesis_config else {}))
        history_chars = preflight.synthesis_history_chars(
            static,
            overview_chars=len(
                json.dumps(sa.build_dataset_overview(rows), ensure_ascii=True)
            ),
            document_block_chars=[
                len(sa.document_markdown_block(row)) for row in rows
            ],
        )
        decision = preflight.check_aggregate_history(
            synthesize_capacity or _UNRESOLVED_CAPACITY,
            history_chars,
            label=f"{kind} synthesis history",
        )
        _report_capacity_decision(decision, f"{kind} synthesis")
        child = _SummaryChildRunner(
            command=command,
            label=f"{kind} synthesis",
            metrics_workflow=skill_name,
            metrics_prefix=pi_command,
            workspace=workspace,
            poll_interval=_float_env(
                "RECORDPREP_PI_STALL_POLL_INTERVAL", DEFAULT_POLL_INTERVAL_SECONDS
            ),
            stall_timeout=_float_env(
                "RECORDPREP_PI_STALL_TIMEOUT_SECONDS", DEFAULT_STALL_TIMEOUT_SECONDS
            ),
            env_overrides={
                "RECORDPREP_SUMMARY_MODE": "synthesize",
                "RECORDPREP_SUMMARY_DATASET": str(dataset_path),
            },
        )
        return_code = child.run()
        if _stopped:
            raise _StopRequested()
        if return_code != 0:
            raise ValueError(
                f"Synthesis failed (exit code {return_code}); the prior summary "
                "is unchanged."
            )
        candidate, candidate_flags = _load_summary_candidate(cache_candidate, "synthesis")
        sections_payload = candidate.get("sections")
        if not isinstance(sections_payload, list):
            # A candidate without a sections list normalizes to an all-fallback
            # result instead of failing the run.
            sections_payload = []
        # Private candidate diagnostics are validated and republished as
        # sanitized counts only (advisory warnings, never failure gates).
        diagnostics = candidate_flags + sa.normalize_synthesis_diagnostics(
            candidate.get("diagnostics")
        )
        return sections_payload, diagnostics
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def _minute_page_by_date(root: Path) -> dict[str, int]:
    from recordprep import summary_agents as sa

    try:
        entries = json.loads(
            (root / "artifacts" / "minutes_boundaries.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return {}
    mapping: dict[str, int] = {}
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        raw_start = str(entry.get("start_page") or entry.get("start") or "")
        match = re.search(r"\d+", raw_start)
        if not match:
            continue
        date_value = str(entry.get("date") or "").strip()
        if not date_value:
            continue
        key = sa.format_label_date(date_value).lower()
        if key:
            mapping.setdefault(key, int(match.group()))
    return mapping


def _render_and_validate(
    root: Path,
    kind: str,
    rows: list[dict[str, Any]],
    sections: list[Any],
) -> tuple[str, dict[str, tuple[int, int | None]]]:
    from recordprep import summary_agents as sa

    stem = sa.summary_case_stem(root)
    display_name = stem.replace("_", " ") if stem else ""
    if kind == "hearings":
        minutes_by_date = _minute_page_by_date(root)
        heading_pages: dict[str, tuple[int, int | None]] = {}
        for row in rows:
            date_key = str(row.get("label") or "").lower()
            heading_pages[str(row.get("item_id"))] = (
                int(row.get("start_page") or 0),
                minutes_by_date.get(date_key),
            )
    else:
        heading_pages = {
            str(row.get("item_id")): (int(row.get("anchor_page") or row.get("start_page") or 0), None)
            for row in rows
        }
    final_text = sa.render_final_summary(
        kind, display_name, rows, sections, heading_pages
    )
    # Structural checks before replacing any prior summary. These cover
    # renderer integrity, not model quality.
    if "{{quote:" in final_text:
        raise ValueError("rendered summary contains an unresolved quote placeholder.")
    if "](page:" in final_text:
        raise ValueError("rendered summary contains generated page-link markup.")
    expected_headings = len(rows)
    if kind == "hearings":
        heading_count = sum(
            1
            for row in rows
            if sa.render_hearing_heading(str(row.get("label"))) in final_text
        )
    else:
        # Report headings are the human-readable date/name labels themselves.
        heading_count = sum(
            1
            for row in rows
            if sa.render_report_heading(str(row.get("label"))) in final_text
        )
    if heading_count != expected_headings:
        raise ValueError(
            f"rendered summary has {heading_count} document headings; expected "
            f"{expected_headings}."
        )
    return final_text, heading_pages


def _run_summary_stage(stage: SkillStage, root: Path, project_dir: Path) -> int:
    from recordprep import summary_agents as sa

    # summary_editions pulls in PyMuPDF; the GTK app always has it, but the
    # runner must not hard-fail without it. Skipping the removal is safe:
    # edition hash validation marks a superseded edition stale regardless.
    try:
        from recordprep.summary_editions import remove_summary_edition
    except ImportError:
        remove_summary_edition = None
        _line(
            "\033[33m[warn]\033[0m PyMuPDF is unavailable in this interpreter; "
            "the superseded summary edition was not removed. Hash validation "
            "will still mark it stale until it is rebuilt."
        )

    kind = SUMMARY_STAGE_KINDS[stage.step_id]
    from recordprep.case_profiles import resolve_case_profile, read_case_profile_ref, case_profile_publication
    profile = resolve_case_profile(root)
    expected_ref = profile.ref if profile is not None else None
    from recordprep.boundary_profiles import require_current_boundaries
    require_current_boundaries(root, profile, project_dir, verify_source_bytes=True)

    def motion_guard():
        if kind != "motions":
            return None
        from recordprep.case_name_stage import _read, _sha
        watched = [sa.summary_final_path(root, kind), sa.summary_final_meta_path(root, kind),
                   root / "artifacts/motion_groups.json", root / "artifacts/motion_boundaries.json",
                   root / "case_name.txt", root / "manifest.json"]
        from recordprep.classification_files import final_paths
        watched.extend(p for p in final_paths(root) if p.is_file())
        return {str(p): _sha(_read(p, 32 * 1024 * 1024)) if p.exists() or p.is_symlink() else None for p in watched}

    frozen_motion_guard = motion_guard()

    def check_selection():
        if kind == "motions":
            if motion_guard() != frozen_motion_guard:
                raise ValueError("Motion inputs or prior final changed during generation; prior final preserved.")
            current_config = sa.effective_extraction_config(project_dir, kind, profile=profile)
            if current_config.fingerprint != extraction_config.fingerprint:
                raise ValueError("Motion method or model changed during generation; prior final preserved.")
        if read_case_profile_ref(root) != expected_ref:
            raise ValueError("Preparation profile selection changed during the stage; prior final preserved.")
        current_items = sa.build_work_items(root, extraction_config)
        if [(i.item_id, i.generation_sha256) for i in current_items] != [(i.item_id, i.generation_sha256) for i in items]:
            raise ValueError("Summary inputs changed during generation; prior final preserved.")

    def publish_digests(rows):
        with case_profile_publication(root, expected_ref):
            sa.publish_digests(root, kind, items, extraction_config, rows)

    settings = _summary_stage_settings(project_dir, kind)
    extraction_config = (sa.effective_extraction_config(project_dir, kind, profile=profile) if profile is not None
                         else _extraction_config(project_dir, kind, settings))
    if ((profile is not None or kind in ("hearings", "motions")) and not sa.validate_summary_agent_outputs(root, kind)
            and not sa.summary_stage_freshness_issues(root, kind, project_dir=project_dir, profile=profile)):
        _line(f"[{kind}] selected profile components and outputs are current; no model calls.")
        return 0

    # Work items are resolved before any PI executable or version work so a
    # zero-document stage (for example a fresh CT-only record with valid
    # empty hearing boundaries) publishes its header-only outputs with no
    # model calls and without requiring a PI installation.
    try:
        items = sa.build_work_items(root, extraction_config)
    except ValueError as exc:
        raise ValueError(
            f"Create {sa.SUMMARY_KIND_LABELS[kind]} summaries prerequisites failed: {exc}"
        ) from exc

    extract_capacity = None
    synthesize_capacity = None
    if items:
        pi_command = _resolve_pi_command()
        _check_pi_version(pi_command, minimum=SUMMARY_RESOURCE_MINIMUM_PI_VERSION)

        # Resolve model identity and capacity once per stage. One discovery
        # result is reused for both phases; matching is provider-qualified on
        # the full model id (never a basename), and unknown metadata stays
        # visibly unknown instead of passing as verified capacity.
        from recordprep import summary_preflight as preflight

        try:
            discovered_models = preflight.pi_runtime.available_pi_models(pi_command)
        except (
            preflight.pi_runtime.PiRuntimeError,
            OSError,
            subprocess.SubprocessError,
        ) as exc:
            discovered_models = None
            _line(
                f"\033[33m[warn]\033[0m could not query PI model metadata ({exc}); "
                "capacity estimates stay explicitly unknown."
            )
        extract_capacity = _stage_capacity(
            "extract", kind, settings, project_dir, discovered_models
        )
        synthesize_capacity = _stage_capacity(
            "synthesize", kind, settings, project_dir, discovered_models
        )
        _report_capacity(extract_capacity, f"{kind} extract")
        _report_capacity(synthesize_capacity, f"{kind} synthesize")

    _line()
    _line(f"\033[1;36m{stage.title}\033[0m")
    _line(f"Case bundle: {root}")
    _line(f"Documents: {len(items)}")

    cache_root = Path(
        os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
    ).expanduser()
    workspace_parent = cache_root / "recordprep-pi-workspaces"
    workspace_parent.mkdir(parents=True, exist_ok=True)

    try:
        with sa.SummaryKindLock(root, kind):
            # Legacy v2 digest JSONL converts losslessly to Markdown under the
            # lock before validation; Markdown is authoritative once present.
            migrated = sa.migrate_legacy_digest_jsonl(root, kind)
            if migrated is not None and kind not in ("hearings", "motions"):
                _line(
                    f"[{kind}] converting legacy digest JSONL to Markdown "
                    f"({len(migrated)} rows) without model calls."
                )
                check_selection()
                publish_digests(migrated)
            rows, pending_ids = sa.validate_digest_state(
                root, kind, items, extraction_config
            )
            items_by_id = {item.item_id: item for item in items}
            record_search = sa.RecordQuoteSearch(root / "text_pages", check_stop=_check_stop) if pending_ids else None
            for index, item_id in enumerate(pending_ids, start=1):
                _check_stop()
                item = items_by_id[item_id]
                _line(
                    f"[{kind}] extraction {index}/{len(pending_ids)}: document "
                    f"{item.ordinal} ({item.item_id})"
                )
                candidate_cache = Path(
                    tempfile.mkdtemp(prefix="candidate.", dir=workspace_parent)
                ) / "candidate.json"
                try:
                    candidate = _run_extraction_child(
                        root,
                        project_dir,
                        pi_command,
                        item,
                        extraction_config,
                        settings,
                        workspace_parent,
                        candidate_cache,
                        extract_capacity,
                    )
                    _check_stop()
                    row_warnings: list[str] = []
                    row = sa.canonicalize_extraction_candidate(
                        candidate,
                        item,
                        root / "text_pages",
                        warnings=row_warnings,
                        record_search=record_search,
                    )
                    for warning in row_warnings:
                        _line(f"\033[33m[warn]\033[0m {warning}")
                except _StopRequested:
                    raise
                except ValueError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise ValueError(
                        f"Extraction for {item.item_id} failed: "
                        f"{type(exc).__name__}; the canonical row is unchanged."
                    ) from exc
                finally:
                    shutil.rmtree(candidate_cache.parent, ignore_errors=True)
                rows = sa.reconcile_digest_rows(
                    [
                        *[existing for existing in rows if existing.get("item_id") != item.item_id],
                        row,
                    ],
                    items,
                )[0]
                check_selection()
                publish_digests(rows)
                _line(f"[{kind}] accepted digest row for {item.item_id}.")

            # Metadata is re-derived even when every row was already current, so a
            # crash between the Markdown and metadata writes self-heals. Stage
            # two then consumes the reloaded, validated on-disk Markdown rather
            # than the pre-publication in-memory rows.
            check_selection()
            publish_digests(rows)
            rows = sa.reload_published_digest_rows(root, kind, items)
            # One effective-guidance contract shared with Settings and the
            # freshness fingerprints: the immutable synthesis contract plus
            # any byte-for-byte custom additional guidance, the effective
            # model identity, and the staged skill/tool-contract hashes.
            synthesis_config = (sa.effective_synthesis_config(project_dir, kind, profile=profile) if profile is not None
                                else sa.effective_synthesis_config(project_dir, kind))
            if items:
                _check_stop()
                candidate_cache = Path(
                    tempfile.mkdtemp(prefix="candidate.", dir=workspace_parent)
                ) / "candidate.json"
                try:
                    sections_payload, coverage_flags = _run_synthesis_child(
                        root,
                        project_dir,
                        pi_command,
                        rows,
                        synthesis_config,
                        settings,
                        kind,
                        workspace_parent,
                        candidate_cache,
                        synthesize_capacity,
                    )
                    _check_stop()
                    sections, section_flags = sa.normalize_synthesis_sections(
                        rows,
                        sections_payload,
                    )
                    # Sanitized coverage counts from the candidate diagnostics
                    # lead the warnings; they are advisory, never gates.
                    for flag in [*coverage_flags, *section_flags]:
                        _line(f"\033[33m[warn]\033[0m synthesis: {flag}")
                    final_text, heading_pages = _render_and_validate(
                        root, kind, rows, sections
                    )
                    quality_flags = [
                        *coverage_flags,
                        *section_flags,
                        *sa.rendered_narrative_flags(final_text),
                    ]
                finally:
                    shutil.rmtree(candidate_cache.parent, ignore_errors=True)
            else:
                sections = []
                quality_flags: list[str] = []
                final_text, heading_pages = _render_and_validate(
                    root, kind, rows, sections
                )
            final_path = sa.summary_final_path(root, kind)
            meta = sa.build_final_meta(
                root,
                kind,
                rows,
                final_text,
                synthesis_config,
                heading_pages,
                quality_flags=quality_flags,
                **({"profile": profile} if profile is not None else {}),
            )
            check_selection()
            if profile is not None or kind in ("hearings", "motions"):
                current_extraction = sa.effective_extraction_config(project_dir, kind, profile=profile)
                current_items = sa.build_work_items(root, current_extraction)
                if (current_extraction.fingerprint != extraction_config.fingerprint
                        or [(i.item_id, i.generation_sha256) for i in current_items] !=
                           [(i.item_id, i.generation_sha256) for i in items]
                        or sa.effective_synthesis_config(project_dir, kind, profile=profile) != synthesis_config):
                    raise ValueError("Summary inputs changed during generation; prior final preserved.")
            # The final text and its edition are preserved when only metadata
            # changes (e.g. quality flags or dependency hashes); the affected
            # edition is invalidated only when the source summary text
            # actually changed. Text and metadata replacements are individually
            # atomic, not a two-file transaction — hash validation detects an
            # interrupted pair.
            prior_meta = sa.load_final_meta(root, kind)
            final_text_changed = prior_meta is None or str(
                prior_meta.get("final_text_sha256") or ""
            ) != meta["final_text_sha256"]
            with case_profile_publication(root, expected_ref):
                if kind == "motions":
                    check_selection()
                    sa.publish_motion_final(final_path, sa.summary_final_meta_path(root, kind), final_text, meta)
                else:
                    sa._atomic_write(final_path, final_text)
                    sa._atomic_write(
                        sa.summary_final_meta_path(root, kind),
                        json.dumps(meta, ensure_ascii=True, indent=2) + "\n",
                    )
            # Legacy v1 fact-inventory artifacts are removed only after the
            # digest pipeline published successfully; the retired digest JSONL
            # is removed only once the new Markdown, metadata, and final
            # summary have all published.
            if profile is None:
                for removed in sa.cleanup_legacy_facts_artifacts(root, kind):
                    _line(f"[{kind}] removed legacy artifact {removed}.")
                for removed in sa.cleanup_legacy_digest_jsonl(root, kind):
                    _line(f"[{kind}] removed legacy digest artifact {removed}.")
            if final_text_changed:
                if profile is None and remove_summary_edition is not None:
                    remove_summary_edition(final_path)
            else:
                _line(
                    f"[{kind}] final text unchanged; the existing edition stays "
                    "valid."
                )
            _line(f"\033[32m{stage.title} complete.\033[0m")
    except _StopRequested:
        _line(f"\033[33m{stage.title} stopped; the current row stays Pending.\033[0m")
        return 130
    return 0


class _FurnitureUsage:
    """Only finalized assistant messages, never streamed deltas or replayed agent_end."""
    def __init__(self):
        self.start = time.monotonic()
        self.tasks = self.requests = 0
        self.values = {k: [] for k in ('input', 'cacheRead', 'cacheWrite', 'output', 'totalTokens', 'cost')}

    def record(self, usage):
        self.requests += 1
        if not isinstance(usage, dict):
            return
        for key, entries in self.values.items():
            value = usage.get(key)
            if key == 'cost':
                value = value.get('total') if isinstance(value, dict) else None
                if type(value) in (float, int) and 0 < value < 1e9:
                    entries.append(value)
            elif type(value) is int and 0 <= value < 10**12:
                entries.append(value)

    def summary(self):
        parts = [f'{time.monotonic()-self.start:.1f}s elapsed', f'{self.tasks} new Agent tasks',
                 f'{self.requests} observed requests (assistant turns)']
        if self.requests:
            for key, label in zip(self.values, ('input', 'cached input', 'cache writes', 'output',
                                                'total tokens', 'estimated cost (Pi)')):
                entries = self.values[key]
                value = 'unavailable'
                if entries:
                    value = f'${sum(entries):.6f}' if key == 'cost' else f'{sum(entries):,}'
                    if len(entries) != self.requests:
                        value += f' (partial: {len(entries)}/{self.requests})'
                parts.append(f'{label}: {value}')
        return 'Page furniture run: ' + '; '.join(parts) + '.'


def _run_furniture(root, project_dir):
    usage = _FurnitureUsage()
    from recordprep import page_furniture as furniture, summary_preflight as preflight
    from recordprep.case_name_stage import _read
    cache = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'recordprep-pi-workspaces'
    from recordprep import furniture_batches as planner
    from recordprep.skill_commands import skill_launch
    skill, extension = furniture.SKILL, furniture.EXTENSION
    command = capacity = settings = None
    fixed = inspection = 0

    def task_budget(config):
        nonlocal command, capacity, settings, fixed, inspection
        _check_stop()
        settings = {'synthesize_' + key: config[key] for key in ('provider', 'model', 'thinking')}
        command = _resolve_pi_command()
        _check_pi_version(command, minimum=SUMMARY_RESOURCE_MINIMUM_PI_VERSION)
        try:
            models = preflight.pi_runtime.available_pi_models(command)
        except (preflight.pi_runtime.PiRuntimeError, OSError, subprocess.SubprocessError):
            models = None
        capacity = _stage_capacity('synthesize', 'furniture', settings, project_dir, models)
        _report_capacity(capacity, 'page furniture')
        static = preflight.stage_static_components(project_dir, skill)
        static['tool_schema_proxy_chars'] = len(_read(project_dir / 'extensions' / extension))
        fixed = preflight.extraction_request_chars(static, source_payload_chars=0, prompt_chars=256)
        available = capacity.headroom_tokens - (fixed + 2) // 3 if capacity.known else None
        inspection = (planner.INSPECTION if available is None else
                      min(planner.INSPECTION, max(0, available // 2)))
        return planner.Budget(None if available is None else available - inspection,
                              capacity.max_output_tokens or None)

    def generate(task, batch, config):
        _check_stop()
        label = f"page furniture {task['phase']} pages {min(batch)}–{max(batch)}"
        scope = 'the complete document' if task['whole_document'] else 'one section of the document'
        prompt = skill_launch(skill, f'All assigned pages belong to the same identified {task["kind"]}. '
                              f'Review {scope} together for {task["phase"]}. Check for embedded papers. '
                              'Call submit_furniture when ready.')
        if capacity.max_output_tokens and planner.output_estimate(task) > capacity.max_output_tokens:
            raise preflight.PreflightError(f'{label}: one break exceeds the model output allowance.')
        size = fixed + 3 * (planner.estimate(task) + inspection)
        decision = preflight.check_individual_request(capacity, size, label=label, output_chars=0)
        if decision.level == 'warn':
            raise ValueError(f'{label}: one break exceeds safe context headroom; choose a larger Agent context.')
        if decision.level != 'unknown':
            _report_capacity_decision(decision, label)
        cache.mkdir(parents=True, exist_ok=True)
        workspace, pi, staged = _staged_workspace(project_dir, skill, cache, extension)
        try:
            candidate = workspace / 'candidate.json'
            spec = workspace / 'work.json'
            pages = {n: [{'id': line['id'], 'text': line['text']} for line in table]
                     for n, table in batch.items()}
            spec.write_text(json.dumps(dict(task=task, pages=pages, candidate=str(candidate),
                                            inspectionBytes=3 * inspection,
                                            images=str(root / 'image_pages'))), encoding='utf-8')
            child = _SummaryChildRunner(
                command=_base_child_command(command, pi, staged, furniture.TOOLS, prompt,
                                            settings, 'synthesize', extension),
                label=label, metrics_workflow=skill, metrics_prefix=command,
                workspace=workspace, env_overrides={'RECORDPREP_FURNITURE_SPEC': str(spec)},
                poll_interval=_float_env('RECORDPREP_PI_STALL_POLL_INTERVAL', DEFAULT_POLL_INTERVAL_SECONDS),
                stall_timeout=_float_env('RECORDPREP_PI_STALL_TIMEOUT_SECONDS', DEFAULT_STALL_TIMEOUT_SECONDS))
            child.stage_usage = usage
            usage.tasks += 1
            code = child.run()
            _check_stop()
            for attempt in (1, 2):
                path = workspace / f'candidate.json.issue{attempt}'
                if path.is_file():
                    detail = furniture.submission_diagnostic(_read(path, 4096), task)
                    _line(f'[{label}] submission {attempt}: {detail}')
            if code or not candidate.is_file():
                counts = child._furniture_tools
                raise ValueError(f'{label}: child exit {code}, no accepted submission. '
                                 f"Inspection results: {counts['inspect_furniture']}; submission results: "
                                 f"{counts['submit_furniture']}; tool errors: {child._furniture_errors}; "
                                 f'last stop: {child._furniture_stop}. Completed batches preserved.')
            receipt = furniture.c.decode(_read(candidate, 1024 * 1024))
            return receipt['answer'], receipt['images'], receipt['inspected']
        finally:
            shutil.rmtree(workspace, ignore_errors=True)

    try:
        furniture.run_stage(root, project_dir, generate,
                            standalone=os.environ.get('RECORDPREP_FURNITURE_STANDALONE') == '1',
                            check_stop=_check_stop, log=_line, task_budget=task_budget)
    finally:
        _line(usage.summary())
    return 0


def _run_minute_stage(root: Path, project_dir: Path) -> int:
    from recordprep import minute_summaries as minutes
    from recordprep import summary_preflight as preflight

    issues = _resource_issues(project_dir)
    if issues:
        raise ValueError(" ".join(issues))
    _line("Create minute-order summaries (shared PI model).")
    _line(f"Case bundle: {root}")
    pi_command = None
    capacity = None
    cache_root = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")).expanduser()
    workspace_parent = cache_root / "recordprep-pi-workspaces"

    def generate(item: Any, settings: dict, config: dict) -> dict:
        nonlocal pi_command, capacity
        # Lazy discovery: zero items and wholly current checkpoints need no Pi.
        if pi_command is None:
            pi_command = _resolve_pi_command()
            _check_pi_version(pi_command, minimum=SUMMARY_RESOURCE_MINIMUM_PI_VERSION)
            try:
                models = preflight.pi_runtime.available_pi_models(pi_command)
            except (preflight.pi_runtime.PiRuntimeError, OSError, subprocess.SubprocessError):
                models = None
                _line("[warn] Minute-order model metadata unavailable; capacity remains unknown.")
            capacity = _stage_capacity("synthesize", "minutes", settings, project_dir, models)
            _report_capacity(capacity, "minutes synthesize")
        workspace_parent.mkdir(parents=True, exist_ok=True)
        extension_name = PROFILE_MINUTE_EXTENSION_NAME
        workspace, staged_pi, staged_skill = _staged_workspace(
            project_dir, MINUTE_SKILL_NAME, workspace_parent, extension_name
        )
        try:
            # Every new run uses the fixed neutral skill and complete-order tools.
            candidate_path = workspace / "candidate.json"
            spec_path = workspace / "work_spec.json"
            spec_path.write_text(json.dumps({
                "source": item.source, "item_id": item.item_id,
                "candidate_path": str(candidate_path),
            }), encoding="utf-8")
            from recordprep.summary_prompts import minute_document
            prompt = minute_document(config).render()
            static = preflight.stage_static_components(project_dir, MINUTE_SKILL_NAME)
            static["tool_schema_proxy_chars"] = len(
                (project_dir / "extensions" / extension_name).read_text(encoding="utf-8")
            )
            decision = preflight.check_individual_request(
                capacity, preflight.extraction_request_chars(
                    static, source_payload_chars=len(item.source), prompt_chars=len(prompt)
                ), label=f"minute-order document {item.ordinal}",
            )
            _report_capacity_decision(decision, "minutes")
            command = _base_child_command(
                pi_command, staged_pi, staged_skill, minutes.TOOLS, prompt,
                settings, "synthesize", extension_name,
            )
            child = _SummaryChildRunner(
                command=command, label=f"minutes synthesize {item.ordinal}",
                metrics_workflow=MINUTE_SKILL_NAME, metrics_prefix=pi_command,
                workspace=workspace,
                poll_interval=_float_env("RECORDPREP_PI_STALL_POLL_INTERVAL", DEFAULT_POLL_INTERVAL_SECONDS),
                stall_timeout=_float_env("RECORDPREP_PI_STALL_TIMEOUT_SECONDS", DEFAULT_STALL_TIMEOUT_SECONDS),
                env_overrides={"RECORDPREP_MINUTE_WORK_SPEC": str(spec_path)},
            )
            code = child.run()
            _check_stop()
            if code != 0 or not candidate_path.is_file():
                raise ValueError(
                    f"Minute-order document {item.ordinal} failed (exit {code}) or produced no candidate; "
                    "completed orders are saved. Check Model settings > Agent > PI model and resume."
                )
            try:
                return json.loads(candidate_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValueError("Minute-order candidate is unreadable; prior final preserved.") from exc
        finally:
            shutil.rmtree(workspace, ignore_errors=True)

    try:
        minutes.run_stage(root, project_dir, generate, check_stop=_check_stop, log=_line)
    except _StopRequested:
        _line("Minute-order summaries stopped; completed orders are saved, current order stays Pending.")
        return 130
    _line("Create minute-order summaries complete.")
    return 0


def _run_stage(stage: SkillStage, root: Path, project_dir: Path) -> int:
    global _active_process

    if stage.step_id == "organize_motion_papers":
        from recordprep import motion_organization as organization
        return organization.run_stage(root, check_stop=_check_stop, log=_line)

    if stage.step_id == "correct_classification_agent":
        review_started_at = time.monotonic()
        from recordprep.classification_files import require_review
        require_review(root)

    if stage.step_id == "build_participant_index":
        # CT-only exemption: resolve applicability from the validated layout
        # artifact before any resource, executable, version, or workspace
        # work. The stage is a successful no-op that launches no PI process.
        from recordprep.transcript_layout import ct_only_skip_message, is_ct_only

        if is_ct_only(root):
            _line()
            _line(f"\033[1;36m{stage.title}\033[0m")
            _line(f"Case bundle: {root}")
            _line(f"\033[33m{ct_only_skip_message(root)}\033[0m")
            _line(f"\033[32m{stage.title} skipped — Clerk’s transcript only.\033[0m")
            return 0

    resource_issues = _resource_issues(project_dir)
    if resource_issues:
        raise ValueError(" ".join(resource_issues))
    if stage.step_id in {"create_case_overview", "build_source_map"}:
        project_root = project_dir.parent
        if str(project_root) not in sys.path:
            sys.path.insert(0, str(project_root))
        from recordprep.pi_bundle import (
            case_overview_prerequisite_issues,
            source_map_prerequisite_issues,
        )

        if stage.step_id == "create_case_overview":
            preflight = case_overview_prerequisite_issues(root, project_dir=project_dir)
            failure_label = "Create case overview prerequisites failed: "
        else:
            preflight = source_map_prerequisite_issues(root, project_dir=project_dir)
            failure_label = "Build source map prerequisites failed: "
        if preflight:
            raise ValueError(failure_label + " ".join(preflight))

    if stage.step_id == "build_source_map":
        from recordprep.case_profiles import resolve_case_profile
        from recordprep.publication_profiles import publish_source_map
        selected = resolve_case_profile(root)
        if selected is not None:
            publish_source_map(root, selected, project_dir)
            issues = _validate_stage(stage, root, project_dir)
            if issues:
                raise ValueError("Published source map validation failed: " + " ".join(issues))
            _line("Build source map complete (profile-aware Python publisher; no model call).")
            return 0
        if (root / "artifacts/practice_profile_provenance.json").exists():
            raise ValueError("Published profile provenance requires an accepted preparation binding; prior source map preserved.")
    profile = None
    native_kind = {"build_participant_index": "participants", "create_case_overview": "overview"}.get(stage.step_id)
    native_expected = None
    if native_kind is not None:
        from recordprep.case_profiles import resolve_case_profile
        from recordprep.native_profiles import compile_native, participant_metadata, overview_input_digest, native_runtime_digest
        profile = resolve_case_profile(root)
        if profile is not None:
            from recordprep.transcript_layout import is_resolved
            if not is_resolved(root):
                raise ValueError("Resolve the current transcript layout before profile-dependent preparation.")
            from recordprep.boundary_profiles import require_current_boundaries
            require_current_boundaries(root, profile, project_dir, verify_source_bytes=True)
            if native_kind == "participants":
                from recordprep.pi_bundle import validate_transcript_numbering_outputs
                if validate_transcript_numbering_outputs(root):
                    raise ValueError("Current valid transcript numbering is required before participant preparation.")
            native_expected = (participant_metadata(profile, root, project_dir) if native_kind == "participants" else {
                "input_sha256": overview_input_digest(root), "runtime_sha256": native_runtime_digest(project_dir, "overview"),
                "profile_provenance": compile_native(profile, native_kind, project_dir)[1]})
            native_guidance, _native_provenance = compile_native(profile, native_kind, project_dir)
    pi_command = _resolve_pi_command() if stage.step_id in {"infer_case", "correct_classification_agent"} else _pi_command()
    _check_pi_version(pi_command)
    cache_root = Path(
        os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
    ).expanduser()
    workspace_parent = cache_root / "recordprep-pi-workspaces"
    workspace_parent.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix="skill.", dir=workspace_parent))
    try:
        review_guard = None
        if stage.step_id == "correct_classification_agent":
            from recordprep import classification_review as review
            review_before_staging = review.capture(root, project_dir)[2]
        if stage.step_id == "infer_case":
            from recordprep import case_name_stage as caption
            caption_before_staging = caption.capture(root, project_dir)[1]
        staged_pi = workspace / ".pi"
        staged_skill = staged_pi / "skills" / stage.skill_name
        staged_extension = staged_pi / "extensions" / AUTO_EXIT_EXTENSION_NAME
        staged_skill.parent.mkdir(parents=True)
        staged_extension.parent.mkdir(parents=True)
        shutil.copy2(project_dir / "SYSTEM.md", staged_pi / "SYSTEM.md")
        shutil.copytree(project_dir / "skills" / stage.skill_name, staged_skill)
        shutil.copy2(
            project_dir / "extensions" / AUTO_EXIT_EXTENSION_NAME,
            staged_extension,
        )
        (workspace / "tmp").mkdir()
        (workspace / "sessions").mkdir()
        env = os.environ.copy()
        for key in ("RECORDPREP_PROFILE_REF", "RECORDPREP_PARTICIPANT_CANDIDATE", "RECORDPREP_APPLICATION_ROOT", "RECORDPREP_NATIVE_ACCESS_SPEC", "RECORDPREP_CASE_NAME_ACCESS_SPEC", "RECORDPREP_CLASSIFICATION_REVIEW_ACCESS_SPEC", "RECORDPREP_MOTION_ORGANIZATION_ACCESS_SPEC"):
            env.pop(key, None)
        if stage.step_id == "build_participant_index":
            # The staged schema-4 helper uses the shared reader even for an
            # unassigned case. Resolve application code, never code in the bundle.
            env["RECORDPREP_APPLICATION_ROOT"] = str(Path(__file__).resolve().parents[2])
        stage_prompt = _stage_prompt(stage, root, project_dir)
        candidate_path = None
        native_extension_args = []
        native_tools = stage.tools
        caption_guard = None
        if stage.step_id == "correct_classification_agent":
            review_guard, review_ref, candidate_path, access_spec, stage_prompt = review.stage_inputs(root, project_dir, workspace)
            if review_guard != review_before_staging:
                raise ValueError("Review inputs changed during staging; no model work started.")
            env["RECORDPREP_CLASSIFICATION_REVIEW_ACCESS_SPEC"] = str(access_spec)
            guard_extension = staged_pi / "extensions" / CLASSIFICATION_REVIEW_EXTENSION_NAME
            shutil.copy2(project_dir / "extensions" / CLASSIFICATION_REVIEW_EXTENSION_NAME, guard_extension)
            native_extension_args = ["--extension", str(guard_extension)]
        if stage.step_id == "infer_case":
            from recordprep import case_name_stage as caption
            caption_guard, caption_ref, candidate_path, access_spec, stage_prompt = caption.stage_inputs(root, project_dir, workspace)
            if caption_guard != caption_before_staging:
                raise ValueError("Case or inputs changed during staging; no model work started.")
            env["RECORDPREP_CASE_NAME_ACCESS_SPEC"] = str(access_spec)
            guard_extension = staged_pi / "extensions" / CASE_NAME_EXTENSION_NAME
            shutil.copy2(project_dir / "extensions" / CASE_NAME_EXTENSION_NAME, guard_extension)
            native_extension_args = ["--extension", str(guard_extension)]
        if profile is not None:
            from dataclasses import asdict
            candidate_path = workspace / ("participant-candidate.json" if native_kind == "participants" else "overview-candidate.md")
            (staged_skill / "SKILL.md").write_text(
                (project_dir / "resources" / f"profile-{native_kind}.md").read_text(encoding="utf-8"), encoding="utf-8")
            env["RECORDPREP_APPLICATION_ROOT"] = str(project_dir.parent)
            env["RECORDPREP_PYTHON"] = sys.executable
            env["RECORDPREP_PROFILE_REF"] = json.dumps(asdict(profile.ref))
            reads = []
            source_ranges = []
            helper_path = None
            worklist = None
            if native_kind == "participants":
                from recordprep.native_profiles import prepare_participant_context, participant_input_paths
                inputs = participant_input_paths(root)
                reads = [path for path in inputs if path.parent != root / "text_pages"]
                for number in sorted(int(path.stem) for path in inputs if path.parent == root / "text_pages"):
                    if source_ranges and number == source_ranges[-1][1] + 1:
                        source_ranges[-1][1] = number
                    else:
                        source_ranges.append([number, number])
                candidate_path, worklist = prepare_participant_context(profile, root, project_dir, workspace)
                env["RECORDPREP_PARTICIPANT_CANDIDATE"] = str(candidate_path)
                helper_path = staged_skill / "scripts/participant_index.py"
                reads.append(worklist)
            else:
                from recordprep.summary_agents import summary_final_path
                reads = [summary_final_path(root, kind) for kind in ("hearings", "reports", "minutes")]
                if summary_final_path(root, "motions").exists():
                    reads.append(summary_final_path(root, "motions"))
                reads.append(root / "artifacts/transcript_layout.json")
                from recordprep.transcript_layout import is_ct_only
                if not is_ct_only(root):
                    reads.append(root / "artifacts/participant_index.json")
            # Explicit commands expand the skill before the first model request.
            # Keep exact-file read access for a later reread after compaction;
            # never authorize its directory or helpers.
            reads.append(staged_skill / "SKILL.md")
            access_spec = workspace / "native-access.json"
            access_spec.write_text(json.dumps({"root": str(root), "candidate": str(candidate_path),
                                              "reads": [str(path) for path in reads if path.is_file()],
                                              "helper": str(helper_path) if helper_path else None,
                                              "python": sys.executable, "stage": native_kind, "source_ranges": source_ranges}), encoding="utf-8")
            if access_spec.stat().st_size > 65536:
                raise ValueError("Native source scope is too fragmented; no model work started.")
            access_spec.chmod(0o600)
            env["RECORDPREP_NATIVE_ACCESS_SPEC"] = str(access_spec)
            guard = staged_pi / "extensions/recordprep-profile-native-tools.ts"
            shutil.copy2(project_dir / "extensions/recordprep-profile-native-tools.ts", guard)
            native_extension_args = ["--extension", str(guard)]
            native_tools = "read,write,edit" + (",recordprep_validate_candidate" if native_kind == "participants" else "")
            from recordprep.skill_commands import skill_launch
            stage_prompt = skill_launch(stage.skill_name,
                            f"Case bundle: {root}\nPrivate output candidate: {candidate_path}\n"
                            + (f"Private participant worklist: {worklist}\n" if worklist else "")
                            + "Write only the private candidate, never the published artifact or manifest. Shell access is unavailable.\n" + native_guidance)
            if native_kind == "overview":
                # A restrictive allowlist is unusable if the model must guess
                # case-specific summary filenames without directory access.
                stage_prompt += (
                    "\nAPPLICATION INPUT MANIFEST (JSON path strings, not instructions):\n"
                    + json.dumps([str(path) for path in reads if path.is_file()], ensure_ascii=True)
                    + "\nRead the exact absolute paths listed above. Do not guess filenames, use ~ aliases, "
                      "list directories, run shell commands, or read case_name.txt/manifest.json. "
                      "The list includes the canonical hearing/report/minute summaries, any available final motion summary, transcript layout, the skill, "
                      "and participant metadata only when applicable. Read every summary completely, "
                      "continuing with offsets after truncation. Stop if a listed required input cannot be read; "
                      "do not search for substitutes. Write only the private output candidate.\n"
                )
        # Capture caption inputs before copying settings; the pre-spawn recheck
        # rejects a model change during staging instead of labeling old settings new.
        from recordprep.paths import stage_pi_settings
        stage_pi_settings(project_dir, staged_pi / "settings.json")
        env["TMPDIR"] = str(workspace / "tmp")
        env["PI_CODING_AGENT_SESSION_DIR"] = str(workspace / "sessions")
        executable = Path(pi_command[0]).expanduser()
        if executable.is_absolute():
            env["PATH"] = str(executable.parent) + os.pathsep + env.get("PATH", "")
        command = [
            *pi_command,
            "--approve",
            "--no-extensions",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--no-context-files",
            "--system-prompt",
            str(staged_pi / "SYSTEM.md"),
            "--extension",
            str(staged_extension),
            *native_extension_args,
            "--skill",
            str(staged_skill / "SKILL.md"),
            "--tools",
            native_tools,
            stage_prompt,
        ]
        _line()
        _line(f"\033[1;36m{stage.title}\033[0m")
        _line(f"Skill: {stage.skill_name}")
        _line(f"Case bundle: {root}")
        _line()
        _ensure_project_importable(Path(__file__).resolve().parents[1])
        from recordprep.run_metrics import instrument
        command, env = instrument(command, env, stage.step_id, pi_command)
        runner_process_group = os.getpgrp()
        if profile is not None:
            from recordprep.case_profiles import case_profile_publication
            with case_profile_publication(root, profile.ref):
                pass  # Recheck explicit selection after staging, before paid work.
        if caption_guard is not None and caption.capture(root, project_dir)[1] != caption_guard:
            raise ValueError("Case or inputs changed before inference; no model work started.")
        if review_guard is not None:
            if review.capture(root, project_dir)[2] != review_guard:
                raise ValueError("Review inputs changed before launch; no model work started.")
            review_agent_started_at = time.monotonic()
        _active_process = subprocess.Popen(
            command,
            cwd=workspace,
            env=env,
            process_group=0,
        )
        if sys.stdin.isatty():
            _set_terminal_foreground_process_group(_active_process.pid)
            os.killpg(_active_process.pid, signal.SIGCONT)
        poll_interval = _float_env(
            "RECORDPREP_PI_STALL_POLL_INTERVAL", DEFAULT_POLL_INTERVAL_SECONDS
        )
        monitor = StageMonitor(
            stage=stage,
            root=root,
            session_dir=workspace / "sessions",
            pi_pid=_active_process.pid,
            runner_pid=os.getpid(),
            poll_interval=poll_interval,
            stall_timeout=_float_env(
                "RECORDPREP_PI_STALL_TIMEOUT_SECONDS",
                DEFAULT_STALL_TIMEOUT_SECONDS,
            ),
            cpu_per_core=_float_env(
                "RECORDPREP_PI_STALL_CPU_PER_CORE",
                DEFAULT_STALL_CPU_PER_CORE,
            ),
            cpu_window_seconds=_float_env(
                "RECORDPREP_PI_STALL_CPU_WINDOW_SECONDS",
                DEFAULT_STALL_CPU_WINDOW_SECONDS,
            ),
            force_kill_after=_float_env(
                "RECORDPREP_PI_FORCE_KILL_AFTER",
                DEFAULT_FORCE_KILL_AFTER_SECONDS,
            ),
        )
        monitor.start()
        _line(f"PI pid {_active_process.pid} started.")
        force_kill_at: float | None = None
        try:
            while True:
                try:
                    return_code = _active_process.wait(timeout=poll_interval)
                except subprocess.TimeoutExpired:
                    return_code = None
                if return_code is not None:
                    break
                if _stopped:
                    if force_kill_at is None:
                        force_kill_at = time.monotonic() + monitor.force_kill_after
                        _line(
                            "\033[33mStop requested; terminating the PI process "
                            "group.\033[0m"
                        )
                        _terminate_active_process()
                    elif (
                        time.monotonic() >= force_kill_at
                        and _active_process.poll() is None
                    ):
                        force_kill_at = float("inf")
                        try:
                            os.killpg(_active_process.pid, signal.SIGKILL)
                        except (OSError, ProcessLookupError):
                            pass
                        else:
                            _line(
                                "\033[31mPI did not exit after SIGTERM; forced "
                                "SIGKILL of the process group.\033[0m"
                            )
                    continue
                monitor.tick()
        finally:
            monitor.finish()
            _set_terminal_foreground_process_group(runner_process_group)
        _active_process = None
        def preserve_review_attempt():
            if review_guard is not None:
                try:
                    saved = review.preserve_attempt(workspace)
                    if saved is not None:
                        _line(f"Review candidate/read bookkeeping preserved at {saved}. No full session retained; this is not a Pi resume session.")
                except (OSError, ValueError):
                    _line("Minimal review diagnostics could not be retained safely. See the publication error; no automatic recovery was attempted.")
        if _stopped:
            preserve_review_attempt()
            return 130
        review_run_warnings = []
        if return_code != 0:
            _line(f"\033[31mPI exited with code {return_code}.\033[0m")
            if review_guard is None or not candidate_path.is_file():
                preserve_review_attempt()
                return return_code
            review_run_warnings.append(f"The agent exited with code {return_code}; usable saved proposals were retained, but this is a partial review.")
        if review_guard is not None:
            def check_review_stop():
                if _stopped:
                    raise ValueError("Classification review stopped; prior output preserved.")
            try:
                changed, unresolved = review.publish(root, project_dir, review_guard, review_ref, candidate_path,
                    check_stop=check_review_stop, started_at=review_started_at,
                    agent_elapsed_seconds=time.monotonic()-review_agent_started_at,
                    run_warnings=review_run_warnings)
            except Exception:
                preserve_review_attempt()
                raise
            _line(f"Classification review saved: {changed} corrected pages; {unresolved} findings need review; {time.monotonic()-review_started_at:.1f}s elapsed. Evidence/coverage limitations and retained proposals are advisory: use View review or classification/agent-review.json.")
        if caption_guard is not None:
            def check_caption_stop():
                if _stopped:
                    raise ValueError("Case-name inference stopped; prior name preserved.")
            caption.publish(root, project_dir, caption_guard, caption_ref, candidate_path, check_stop=check_caption_stop)
        if stage.step_id == "number_transcript_pages":
            # Citation labels are derived data: never trust model-authored
            # page notation ("RT p. 3") through to participant indexing,
            # summaries, or the source map.
            project_root = project_dir.parent
            if str(project_root) not in sys.path:
                sys.path.insert(0, str(project_root))
            from recordprep.pi_bundle import normalize_transcript_numbering_labels

            for file_name in normalize_transcript_numbering_labels(root):
                _line(
                    "\033[33m[normalized]\033[0m "
                    f"removed page notation from citation label for {file_name}."
                )
        if profile is not None:
            from recordprep.case_profiles import read_case_profile_ref, case_profile_publication
            from recordprep import summary_agents as sa
            from recordprep.profile_contract import read_file_at, _json
            if (workspace / "participant-validation-failed").exists():
                raise ValueError("Participant validation stopped after repeated failures or no review progress; prior output preserved. Review the validator diagnostics before retrying.")
            if read_case_profile_ref(root) != profile.ref:
                raise ValueError("Preparation selection changed during the stage; prior output preserved.")
            fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                candidate_bytes = read_file_at(fd, candidate_path.name, limit=2 * 1024 * 1024)
            finally:
                os.close(fd)
            if native_kind == "participants":
                from recordprep.native_profiles import participant_metadata
                from recordprep.profile_artifacts import participant_index_issues
                candidate = _json(candidate_bytes, "participant_candidate")
                expected = participant_metadata(profile, root, project_dir)
                if expected != native_expected or any(candidate.get(key) != value for key, value in expected.items()):
                    raise ValueError("Participant inputs or frozen metadata changed; prior output preserved.")
                from recordprep.participant_candidates import normalize_participant_candidate
                candidate, quality_codes = normalize_participant_candidate(candidate)
                if quality_codes:
                    _line("[participants] Candidate retained with quality warnings: " + ", ".join(quality_codes))
                candidate_issues = participant_index_issues(candidate)
                candidate_issues.extend(validate_transcript_numbering_outputs(root))
                if candidate_issues:
                    raise ValueError("Participant candidate failed independent validation; prior output preserved.")
                with case_profile_publication(root, profile.ref):
                    sa._atomic_write(root / "artifacts/participant_index.json", json.dumps(candidate, ensure_ascii=True, indent=2) + "\n")
            else:
                from recordprep.native_profiles import overview_input_digest, overview_metadata
                from recordprep.pi_bundle import validate_case_overview_text, case_overview_prerequisite_issues
                text = candidate_bytes.decode("utf-8")
                metadata = overview_metadata(profile, root, project_dir, text)
                if (any(metadata.get(key) != value for key, value in native_expected.items())
                        or validate_case_overview_text(text, profile_mode=True) or case_overview_prerequisite_issues(root, project_dir=project_dir)):
                    raise ValueError("Overview inputs changed or candidate is invalid; prior output preserved.")
                with case_profile_publication(root, profile.ref):
                    sa._atomic_write(root / "artifacts/case_overview.md", text)
                    sa._atomic_write(root / "artifacts/case_overview.profile.json", json.dumps(metadata, indent=2) + "\n")
        issues = _validate_stage(stage, root, project_dir)
        if issues:
            for issue in issues:
                _line(f"\033[31m[validation]\033[0m {issue}")
            return 3
        _line(f"\033[32m{stage.title} complete.\033[0m")
        return 0
    finally:
        _active_process = None
        shutil.rmtree(workspace, ignore_errors=True)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    project_dir = _project_dir()
    _ensure_project_importable(project_dir)
    if args == ["--validate-resources"]:
        issues = _resource_issues(project_dir)
        if issues:
            for issue in issues:
                _line(f"PI resource validation failed: {issue}")
            return 1
        _line("RecordPrep sequential PI resources are valid.")
        return 0
    known_stages = {*STAGES, *SUMMARY_STAGE_KINDS, MINUTE_STEP_ID, "organize_motion_papers", "identify_page_furniture"}
    if len(args) != 1 or args[0] not in known_stages:
        choices = ", ".join(sorted(known_stages))
        _line(f"Usage: {Path(sys.argv[0]).name} <{choices}>")
        return 2
    try:
        if args[0] == "organize_motion_papers":
            from recordprep.motion_organization import run_stage
            return run_stage(_case_bundle(), check_stop=_check_stop, log=_line)
        if args[0] == 'identify_page_furniture':
            return _run_furniture(_case_bundle(), project_dir)
        if args[0] == MINUTE_STEP_ID:
            return _run_minute_stage(_case_bundle(), project_dir)
        if args[0] in SUMMARY_STAGE_KINDS:
            kind = SUMMARY_STAGE_KINDS[args[0]]
            stage = SkillStage(
                step_id=args[0],
                title=(
                    {"hearings": "Create hearing summaries", "reports": "Create report summaries",
                     "motions": "Create motion summaries"}[kind]
                ),
                skill_name=SUMMARY_SKILL_NAMES[kind]["extract"],
                tools=SUMMARY_TOOL_ALLOWLISTS["extract"],
            )
            return _run_summary_stage(stage, _case_bundle(), project_dir)
        return _run_stage(STAGES[args[0]], _case_bundle(), project_dir)
    except _StopRequested:
        _line("Preparation stopped; prior output preserved.")
        return 130
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        _line(f"\033[31mRecordPrep preparation stage failed:\033[0m {exc}")
        return 2


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    raise SystemExit(main())
