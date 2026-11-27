#!/usr/bin/env python3
"""YouTube Data API v3 uploader for shorts-remote.

Defaults:
- Privacy: unlisted (일부 공개) unless explicitly overridden
- Target account hint: YOUTUBE_ACCOUNT_HINT in the environment or ~/.hermes/.env (optional)
- Credentials:
    ~/.hermes/shorts-remote/youtube_client_secret.json  (0600)
    ~/.hermes/shorts-remote/youtube_token.json          (0600)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional

CLIENT_SECRET_PATH = Path(
    os.environ.get("YOUTUBE_CLIENT_SECRET", "~/.hermes/shorts-remote/youtube_client_secret.json")
).expanduser()
TOKEN_PATH = Path(
    os.environ.get("YOUTUBE_TOKEN_PATH", "~/.hermes/shorts-remote/youtube_token.json")
).expanduser()

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]

DEFAULT_PRIVACY = "unlisted"
DEFAULT_CATEGORY_ID = "22"  # People & Blogs (standard for Shorts)
def _account_hint() -> Optional[str]:
    """The Google account to pre-select at sign-in: YOUTUBE_ACCOUNT_HINT from the environment, else ~/.hermes/.env."""
    if os.environ.get("YOUTUBE_ACCOUNT_HINT"):
        return os.environ["YOUTUBE_ACCOUNT_HINT"]
    from bb_notify import load_hermes_env
    return load_hermes_env().get("YOUTUBE_ACCOUNT_HINT") or None


DEFAULT_ACCOUNT_HINT = _account_hint()
VALID_PRIVACY = ("unlisted", "private", "public")


def _extract_fenced_after(section: str, label: str) -> str:
    """Extract content of the first fenced code block following **<label>**."""
    pat = re.compile(
        rf"\*\*{re.escape(label)}\*\*\s*\n```[^\n]*\n(.*?)\n```",
        re.DOTALL,
    )
    m = pat.search(section)
    return m.group(1).strip() if m else ""


def parse_publish_md(publish_md_path: str | Path, short_index: int = 1) -> dict[str, Any]:
    """Parse YouTube Shorts Title, Description, and hashtags from edit/PUBLISH.md."""
    path = Path(publish_md_path)
    if not path.is_file():
        raise FileNotFoundError(f"PUBLISH.md를 찾을 수 없습니다: {path}")

    raw = path.read_text(encoding="utf-8")

    # Narrow to the requested "## Short NN:" section if multiple shorts exist
    short_pat = re.compile(
        rf"(?m)^##\s+Short\s+0?{int(short_index)}\b.*?(?=^##\s+Short\s+\d+\b|\Z)",
        re.DOTALL,
    )
    sm = short_pat.search(raw)
    scope = sm.group(0) if sm else raw

    # Narrow to "### YouTube Shorts" (or "### YouTube") subsection
    yt_pat = re.compile(
        r"(?m)^###\s+YouTube(?:\s+Shorts)?\b.*?(?=^###\s+|\Z)",
        re.DOTALL | re.IGNORECASE,
    )
    ym = yt_pat.search(scope)
    yt_section = ym.group(0) if ym else scope

    title = _extract_fenced_after(yt_section, "Title")
    description = _extract_fenced_after(yt_section, "Description")

    if not title:
        raise ValueError(f"PUBLISH.md에서 YouTube Title을 찾지 못했습니다: {path}")

    # YouTube API hard limits: title <= 100 chars, description <= 5000 chars
    title = title.splitlines()[0].strip()[:100]
    description = description.strip()[:5000]

    # Extract hashtags from description as YouTube tags (deduped, without '#')
    raw_tags = re.findall(r"#([^\s#,]+)", description)
    seen: set[str] = set()
    tags: list[str] = []
    for tag in raw_tags:
        clean = tag.strip()
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            tags.append(clean)
        if len(tags) >= 15:
            break

    return {
        "title": title,
        "description": description,
        "tags": tags,
        "publish_md": str(path),
    }


def _save_credentials(creds) -> None:
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = TOKEN_PATH.parent / f".{TOKEN_PATH.name}.tmp.{os.getpid()}"
    tmp.write_text(creds.to_json() + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, TOKEN_PATH)


def get_credentials(*, interactive: bool = False):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = None
    if TOKEN_PATH.is_file():
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        _save_credentials(creds)
        return creds

    if not interactive:
        raise RuntimeError(
            "YouTube OAuth 인증 토큰이 없거나 만료되었습니다. "
            "맥북 터미널에서 아래 명령으로 1회 로그인해 주세요:\n"
            f"  /Users/admin/miniconda3/bin/python3 {Path(__file__).resolve()} auth"
        )

    if not CLIENT_SECRET_PATH.is_file():
        raise FileNotFoundError(
            f"OAuth 클라이언트 JSON 파일이 없습니다: {CLIENT_SECRET_PATH}"
        )

    from google_auth_oauthlib.flow import InstalledAppFlow

    who = f"'{DEFAULT_ACCOUNT_HINT}' 계정으로" if DEFAULT_ACCOUNT_HINT else "업로드할 YouTube 채널의 계정으로"
    print(f"[youtube] 브라우저가 열리면 {who} 로그인하고 권한을 허용해 주세요.", flush=True)
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_PATH), SCOPES)
    creds = flow.run_local_server(
        port=0,
        prompt="select_account consent",
        **({"login_hint": DEFAULT_ACCOUNT_HINT} if DEFAULT_ACCOUNT_HINT else {}),
        access_type="offline",
    )
    _save_credentials(creds)
    return creds


def get_youtube_service(*, interactive: bool = False):
    from googleapiclient.discovery import build

    creds = get_credentials(interactive=interactive)
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def fetch_channel_info(youtube) -> dict[str, Any]:
    resp = youtube.channels().list(part="snippet", mine=True).execute()
    items = resp.get("items") or []
    if not items:
        return {"channel_id": None, "title": "(채널 없음)", "custom_url": None}
    ch = items[0]
    snip = ch.get("snippet") or {}
    return {
        "channel_id": ch.get("id"),
        "title": snip.get("title"),
        "custom_url": snip.get("customUrl"),
    }


def upload_video(
    *,
    video_path: str | Path,
    title: str,
    description: str,
    privacy: str = DEFAULT_PRIVACY,
    tags: Optional[list[str]] = None,
    category_id: str = DEFAULT_CATEGORY_ID,
    made_for_kids: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    privacy = (privacy or DEFAULT_PRIVACY).strip().lower()
    if privacy not in VALID_PRIVACY:
        raise ValueError(f"지원하지 않는 공개 범위입니다: {privacy} (가능: {', '.join(VALID_PRIVACY)})")

    vpath = Path(video_path).expanduser()
    if not vpath.is_file():
        raise FileNotFoundError(f"업로드할 MP4 파일을 찾을 수 없습니다: {vpath}")

    body: dict[str, Any] = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "categoryId": str(category_id),
            "defaultLanguage": "ko",
            "defaultAudioLanguage": "ko",
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": bool(made_for_kids),
        },
    }
    if tags:
        body["snippet"]["tags"] = tags[:15]

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "video_path": str(vpath),
            "size_bytes": vpath.stat().st_size,
            "requested_privacy": privacy,
            "actual_privacy": privacy,
            "title": body["snippet"]["title"],
            "description_len": len(body["snippet"]["description"]),
            "tags": body["snippet"].get("tags", []),
            "video_id": "DRYRUN_VIDEO_ID",
            "shorts_url": "https://youtube.com/shorts/DRYRUN_VIDEO_ID",
            "watch_url": "https://youtu.be/DRYRUN_VIDEO_ID",
            "studio_url": "https://studio.youtube.com/video/DRYRUN_VIDEO_ID/edit",
        }

    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    youtube = get_youtube_service(interactive=False)
    channel = fetch_channel_info(youtube)

    media = MediaFileUpload(
        str(vpath),
        mimetype="video/mp4",
        chunksize=4 * 1024 * 1024,
        resumable=True,
    )
    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
    )

    response = None
    retries = 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                pct = int(status.progress() * 100)
                print(f"[youtube] upload progress: {pct}%", flush=True)
        except HttpError as exc:
            code = getattr(exc.resp, "status", 0)
            if code in (500, 502, 503, 504) and retries < 4:
                retries += 1
                time.sleep(2 ** retries)
                continue
            raise

    video_id = response["id"]
    actual_privacy = (response.get("status") or {}).get("privacyStatus", privacy)
    return {
        "ok": True,
        "dry_run": False,
        "channel": channel,
        "video_id": video_id,
        "title": body["snippet"]["title"],
        "requested_privacy": privacy,
        "actual_privacy": actual_privacy,
        "privacy_locked_by_unverified_app": (privacy != "private" and actual_privacy == "private"),
        "shorts_url": f"https://youtube.com/shorts/{video_id}",
        "watch_url": f"https://youtu.be/{video_id}",
        "studio_url": f"https://studio.youtube.com/video/{video_id}/edit",
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="YouTube Data API v3 uploader for shorts-remote")
    sub = parser.add_subparsers(dest="command", required=True)

    p_auth = sub.add_parser("auth", help="Run 1-time interactive OAuth login")
    p_auth.add_argument("--json", action="store_true")

    p_who = sub.add_parser("whoami", help="Verify saved token and print channel info")
    p_who.add_argument("--json", action="store_true")

    p_parse = sub.add_parser("parse", help="Parse PUBLISH.md YouTube metadata")
    p_parse.add_argument("--publish-md", required=True)
    p_parse.add_argument("--short-index", type=int, default=1)

    p_up = sub.add_parser("upload", help="Upload MP4 to YouTube")
    p_up.add_argument("--video", required=True)
    p_up.add_argument("--publish-md", required=True)
    p_up.add_argument("--short-index", type=int, default=1)
    p_up.add_argument("--privacy", default=DEFAULT_PRIVACY, choices=VALID_PRIVACY)
    p_up.add_argument("--category", default=DEFAULT_CATEGORY_ID)
    p_up.add_argument("--dry-run", action="store_true")
    p_up.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "auth":
            yt = get_youtube_service(interactive=True)
            info = fetch_channel_info(yt)
            payload = {"ok": True, "token_path": str(TOKEN_PATH), "channel": info}
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        if args.command == "whoami":
            yt = get_youtube_service(interactive=False)
            info = fetch_channel_info(yt)
            print(json.dumps({"ok": True, "channel": info}, ensure_ascii=False, indent=2))
            return 0

        if args.command == "parse":
            meta = parse_publish_md(args.publish_md, short_index=args.short_index)
            print(json.dumps(meta, ensure_ascii=False, indent=2))
            return 0

        if args.command == "upload":
            meta = parse_publish_md(args.publish_md, short_index=args.short_index)
            res = upload_video(
                video_path=args.video,
                title=meta["title"],
                description=meta["description"],
                privacy=args.privacy,
                tags=meta["tags"],
                category_id=args.category,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
