"""FastAPI wrapper around transcribe.py.

Serves the upload UI at /, handles:
  POST /transcribe          — single-file diarized transcript + prompt
                               (speaker count always auto-detected)
  POST /transcribe-meeting  — same pipeline, but num_speakers is
                               caller-specified (optional), and a
                               user-maintained keyterms list is fetched
                               live from a gist (KEYTERMS_GIST_URL) and
                               passed as Scribe's keyterms bias —
                               degrades to no keyterms on fetch failure
  POST /transcribe-voice    — no diarization, no correction prompt.
                               For the Dictate tab: browser records
                               the mic directly and uploads the blob
                               right after stopping (ChatGPT/Claude/
                               Gemini-app voice-input pattern) — one
                               speaker, just the text, nothing to pair
                               an LLM-correction prompt against.
  POST /transcribe-meet-url — same pipeline as /transcribe-meeting, but
                               the browser sends a Google Drive share
                               link instead of a file (Google Meet
                               auto-saves recordings to the host's
                               Drive) — the server downloads it
                               directly rather than routing the
                               recording's bytes through the browser.
                               The Drive file must be shared with
                               download allowed (plain "Anyone with the
                               link" viewer access is sometimes not
                               enough — Drive has a separate per-file
                               "allow download" toggle; Editor access
                               always works) — this uses no Google
                               auth, so a restricted file errors out.
                               ElevenLabs Scribe accepts video
                               containers directly, so the downloaded
                               .mp4/.webm goes straight to
                               get_diarized_transcript, no local audio
                               extraction step needed. Download +
                               transcription both take real wall-clock
                               time on a full recording, so this
                               streams newline-delimited JSON progress
                               events instead of one plain JSON
                               response — see its own docstring.
  WS   /ws/lazy             — Lazy tab. Browser shares a meeting tab's
                               audio (getDisplayMedia) and streams PCM16
                               chunks here continuously; backend relays
                               to ElevenLabs' realtime STT and runs two
                               Claude lines (detect + auto-refine) on
                               new transcript — see lazy_assistant.py.
                               Pushes status/topic/alert/refine_status/
                               refine_result/error events back over the
                               same connection; nothing is returned via
                               a regular HTTP response.
  WS   /ws/technical         — Technical tab. Same audio-share pattern,
                               but for 1-on-1 technical Q&A: a friend is
                               actively asking you things, so (unlike
                               Lazy) there's no "is this worth
                               processing" gate — nearly every
                               committed sentence gets a substantive,
                               technically-specific answer (not the
                               safe/vague framing Lazy uses for a
                               meeting audience). See
                               technical_assistant.py. Pushes
                               status/entry/error — "entry" APPENDS
                               (this tab keeps running history on
                               purpose, unlike Lazy's single
                               superseded alert card).

All POST endpoints that take `language` accept "zh-TW", "en", or
"multi" (default — see transcribe.AUTO_LANGUAGE) to let Scribe
auto-detect. Responses always include `detected_language` (the
resolved zh-TW/en bucket — unchanged from the request when a specific
language was picked, Scribe's own detection when "multi" was
requested) so the frontend can show what it actually used.

/transcribe and /transcribe-meeting return { transcript, prompt,
detected_language }; /transcribe-voice returns { transcript,
detected_language }. /transcribe-meet-url instead streams
newline-delimited JSON lines, each {"type": "status"|"error"|"done",
...} — the final "done" line carries the same
{transcript, prompt, detected_language} shape. ELEVENLABS_API_KEY and
ANTHROPIC_API_KEY stay server-side — never returned to the browser.
"""
import asyncio
import json
import re
import tempfile
from pathlib import Path
from typing import Optional

import gdown
from fastapi import (
    FastAPI,
    File,
    Form,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import HTMLResponse, StreamingResponse

from lazy_assistant import LazySession
from technical_assistant import TechnicalSession
from transcribe import (
    AUTO_LANGUAGE,
    DEFAULT_LANGUAGE,
    LANGUAGES,
    build_correction_prompt,
    fetch_gist_keyterms,
    get_diarized_transcript,
    get_plain_transcript,
)

app = FastAPI()

INDEX_HTML = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")

# Matches the cloudflared free-tier tunnel body cap (100 MB). Fine
# for manual review-workflow recordings; anything longer belongs in
# a batch pipeline, not a browser upload. Only applies to the file-
# upload endpoints — /transcribe-meet-url's heavy transfer is
# server→Google, never through the tunnel, so it gets its own larger
# cap below (bounded by ElevenLabs' own 5GB ceiling, not Cloudflare's).
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_DRIVE_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024

MAX_SPEAKERS = 32

# Matches a Google Drive file id out of any of the common share-link
# shapes: .../file/d/<id>/view, ?id=<id>, uc?id=<id>&export=download.
_DRIVE_ID_RE = re.compile(r"(?:/d/|[?&]id=)([a-zA-Z0-9_-]{15,})")


async def _fetch_meeting_keyterms() -> Optional[list[str]]:
    terms = await fetch_gist_keyterms()
    return terms or None


def _extract_drive_file_id(url: str) -> str:
    match = _DRIVE_ID_RE.search(url)
    if not match:
        raise HTTPException(400, "看起來不是有效的 Google Drive 分享連結")
    return match.group(1)


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return INDEX_HTML


async def _read_and_validate_upload(file: UploadFile) -> bytes:
    audio_bytes = await file.read()
    if not audio_bytes:
        raise HTTPException(400, "空檔案")
    if len(audio_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            413,
            f"檔案 {len(audio_bytes) // (1024 * 1024)} MB 超過 "
            f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB 上限",
        )
    return audio_bytes


def _validate_language(language: str) -> None:
    # Explicit allowlist — never pass arbitrary user input straight to
    # the ElevenLabs language_code param. AUTO_LANGUAGE ("multi") is
    # a meta-value (resolved after the API call, not a real
    # language_code), so it's checked separately from LANGUAGES.
    if language != AUTO_LANGUAGE and language not in LANGUAGES:
        raise HTTPException(400, f"不支援的語言：{language}")


def _parse_num_speakers(raw: Optional[str]) -> Optional[int]:
    """Empty / missing → None (auto-detect). Otherwise must be a valid
    int in [1, MAX_SPEAKERS] — Scribe's own documented ceiling."""
    if raw is None or raw.strip() == "":
        return None
    try:
        n = int(raw)
    except ValueError:
        raise HTTPException(400, f"人數必須是數字，收到：{raw!r}")
    if not (1 <= n <= MAX_SPEAKERS):
        raise HTTPException(400, f"人數必須介於 1-{MAX_SPEAKERS}，收到：{n}")
    return n


@app.post("/transcribe")
async def transcribe(
    file: UploadFile = File(...),
    language: str = Form(DEFAULT_LANGUAGE),
) -> dict:
    _validate_language(language)
    audio_bytes = await _read_and_validate_upload(file)
    try:
        transcript, resolved = get_diarized_transcript(
            audio_bytes, language=language, filename=file.filename or "audio.m4a",
        )
    except Exception as exc:
        raise HTTPException(500, f"轉錄失敗：{exc}") from exc
    prompt = build_correction_prompt(transcript, language=resolved)
    return {"transcript": transcript, "prompt": prompt, "detected_language": resolved}


@app.post("/transcribe-voice")
async def transcribe_voice(
    file: UploadFile = File(...),
    language: str = Form(DEFAULT_LANGUAGE),
) -> dict:
    _validate_language(language)
    audio_bytes = await _read_and_validate_upload(file)
    try:
        transcript, resolved = get_plain_transcript(
            audio_bytes, language=language, filename=file.filename or "audio.webm",
        )
    except Exception as exc:
        raise HTTPException(500, f"轉錄失敗：{exc}") from exc
    return {"transcript": transcript, "detected_language": resolved}


@app.post("/transcribe-meeting")
async def transcribe_meeting(
    file: UploadFile = File(...),
    language: str = Form(DEFAULT_LANGUAGE),
    num_speakers: Optional[str] = Form(None),
) -> dict:
    _validate_language(language)
    speakers = _parse_num_speakers(num_speakers)
    audio_bytes = await _read_and_validate_upload(file)
    keyterms = await _fetch_meeting_keyterms()
    try:
        transcript, resolved = get_diarized_transcript(
            audio_bytes, language=language, num_speakers=speakers,
            filename=file.filename or "audio.m4a", keyterms=keyterms,
        )
    except Exception as exc:
        raise HTTPException(500, f"轉錄失敗：{exc}") from exc
    prompt = build_correction_prompt(transcript, language=resolved)
    return {"transcript": transcript, "prompt": prompt, "detected_language": resolved}


@app.post("/transcribe-meet-url")
async def transcribe_meet_url(
    url: str = Form(...),
    language: str = Form(DEFAULT_LANGUAGE),
    num_speakers: Optional[str] = Form(None),
) -> StreamingResponse:
    """Download + transcribe can together take a couple of minutes on
    a real recording, with nothing to report back for most of that
    time if we wait for one plain JSON response — so this streams
    newline-delimited JSON progress events as the request is still
    being handled.  Each line is {"type": "status"|"error"|"done",
    ...}; "done" carries the usual {transcript, prompt,
    detected_language}. Validation that can fail before any of that
    starts (bad language, bad num_speakers, unparseable URL) still
    raises a normal HTTPException — the stream only starts once we
    know the request itself is well-formed."""
    _validate_language(language)
    speakers = _parse_num_speakers(num_speakers)
    file_id = _extract_drive_file_id(url)

    async def events():
        def emit(kind: str, **fields) -> bytes:
            return (json.dumps({"type": kind, **fields}, ensure_ascii=False) + "\n").encode()

        yield emit("status", text="從 Google Drive 下載中…")
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                # Trailing slash tells gdown to pick the output filename
                # from the response itself (Content-Disposition) — we
                # don't know the real extension up front, and a wrong
                # one would weaken Scribe's own format-sniffing.
                out_path = await asyncio.to_thread(
                    gdown.download, id=file_id, output=f"{tmp_dir}/", quiet=True
                )
            except Exception as exc:
                yield emit("error", text=f"下載失敗：{exc}")
                return
            if not out_path:
                yield emit(
                    "error",
                    text="下載失敗，請確認檔案分享設定允許下載（不只是檢視），"
                         "且連結本身沒有打錯。",
                )
                return
            video_path = Path(out_path)
            size = video_path.stat().st_size
            if size > MAX_DRIVE_DOWNLOAD_BYTES:
                yield emit(
                    "error",
                    text=f"檔案 {size // (1024 * 1024)} MB 超過 "
                         f"{MAX_DRIVE_DOWNLOAD_BYTES // (1024 * 1024)} MB 上限",
                )
                return
            video_bytes = video_path.read_bytes()
            filename = video_path.name

        if not video_bytes:
            yield emit("error", text="下載到空檔案")
            return

        yield emit(
            "status",
            text=f"下載完成（{size // (1024 * 1024)} MB），上傳至 ElevenLabs 轉錄中…",
        )
        keyterms = await _fetch_meeting_keyterms()
        try:
            transcript, resolved = await asyncio.to_thread(
                get_diarized_transcript, video_bytes, language=language,
                num_speakers=speakers, filename=filename, keyterms=keyterms,
            )
        except Exception as exc:
            yield emit("error", text=f"轉錄失敗：{exc}")
            return
        prompt = build_correction_prompt(transcript, language=resolved)
        yield emit("done", transcript=transcript, prompt=prompt, detected_language=resolved)

    return StreamingResponse(events(), media_type="application/x-ndjson")


@app.websocket("/ws/lazy")
async def ws_lazy(websocket: WebSocket) -> None:
    """One connection per Lazy-tab session. Binary frames in = raw
    PCM16 audio chunks (browser already downsampled to
    lazy_assistant.SAMPLE_RATE); text frames in = JSON control
    messages:
      {"type": "manual_trigger", "hint": "..."} — re-run full
        detection now (the "問我了嗎？" button)
      {"type": "refine", "seq": N, "question": "..."} — manually
        retry the accurate pass for a specific alert (the "重新分析"
        button) — seq/question come from whatever alert is currently
        on screen client-side, NOT inferred server-side, since the
        auto-fired refine already covers the common case and a stale
        server-side "last question" could've moved on by the time a
        manual click lands.
    Everything that goes back out — status/topic/alert/refine_status/
    refine_result/error — is pushed by LazySession via `emit`, not
    returned from this function; this handler's only job is pumping
    messages in both directions until disconnect."""
    await websocket.accept()

    async def emit(data: dict) -> None:
        try:
            await websocket.send_json(data)
        except Exception:
            pass  # browser side already gone — the receive loop below will notice and exit

    session = LazySession(emit)
    session.start()
    try:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            audio = message.get("bytes")
            if audio is not None:
                await session.push_audio(audio)
                continue
            text = message.get("text")
            if not text:
                continue
            try:
                control = json.loads(text)
            except ValueError:
                continue
            if control.get("type") == "manual_trigger":
                await session.manual_trigger(control.get("hint", ""))
            elif control.get("type") == "refine":
                seq = control.get("seq")
                question = control.get("question", "")
                if isinstance(seq, int) and question:
                    await session.refine(seq, question)
    except WebSocketDisconnect:
        pass
    finally:
        await session.close()


@app.websocket("/ws/technical")
async def ws_technical(websocket: WebSocket) -> None:
    """One connection per Technical-tab session. Audio streams in
    continuously and accumulates server-side, but — unlike Lazy —
    nothing is ever processed automatically. The only control message:
      {"type": "manual_trigger"} — the ONLY way processing happens;
        you press this once your friend's finished asking something,
        and the backend answers the most recent question from
        whatever's accumulated so far. No hint field needed — there's
        no "which question" ambiguity to steer.
    Pushes status/entry/error via TechnicalSession's `emit` — "entry"
    appends to the UI's running list (one per button press)."""
    await websocket.accept()

    async def emit(data: dict) -> None:
        try:
            await websocket.send_json(data)
        except Exception:
            pass

    session = TechnicalSession(emit)
    session.start()
    try:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            audio = message.get("bytes")
            if audio is not None:
                await session.push_audio(audio)
                continue
            text = message.get("text")
            if not text:
                continue
            try:
                control = json.loads(text)
            except ValueError:
                continue
            if control.get("type") == "manual_trigger":
                await session.manual_trigger()
    except WebSocketDisconnect:
        pass
    finally:
        await session.close()
