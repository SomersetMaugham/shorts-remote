#!/usr/bin/env python3
"""Detached stage worker for shorts-remote.

Launched by remote_job.py (wrapped in `caffeinate -i`) so long-running
create-video-shorts stages run asynchronously without blocking Hermes webhooks.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any, Optional



SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from bb_notify import BlueBubblesNotifier, redact_secret
from prompts import build_stage_prompt
from state import (
    is_market_brief,
    load_job,
    mutate_job,
    now_iso,
    transition_job,
)
from youtube_upload import DEFAULT_PRIVACY, VALID_PRIVACY, parse_publish_md, upload_video

# Per-stage Claude Code model defaults (global ~/.claude/settings.json stays untouched)
STAGE_CLAUDE_MODELS: dict[str, str] = {
    "RESEARCHING": "sonnet",
    "RECORDING": "sonnet",
    "EDITING": "sonnet",
    "RENDERING": "haiku",
}


def resolve_claude_model(job: dict[str, Any], stage: str) -> str:
    explicit = (job.get("request") or {}).get("model")
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    return STAGE_CLAUDE_MODELS.get(stage, "sonnet")


def _find_binary(name: str, fallbacks: tuple[str, ...]) -> str:
    found = shutil.which(name)
    if found:
        return found
    for candidate in fallbacks:
        expanded = os.path.expanduser(candidate)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
    raise FileNotFoundError(f"실행 파일을 찾을 수 없습니다: {name}")


def _ensure_project_setup(job: dict[str, Any], *, dry_run: bool = False) -> Path:
    project_dir = Path(job["project_dir"])
    work_dir = project_dir / "work"
    skill_dir = Path(job["skill_dir"])
    theme = job["request"]["theme"]

    # The final MP4's name is create-video-shorts' call (config.final_video_name): MarketBrief_YYYY_MM_DD_A/P.mp4 at
    # render time for "format": "market-brief", final_video.mp4 otherwise. Only the format is set here.
    market_brief = is_market_brief(job["request"].get("topic"))

    def _apply(cfg: dict[str, Any]) -> None:
        if market_brief:
            cfg["format"] = "market-brief"
        # earlier versions of this worker stamped a MarketBrief name on every job
        if str(cfg.get("output_name", "")).startswith("MarketBrief_"):
            cfg.pop("output_name")
        cfg.pop("requested_at", None)

    if dry_run:
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "narration" / "s1").mkdir(parents=True, exist_ok=True)
        (work_dir / "chk" / "remote_draft").mkdir(parents=True, exist_ok=True)
        proj_json = work_dir / "project.json"
        cfg = json.loads(proj_json.read_text(encoding="utf-8")) if proj_json.exists() else {}
        cfg.update({
            "lang": "ko",
            "fps": 60,
            "theme": theme,
            "skill_dir": str(skill_dir),
        })
        _apply(cfg)
        proj_json.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return work_dir

    if not (work_dir / "scripts" / "prep.sh").exists():
        setup_sh = skill_dir / "scripts" / "setup.sh"
        if not setup_sh.exists():
            raise FileNotFoundError(f"setup.sh를 찾을 수 없습니다: {setup_sh}")
        print(f"[worker] running setup.sh for {project_dir}", flush=True)
        proc = subprocess.run(
            ["bash", str(setup_sh), str(project_dir)],
            check=False,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"setup.sh 실패 (exit {proc.returncode})")

    proj_json = work_dir / "project.json"
    cfg = json.loads(proj_json.read_text(encoding="utf-8")) if proj_json.exists() else {}
    cfg.setdefault("lang", "ko")
    cfg.setdefault("fps", 60)
    cfg["theme"] = theme
    cfg["skill_dir"] = str(skill_dir)
    _apply(cfg)
    proj_json.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[worker] project.json configured (theme={theme}, format={cfg.get('format', 'question')})", flush=True)
    return work_dir


def _run_headless_agent(
    job: dict[str, Any],
    stage: str,
    work_dir: Path,
    prompt_text: str,
    prompt_path: Path,
    *,
    dry_run: bool = False,
) -> None:
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text(prompt_text, encoding="utf-8")

    if dry_run:
        print(f"[worker] DRY-RUN stage={stage} job={job['job_id']}", flush=True)
        if stage == "RESEARCHING":
            script_path = work_dir / "narration" / "s1" / "script.txt"
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text(
                f"[DRY-RUN 대본]\n주제: {job['request']['topic']}\n테마: {job['request']['theme']}\n",
                encoding="utf-8",
            )
            (work_dir / "index.html").write_text("<!-- dry-run preview -->\n", encoding="utf-8")
            (work_dir / "remote_summary.txt").write_text(
                f"[드라이런 초안] '{job['request']['topic']}' ({job['request']['theme']} 테마, 약 {job['request']['duration_sec']}초)",
                encoding="utf-8",
            )
        elif stage == "RECORDING":
            (work_dir / "remote_summary.txt").write_text(
                f"[드라이런 녹음 완료] 실제 길이 약 {job['request']['duration_sec']}.0초 · phrasing/narration 체크 통과(시뮬레이션)",
                encoding="utf-8",
            )
        elif stage == "EDITING":
            edits = job.get("pending_edits") or []
            note_preview = edits[-1]["note"] if edits else "수정"
            (work_dir / "remote_summary.txt").write_text(
                f"[드라이런 수정 완료] 반영 내역: {note_preview}",
                encoding="utf-8",
            )
        elif stage == "RENDERING":
            out_dir = Path(job["project_dir"]) / "edit" / "short-01_dryrun"
            out_dir.mkdir(parents=True, exist_ok=True)
            out_name = "MarketBrief_dryrun.mp4" if is_market_brief(job["request"].get("topic")) else "final.mp4"
            (out_dir / out_name).write_bytes(b"DRYRUN_MP4")
            (Path(job["project_dir"]) / "edit" / "PUBLISH.md").write_text("# Dry-run PUBLISH\n", encoding="utf-8")
            (work_dir / "remote_summary.txt").write_text(
                f"[드라이런 렌더 완료] 출력: {out_dir / out_name}",
                encoding="utf-8",
            )
        return

    runner = job["request"].get("runner", "claude")
    skill_dir = job["skill_dir"]

    if runner == "claude":
        claude_bin = _find_binary("claude", ("~/.local/bin/claude", "/usr/local/bin/claude"))
        claude_model = resolve_claude_model(job, stage)
        cmd = [
            claude_bin,
            "-p",
            "--model",
            claude_model,
            # Auto mode: a classifier approves routine steps and blocks risky ones; nobody is there to answer a
            # prompt, so anything that would ask is denied instead (tested 2026-11-27, Claude Code 2.1.332).
            "--permission-mode",
            "auto",
            "--permission-prompts",
            "none",
            # Never the worker's job: publishing, uploading (remote_job.py does it after the user's approval),
            # and remote_job.py itself (a job inside a job).
            "--disallowedTools",
            "Bash(git push:*)",
            "Bash(*remote_job.py*)",
            "Bash(*youtube_upload.py*)",
            "--add-dir",
            str(skill_dir),
            "--add-dir",
            str(job["project_dir"]),
        ]
        print(f"[worker] invoking claude runner (model={claude_model}) in {work_dir}", flush=True)
        proc = subprocess.run(
            cmd,
            input=prompt_text,
            text=True,
            cwd=str(work_dir),
            check=False,
        )
    elif runner == "hermes":
        hermes_bin = _find_binary("hermes", ("~/.local/bin/hermes",))
        cmd = [
            hermes_bin,
            "chat",
            "--query-file",
            str(prompt_path),
            "--oneshot",
            "-Q",
        ]
        print(f"[worker] invoking hermes runner in {work_dir}", flush=True)
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            text=True,
            cwd=str(work_dir),
            check=False,
        )
    else:
        raise ValueError(f"지원하지 않는 러너입니다: {runner}")

    if proc.returncode != 0:
        raise RuntimeError(f"{runner} 워커가 비정상 종료했습니다 (exit code {proc.returncode})")


def _discover_artifacts(job: dict[str, Any], stage: str) -> dict[str, Any]:
    project_dir = Path(job["project_dir"])
    work_dir = project_dir / "work"
    edit_dir = project_dir / "edit"

    artifacts = dict(job.get("artifacts") or {})

    scripts = sorted(work_dir.glob("narration/*/script.txt"))
    if scripts:
        artifacts["script_txt"] = str(scripts[0])

    if (work_dir / "index.html").exists():
        artifacts["preview_html"] = str(work_dir / "index.html")

    # Prefer stage-specific contact sheet dir, fallback to newest PNGs under work/chk/
    stage_dirs = {
        "RESEARCHING": [work_dir / "chk" / "remote_draft", work_dir / "chk"],
        "RECORDING": [work_dir / "chk" / "remote_preview", work_dir / "chk"],
        "EDITING": [work_dir / "chk" / "remote_edit", work_dir / "chk"],
        "RENDERING": [work_dir / "chk"],
    }.get(stage, [work_dir / "chk"])

    sheets: list[str] = []
    for d in stage_dirs:
        if d.exists():
            pngs = sorted(
                d.rglob("*.png"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            # Prefer sheet/overview PNGs if named so
            prioritized = sorted(
                pngs,
                key=lambda p: (
                    0 if any(k in p.name.lower() for k in ("sheet", "final", "thumb", "overview")) else 1,
                    -p.stat().st_mtime,
                ),
            )
            if prioritized:
                sheets = [str(p) for p in prioritized[:2]]
                break
    if sheets:
        artifacts["contact_sheets"] = sheets

    if edit_dir.exists():
        mp4s = sorted(edit_dir.rglob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        if mp4s:
            artifacts["final_mp4"] = str(mp4s[0])
        thumbs = sorted(
            [p for p in edit_dir.rglob("*.png") if "thumb" in p.name.lower()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if thumbs:
            artifacts["thumbnail_png"] = str(thumbs[0])
        if (edit_dir / "PUBLISH.md").exists():
            artifacts["publish_md"] = str(edit_dir / "PUBLISH.md")

    return artifacts


def _read_summary(work_dir: Path, fallback: str) -> str:
    summary_file = work_dir / "remote_summary.txt"
    if summary_file.exists():
        txt = summary_file.read_text(encoding="utf-8", errors="replace").strip()
        if txt:
            return txt[:1600]
    return fallback


def _read_script_preview(artifacts: dict[str, Any]) -> str:
    sp = artifacts.get("script_txt")
    if not sp or not Path(sp).exists():
        return ""
    raw = Path(sp).read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return ""
    if len(raw) > 1500:
        return raw[:1500].rstrip() + "\n... (이하 생략)"
    return raw


def _tail_log(log_path: Optional[str], lines: int = 15) -> str:
    if not log_path or not Path(log_path).exists():
        return "(로그 없음)"
    content = Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:])[-900:]


def _notify_stage(
    notifier: BlueBubblesNotifier,
    job: dict[str, Any],
    message: str,
    attachments: Optional[list[str]] = None,
    *,
    dry_run: bool = False,
) -> None:
    chat_guid = job.get("chat_guid") or None
    files = [f for f in (attachments or []) if f and Path(f).is_file()]
    if files:
        # Send first image with caption = None, rest images, then text message cleanly
        for fp in files[:2]:
            try:
                res = notifier.send_file(fp, chat_guid=chat_guid, dry_run=dry_run)
                print(f"[worker] notify file {fp}: ok={res.get('ok')} dry_run={dry_run}", flush=True)
            except Exception as exc:
                print(f"[worker] warning: file notify failed: {redact_secret(str(exc), notifier.password)}", flush=True)
    res = notifier.send_text(message, chat_guid=chat_guid, dry_run=dry_run)
    print(f"[worker] notify text: ok={res.get('ok')} dry_run={dry_run}", flush=True)


def execute_stage(
    job_id: str,
    stage: str,
    *,
    dry_run: bool = False,
    send_mp4: bool = False,
    privacy: str = DEFAULT_PRIVACY,
) -> int:
    job = load_job(job_id, reconcile=False)
    project_dir = Path(job["project_dir"])
    fallback_log = project_dir / "remote_logs" / "notify_fallback.log"
    notifier = BlueBubblesNotifier(
        default_chat_guid=job.get("chat_guid") or None,
        fallback_log=fallback_log,
    )

    ts_tag = now_iso().replace(":", "").replace("+", "_")
    prompt_path = project_dir / "remote_logs" / f"prompt_{stage.lower()}_{ts_tag}.md"

    # Stamp live PID + stage
    def _stamp_worker(j: dict[str, Any]) -> None:
        j["worker"]["pid"] = os.getpid()
        j["worker"]["stage"] = stage
        j["worker"]["started_at"] = now_iso()
        j["worker"]["prompt_path"] = str(prompt_path) if stage != "UPLOADING" else None
        j["failed_stage"] = None
        j["last_error"] = None

    job = mutate_job(job_id, _stamp_worker)

    try:
        if stage == "UPLOADING":
            artifacts = _discover_artifacts(job, "RENDERING")
            video_path = artifacts.get("final_mp4")
            publish_md = artifacts.get("publish_md")
            if not video_path or not Path(video_path).is_file():
                raise FileNotFoundError(f"최종 MP4 파일을 찾을 수 없습니다: {video_path}")
            if not publish_md or not Path(publish_md).is_file():
                raise FileNotFoundError(f"PUBLISH.md를 찾을 수 없습니다: {publish_md}")

            meta = parse_publish_md(publish_md, short_index=1)
            res = upload_video(
                video_path=video_path,
                title=meta["title"],
                description=meta["description"],
                privacy=privacy,
                tags=meta["tags"],
                dry_run=dry_run,
            )
            yt_info = {
                "video_id": res["video_id"],
                "title": res["title"],
                "requested_privacy": res["requested_privacy"],
                "actual_privacy": res["actual_privacy"],
                "shorts_url": res["shorts_url"],
                "watch_url": res["watch_url"],
                "studio_url": res["studio_url"],
                "uploaded_at": now_iso(),
            }
            artifacts["youtube"] = yt_info
            job = transition_job(
                job_id,
                "UPLOADED",
                note=f"uploaded to YouTube ({res['video_id']}, {res['actual_privacy']})",
                extra_updates={"artifacts": artifacts},
                clear_worker=True,
            )
            privacy_ko = {"unlisted": "일부 공개", "private": "비공개", "public": "공개"}.get(
                res["actual_privacy"], res["actual_privacy"]
            )
            warn = (
                "\n주의: 미검증 OAuth 앱 제한으로 YouTube가 비공개로 잠갔습니다. 아래 Studio 링크에서 '일부 공개'로 변경해 주세요."
                if res.get("privacy_locked_by_unverified_app")
                else ""
            )
            msg = (
                f"[{job['short_code']}] YouTube 업로드 완료!\n"
                f"제목: {res['title']}\n"
                f"공개 상태: {privacy_ko}{warn}\n\n"
                f"영상 링크: {res['shorts_url']}\n"
                f"Studio 편집: {res['studio_url']}"
            )
            _notify_stage(notifier, job, msg, dry_run=dry_run)
            return 0

        work_dir = _ensure_project_setup(job, dry_run=dry_run)
        prompt_text = build_stage_prompt(job, stage)
        _run_headless_agent(job, stage, work_dir, prompt_text, prompt_path, dry_run=dry_run)

        artifacts = _discover_artifacts(job, stage)
        summary = _read_summary(work_dir, f"{stage} 단계 완료")
        code = job["short_code"]
        topic = job["request"]["topic"]

        if stage == "RESEARCHING":
            job = transition_job(
                job_id,
                "DRAFT_READY",
                note="research & silent draft complete",
                extra_updates={"artifacts": artifacts},
            )
            if job["request"].get("autonomous"):
                # Policy 2A: autonomous auto-runs up to PREVIEW_READY (never final render.py)
                msg = (
                    f"[{code}] 초안 완료 (자율 모드 → 녹음 자동 시작)\n"
                    f"주제: {topic}\n\n"
                    f"{summary}\n\n"
                    f"녹음 및 타이밍 동기화를 이어서 진행합니다. 완료되면 프리뷰 시트를 보내드릴게요."
                )
                _notify_stage(notifier, job, msg, artifacts.get("contact_sheets"), dry_run=dry_run)
                transition_job(job_id, "RECORDING", note="autonomous advance to RECORDING")
                return execute_stage(job_id, "RECORDING", dry_run=dry_run, send_mp4=send_mp4)

            job = transition_job(
                job_id,
                "WAITING_RECORD",
                note="waiting for iPhone recording approval",
                clear_worker=True,
            )
            script_preview = _read_script_preview(artifacts)
            script_block = f"\n\n[대본]\n{script_preview}" if script_preview else ""
            msg = (
                f"[{code}] 초안 완료 · 녹음 대기 중\n"
                f"주제: {topic}\n\n"
                f"{summary}{script_block}\n\n"
                f"다음 행동:\n"
                f"- 녹음 진행: /rec\n"
                f"- 수정 요청: /shorts-remote 3번 카드 수정해\n"
                f"- 상태 확인: /st"
            )
            _notify_stage(notifier, job, msg, artifacts.get("contact_sheets"), dry_run=dry_run)
            return 0

        if stage == "RECORDING":
            job = transition_job(
                job_id,
                "PREVIEW_READY",
                note="recording & post-record preview ready",
                extra_updates={"artifacts": artifacts},
                clear_worker=True,
            )
            msg = (
                f"[{code}] 녹음 + 프리뷰 완료\n"
                f"주제: {topic}\n\n"
                f"{summary}\n\n"
                f"맥북 프리뷰: {artifacts.get('preview_html') or 'work/index.html'}\n\n"
                f"다음 행동:\n"
                f"- 최종 MP4 렌더: /render\n"
                f"- 수정 요청: /shorts-remote 수정할 내용"
            )
            _notify_stage(notifier, job, msg, artifacts.get("contact_sheets"), dry_run=dry_run)
            return 0

        if stage == "EDITING":
            rerecord_flag = work_dir / "remote_needs_rerecord.flag"
            needs_rerecord = rerecord_flag.exists()
            rerecord_detail = ""
            if needs_rerecord:
                rerecord_detail = rerecord_flag.read_text(encoding="utf-8", errors="replace").strip()
                rerecord_flag.unlink(missing_ok=True)

            target_status = "WAITING_RECORD" if needs_rerecord else (job.get("return_status_after_edit") or "WAITING_RECORD")
            if target_status not in ("WAITING_RECORD", "PREVIEW_READY"):
                target_status = "WAITING_RECORD"

            def _move_edits(j: dict[str, Any]) -> None:
                pending = j.get("pending_edits") or []
                j.setdefault("applied_edits", []).extend(
                    [{**e, "applied_at": now_iso()} for e in pending]
                )
                j["pending_edits"] = []
                j["return_status_after_edit"] = None

            mutate_job(job_id, _move_edits)
            job = transition_job(
                job_id,
                target_status,
                note=f"edit applied (needs_rerecord={needs_rerecord})",
                extra_updates={"artifacts": artifacts},
                clear_worker=True,
            )
            next_hint = (
                f"대사가 변경되어 재녹음이 필요합니다.\n{rerecord_detail}\n확인 후 /rec 으로 답장해 주세요."
                if needs_rerecord
                else (
                    "다음 행동: /render 또는 /shorts-remote <추가 수정 내용>"
                    if target_status == "PREVIEW_READY"
                    else "다음 행동: /rec 또는 /shorts-remote <추가 수정 내용>"
                )
            )
            msg = f"[{code}] 수정 반영 완료 ({target_status})\n\n{summary}\n\n{next_hint}"
            _notify_stage(notifier, job, msg, artifacts.get("contact_sheets"), dry_run=dry_run)
            return 0

        if stage == "RENDERING":
            job = transition_job(
                job_id,
                "DONE",
                note="final MP4 render complete",
                extra_updates={"artifacts": artifacts},
                clear_worker=True,
            )
            attach: list[str] = []
            if artifacts.get("thumbnail_png"):
                attach.append(artifacts["thumbnail_png"])
            if send_mp4 and artifacts.get("final_mp4"):
                mp4_path = Path(artifacts["final_mp4"])
                if mp4_path.exists() and mp4_path.stat().st_size <= 50 * 1024 * 1024:
                    attach.append(str(mp4_path))
            msg = (
                f"[{code}] 최종 렌더링 완료!\n"
                f"주제: {topic}\n\n"
                f"{summary}\n\n"
                f"MP4: {artifacts.get('final_mp4') or '(edit 폴더 확인)'}\n"
                f"발행 패키지: {artifacts.get('publish_md') or '(edit/PUBLISH.md 확인)'}\n\n"
                f"다음 행동:\n"
                f"- YouTube 일부 공개 업로드: /upload"
            )
            _notify_stage(notifier, job, msg, attach, dry_run=dry_run)
            return 0

        raise ValueError(f"알 수 없는 단계: {stage}")

    except Exception as exc:
        err_text = redact_secret(str(exc), notifier.password)
        print(f"[worker] ERROR in stage={stage}: {err_text}", flush=True)
        traceback.print_exc()
        latest = load_job(job_id, reconcile=False)
        log_tail = _tail_log((latest.get("worker") or {}).get("log_path"), lines=12)
        transition_job(
            job_id,
            "FAILED",
            note=f"error in {stage}: {err_text[:200]}",
            extra_updates={"failed_stage": stage, "last_error": err_text},
            clear_worker=True,
        )
        err_msg = (
            f"[{latest['short_code']}] 오류 발생 ({stage})\n"
            f"원인: {err_text}\n\n"
            f"최근 로그:\n{log_tail}\n\n"
            f"/sretry 라고 답장하면 {stage} 단계부터 다시 이어서 실행합니다."
        )
        try:
            _notify_stage(notifier, latest, err_msg, dry_run=dry_run)
        except Exception as notify_exc:
            print(f"[worker] error notification also failed: {notify_exc}", flush=True)
        return 1


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="shorts-remote stage worker")
    parser.add_argument("--job-id", required=True)
    parser.add_argument(
        "--stage",
        required=True,
        choices=("RESEARCHING", "RECORDING", "EDITING", "RENDERING", "UPLOADING"),
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--send-mp4", action="store_true")
    parser.add_argument("--privacy", default=DEFAULT_PRIVACY, choices=VALID_PRIVACY)
    args = parser.parse_args(argv)
    return execute_stage(
        args.job_id,
        args.stage,
        dry_run=args.dry_run,
        send_mp4=args.send_mp4,
        privacy=args.privacy,
    )


if __name__ == "__main__":
    raise SystemExit(main())
