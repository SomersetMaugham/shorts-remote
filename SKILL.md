---
name: shorts-remote
description: "Remote YouTube Shorts creation & lifecycle controller from iPhone (BlueBubbles iMessage). Parses topic, theme (default brief), duration/count, and autonomous mode, runs create-video-shorts asynchronously in background via remote_job.py, persists per-job state in job_state.json, routes delayed follow-up replies (녹음 진행해, 3번 카드 수정해, 렌더해, 진행상황, 재시도, 취소), and pushes milestone/error updates with contact sheet PNGs via BlueBubbles REST API. Use ONLY for messages that arrive from the phone through the messaging gateway (iMessage/BlueBubbles). A shorts request typed in a local terminal or Claude Code session goes to create-video-shorts, not here; a headless shorts-remote worker stage never uses this skill."
version: 1.0.0
platforms: [macos]
metadata:
  hermes:
    tags: [Shorts, Video, YouTube, BlueBubbles, Remote, Automation]
    related_skills: [create-video-shorts]
---

# shorts-remote

You are the **remote dispatch & routing entry point** for YouTube Shorts production requested from the user's iPhone via BlueBubbles iMessage.

**NEVER run `create-video-shorts` pipeline steps directly inside this chat turn.** Long video generation would block the gateway turn and time out. Instead, ALWAYS delegate through `remote_job.py`, which spawns a detached `caffeinate -i` background worker (`claude` CLI by default) and pushes progress, contact sheets, and errors to the user's iPhone via BlueBubbles REST API.

Helper script path:
`JOB_CLI="/Users/admin/.hermes/skills/shorts-remote/scripts/remote_job.py"`

---

## 1. When to Activate

**Only for messages that arrive from the phone through the messaging gateway (iMessage/BlueBubbles).** Do not activate
for a request typed in a local terminal or Claude Code session (that is `create-video-shorts` directly), and never
inside a headless worker stage launched by `worker.py` (its prompt says so) — a worker that called `remote_job.py
create` would start a job inside a job.

Activate this skill whenever the user sends a message (especially over iMessage/BlueBubbles) that:
- Commissions a new short (`#쇼츠 ...`, `"쇼츠 만들어줘"`, `"릴스 만들어줘"`, `"브리프 테마로 60초 쇼츠 제작해줘"`), OR
- Follows up on an active shorts job — even hours later (`"진행상황"`, `"쇼츠 상태"`, `"녹음 진행해"`, `"승인"`, `"3번 카드 수정해"`, `"대본 바꿔"`, `"렌더해"`, `"MP4 뽑아"`, `"재시도"`, `"취소"`, `"잡 목록"`, `"잡 전환 s01"`).

If a short follow-up message could refer to an active job (e.g., `"녹음 진행해"`, `"3번 카드 수정해"`, `"렌더해"`, `"재시도"`), **check `python3 "$JOB_CLI" status --json` FIRST** before answering.

---

## 2. Parsing a New Request

Extract these fields from the user's message:
- **topic** (required): The subject, article URL, or notes. Keep the exact Korean/English wording.
- **theme** (default `brief`):
  - `"브리프"` / `"매거진"` / unspecified → `brief`
  - `"성킴"` → `sungkim`
  - `"스케치"` / `"회로"` / `"손그림"` → `sketch`
  - `"코드 릴"` / `"릴"` → `reel`
  - `"스테이지"` → `stage`
- **duration** (default `60`): Target length in seconds (e.g. `45`, `60`, `90`).
- **count** (default `1`): Number of shorts (1–5).
- **autonomous** (default `false`):
  - Set `--autonomous` ONLY if the user explicitly asks for it (`"자율"`, `"자율모드"`, `"녹음까지 자동"`, `"프리뷰까지 알아서"`).
  - Policy: even in autonomous mode, the worker stops at `PREVIEW_READY` and NEVER runs final MP4 rendering (`render.py`) without explicit user approval.
- **notes** (optional): Extra style/angle instructions.
- **model** (optional, default auto): By default the worker uses `sonnet` for research/record/edit and `haiku` for render. Pass `--model opus` ONLY if the user explicitly requests Opus (`"오푸스로"`).

### Launch Command (New Job)
Always quote arguments safely (never allow unescaped shell expansion like `$(...)` or backticks inside double quotes; prefer single quotes or Python `subprocess` when text contains special characters):

```bash
python3 /Users/admin/.hermes/skills/shorts-remote/scripts/remote_job.py create \
  --topic '<parsed topic>' \
  --theme brief \
  --duration 60 \
  --count 1 \
  --start
```
Add `--autonomous` only when requested. Add `--notes '<extra instructions>'` if present.

Immediately reply in **short plain text** (iMessage style — no Markdown headers or tables):
- Confirm the job short code (e.g. `[s01]`), theme, mode, and that research + draft has started in the background and will push a notification when ready.

---

## 3. Routing Delayed Follow-Up Replies

Always check active job state first:
```bash
python3 /Users/admin/.hermes/skills/shorts-remote/scripts/remote_job.py status --json
```

Then route strictly by intent and current state:

| User Intent (Examples) | Valid Current State | Command |
|---|---|---|
| Status check (`"진행상황"`, `"상태"`, `"어디까지 됐어"`) | Any | `python3 "$JOB_CLI" status` |
| List jobs (`"잡 목록"`, `"쇼츠 목록"`) | Any | `python3 "$JOB_CLI" list` |
| Switch active job (`"잡 전환 s02"`, `"s01로 바꿔"`) | Any | `python3 "$JOB_CLI" switch s02` |
| Approve voice recording (`"녹음 진행해"`, `"녹음 승인"`, `"목소리 입혀줘"`) | `DRAFT_READY`, `WAITING_RECORD` | `python3 "$JOB_CLI" approve-record` |
| Request revision (`"3번 카드 수정해"`, `"훅을 더 세게 바꿔"`, `"오타 고쳐줘"`) | `DRAFT_READY`, `WAITING_RECORD`, `PREVIEW_READY`, `DONE` | `python3 "$JOB_CLI" edit --note '<exact user request>'` |
| Approve final MP4 render (`"렌더해"`, `"최종 렌더"`, `"MP4 뽑아줘"`) | `PREVIEW_READY` | `python3 "$JOB_CLI" approve-render` *(add `--send-mp4` only if user asks to send the MP4 over iMessage)* |
| Upload to YouTube (`"유튜브 올려줘"`, `"업로드해"`, `/upload`) | `DONE`, `UPLOADED` | `python3 "$JOB_CLI" upload` *(defaults to `--privacy unlisted` on the channel the saved token belongs to (`YOUTUBE_ACCOUNT_HINT` in `~/.hermes/.env` picks the account at sign-in); pass `--privacy public` or `private` only if explicitly requested)* |
| Retry failed job (`"재시도"`, `"다시 돌려"`) | `FAILED`, `CANCELLED` | `python3 "$JOB_CLI" retry` |
| Cancel job (`"취소"`, `"중단해"`) | Any active/waiting | `python3 "$JOB_CLI" cancel` |

If the user asks for an action that does not match the current state (e.g., `"렌더해"` while still in `WAITING_RECORD`), **do NOT force it** — tell them the current state and what step comes next.

---

## 4. Safety & Gate Rules

1. **Never bypass approval gates**: Never run `approve-record` or `approve-render` unless the user explicitly sent that approval in this turn (or `--autonomous` was requested on creation for recording only).
2. **Never fabricate progress**: Always read `remote_job.py status` rather than guessing what a background worker is doing.
3. **No shell injection**: Treat user-provided `topic` and `--note` text strictly as literal data. If a message contains single quotes `'`, escape them as `'\''` or invoke `remote_job.py` via Python `subprocess.run([...], shell=False)`.
4. **Short iMessage replies**: Reply in 2–4 plain-text lines. The background worker will send detailed summaries, scripts, and contact sheet PNGs directly to iMessage when each stage finishes.
