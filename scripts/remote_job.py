#!/usr/bin/env python3
"""CLI Job Manager for shorts-remote.

Usage examples:
  remote_job.py create --topic "HBM4 수혜주" --theme brief --duration 60
  remote_job.py run
  remote_job.py status
  remote_job.py edit --note "3번 카드 수치 강조해줘"
  remote_job.py approve-record
  remote_job.py approve-render
  remote_job.py retry
  remote_job.py cancel
  remote_job.py list
  remote_job.py switch s01
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from bb_notify import BlueBubblesNotifier, load_hermes_env
from state import (
    RUNNING_STATES,
    VALID_RUNNERS,
    VALID_THEMES,
    create_job,
    is_pid_alive,
    list_jobs,
    load_job,
    mutate_job,
    now_iso,
    switch_active_job,
    transition_job,
)


def _spawn_worker(
    job: dict[str, Any],
    stage: str,
    *,
    dry_run: bool = False,
    foreground: bool = False,
    send_mp4: bool = False,
    privacy: Optional[str] = None,
) -> dict[str, Any]:
    project_dir = Path(job["project_dir"])
    logs_dir = project_dir / "remote_logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = now_iso().replace(":", "").replace("+", "_")
    log_path = logs_dir / f"worker_{stage.lower()}_{ts_tag}.log"

    worker_py = SCRIPT_DIR / "worker.py"
    base_cmd = [sys.executable, "-u", str(worker_py), "--job-id", job["job_id"], "--stage", stage]
    if dry_run:
        base_cmd.append("--dry-run")
    if send_mp4:
        base_cmd.append("--send-mp4")
    if privacy:
        base_cmd.extend(["--privacy", privacy])

    caffeinate = shutil.which("caffeinate")
    cmd = ([caffeinate, "-i"] + base_cmd) if (caffeinate and not foreground) else base_cmd

    if foreground:
        with open(log_path, "w", encoding="utf-8") as log_fh:
            mutate_job(job["job_id"], lambda j: j["worker"].update({"log_path": str(log_path), "stage": stage}))
            proc = subprocess.run(cmd, stdout=log_fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, check=False)
        updated = load_job(job["job_id"], reconcile=False)
        return {"spawned": True, "foreground": True, "exit_code": proc.returncode, "log_path": str(log_path), "job": updated}

    log_fh = open(log_path, "w", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        log_fh.close()

    updated = mutate_job(
        job["job_id"],
        lambda j: j["worker"].update(
            {
                "pid": proc.pid,
                "stage": stage,
                "started_at": now_iso(),
                "log_path": str(log_path),
            }
        ),
    )
    return {"spawned": True, "foreground": False, "pid": proc.pid, "log_path": str(log_path), "job": updated}


def _assert_not_running(job: dict[str, Any]) -> None:
    if job["status"] in RUNNING_STATES:
        pid = (job.get("worker") or {}).get("pid")
        raise RuntimeError(
            f"[{job['short_code']}] 이미 {job['status']} 단계가 실행 중입니다 (PID={pid}). "
            "완료될 때까지 기다리거나 '취소' 후 다시 시도해 주세요."
        )


def _format_status(job: dict[str, Any]) -> str:
    req = job["request"]
    worker = job.get("worker") or {}
    model_label = req.get("model") or "자동(sonnet/haiku)"
    lines = [
        f"[{job['short_code']}] {job['job_id']}",
        f"상태: {job['status']}" + (f" (PID {worker['pid']} 실행 중)" if worker.get("pid") and is_pid_alive(worker["pid"]) else ""),
        f"주제: {req['topic']}",
        f"설정: 테마={req['theme']} · {req['count']}편 · 약 {req['duration_sec']}초 · 자율모드={'ON(프리뷰까지)' if req['autonomous'] else 'OFF'} · 러너={req['runner']}({model_label})",
        f"폴더: {job['project_dir']}",
    ]
    if job.get("last_error"):
        lines.append(f"마지막 오류 ({job.get('failed_stage')}): {job['last_error']}")
    if job.get("pending_edits"):
        lines.append(f"대기 수정 메모: {len(job['pending_edits'])}건")
    yt = (job.get("artifacts") or {}).get("youtube")
    if isinstance(yt, dict) and yt.get("shorts_url"):
        lines.append(f"YouTube ({yt.get('actual_privacy')}): {yt['shorts_url']}")
    log_path = worker.get("log_path")
    if log_path and Path(log_path).exists():
        tail = Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines()[-3:]
        if tail:
            lines.append("최근 로그:\n  " + "\n  ".join(tail))
    return "\n".join(lines)


def _emit(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif isinstance(payload, str):
        print(payload)
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def cmd_create(args: argparse.Namespace) -> int:
    env = load_hermes_env()
    chat_guid = args.chat_guid or env.get("BLUEBUBBLES_HOME_CHANNEL") or ""
    job = create_job(
        topic=args.topic,
        theme=args.theme,
        count=args.count,
        duration_sec=args.duration,
        autonomous=args.autonomous,
        runner=args.runner,
        model=args.model,
        chat_guid=chat_guid,
        explicit_slug=args.slug,
        notes=args.notes or "",
    )
    if args.start:
        job = transition_job(job["job_id"], "RESEARCHING", note="auto-started on create")
        res = _spawn_worker(job, "RESEARCHING", dry_run=args.dry_run, foreground=args.foreground)
        if args.json:
            _emit(res, as_json=True)
        else:
            mode = "자율(프리뷰까지)" if job["request"]["autonomous"] else "단계 확인"
            _emit(
                f"[{job['short_code']}] 접수 완료 · {job['request']['theme']} 테마 · {mode}\n"
                f"폴더: {job['project_dir']}\n"
                f"리서치 + 초안 제작을 백그라운드에서 시작했습니다. 완료되면 바로 알려드릴게요.",
                as_json=False,
            )
        return 0

    if args.json:
        _emit(job, as_json=True)
    else:
        _emit(f"[{job['short_code']}] 잡 생성 완료: {job['job_id']} ({job['project_dir']})", as_json=False)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    job = load_job(args.job_ref)
    _assert_not_running(job)
    if job["status"] != "QUEUED":
        raise RuntimeError(
            f"[{job['short_code']}] 현재 상태({job['status']})에서는 `run`을 실행할 수 없습니다. "
            "대기 중이라면 approve-record / edit / approve-render / retry를 사용하세요."
        )
    job = transition_job(job["job_id"], "RESEARCHING", note="started RESEARCHING")
    res = _spawn_worker(job, "RESEARCHING", dry_run=args.dry_run, foreground=args.foreground)
    if args.json:
        _emit(res, as_json=True)
    else:
        _emit(
            f"[{job['short_code']}] 리서치 + 초안 제작 시작 (PID={res.get('pid')})\n"
            f"완료되면 아이폰으로 대본과 시트를 보내드릴게요.",
            as_json=False,
        )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    job = load_job(args.job_ref)
    if args.json:
        _emit(job, as_json=True)
    else:
        _emit(_format_status(job), as_json=False)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    data = list_jobs(limit=args.limit)
    if args.json:
        _emit(data, as_json=True)
        return 0
    if not data["jobs"]:
        _emit("등록된 쇼츠 잡이 없습니다.", as_json=False)
        return 0
    lines = []
    for entry in data["jobs"]:
        marker = "*" if entry["job_id"] == data["active_job_id"] else " "
        lines.append(
            f"{marker} [{entry['short_code']}] {entry['status']:<14} | {entry['theme']:<7} | {entry['topic'][:40]}"
        )
    _emit("\n".join(lines), as_json=False)
    return 0


def cmd_switch(args: argparse.Namespace) -> int:
    job = switch_active_job(args.job_ref)
    if args.json:
        _emit(job, as_json=True)
    else:
        _emit(f"활성 잡 전환 완료: [{job['short_code']}] {job['job_id']} (상태: {job['status']})", as_json=False)
    return 0


def cmd_approve_record(args: argparse.Namespace) -> int:
    job = load_job(args.job_ref)
    _assert_not_running(job)
    if job["status"] not in ("DRAFT_READY", "WAITING_RECORD"):
        raise RuntimeError(
            f"[{job['short_code']}] 현재 상태({job['status']})에서는 녹음 승인이 불가능합니다. "
            "(DRAFT_READY 또는 WAITING_RECORD 상태에서만 가능)"
        )
    job = transition_job(job["job_id"], "RECORDING", note="user approved recording")
    res = _spawn_worker(job, "RECORDING", dry_run=args.dry_run, foreground=args.foreground)
    if args.json:
        _emit(res, as_json=True)
    else:
        _emit(
            f"[{job['short_code']}] 녹음 승인 확인 → TTS 녹음 및 타이밍 동기화를 시작합니다.",
            as_json=False,
        )
    return 0


def cmd_edit(args: argparse.Namespace) -> int:
    job = load_job(args.job_ref)
    _assert_not_running(job)
    if job["status"] not in ("DRAFT_READY", "WAITING_RECORD", "PREVIEW_READY", "DONE"):
        raise RuntimeError(
            f"[{job['short_code']}] 현재 상태({job['status']})에서는 수정을 요청할 수 없습니다."
        )
    return_to = "PREVIEW_READY" if job["status"] in ("PREVIEW_READY", "DONE") else "WAITING_RECORD"
    note = args.note.strip()
    if not note:
        raise ValueError("수정 내용(--note)을 입력해 주세요.")

    mutate_job(
        job["job_id"],
        lambda j: (
            j.setdefault("pending_edits", []).append({"ts": now_iso(), "note": note}),
            j.__setitem__("return_status_after_edit", return_to),
        ),
    )
    job = transition_job(job["job_id"], "EDITING", note=f"edit requested: {note[:80]}")
    res = _spawn_worker(job, "EDITING", dry_run=args.dry_run, foreground=args.foreground)
    if args.json:
        _emit(res, as_json=True)
    else:
        _emit(
            f"[{job['short_code']}] 수정 요청 접수 → 증분 수정 작업을 시작합니다.\n요청: {note}",
            as_json=False,
        )
    return 0


def cmd_approve_render(args: argparse.Namespace) -> int:
    job = load_job(args.job_ref)
    _assert_not_running(job)
    if job["status"] != "PREVIEW_READY":
        raise RuntimeError(
            f"[{job['short_code']}] 현재 상태({job['status']})에서는 최종 렌더가 불가능합니다. "
            "(녹음과 프리뷰가 끝난 PREVIEW_READY 상태에서만 가능)"
        )
    job = transition_job(job["job_id"], "RENDERING", note="user approved final MP4 render")
    res = _spawn_worker(
        job,
        "RENDERING",
        dry_run=args.dry_run,
        foreground=args.foreground,
        send_mp4=args.send_mp4,
    )
    if args.json:
        _emit(res, as_json=True)
    else:
        _emit(
            f"[{job['short_code']}] 최종 MP4 렌더링을 시작합니다. 완료되면 썸네일과 경로를 보내드릴게요.",
            as_json=False,
        )
    return 0


def cmd_upload(args: argparse.Namespace) -> int:
    job = load_job(args.job_ref)
    _assert_not_running(job)
    if job["status"] not in ("DONE", "UPLOADED"):
        raise RuntimeError(
            f"[{job['short_code']}] 현재 상태({job['status']})에서는 업로드할 수 없습니다. "
            "(최종 렌더가 끝난 DONE 상태에서만 가능)"
        )
    job = transition_job(job["job_id"], "UPLOADING", note=f"user requested YouTube upload ({args.privacy})")
    res = _spawn_worker(
        job,
        "UPLOADING",
        dry_run=args.dry_run,
        foreground=args.foreground,
        privacy=args.privacy,
    )
    if args.json:
        _emit(res, as_json=True)
    else:
        privacy_ko = {"unlisted": "일부 공개", "private": "비공개", "public": "공개"}.get(args.privacy, args.privacy)
        _emit(
            f"[{job['short_code']}] YouTube 업로드({privacy_ko})를 시작합니다. 완료되면 링크를 보내드릴게요.",
            as_json=False,
        )
    return 0


def cmd_retry(args: argparse.Namespace) -> int:
    job = load_job(args.job_ref)
    _assert_not_running(job)
    if job["status"] not in ("FAILED", "CANCELLED"):
        raise RuntimeError(f"[{job['short_code']}] 현재 상태({job['status']})에서는 재시도할 수 없습니다. (FAILED 또는 CANCELLED 상태에서만 가능)")
    stage = job.get("failed_stage") or (job.get("worker") or {}).get("stage") or "RESEARCHING"
    job = transition_job(job["job_id"], stage, note=f"retrying stage {stage}")
    res = _spawn_worker(job, stage, dry_run=args.dry_run, foreground=args.foreground)
    if args.json:
        _emit(res, as_json=True)
    else:
        _emit(f"[{job['short_code']}] {stage} 단계부터 재시도를 시작합니다.", as_json=False)
    return 0


def cmd_help(args: argparse.Namespace) -> int:
    text = (
        "[쇼츠 원격 제작 명령어 안내]\n\n"
        "1. 새 쇼츠 의뢰\n"
        "#쇼츠 <주제> 브리프 테마 60초\n"
        "(끝에 '자율' 붙이면 녹음+프리뷰까지 자동 진행 / '오푸스로' 붙이면 Opus 사용)\n\n"
        "2. 단계 제어 (즉시 실행)\n"
        "/st : 진행 상황 확인\n"
        "/slist : 최근 쇼츠 잡 목록\n"
        "/rec : 녹음 승인 및 TTS·프리뷰 시작\n"
        "/render : 최종 MP4 렌더링 시작\n"
        "/upload : YouTube 일부 공개 업로드\n"
        "/sretry : 실패/취소 단계 재시도\n"
        "/scancel : 현재 잡 취소\n"
        "/쇼츠 (또는 /shelp) : 이 도움말 보기\n\n"
        "3. 중간 수정 요청\n"
        "/shorts-remote 3번 카드 수치 키워줘"
    )
    try:
        active = load_job(None)
        text += f"\n\n현재 활성 잡: [{active['short_code']}] {active['status']} · {active['request']['topic'][:30]}"
    except Exception:
        pass
    _emit(text, as_json=False)
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    job = load_job(args.job_ref)
    pid = (job.get("worker") or {}).get("pid")
    killed = False
    if pid and is_pid_alive(pid):
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
            killed = True
        except Exception:
            try:
                os.kill(pid, signal.SIGTERM)
                killed = True
            except OSError:
                pass
    if job["status"] not in ("DONE", "CANCELLED"):
        job = transition_job(job["job_id"], "CANCELLED", note=f"cancelled by user (killed_pid={killed})", clear_worker=True)
    if args.notify:
        BlueBubblesNotifier(default_chat_guid=job.get("chat_guid") or None).send_text(
            f"[{job['short_code']}] 잡이 취소되었습니다.", dry_run=args.dry_run
        )
    if args.json:
        _emit({"cancelled": True, "killed_worker": killed, "job": job}, as_json=True)
    else:
        _emit(f"[{job['short_code']}] 잡을 취소했습니다." + (" (실행 중 워커 종료)" if killed else ""), as_json=False)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="shorts-remote job manager")
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("create", help="Create a new shorts project job")
    c.add_argument("--topic", required=True)
    c.add_argument("--theme", default="brief", choices=VALID_THEMES)
    c.add_argument("--count", type=int, default=1)
    c.add_argument("--duration", type=int, default=60)
    c.add_argument("--autonomous", action="store_true")
    c.add_argument("--runner", default="claude", choices=VALID_RUNNERS)
    c.add_argument("--model", default=None, help="Override Claude model (default: auto sonnet/haiku per stage)")
    c.add_argument("--slug", default=None)
    c.add_argument("--notes", default="")
    c.add_argument("--chat-guid", default=None)
    c.add_argument("--start", action="store_true", help="Immediately start RESEARCHING after create")
    c.add_argument("--dry-run", action="store_true")
    c.add_argument("--foreground", action="store_true")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_create)

    r = sub.add_parser("run", help="Start RESEARCHING for a queued job")
    r.add_argument("job_ref", nargs="?")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--foreground", action="store_true")
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=cmd_run)

    s = sub.add_parser("status", help="Show active or named job status")
    s.add_argument("job_ref", nargs="?")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    ls = sub.add_parser("list", help="List recent jobs")
    ls.add_argument("--limit", type=int, default=10)
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(func=cmd_list)

    sw = sub.add_parser("switch", help="Switch active job")
    sw.add_argument("job_ref")
    sw.add_argument("--json", action="store_true")
    sw.set_defaults(func=cmd_switch)

    ar = sub.add_parser("approve-record", help="Approve voice recording and resume")
    ar.add_argument("job_ref", nargs="?")
    ar.add_argument("--dry-run", action="store_true")
    ar.add_argument("--foreground", action="store_true")
    ar.add_argument("--json", action="store_true")
    ar.set_defaults(func=cmd_approve_record)

    ed = sub.add_parser("edit", help="Request an incremental revision on active job")
    ed.add_argument("job_ref", nargs="?")
    ed.add_argument("--note", required=True)
    ed.add_argument("--dry-run", action="store_true")
    ed.add_argument("--foreground", action="store_true")
    ed.add_argument("--json", action="store_true")
    ed.set_defaults(func=cmd_edit)

    rn = sub.add_parser("approve-render", help="Approve final MP4 render")
    rn.add_argument("job_ref", nargs="?")
    rn.add_argument("--send-mp4", action="store_true", help="Also attach final MP4 to iMessage if <=50MB")
    rn.add_argument("--dry-run", action="store_true")
    rn.add_argument("--foreground", action="store_true")
    rn.add_argument("--json", action="store_true")
    rn.set_defaults(func=cmd_approve_render)

    up = sub.add_parser("upload", help="Upload finished MP4 to YouTube (default: unlisted)")
    up.add_argument("job_ref", nargs="?")
    up.add_argument("--privacy", default="unlisted", choices=("unlisted", "private", "public"))
    up.add_argument("--dry-run", action="store_true")
    up.add_argument("--foreground", action="store_true")
    up.add_argument("--json", action="store_true")
    up.set_defaults(func=cmd_upload)

    rt = sub.add_parser("retry", help="Retry a failed job from its failed stage")
    rt.add_argument("job_ref", nargs="?")
    rt.add_argument("--dry-run", action="store_true")
    rt.add_argument("--foreground", action="store_true")
    rt.add_argument("--json", action="store_true")
    rt.set_defaults(func=cmd_retry)

    cn = sub.add_parser("cancel", help="Cancel active job and stop worker")
    cn.add_argument("job_ref", nargs="?")
    cn.add_argument("--notify", action="store_true")
    cn.add_argument("--dry-run", action="store_true")
    cn.add_argument("--json", action="store_true")
    cn.set_defaults(func=cmd_cancel)

    hp = sub.add_parser("help", help="Print iPhone command cheat sheet")
    hp.set_defaults(func=cmd_help)

    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"오류: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
