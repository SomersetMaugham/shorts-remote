#!/usr/bin/env python3
"""BlueBubbles REST API push notifier (stdlib-only, zero external deps).

Reads credentials from ~/.hermes/.env (or process environment):
  BLUEBUBBLES_SERVER_URL
  BLUEBUBBLES_PASSWORD
  BLUEBUBBLES_HOME_CHANNEL
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional

HERMES_ENV_PATH = Path(
    os.environ.get("HERMES_ENV_FILE", "~/.hermes/.env")
).expanduser()
MAX_TEXT_LEN = 3800


def load_hermes_env(env_path: Path = HERMES_ENV_PATH) -> dict[str, str]:
    values: dict[str, str] = {}
    if env_path.exists():
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            values[key] = val
    # Process environment takes precedence over .env
    for k in (
        "BLUEBUBBLES_SERVER_URL",
        "BLUEBUBBLES_PASSWORD",
        "BLUEBUBBLES_HOME_CHANNEL",
    ):
        if os.environ.get(k):
            values[k] = os.environ[k]
    return values


def redact_secret(text: str, password: str = "") -> str:
    redacted = re.sub(r"([?&]password=)[^&\s]+", r"\1***", str(text))
    if password:
        redacted = redacted.replace(password, "***")
    return redacted


class BlueBubblesNotifier:
    def __init__(
        self,
        server_url: Optional[str] = None,
        password: Optional[str] = None,
        default_chat_guid: Optional[str] = None,
        fallback_log: Optional[Path] = None,
    ) -> None:
        env = load_hermes_env()
        self.server_url = (server_url or env.get("BLUEBUBBLES_SERVER_URL") or "").rstrip("/")
        self.password = password if password is not None else env.get("BLUEBUBBLES_PASSWORD", "")
        self.default_chat_guid = default_chat_guid or env.get("BLUEBUBBLES_HOME_CHANNEL") or ""
        self.fallback_log = fallback_log

    def _api_url(self, path: str) -> str:
        if not self.server_url or not self.password:
            raise RuntimeError("BLUEBUBBLES_SERVER_URL 또는 BLUEBUBBLES_PASSWORD가 설정되어 있지 않습니다.")
        sep = "&" if "?" in path else "?"
        return f"{self.server_url}{path}{sep}password={urllib.parse.quote(self.password, safe='')}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        data: Optional[bytes] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 30.0,
        retries: int = 3,
    ) -> dict[str, Any]:
        url = self._api_url(path)
        last_err: Optional[str] = None
        for attempt in range(1, retries + 1):
            req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    return json.loads(raw) if raw.strip() else {"status": resp.status}
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
                last_err = redact_secret(str(exc), self.password)
                if attempt < retries:
                    time.sleep(1.5 * attempt)
        self._log_fallback(f"BlueBubbles {method} {path} failed after {retries} tries: {last_err}")
        raise RuntimeError(f"BlueBubbles 전송 실패: {last_err}")

    def _log_fallback(self, msg: str) -> None:
        if not self.fallback_log:
            return
        try:
            self.fallback_log.parent.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            with open(self.fallback_log, "a", encoding="utf-8") as fh:
                fh.write(f"[{ts}] {redact_secret(msg, self.password)}\n")
        except OSError:
            pass

    def ping(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/ping", timeout=10.0, retries=1)

    @staticmethod
    def _split_chunks(text: str, limit: int = MAX_TEXT_LEN) -> list[str]:
        text = (text or "").strip()
        if not text:
            return []
        if len(text) <= limit:
            return [text]
        chunks: list[str] = []
        buf = ""
        for para in re.split(r"\n\s*\n", text):
            candidate = f"{buf}\n\n{para}" if buf else para
            if len(candidate) <= limit:
                buf = candidate
            else:
                if buf:
                    chunks.append(buf)
                if len(para) <= limit:
                    buf = para
                else:
                    for i in range(0, len(para), limit):
                        chunks.append(para[i : i + limit])
                    buf = ""
        if buf:
            chunks.append(buf)
        return chunks

    def send_text(
        self,
        message: str,
        chat_guid: Optional[str] = None,
        *,
        dry_run: bool = False,
        retries: int = 3,
    ) -> dict[str, Any]:
        target = (chat_guid or self.default_chat_guid).strip()
        if not target:
            raise RuntimeError("전송 대상 chat_guid(BLUEBUBBLES_HOME_CHANNEL)가 비어 있습니다.")
        chunks = self._split_chunks(message)
        if not chunks:
            return {"ok": False, "error": "empty message"}
        if dry_run:
            return {"ok": True, "dry_run": True, "chat_guid": target, "chunks": len(chunks), "preview": chunks[0][:120]}

        last_resp: dict[str, Any] = {}
        for chunk in chunks:
            body = json.dumps(
                {
                    "chatGuid": target,
                    "tempGuid": f"shorts-remote-{uuid.uuid4().hex}",
                    "message": chunk,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            last_resp = self._request(
                "POST",
                "/api/v1/message/text",
                data=body,
                headers={"Content-Type": "application/json"},
                timeout=30.0,
                retries=retries,
            )
        return {"ok": True, "chat_guid": target, "chunks": len(chunks), "response": last_resp}

    def send_file(
        self,
        file_path: str | Path,
        caption: Optional[str] = None,
        chat_guid: Optional[str] = None,
        *,
        dry_run: bool = False,
        retries: int = 3,
    ) -> dict[str, Any]:
        target = (chat_guid or self.default_chat_guid).strip()
        if not target:
            raise RuntimeError("전송 대상 chat_guid(BLUEBUBBLES_HOME_CHANNEL)가 비어 있습니다.")
        path = Path(file_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"첨부 파일을 찾을 수 없습니다: {path}")
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "chat_guid": target,
                "file": str(path),
                "size_bytes": path.stat().st_size,
                "caption": caption,
            }

        boundary = f"----ShortsRemote{uuid.uuid4().hex}"
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        parts: list[bytes] = []

        def add_field(name: str, val: str) -> None:
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{val}\r\n".encode("utf-8")
            )

        add_field("chatGuid", target)
        add_field("name", path.name)
        add_field("tempGuid", f"shorts-remote-{uuid.uuid4().hex}")

        file_bytes = path.read_bytes()
        safe_name = path.name.replace('"', "_")
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="attachment"; filename="{safe_name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
            + file_bytes
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        resp = self._request(
            "POST",
            "/api/v1/message/attachment",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            timeout=120.0,
            retries=retries,
        )
        caption_resp = None
        if caption:
            caption_resp = self.send_text(caption, chat_guid=target, retries=retries)
        return {"ok": True, "chat_guid": target, "file": str(path), "response": resp, "caption": caption_resp}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Send BlueBubbles notifications")
    parser.add_argument("--text", help="Text message to send")
    parser.add_argument("--file", help="File path (PNG/MP4/etc.) to attach")
    parser.add_argument("--caption", help="Optional caption sent after --file")
    parser.add_argument("--chat-guid", help="Override target chatGuid")
    parser.add_argument("--ping", action="store_true", help="Ping BlueBubbles server")
    parser.add_argument("--dry-run", action="store_true", help="Validate without sending")
    args = parser.parse_args(argv)

    notifier = BlueBubblesNotifier()
    try:
        if args.ping:
            res = notifier.ping()
            print(json.dumps({"ok": True, "ping": res}, ensure_ascii=False))
            return 0
        if args.file:
            res = notifier.send_file(args.file, caption=args.caption, chat_guid=args.chat_guid, dry_run=args.dry_run)
            print(json.dumps(res, ensure_ascii=False))
            return 0
        if args.text:
            res = notifier.send_text(args.text, chat_guid=args.chat_guid, dry_run=args.dry_run)
            print(json.dumps(res, ensure_ascii=False))
            return 0
        parser.error("Specify --ping, --text, or --file")
    except Exception as exc:
        print(json.dumps({"ok": False, "error": redact_secret(str(exc), notifier.password)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
