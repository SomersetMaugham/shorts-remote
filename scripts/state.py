"""Persistent state management for shorts-remote jobs.

Source of truth:
- Per job:  /Users/admin/project/shorts/<job_id>/job_state.json
- Registry: ~/.hermes/shorts-remote/jobs.json
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional

SCHEMA_VERSION = 1

SHORTS_ROOT = Path(
    os.environ.get("SHORTS_REMOTE_PROJECTS_DIR", "/Users/admin/project/shorts")
).expanduser()
SKILL_SRC_DIR = Path(
    os.environ.get(
        "CREATE_VIDEO_SHORTS_DIR",
        "/Users/admin/project/skills/create-video-shorts",
    )
).expanduser()
REGISTRY_DIR = Path(
    os.environ.get("SHORTS_REMOTE_STATE_DIR", "~/.hermes/shorts-remote")
).expanduser()
REGISTRY_PATH = REGISTRY_DIR / "jobs.json"
LOCK_PATH = REGISTRY_DIR / ".lock"

VALID_THEMES = ("brief", "sungkim", "stage", "sketch", "reel")
VALID_RUNNERS = ("claude", "hermes")

RUNNING_STATES = frozenset({"RESEARCHING", "RECORDING", "EDITING", "RENDERING", "UPLOADING"})
WAITING_STATES = frozenset({"DRAFT_READY", "WAITING_RECORD", "PREVIEW_READY"})

VALID_TRANSITIONS: dict[str, frozenset[str]] = {
    "QUEUED": frozenset({"RESEARCHING", "FAILED", "CANCELLED"}),
    "RESEARCHING": frozenset({"DRAFT_READY", "WAITING_RECORD", "FAILED", "CANCELLED"}),
    "DRAFT_READY": frozenset({"WAITING_RECORD", "RECORDING", "EDITING", "FAILED", "CANCELLED"}),
    "WAITING_RECORD": frozenset({"RECORDING", "EDITING", "FAILED", "CANCELLED"}),
    "RECORDING": frozenset({"PREVIEW_READY", "FAILED", "CANCELLED"}),
    "PREVIEW_READY": frozenset({"EDITING", "RENDERING", "WAITING_RECORD", "FAILED", "CANCELLED"}),
    "EDITING": frozenset({"WAITING_RECORD", "PREVIEW_READY", "FAILED", "CANCELLED"}),
    "RENDERING": frozenset({"DONE", "FAILED", "CANCELLED"}),
    "UPLOADING": frozenset({"UPLOADED", "FAILED", "CANCELLED"}),
    "FAILED": frozenset({"RESEARCHING", "RECORDING", "EDITING", "RENDERING", "UPLOADING", "CANCELLED"}),
    "DONE": frozenset({"EDITING", "UPLOADING"}),
    "UPLOADED": frozenset({"EDITING", "UPLOADING"}),
    "CANCELLED": frozenset({"RESEARCHING", "RECORDING", "EDITING", "RENDERING", "UPLOADING"}),
}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def today_str() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def is_pid_alive(pid: Optional[int]) -> bool:
    if not pid or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def slugify_topic(topic: str, explicit_slug: Optional[str] = None) -> str:
    raw = (explicit_slug or "").strip()
    if raw:
        cleaned = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
        if cleaned:
            return cleaned[:36].strip("-")

    # Strip date tokens (e.g. 2026-11-27) so job_id doesn't duplicate YYYY-MM-DD
    stripped = re.sub(r"\b20\d{2}[-./]?\d{2}[-./]?\d{2}\b", " ", topic or "")
    ascii_tokens = re.findall(r"[a-z0-9]+", stripped.lower())
    # Drop pure boilerplate URL tokens or pure numeric tokens
    filtered = [
        t for t in ascii_tokens
        if t not in {"http", "https", "www", "com", "org", "net", "html"} and not t.isdigit()
    ]
    if filtered:
        slug = "-".join(filtered[:5])[:36].strip("-")
        if len(slug) >= 3:
            return slug

    if is_market_brief(topic):
        return "market-brief"

    digest = hashlib.sha1((topic or now_iso()).encode("utf-8")).hexdigest()[:6]
    return f"short-{digest}"


MARKET_BRIEF_KEYWORDS = ("출근길", "미국장", "시장 브리핑", "시장브리핑", "장전")


def is_market_brief(topic: Optional[str]) -> bool:
    """A request for the morning market briefing (create-video-shorts' "format": "market-brief")."""
    return any(k in (topic or "") for k in MARKET_BRIEF_KEYWORDS)


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json(path: Path, default: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    if not path.exists():
        return {} if default is None else dict(default)
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else ({} if default is None else dict(default))


@contextlib.contextmanager
def registry_lock() -> Iterator[None]:
    REGISTRY_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_PATH, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def load_registry() -> dict[str, Any]:
    data = read_json(REGISTRY_PATH)
    data.setdefault("schema_version", SCHEMA_VERSION)
    data.setdefault("next_seq", 1)
    data.setdefault("active_job_id", None)
    data.setdefault("jobs", {})
    return data


def save_registry(reg: dict[str, Any]) -> None:
    reg["updated_at"] = now_iso()
    atomic_write_json(REGISTRY_PATH, reg)


def job_state_path(project_dir: str | Path) -> Path:
    return Path(project_dir) / "job_state.json"


def _sync_registry_entry(reg: dict[str, Any], job: dict[str, Any]) -> None:
    reg["jobs"][job["job_id"]] = {
        "job_id": job["job_id"],
        "short_code": job["short_code"],
        "project_dir": job["project_dir"],
        "topic": job["request"]["topic"],
        "theme": job["request"]["theme"],
        "autonomous": job["request"]["autonomous"],
        "status": job["status"],
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
    }


def save_job(job: dict[str, Any], *, set_active: bool = False) -> None:
    job["updated_at"] = now_iso()
    atomic_write_json(job_state_path(job["project_dir"]), job)
    reg = load_registry()
    _sync_registry_entry(reg, job)
    if set_active:
        reg["active_job_id"] = job["job_id"]
    save_registry(reg)


def create_job(
    *,
    topic: str,
    theme: str = "brief",
    count: int = 1,
    duration_sec: int = 60,
    autonomous: bool = False,
    runner: str = "claude",
    model: Optional[str] = None,
    chat_guid: Optional[str] = None,
    explicit_slug: Optional[str] = None,
    notes: str = "",
) -> dict[str, Any]:
    theme = (theme or "brief").strip().lower()
    if theme not in VALID_THEMES:
        raise ValueError(f"Unsupported theme '{theme}'. Choose from: {', '.join(VALID_THEMES)}")
    runner = (runner or "claude").strip().lower()
    if runner not in VALID_RUNNERS:
        raise ValueError(f"Unsupported runner '{runner}'. Choose from: {', '.join(VALID_RUNNERS)}")

    with registry_lock():
        reg = load_registry()
        seq = int(reg.get("next_seq", 1))
        short_code = f"s{seq:02d}"
        reg["next_seq"] = seq + 1

        base_slug = slugify_topic(topic, explicit_slug)
        prefix = f"{today_str()}-{base_slug}"
        job_id = prefix
        suffix = 2
        while (SHORTS_ROOT / job_id).exists() or job_id in reg["jobs"]:
            job_id = f"{prefix}-{suffix}"
            suffix += 1

        project_dir = SHORTS_ROOT / job_id
        (project_dir / "remote_logs").mkdir(parents=True, exist_ok=True)

        ts = now_iso()
        job: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "job_id": job_id,
            "short_code": short_code,
            "project_dir": str(project_dir),
            "skill_dir": str(SKILL_SRC_DIR),
            "chat_guid": chat_guid or "",
            "request": {
                "topic": topic.strip(),
                "theme": theme,
                "count": max(1, min(5, int(count))),
                "duration_sec": max(15, min(180, int(duration_sec))),
                "autonomous": bool(autonomous),
                "runner": runner,
                "model": (model or "").strip() or None,
                "notes": notes.strip(),
            },
            "status": "QUEUED",
            "return_status_after_edit": None,
            "failed_stage": None,
            "last_error": None,
            "worker": {
                "pid": None,
                "stage": None,
                "started_at": None,
                "log_path": None,
                "prompt_path": None,
            },
            "artifacts": {
                "script_txt": None,
                "preview_html": None,
                "contact_sheets": [],
                "final_mp4": None,
                "thumbnail_png": None,
                "publish_md": None,
            },
            "pending_edits": [],
            "applied_edits": [],
            "history": [
                {"ts": ts, "from": None, "to": "QUEUED", "note": "job created"}
            ],
            "created_at": ts,
            "updated_at": ts,
        }

        atomic_write_json(job_state_path(project_dir), job)
        _sync_registry_entry(reg, job)
        reg["active_job_id"] = job_id
        save_registry(reg)
        return job


def resolve_job_id(job_ref: Optional[str] = None, reg: Optional[dict[str, Any]] = None) -> str:
    reg = reg if reg is not None else load_registry()
    jobs = reg.get("jobs", {})
    if not job_ref:
        active = reg.get("active_job_id")
        if not active or active not in jobs:
            raise KeyError("활성 쇼츠 잡이 없습니다. 새 주제를 보내거나 잡 목록을 확인해 주세요.")
        return active

    ref = job_ref.strip()
    if ref in jobs:
        return ref
    ref_lower = ref.lower()
    for jid, meta in jobs.items():
        if str(meta.get("short_code", "")).lower() == ref_lower:
            return jid
    # Suffix / substring fallback (unambiguous only)
    matches = [jid for jid in jobs if ref_lower in jid.lower()]
    if len(matches) == 1:
        return matches[0]
    raise KeyError(f"잡을 찾을 수 없습니다: {job_ref}")


def load_job(job_ref: Optional[str] = None, *, reconcile: bool = True) -> dict[str, Any]:
    with registry_lock():
        reg = load_registry()
        job_id = resolve_job_id(job_ref, reg)
        meta = reg["jobs"][job_id]
        path = job_state_path(meta["project_dir"])
        if not path.exists():
            raise FileNotFoundError(f"job_state.json이 없습니다: {path}")
        job = read_json(path)
        if reconcile:
            job = _reconcile_worker_unlocked(job, reg)
        return job


def _reconcile_worker_unlocked(job: dict[str, Any], reg: dict[str, Any]) -> dict[str, Any]:
    status = job.get("status")
    if status not in RUNNING_STATES:
        return job
    pid = (job.get("worker") or {}).get("pid")
    if pid and is_pid_alive(pid):
        return job

    ts = now_iso()
    job["failed_stage"] = status
    job["last_error"] = (
        f"워커 프로세스(PID={pid})가 예기치 않게 종료되었습니다. '재시도'로 이어서 실행할 수 있습니다."
    )
    job["status"] = "FAILED"
    job["worker"]["pid"] = None
    job["history"].append(
        {"ts": ts, "from": status, "to": "FAILED", "note": "reconciled dead worker"}
    )
    job["updated_at"] = ts
    atomic_write_json(job_state_path(job["project_dir"]), job)
    _sync_registry_entry(reg, job)
    save_registry(reg)
    return job


def transition_job(
    job_id: str,
    new_status: str,
    *,
    note: str = "",
    extra_updates: Optional[dict[str, Any]] = None,
    clear_worker: bool = False,
) -> dict[str, Any]:
    with registry_lock():
        reg = load_registry()
        resolved = resolve_job_id(job_id, reg)
        path = job_state_path(reg["jobs"][resolved]["project_dir"])
        job = read_json(path)
        cur = job.get("status")
        if cur != new_status:
            allowed = VALID_TRANSITIONS.get(cur, frozenset())
            if new_status not in allowed:
                raise ValueError(
                    f"잘못된 상태 전이입니다: {cur} → {new_status} (허용: {sorted(allowed)})"
                )
            job["status"] = new_status
            job["history"].append(
                {"ts": now_iso(), "from": cur, "to": new_status, "note": note}
            )
        if clear_worker:
            job["worker"]["pid"] = None
        if extra_updates:
            for k, v in extra_updates.items():
                if isinstance(v, dict) and isinstance(job.get(k), dict):
                    job[k].update(v)
                else:
                    job[k] = v
        job["updated_at"] = now_iso()
        atomic_write_json(path, job)
        _sync_registry_entry(reg, job)
        save_registry(reg)
        return job


def mutate_job(job_id: str, fn) -> dict[str, Any]:
    """Run an atomic locked mutation callback `fn(job)` and persist."""
    with registry_lock():
        reg = load_registry()
        resolved = resolve_job_id(job_id, reg)
        path = job_state_path(reg["jobs"][resolved]["project_dir"])
        job = read_json(path)
        fn(job)
        job["updated_at"] = now_iso()
        atomic_write_json(path, job)
        _sync_registry_entry(reg, job)
        save_registry(reg)
        return job


def list_jobs(limit: int = 10) -> dict[str, Any]:
    with registry_lock():
        reg = load_registry()
        entries = list(reg.get("jobs", {}).values())
        entries.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
        return {
            "active_job_id": reg.get("active_job_id"),
            "jobs": entries[:limit],
        }


def switch_active_job(job_ref: str) -> dict[str, Any]:
    with registry_lock():
        reg = load_registry()
        job_id = resolve_job_id(job_ref, reg)
        reg["active_job_id"] = job_id
        save_registry(reg)
        return read_json(job_state_path(reg["jobs"][job_id]["project_dir"]))
