# /// script
# requires-python = ">=3.11"
# dependencies = ["sounddevice", "numpy", "websockets>=14", "anthropic"]
# ///
"""会议助手：串流转写 + 自动判断是否被点名 + 候选回答

    export ELEVENLABS_API_KEY=...
    export ANTHROPIC_API_KEY=...
    uv run meeting.py --list    # 列出音频设备
    uv run meeting.py           # 开始
Enter = 手动触发（可先打一句你想表达的意思再按 Enter）；Ctrl+C 结束
"""
import asyncio, base64, json, os, sys, threading, time
from datetime import datetime
from urllib.parse import urlencode

import numpy as np
import sounddevice as sd
import websockets
from anthropic import AsyncAnthropic

# ===== 设置 =====
DEVICE = "BlackHole 2ch"      # 用 --list 查设备名，写名字的一部分即可
SAMPLE_RATE = 16000           # 若打开设备报错，改成 48000
CHANNELS = 2
MY_NAMES = ["小明", "Ming", "小名"]          # 把转写常出错的写法也放进来
MY_CONTEXT = "我在这个项目里主要负责……"        # 可选：一两句话说明你的角色
LANGUAGE = None               # 例如 "zh"；None = 自动检测（中英混杂建议 None）
WINDOW_SEC = 300              # 每次给 Haiku 看最近 5 分钟
MODEL = "claude-haiku-5-5"

SYSTEM = f"""你是我的会议助手。我在一个无聊的会议里，不想一直盯着听。
你会收到会议的自动转写（可能有错字，没有说话人标注，我的名字可能被转错）。
我的名字/别名：{', '.join(MY_NAMES)}。{MY_CONTEXT}
标有【新】的是刚转写出来、你还没判断过的内容；没标的只是上下文。

任务：
1. topic：一句话（20 字内）概括现在在讨论什么。
2. asked_me：只有当【新】内容里，有人已经完整说出了针对我的问题或请求（点我名字，
   或明显问到我负责的事项）才为 true。只叫了名字但问题还没说完、问的是"大家"或别人、
   或与"上次已提醒的问题"是同一个问题，一律 false。
3. 若 asked_me 为 true：question 用一句话概括问题；suggestions 给 3 个简短的回答候选
   （每个不超过 40 字），风格合理、稳妥、偏模糊，不编造具体数字、日期、承诺，
   可以用"这块在推进中，细节我会后面跟进"这类说法。

只输出一个 JSON 对象，不要其他文字：
{{"topic": "...", "asked_me": false, "question": "", "suggestions": []}}"""

MANUAL_NOTE = ("【手动触发】我按了键，说明刚刚很可能有人在叫我。请忽略【新】的限制，"
               "从最近内容里找出最可能问我的问题，asked_me 设为 true；"
               "如果找不到明确问题，question 写'没听到明确问题'，suggestions 给 3 句能安全接话的万能句。")

# ===== 状态 =====
FATAL = {"auth_error", "quota_exceeded", "unaccepted_terms"}
transcript: list[tuple[float, str]] = []   # (时间戳, 文字)
partial = ""                               # 还没确认的半句
checked_upto = 0                           # 已经判断过的 transcript 下标
last_question = ""
last_topic = ""
LOG = open(f"transcript-{datetime.now():%Y%m%d-%H%M}.txt", "a", encoding="utf-8")

claude = AsyncAnthropic()
lock = asyncio.Lock()
new_event = asyncio.Event()


# ===== 音频采集 =====
def push(q: asyncio.Queue, data: bytes):
    if q.full():                           # 队列满了就丢最旧的
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
    q.put_nowait(data)


def start_audio(loop, q):
    def cb(indata, frames, t, status):
        mono = (np.frombuffer(indata, dtype=np.int16)
                .reshape(-1, CHANNELS).mean(axis=1).astype(np.int16))
        loop.call_soon_threadsafe(push, q, mono.tobytes())
    return sd.RawInputStream(device=DEVICE, samplerate=SAMPLE_RATE, channels=CHANNELS,
                             dtype="int16", blocksize=SAMPLE_RATE // 10, callback=cb)


# ===== ElevenLabs 串流转写 =====
def ws_url():
    q = {"model_id": "scribe_v2_realtime",
         "audio_format": f"pcm_{SAMPLE_RATE}",
         "commit_strategy": "vad"}
    if LANGUAGE:
        q["language_code"] = LANGUAGE
    return "wss://api.elevenlabs.io/v1/speech-to-text/realtime?" + urlencode(q)


def handle(msg: dict):
    global partial
    t = msg.get("message_type")
    if t == "session_started":
        print("✅ 转写已连线，开始监听")
    elif t == "partial_transcript":
        partial = msg.get("text", "")
    elif t == "committed_transcript":
        text = msg.get("text", "").strip()
        partial = ""
        if text:
            transcript.append((time.time(), text))
            LOG.write(f"[{datetime.now():%H:%M:%S}] {text}\n")
            LOG.flush()
            new_event.set()
    elif t in FATAL:
        raise SystemExit(f"❌ {t}: {msg.get('error')}")
    else:
        detail = msg.get("error") or msg.get("warning")
        if detail:
            print(f"⚠️ {t}: {detail}")


async def stt_session(audio_q: asyncio.Queue):
    headers = {"xi-api-key": os.environ["ELEVENLABS_API_KEY"]}
    async with websockets.connect(ws_url(), additional_headers=headers, max_size=None) as ws:
        async def sender():
            while True:                    # 静音也要持续送，服务端靠它保持连线
                pcm = await audio_q.get()
                await ws.send(json.dumps({
                    "message_type": "input_audio_chunk",
                    "audio_base_64": base64.b64encode(pcm).decode(),
                    "commit": False,
                    "sample_rate": SAMPLE_RATE,
                }))
        task = asyncio.create_task(sender())
        try:
            async for raw in ws:
                handle(json.loads(raw))
        finally:
            task.cancel()


async def stt_loop(audio_q):
    while True:
        try:
            await stt_session(audio_q)
            print("⚠️ 转写连线被关闭，2 秒后重连")
        except Exception as e:
            print(f"⚠️ 转写连线中断（{e!r}），2 秒后重连")
        await asyncio.sleep(2)


# ===== Haiku 判断 =====
def build_context(new_from: int, include_partial: bool) -> str:
    now = time.time()
    lines = []
    for i, (ts, text) in enumerate(transcript):
        if now - ts > WINDOW_SEC:
            continue
        mark = "【新】" if i >= new_from else "    "
        lines.append(f"{mark}[{int(now - ts)}秒前] {text}")
    if include_partial and partial:
        lines.append(f"【新】[刚刚] {partial}（尚未确认）")
    return "\n".join(lines)


async def detect(manual: bool = False, hint: str = ""):
    global checked_upto, last_question, last_topic
    async with lock:
        end = len(transcript)
        if not manual and end <= checked_upto:
            return
        ctx = build_context(checked_upto, include_partial=manual)
        if not ctx:
            if manual:
                print("（还没有转写内容）")
            return
        user = f"会议转写（最近 {WINDOW_SEC // 60} 分钟）：\n{ctx}\n\n"
        if last_question:
            user += f"上次已提醒过的问题（不要重复）：{last_question}\n"
        if manual:
            user += MANUAL_NOTE + "\n"
            if hint:
                user += f"我想表达的意思：{hint}。请让候选回答围绕这个意思。\n"
        try:
            r = await claude.messages.create(model=MODEL, max_tokens=400, system=SYSTEM,
                                             messages=[{"role": "user", "content": user}])
            raw = r.content[0].text
            data = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
        except Exception as e:
            print(f"⚠️ LLM 调用或解析失败：{e!r}")
            return
        checked_upto = end

        now = datetime.now()
        topic = data.get("topic", "")
        if topic and topic != last_topic:
            last_topic = topic
            print(f"[{now:%H:%M:%S}] 📌 {topic}")
        if manual or data.get("asked_me"):
            last_question = data.get("question", "")
            print(f"\n━━━ 🔔 {now:%H:%M:%S} ━━━")
            print(f"问题：{last_question}")
            for i, s in enumerate(data.get("suggestions", []), 1):
                print(f"  {i}. {s}")
            print()


async def auto_loop():
    while True:
        await new_event.wait()
        new_event.clear()
        await detect()                     # 判断期间新来的句子会合并到下一轮


async def manual_loop(line_q: asyncio.Queue):
    while True:
        hint = await line_q.get()
        await detect(manual=True, hint=hint)


def read_stdin(loop, q):
    for line in sys.stdin:
        loop.call_soon_threadsafe(q.put_nowait, line.strip())


async def main():
    for k in ("ELEVENLABS_API_KEY", "ANTHROPIC_API_KEY"):
        if not os.environ.get(k):
            raise SystemExit(f"请先设置环境变量 {k}")
    loop = asyncio.get_running_loop()
    audio_q: asyncio.Queue = asyncio.Queue(maxsize=200)
    line_q: asyncio.Queue = asyncio.Queue()
    threading.Thread(target=read_stdin, args=(loop, line_q), daemon=True).start()
    print("连线中…（Enter = 手动触发，可先打字写下想表达的意思；Ctrl+C 结束）")
    with start_audio(loop, audio_q):
        await asyncio.gather(stt_loop(audio_q), auto_loop(), manual_loop(line_q))


if __name__ == "__main__":
    if "--list" in sys.argv:
        print(sd.query_devices())
        sys.exit()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    print(f"\n已停止。逐字稿存在 {LOG.name}")