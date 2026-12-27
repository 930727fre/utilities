"""Lazy tab backend: relays live meeting audio to ElevenLabs' realtime
STT, and runs Claude Haiku lines over the growing transcript to act as
a "proxy" for the meeting — goal is to not have to pay attention at
all, and still get a decent, roughly-correct answer in the shortest
possible time when a real question lands.

Three lines, sharing one rolling summary:

  Detection line — the "fast" answer. Fires on EITHER:
    (a) every ElevenLabs committed sentence (the normal path), or
    (b) speculatively, on an uncommitted partial transcript that
        already looks question-shaped (see _looks_like_question) —
        this is the single biggest latency lever available: waiting
        for ElevenLabs' VAD to decide a sentence is "done" costs real
        wall-clock time, and a question's wording is usually stable
        well before that commit happens.
  Input is (current summary + last-WINDOW_SEC raw transcript, newest
  lines marked 【新】 + the uncommitted partial). Output is a topic
  line and a three-tier `level` (high / maybe / none) instead of a
  boolean — "maybe" covers the "probably but not sure" case a boolean
  can't express. The summary is background only: whether a question
  just appeared is judged ONLY from the 【新】 content, and the prompt
  explicitly warns the summary may contain errors (numbers/dates in it
  are not to be treated as fact) since it's itself LLM-generated. The
  level threshold is deliberately biased toward over-triggering: this
  is a proxy standing in for the user's attention, so a missed real
  question is a much worse failure than an occasional false alarm.

  Refine line — the "accurate" answer. Auto-fires (no button needed)
  immediately after EVERY alert the detection line raises, using the
  full transcript still held in memory (not just the WINDOW_SEC slice)
  + the summary, and arrives a few seconds later to fill in a second
  "more complete" field below the fast answer — the human just
  eyeballs both and picks whichever is good enough. Each alert carries
  a monotonic `seq`; refine results carry the same `seq` so the
  frontend can discard a late refine result that no longer matches
  what's on screen (a second, newer alert may have already superseded
  it by the time this one's answer comes back). Also triggerable
  manually (the UI's "重新分析" button) to retry if the auto one
  wasn't good enough.

  Compression line — fires roughly every WINDOW_SEC. Takes whatever
  has just aged out of the detection window + the current summary,
  asks Haiku to freely fold the new content in (keep what's
  new/important, drop what's not), capped at 300 characters with
  `max_tokens` as a hard backstop against runaway growth. Once
  compressed, those transcript entries are pruned from memory — their
  content now lives only in the summary, which is what keeps this
  bounded over an hours-long meeting instead of growing forever (the
  original ref.py this evolved from never pruned its transcript list
  at all).

None of the three lines block each other — detection/refine/compress
each only ever hold the shared state lock briefly (a snapshot read or
an in-place mutation), never across a Claude API call.

Audio/transport carried over unchanged from the original rewrite:
  - No `sounddevice` / local mic capture — the browser's
    `getDisplayMedia` (sharing the meeting tab's audio) sends PCM16
    chunks over our own browser↔backend WebSocket instead.
  - stdin-based manual trigger ("press Enter") → a button + optional
    hint text field in the UI, sent as a JSON control message over
    the same WebSocket.
  - Per-connection state (LazySession), not module globals — nothing
    stops opening two Lazy tabs for two different meetings.

Protocol between the browser and /ws/lazy (see server.py):
  browser → backend: binary frames = raw PCM16 mono @ SAMPLE_RATE audio
                      chunks; text frames = JSON control messages:
                        {"type": "manual_trigger", "hint": "..."}
                        {"type": "refine", "seq": N, "question": "..."}
  backend → browser:  JSON messages:
                        {"type": "status"|"error", "text": "..."}
                        {"type": "topic", "topic": "..."}
                        {"type": "alert", "seq": N, "level": "high"|"maybe",
                         "question": "...", "suggestions": [...]}
                        {"type": "refine_status", "seq": N, "text": "..."}
                        {"type": "refine_result", "seq": N,
                         "question": "...", "suggestions": [...]}
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
from typing import Awaitable, Callable, Optional
from urllib.parse import urlencode

import websockets
from anthropic import AsyncAnthropic

from transcribe import fetch_gist_keyterms, traditionalize

STT_WS_URL = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"

# scribe_v3_live — 44% lower semantic WER than scribe_v2_realtime on
# FLEURS per ElevenLabs' own benchmark claim (verified 2026-12-24: a
# real websocket connect with this model_id returns the same
# session_started shape as v2_realtime did; commit_strategy=vad and
# keyterms both still apply unchanged — keyterms cap goes up from
# 50 terms/20 chars to 100 terms/1000 chars total, not that we're
# close to either). Used by both Lazy and Technical (technical_assistant
# imports _ws_url from here).
STT_REALTIME_MODEL = "scribe_v3_live"

# Must match what the browser actually downsamples+sends (see the
# Lazy tab's JS — reuses the same floatTo16BitPCM/downsampleTo helpers
# the Record tab already has).
SAMPLE_RATE = 16000

# Per-line model tier, each independently overridable via env var —
# this file is the only place in the whole stt codebase that calls
# the Anthropic API directly (every other tab only produces a
# copy-paste LLM prompt, never calls Claude itself), so this is the
# full extent of "supporting Haiku/Sonnet/Opus."
#
# Defaults: detect stays on the cheap/fast tier on purpose — the
# speculative-partial firing exists specifically to shave latency,
# and upgrading detect's model would work against that. Refine and
# compress both default to Sonnet: refine already runs a few seconds
# after the fast answer regardless, so there's no latency reason to
# keep it cheap, and the quality bump is exactly what refine exists
# for; compress runs on an unattended 5-minute timer with no one
# waiting on it, so the extra latency genuinely doesn't matter and
# the better summarization quality is free upside. Per rough pricing
# ($2/$10 per 1M tokens for Sonnet vs ~$0.10/$0.50 for Haiku), a
# 2-hour meeting's worth of refine + compress calls on Sonnet is still
# a few NT dollars, nowhere near the user's stated budget ceiling.
DETECT_MODEL = os.environ.get("LAZY_DETECT_MODEL", "claude-haiku-5-5")
REFINE_MODEL = os.environ.get("LAZY_REFINE_MODEL", "claude-sonnet-5-5")
COMPRESS_MODEL = os.environ.get("LAZY_COMPRESS_MODEL", "claude-sonnet-5-5")

# Shared by both lines: the detection line's lookback window, AND the
# compression line's cadence (compress roughly as often as content
# ages out of that window — the two concepts are tied together by
# construction, one constant for both keeps that obvious).
WINDOW_SEC = 300

SUMMARY_MAX_CHARS = 300

# ElevenLabs realtime message types that mean "this won't recover on
# retry" — anything else is treated as transient and the session
# reconnects after a short delay.
FATAL = {"auth_error", "quota_exceeded", "unaccepted_terms"}

# User-specific config — overridable via docker-compose.yml
# environment, but defaults are the real values now (no reason to
# ship this with a placeholder when it's a single-user tool).
_MY_NAMES = [n.strip() for n in os.environ.get("LAZY_MY_NAMES", "翔鈞").split(",") if n.strip()]
_MY_CONTEXT = os.environ.get("LAZY_MY_CONTEXT", "我負責的是後端工程。")
_names_line = ", ".join(_MY_NAMES) if _MY_NAMES else "（未設定，只能靠語意判斷，點名偵測會不準）"

# Keyterm-prompting bias list sent to ElevenLabs realtime (repeated
# `keyterms=` query params — max 50 terms / 20 chars each per their
# docs, we're nowhere close). +20% cost premium on the realtime STT
# while active; worth it for names that would otherwise mis-transcribe.
KEYTERMS = [k.strip() for k in os.environ.get("LAZY_KEYTERMS", "readii,翔鈞,柏儒,家瑋").split(",") if k.strip()]


async def _live_keyterms() -> list[str]:
    """KEYTERMS (static names/jargon above) plus the shared gist's
    "common" terms (see transcribe.fetch_gist_keyterms) — fetched
    fresh on every reconnect, so editing the gist takes effect on the
    next reconnect without a redeploy. Falls back to just KEYTERMS if
    the fetch fails. Deduped (order preserved), capped at 50 —
    ElevenLabs realtime's own ceiling."""
    gist_terms = await fetch_gist_keyterms()
    return list(dict.fromkeys(KEYTERMS + gist_terms))[:50]

# Cheap, generous heuristic gate for whether to speculatively fire the
# detection line on an uncommitted partial transcript — NOT the actual
# question judgment (that's still Haiku's job via `level`). A false
# positive here just costs one extra cheap Haiku call; a false
# negative loses the latency win this exists for. Errs wide on
# purpose — plain substring checks, no API call.
_QUESTION_HINTS = (
    "?", "？", "嗎", "呢", "怎麼", "怎么", "為什麼", "为什么", "如何",
    "誰", "谁", "哪", "什麼", "什么", "多少", "何時", "何时", "多久",
)


def _looks_like_question(text: str) -> bool:
    return any(marker in text for marker in _QUESTION_HINTS)


DETECT_SYSTEM = f"""你是我的會議代理人。我完全不想花心思盯著這個會議，你要幫我頂著聽。
你會收到兩種東西：
1. 目前的會議摘要——僅供背景參考，它本身是另一個 LLM 生成的，可能包含錯誤，
   裡面的具體數字、日期、承諾「不要」當作事實來判斷，只能拿來理解大方向在討論什麼。
2. 最近 {WINDOW_SEC // 60} 分鐘的自動轉寫（可能有錯字，沒有說話人標注）。
   標有【新】的是剛轉寫出來、你還沒判斷過的內容；沒標的只是上下文。

我的名字/別名：{_names_line}。{_MY_CONTEXT}（這兩項只是背景，幫你寫出更貼切的建議回覆，不是判斷依據——判斷不看是不是針對我，看有沒有疑問句）

任務：
1. topic：一句話（20 字內）概括現在在討論什麼。
2. level：只看【新】的內容判斷有沒有出現疑問句——不用判斷是不是針對我，我們的會議本來就很少有人問問題，
   有疑問句出現就值得提醒我準備：
   - "high"：【新】內容裡出現一句完整、明確的疑問句
   - "maybe"：語氣像疑問但話還沒說完、或不太確定算不算疑問句
   - "none"：【新】內容裡沒有任何疑問句，或跟「上次已提醒的問題」是同一題
   因為我完全沒在聽，漏掉一個真正的問題代價遠高於多提醒一次——如果在 "maybe" 跟 "none" 之間猶豫，一律給 "maybe"。
3. 若 level 為 "high" 或 "maybe"：question 用一句話概括這個問題；suggestions 給 3 個簡短的回答候選
   （每個不超過 40 字），風格合理、穩妥、偏模糊，不編造具體數字、日期、承諾，
   可以用「這塊在推進中，細節我會後面跟進」這類說法。

只輸出一個 JSON 物件，不要其他文字：
{{"topic": "...", "level": "none", "question": "", "suggestions": []}}"""

MANUAL_NOTE = ("【手動觸發】我按了鍵，說明我覺得剛剛出現了一個我想準備回答的問題。請忽略【新】的限制，"
               "從最近內容裡找出最可能的問題，level 至少要給 \"maybe\"（不可以給 \"none\"）——"
               "如果問題很明確就給 \"high\"；如果真的找不到明確問題，"
               "question 寫「沒聽到明確問題」，suggestions 給 3 句能安全接話的萬能句。")

SPECULATIVE_NOTE = ("【搶跑】標記【新】的最後一行是語音辨識還沒定稿的暫時結果，"
                     "文字可能還會有小幅修正，但大致語意通常已經穩定了，"
                     "請照平常規則判斷，不用因為是暫定文字而特別保守或特別寬鬆。")

COMPRESS_SYSTEM = f"""你是會議記錄助手。你會收到目前的會議摘要（可能是空的），
以及剛剛滑出 {WINDOW_SEC // 60} 分鐘視窗的一段轉寫內容。
請把這段新內容合併進摘要——自由決定怎麼整理，優先保留新的、重要的內容，捨棄不重要的舊內容。
整份摘要全部加起來不要超過 {SUMMARY_MAX_CHARS} 字。只輸出新的摘要全文本身，不要加任何說明文字、不要加引號。"""

# Auto-fired after every alert (no button needed) + still manually
# retriggerable. Detection line only ever sees a WINDOW_SEC slice + a
# 300-char summary (deliberately compact, to stay cheap and fast
# per-sentence); this gets the full transcript still held in memory
# instead, trading a couple more seconds of latency for a noticeably
# better-grounded answer — the "準" half of the fast+準 pair shown
# side by side in the UI.
REFINE_SYSTEM = f"""你是我的會議代理人。你剛剛已經給過一個快速、比較粗糙的回答建議。
現在請給一個更仔細的版本——你會收到完整的會議摘要 + 完整的逐字稿（不是剛剛那個精簡過的 5 分鐘片段），
請根據更完整的上下文重新想一次。

我的名字/別名：{_names_line}。{_MY_CONTEXT}

任務：
1. question：重新概括這個問題，要比剛剛的快速版本更準確、更貼近實際討論的上下文。
2. suggestions：給 3 個回答候選（每個不超過 60 字，可以比快速版本更具體一點，
   因為現在有更完整的上下文），風格合理、穩妥，不編造具體數字、日期、承諾。

只輸出一個 JSON 物件，不要其他文字：
{{"question": "...", "suggestions": []}}"""


def _thinking_config(model: str) -> dict:
    """Different model families spell "don't think before responding"
    differently — Haiku 5.5 accepts the straightforward
    {"type": "disabled"}. Sonnet 5.5 rejects that outright (a live 400
    from the API spelled out the fix): it wants
    {"type": "between_tools"} instead, which its own error message
    describes as "the model does not think before responding; the
    short updates it writes between tool calls come back as thinking
    blocks" — different mechanism, same practical effect for our
    purposes (no pre-response reasoning latency on a classification/
    templating task that doesn't need it). Opus 5.5 is assumed to
    share Sonnet 5.5's API surface here (same model generation);
    untested, but the fallback branch below covers it the same way."""
    if model.startswith("claude-haiku"):
        return {"type": "disabled"}
    return {"type": "between_tools"}


def _extract_text(response) -> str:
    """Claude's `content` list isn't reliably text-at-position-0 —
    depending on the model + thinking config, a ThinkingBlock (no
    `.text` attribute) can come before the actual TextBlock regardless
    of what `_thinking_config` requested (Sonnet 5.5's
    "between_tools" mode still surfaces short inter-call updates as
    thinking blocks per its own error message, quoted above). Find the
    first block that's actually text instead of assuming position."""
    for block in response.content:
        if getattr(block, "type", None) == "text":
            return block.text
    raise ValueError(f"no text block in Claude response: {response.content!r}")


async def _ws_url() -> str:
    params: list[tuple[str, str]] = [
        ("model_id", STT_REALTIME_MODEL),
        ("audio_format", f"pcm_{SAMPLE_RATE}"),
        ("commit_strategy", "vad"),
    ]
    for term in await _live_keyterms():
        params.append(("keyterms", term))
    return STT_WS_URL + "?" + urlencode(params)


class LazySession:
    """One browser WebSocket connection = one LazySession. Owns its own
    ElevenLabs realtime connection (with auto-reconnect) and runs the
    detection + compression lines as independent background tasks,
    with refine auto-spawned per-alert. Construct with an `emit`
    coroutine that pushes one JSON-able dict out to the browser; call
    `start()` once to kick off the background loops, `close()` on
    disconnect."""

    def __init__(self, emit: Callable[[dict], Awaitable[None]]):
        self._emit = emit
        self._claude = AsyncAnthropic()
        self._audio_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=200)
        # Protects _transcript/_summary — held BRIEFLY only (snapshot
        # read or in-place mutation), never across a Claude API call.
        # That's what keeps the lines from waiting on each other: they
        # only ever contend for microseconds, never for the seconds a
        # Haiku round-trip takes.
        self._state_lock = asyncio.Lock()
        # Serializes the detection line against itself only (a
        # speculative partial-triggered call and the committed-
        # transcript call landing close together, or a manual trigger
        # arriving mid-auto-detection) — unrelated to _state_lock, and
        # never held by compression or refine.
        self._detect_lock = asyncio.Lock()

        self._transcript: list[tuple[float, str]] = []
        self._summary = ""
        self._partial = ""
        self._speculative_fired = False
        self._checked_upto_ts = 0.0
        self._last_question = ""
        self._last_topic = ""
        self._alert_seq = 0

        self._stt_task: Optional[asyncio.Task] = None
        self._compress_task: Optional[asyncio.Task] = None
        self._stopped = False

    def start(self) -> None:
        self._stt_task = asyncio.create_task(self._stt_loop())
        self._compress_task = asyncio.create_task(self._compress_loop())

    async def close(self) -> None:
        self._stopped = True
        for task in (self._stt_task, self._compress_task):
            if task:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

    # ── audio in, from the browser's WebSocket binary frames ────────
    async def push_audio(self, pcm_bytes: bytes) -> None:
        # Backpressure: drop the oldest chunk rather than block or grow
        # unbounded — a live meeting assistant that's a fraction of a
        # second behind is fine; one that falls further and further
        # behind over an hour is not.
        if self._audio_q.full():
            try:
                self._audio_q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self._audio_q.put_nowait(pcm_bytes)

    # ── manual trigger, from the browser's "問我了嗎？" button ───────
    async def manual_trigger(self, hint: str = "") -> None:
        await self._detect(manual=True, hint=hint)

    # ── manual retry of the accurate pass, from the browser's
    # "重新分析" button — frontend supplies the seq + question text of
    # whatever alert is currently on screen, rather than trusting
    # self._last_question (which may have moved on to a newer alert
    # by the time the click lands). ───────────────────────────────────
    async def refine(self, seq: int, question: str) -> None:
        await self._refine(seq, question)

    # ── ElevenLabs relay — mirrors ref.py's stt_loop/stt_session ─────
    async def _stt_loop(self) -> None:
        while not self._stopped:
            try:
                await self._stt_session()
            except Exception as e:
                if self._stopped:
                    return
                await self._emit({"type": "status", "text": f"轉寫連線中斷，重連中…（{e!r}）"})
            if self._stopped:
                return
            await asyncio.sleep(2)

    async def _stt_session(self) -> None:
        api_key = os.environ.get("ELEVENLABS_API_KEY", "")
        headers = {"xi-api-key": api_key}
        async with websockets.connect(await _ws_url(), additional_headers=headers, max_size=None) as ws:
            async def sender():
                while True:
                    pcm = await self._audio_q.get()
                    await ws.send(json.dumps({
                        "message_type": "input_audio_chunk",
                        "audio_base_64": base64.b64encode(pcm).decode(),
                        "commit": False,
                        "sample_rate": SAMPLE_RATE,
                    }))
            send_task = asyncio.create_task(sender())
            try:
                await self._emit({"type": "status", "text": "已連線，開始監聽"})
                async for raw in ws:
                    await self._handle_elevenlabs_message(json.loads(raw))
            finally:
                send_task.cancel()

    async def _handle_elevenlabs_message(self, msg: dict) -> None:
        t = msg.get("message_type")
        if t == "partial_transcript":
            self._partial = msg.get("text", "")
            # Speculative fast-path: don't wait for VAD to commit the
            # sentence if it already looks like a question — that wait
            # is real latency this skips. At most one speculative fire
            # per partial "session"; resets when the next commit lands
            # (see the committed_transcript branch below).
            if not self._speculative_fired and _looks_like_question(self._partial):
                self._speculative_fired = True
                asyncio.create_task(self._detect(speculative=True))
        elif t == "committed_transcript":
            text = traditionalize((msg.get("text") or "").strip())
            self._partial = ""
            self._speculative_fired = False
            if text:
                async with self._state_lock:
                    self._transcript.append((asyncio.get_running_loop().time(), text))
                await self._detect()
        elif t in FATAL:
            self._stopped = True
            await self._emit({"type": "error", "text": f"{t}: {msg.get('error')}"})
            raise RuntimeError(f"fatal ElevenLabs message: {t}")
        else:
            detail = msg.get("error") or msg.get("warning")
            if detail:
                await self._emit({"type": "status", "text": f"{t}: {detail}"})

    # ── Detection line (fast) ─────────────────────────────────────────
    async def _detect(self, manual: bool = False, hint: str = "", speculative: bool = False) -> None:
        async with self._detect_lock:
            now = asyncio.get_running_loop().time()
            async with self._state_lock:
                snapshot = list(self._transcript)
                summary_snapshot = self._summary

            new_count = sum(1 for ts, _ in snapshot if ts > self._checked_upto_ts)
            if not manual and not speculative and new_count == 0:
                return

            # No extra age filter here on top of `snapshot` — self._transcript
            # is already bounded by the compression line's own pruning on
            # the same WINDOW_SEC cadence. Re-filtering by age here used to
            # create a real gap: compression only ticks every WINDOW_SEC
            # (not continuously), so content older than WINDOW_SEC but not
            # yet swept up by the next compression cycle would get dropped
            # from THIS loop's `lines` (invisible to detect) while
            # `_refine` — which doesn't re-filter, just uses whatever's
            # still in self._transcript — could still see it. That
            # inconsistency is exactly why the fast line went blank/generic
            # on a question about something ~5 min old right before a
            # compression cycle, while refine answered it correctly a few
            # seconds later from the same underlying data.
            lines = []
            for ts, text in snapshot:
                mark = "【新】" if ts > self._checked_upto_ts else "    "
                lines.append(f"{mark}[{int(now - ts)}秒前] {text}")
            if (manual or speculative) and self._partial:
                lines.append(f"【新】[剛剛] {self._partial}（尚未確認）")
            ctx = "\n".join(lines)
            if not ctx:
                if manual:
                    await self._emit({"type": "status", "text": "還沒有轉寫內容"})
                return

            user = (
                f"會議摘要（背景參考，可能有誤，數字/日期不要當事實）：\n"
                f"{summary_snapshot or '（尚無摘要）'}\n\n"
                f"最近 {WINDOW_SEC // 60} 分鐘轉寫：\n{ctx}\n\n"
            )
            if self._last_question:
                user += f"上次已提醒過的問題（不要重複提醒同一題）：{self._last_question}\n"
            if manual:
                user += MANUAL_NOTE + "\n"
                if hint:
                    user += f"我想表達的意思：{hint}。請讓候選回答圍繞這個意思。\n"
            elif speculative:
                user += SPECULATIVE_NOTE + "\n"

            try:
                r = await self._claude.messages.create(
                    model=DETECT_MODEL, max_tokens=400, system=DETECT_SYSTEM,
                    thinking=_thinking_config(DETECT_MODEL),
                    messages=[{"role": "user", "content": user}],
                )
                raw = _extract_text(r)
                data = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
            except Exception as e:
                await self._emit({"type": "error", "text": f"LLM 判斷失敗：{e!r}"})
                return

            # Speculative calls don't add anything to self._transcript
            # (that only happens on commit) — they only ever see
            # already-committed entries as extra context, so advancing
            # the watermark to the snapshot's own max is safe and
            # correct regardless of which path triggered this call.
            if snapshot:
                self._checked_upto_ts = max(ts for ts, _ in snapshot)

            topic = data.get("topic", "")
            if topic and topic != self._last_topic:
                self._last_topic = topic
                await self._emit({"type": "topic", "topic": topic})

            level = data.get("level", "none")
            if manual and level == "none":
                level = "maybe"  # belt-and-suspenders — the prompt already asks for this
            if level in ("high", "maybe"):
                self._alert_seq += 1
                seq = self._alert_seq
                question = data.get("question", "")
                self._last_question = question
                await self._emit({
                    "type": "alert",
                    "seq": seq,
                    "level": level,
                    "question": question,
                    "suggestions": data.get("suggestions", []),
                })
                # Auto-fire the accurate pass — no button wait. Each
                # refine() call snapshots `question`/`seq` as plain
                # args (no shared mutable state read mid-flight), so
                # overlapping refine() calls from rapid-fire alerts
                # (e.g. speculative immediately followed by the
                # committed-transcript trigger for the same utterance)
                # can't cross-contaminate each other.
                asyncio.create_task(self._refine(seq, question))

    # ── Refine line (accurate) ────────────────────────────────────────
    async def _refine(self, seq: int, question: str) -> None:
        if not question:
            await self._emit({"type": "refine_status", "seq": seq, "text": "沒有問題可以深入分析"})
            return

        now = asyncio.get_running_loop().time()
        async with self._state_lock:
            snapshot = list(self._transcript)
            summary_snapshot = self._summary

        lines = [f"[{int(now - ts)}秒前] {text}" for ts, text in snapshot]
        ctx = "\n".join(lines) if lines else "（目前記憶體裡沒有逐字稿了，可能已經被壓縮進摘要）"
        user = (
            f"會議摘要：\n{summary_snapshot or '（尚無摘要）'}\n\n"
            f"完整逐字稿（目前記憶體裡保留的部分）：\n{ctx}\n\n"
            f"剛剛判定的問題（快速版本）：{question}\n"
        )

        await self._emit({"type": "refine_status", "seq": seq, "text": "正在補上更完整的版本…", "cls": "working"})
        raw: Optional[str] = None
        try:
            r = await self._claude.messages.create(
                model=REFINE_MODEL, max_tokens=800, system=REFINE_SYSTEM,
                thinking=_thinking_config(REFINE_MODEL),
                messages=[{"role": "user", "content": user}],
            )
            raw = _extract_text(r)
            data = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
        except Exception as e:
            # Print the raw response to container logs — a parse
            # failure here means Claude didn't return the JSON shape
            # we asked for, and the emitted error alone (just the
            # exception repr) doesn't show *what* it said instead.
            print(f"[lazy] refine failed: {e!r}; raw={raw!r}", flush=True)
            await self._emit({"type": "refine_status", "seq": seq, "text": f"深入分析失敗：{e!r}", "cls": "error"})
            return

        await self._emit({
            "type": "refine_result",
            "seq": seq,
            "question": traditionalize(data.get("question", question)),
            "suggestions": [traditionalize(s) for s in data.get("suggestions", [])],
        })

    # ── Compression line ─────────────────────────────────────────────
    async def _compress_loop(self) -> None:
        while not self._stopped:
            await asyncio.sleep(WINDOW_SEC)
            if self._stopped:
                return
            try:
                await self._compress()
            except Exception as e:
                await self._emit({"type": "status", "text": f"摘要壓縮失敗，下次再試（{e!r}）"})

    async def _compress(self) -> None:
        now = asyncio.get_running_loop().time()
        async with self._state_lock:
            cutoff = now - WINDOW_SEC
            aged_out = [text for ts, text in self._transcript if ts <= cutoff]
            n_aged = len(aged_out)
            old_summary = self._summary
        if not aged_out:
            return  # nothing has aged out of the window yet this round

        user = (
            f"舊摘要：\n{old_summary or '（尚無摘要）'}\n\n"
            f"剛滑出視窗的轉寫：\n" + "\n".join(aged_out)
        )
        r = await self._claude.messages.create(
            model=COMPRESS_MODEL, max_tokens=600, system=COMPRESS_SYSTEM,
            thinking=_thinking_config(COMPRESS_MODEL),
            messages=[{"role": "user", "content": user}],
        )
        new_summary = traditionalize(_extract_text(r).strip())[:SUMMARY_MAX_CHARS]

        async with self._state_lock:
            # Drop exactly the n_aged oldest entries — NOT an overwrite
            # with a stale snapshot. New sentences may have been
            # appended at the back while the Haiku call above was in
            # flight (this lock is released during that call); slicing
            # by count rather than replacing the whole list is what
            # keeps those safe instead of silently dropped.
            self._transcript = self._transcript[n_aged:]
            self._summary = new_summary
