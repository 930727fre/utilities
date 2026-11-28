# /// script
# requires-python = ">=3.11"
# dependencies = ["sounddevice", "numpy", "websockets>=14"]
# ///
"""Standalone diagnostic: does ElevenLabs realtime STT actually apply
`keyterms` bias? Completely independent of the stt app — talks to
ElevenLabs directly from your mic, no backend/frontend involved. Prints
every committed transcript live so you can say the keyterm words out
loud and see exactly what comes back.

    export ELEVENLABS_API_KEY=...
    uv run test_keyterms.py --list           # list audio devices
    uv run test_keyterms.py                  # keyterms ON
    uv run test_keyterms.py --no-keyterms    # keyterms OFF (A/B baseline — compare the two)

Say "readii, 翔鈞, 柏儒, 家瑋" (or read a sentence containing them) in
each mode and compare what gets transcribed. Ctrl+C to stop.

If keyterms genuinely do nothing here (same misrecognition with and
without), that's ElevenLabs-side — not a bug in the stt app's wiring,
which builds the exact same URL shape this script does.
"""
import asyncio
import base64
import json
import os
import sys
from urllib.parse import urlencode

import numpy as np
import sounddevice as sd
import websockets

DEVICE = None  # None = system default mic. Use --list to find a specific device name.
SAMPLE_RATE = 16000
CHANNELS = 1
KEYTERMS = ["readii", "翔鈞", "柏儒", "家瑋"]


def ws_url(use_keyterms: bool) -> str:
    params: list[tuple[str, str]] = [
        ("model_id", "scribe_v2_realtime"),
        ("audio_format", f"pcm_{SAMPLE_RATE}"),
        ("commit_strategy", "vad"),
    ]
    if use_keyterms:
        for term in KEYTERMS:
            params.append(("keyterms", term))
    return "wss://api.elevenlabs.io/v1/speech-to-text/realtime?" + urlencode(params)


def push(q: asyncio.Queue, data: bytes) -> None:
    if q.full():
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
    q.put_nowait(data)


def start_audio(loop: asyncio.AbstractEventLoop, q: asyncio.Queue):
    def cb(indata, frames, t, status):
        mono = (np.frombuffer(indata, dtype=np.int16)
                .reshape(-1, CHANNELS).mean(axis=1).astype(np.int16))
        loop.call_soon_threadsafe(push, q, mono.tobytes())
    return sd.RawInputStream(device=DEVICE, samplerate=SAMPLE_RATE, channels=CHANNELS,
                              dtype="int16", blocksize=SAMPLE_RATE // 10, callback=cb)


async def run(use_keyterms: bool) -> None:
    url = ws_url(use_keyterms)
    print(f"keyterms: {'ON ' + str(KEYTERMS) if use_keyterms else 'OFF'}")
    print(f"URL: {url}\n")

    headers = {"xi-api-key": os.environ["ELEVENLABS_API_KEY"]}
    loop = asyncio.get_running_loop()
    audio_q: asyncio.Queue = asyncio.Queue(maxsize=200)

    async with websockets.connect(url, additional_headers=headers, max_size=None) as ws:
        async def sender():
            while True:
                pcm = await audio_q.get()
                await ws.send(json.dumps({
                    "message_type": "input_audio_chunk",
                    "audio_base_64": base64.b64encode(pcm).decode(),
                    "commit": False,
                    "sample_rate": SAMPLE_RATE,
                }))
        send_task = asyncio.create_task(sender())
        with start_audio(loop, audio_q):
            print("✅ 已連線，開始講話（建議唸：readii、翔鈞、柏儒、家瑋）\n")
            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    t = msg.get("message_type")
                    if t == "committed_transcript":
                        text = (msg.get("text") or "").strip()
                        if text:
                            print(f"[定稿] {text}")
                    elif t == "partial_transcript":
                        text = msg.get("text", "")
                        if text:
                            print(f"[暫定] {text}" + " " * 10, end="\r")
                    elif t in ("auth_error", "quota_exceeded", "unaccepted_terms"):
                        print(f"\n❌ {t}: {msg.get('error')}")
                        break
                    else:
                        detail = msg.get("error") or msg.get("warning")
                        if detail:
                            print(f"\n⚠️ {t}: {detail}")
            finally:
                send_task.cancel()


if __name__ == "__main__":
    if "--list" in sys.argv:
        print(sd.query_devices())
        sys.exit()
    if not os.environ.get("ELEVENLABS_API_KEY"):
        sys.exit("請先 export ELEVENLABS_API_KEY")
    use_keyterms = "--no-keyterms" not in sys.argv
    try:
        asyncio.run(run(use_keyterms))
    except KeyboardInterrupt:
        print("\n已停止")
