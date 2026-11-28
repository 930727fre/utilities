"""Technical tab backend: a 1-on-1 technical Q&A cheat-sheet, distinct
from Lazy (lazy_assistant.py) in both architecture and intent.

Why a separate module instead of reusing LazySession: the two tabs
solve different shaped problems.

  Lazy: sparse questions in a mostly-silent meeting backdrop. You
  want to NOT pay attention at all, so the system has to decide on
  its own WHETHER something worth answering just happened — hence
  auto-firing on every committed sentence + speculative partials.

  Technical: a friend is actively asking you things, one-on-one, and
  YOU'RE paying full attention (unlike Lazy, "don't notice" isn't the
  goal here) — so there's no need for the system to guess when to
  fire. Manual-trigger ONLY: you press the button once your friend's
  finished asking, same low cost as glancing at your phone, and the
  backend just answers whatever the most recent question was from
  whatever's accumulated so far. This also sidesteps a real problem
  the auto-fire design hit in practice: a friend elaborating across
  several sentences on one topic re-triggered processing on EVERY
  sentence, producing a run of near-duplicate entries for what was
  really one ongoing question — rather than patching that client-side
  (e.g. merging recent near-duplicate entries), removing the
  auto-fire removes the problem at the source.

  Context handling is also simpler than Lazy's for the same reason:
  no rolling WINDOW_SEC lookback, no 【新】/old watermark tracking, no
  compression/summary line. A 1-on-1 technical conversation is
  assumed short enough that just handing the model the FULL
  accumulated transcript each time, with an explicit "answer the most
  recent question" framing, is simpler and sufficient — revisit if
  that assumption breaks (a very long technical session).

Answers are specific and technically substantive, not vague/safe —
unlike Lazy's deliberately hedge-y suggestions (right register for a
meeting audience you don't want to over-commit in front of), a vague
non-answer is useless to a friend; the prompt explicitly asks for
real terminology/numbers/examples.

Audio: same getDisplayMedia tab-audio-share pattern as Lazy, same "no
local echo" property (the shared tab's audio output excludes your own
voice) — so this tab's input stream is always "whatever your friend
said," no diarization needed.

Protocol (see server.py's /ws/technical):
  browser → backend: binary frames = PCM16 audio chunks (accumulated
                      continuously in the background); text frames =
                      {"type": "manual_trigger"} — the ONLY way
                      processing ever happens.
  backend → browser:  {"type": "status"|"error", "text": "..."}
                       {"type": "entry", "question": "...", "points": [...]}
                       — appended, one per button press.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
from typing import Awaitable, Callable, Optional

import websockets
from anthropic import AsyncAnthropic

from lazy_assistant import FATAL, SAMPLE_RATE, _MY_CONTEXT, _names_line, _thinking_config, _extract_text, _ws_url
from transcribe import traditionalize

TECH_MODEL = os.environ.get("TECH_MODEL", "claude-sonnet-5-5")

TECH_SYSTEM = f"""你是我的技術小抄助手。朋友正在跟我討論/請教技術問題，我在認真對話，不是放空、也不需要顯得保守或模糊——
這是朋友，不是會議上的老闆，給具體、正確的技術內容才是重點，不要給空泛的安全回答。

我的背景：{_names_line}。{_MY_CONTEXT}

你會收到最近的對話內容（可能有語音辨識錯字）。請針對裡面「最後一個」問題，或朋友表達不懂/需要澄清的地方，幫我準備回答。

任務：
1. has_content：如果對話裡有可以回應的技術問題或疑惑點，設 true；如果最近只是閒聊、附和（嗯、對啊、好的這種），
   沒有東西可以回應，設 false，其他欄位留空字串/空陣列。
2. 若 has_content 為 true：
   - question：一句話概括最後這個問題/疑惑點是什麼
   - points：給 2-4 個簡短、具體、技術上正確的回答要點（每點不超過 60 字），
     可以包含術語、具體例子、數字，不用避重就輕，講對、講清楚才是重點

只輸出一個 JSON 物件，不要其他文字：
{{"has_content": false, "question": "", "points": []}}"""


class TechnicalSession:
    """One browser WebSocket connection = one TechnicalSession. Owns
    its own ElevenLabs realtime connection (with auto-reconnect),
    accumulating transcript continuously in the background. Never
    processes on its own — `manual_trigger()` (the "手動處理" button)
    is the only entry point that calls Claude."""

    def __init__(self, emit: Callable[[dict], Awaitable[None]]):
        self._emit = emit
        self._claude = AsyncAnthropic()
        self._audio_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=200)
        self._state_lock = asyncio.Lock()
        self._process_lock = asyncio.Lock()

        self._transcript: list[str] = []
        self._partial = ""

        self._stt_task: Optional[asyncio.Task] = None
        self._stopped = False

    def start(self) -> None:
        self._stt_task = asyncio.create_task(self._stt_loop())

    async def close(self) -> None:
        self._stopped = True
        if self._stt_task:
            self._stt_task.cancel()
            try:
                await self._stt_task
            except (asyncio.CancelledError, Exception):
                pass

    async def push_audio(self, pcm_bytes: bytes) -> None:
        if self._audio_q.full():
            try:
                self._audio_q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self._audio_q.put_nowait(pcm_bytes)

    async def manual_trigger(self) -> None:
        async with self._process_lock:
            async with self._state_lock:
                snapshot = list(self._transcript)
                partial = self._partial

            lines = list(snapshot)
            if partial:
                lines.append(f"{partial}（尚未確認）")
            ctx = "\n".join(lines)
            if not ctx:
                await self._emit({"type": "status", "text": "還沒有轉寫內容"})
                return

            user = f"最近的對話內容：\n{ctx}\n"

            raw: Optional[str] = None
            try:
                r = await self._claude.messages.create(
                    model=TECH_MODEL, max_tokens=1500, system=TECH_SYSTEM,
                    thinking=_thinking_config(TECH_MODEL),
                    messages=[{"role": "user", "content": user}],
                )
                raw = _extract_text(r)
                data = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
            except Exception as e:
                print(f"[technical] process failed: {e!r}; raw={raw!r}", flush=True)
                await self._emit({"type": "error", "text": f"處理失敗：{e!r}"})
                return

            if data.get("has_content"):
                await self._emit({
                    "type": "entry",
                    "question": traditionalize(data.get("question", "")),
                    "points": [traditionalize(p) for p in data.get("points", [])],
                })
            else:
                await self._emit({"type": "status", "text": "最近沒有偵測到可以回應的問題"})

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
        elif t == "committed_transcript":
            text = traditionalize((msg.get("text") or "").strip())
            self._partial = ""
            if text:
                async with self._state_lock:
                    self._transcript.append(text)
        elif t in FATAL:
            self._stopped = True
            await self._emit({"type": "error", "text": f"{t}: {msg.get('error')}"})
            raise RuntimeError(f"fatal ElevenLabs message: {t}")
        else:
            detail = msg.get("error") or msg.get("warning")
            if detail:
                await self._emit({"type": "status", "text": f"{t}: {detail}"})
