# stt

Upload an audio file → get a diarized transcript + ready-to-paste LLM correction prompt.

Backend is **ElevenLabs Scribe v3** (batch tabs) / **Scribe v3 Live** (Lazy/Technical's realtime tabs) — upgraded 2026-12-24 from v2/v2 Realtime (27%/44% fewer word errors per ElevenLabs' own FLEURS benchmark claim; v2 isn't deprecated, this was an opportunistic quality upgrade, not a forced migration). History: started as `deepgram-transcribe` (Deepgram-backed), migrated backend to ElevenLabs (2026-11), then renamed the whole tool to `stt` since the old name named a vendor that's no longer in use. Directory, docker service/container name, and on-page title are now all `stt`, in sync. The standalone `utilities/recorder` tool was later absorbed in as the Record tab (below) and retired — favicon switched to 🎤 to match.

Thin web wrapper (FastAPI + one static HTML file) around `transcribe.py`, which is also standalone runnable via `uv`. The Record tab is the one exception to "thin wrapper": it's fully client-side (Web Audio API → MP3 via [lamejs](https://github.com/zhuker/lamejs), loaded from a CDN — the only external script this app loads; every other tab has zero external deps), never calls the backend at all. Lazy and Technical are a different kind of exception — see their own sections below.

## Seven tabs

- **Fri seminar** — the original flow, renamed for its actual recurring use case. Upload → pick 中文/English → diarized transcript + LLM correction prompt. Speaker count always auto-detected.
- **Meeting** — same pipeline, plus an optional "number of speakers" field. Leave blank to auto-detect (same as Fri seminar); set it if you know the exact headcount — helps Scribe separate speakers who sound similar. Capped at 32 (Scribe's own ceiling). Also the only batch tab with `keyterms` bias: the backend fetches a user-maintained term list live from a gist (`KEYTERMS_GIST_URL` in `server.py`) on every request — no redeploy needed to edit the list — and falls back to no keyterms if the fetch fails.
- **Meet 連結** — same pipeline as Meeting, but instead of uploading a file you paste a Google Drive share link (Google Meet auto-saves recordings to the host's Drive) and the server downloads it directly — see its own section below.
- **Dictate** — click the mic button to record, click again to stop, it auto-uploads and transcribes. No diarization, no correction prompt — just the text, like the voice-input button in the ChatGPT/Claude/Gemini apps. Built for the "it's just me talking" case. Browser-side capture matches `utilities/keyboard`'s push-to-talk (`MediaRecorder`), except click-to-toggle instead of hold-to-talk since a dictated note can run longer than a single held phrase. Picks the first browser-supported mimeType from a candidate list (webm/opus, webm, mp4, mp4/aac) rather than hardcoding one — a mismatch between the declared Blob type and what the browser actually recorded was the root cause of an iOS Safari "Load failed" fetch error during testing.
- **Record** — absorbed from the now-retired `utilities/recorder`. Plain in-browser recorder: live waveform while capturing, encodes to MP3 (16 kHz / 64 kbps, speech-optimized) client-side, auto-downloads on stop and keeps a playable copy in an on-page list for the rest of the session. No transcription, no backend call, no diarization — just a recording you get to keep. The one tab that still works if `ELEVENLABS_API_KEY` is wrong or ElevenLabs is down.
- **Lazy** — live meeting proxy, absorbed from a standalone `ref.py` CLI tool. Goal: don't pay attention to the meeting at all, and still get a decent, reasonably-correct answer in the shortest possible time whenever a real question lands. Share a meeting tab's audio; in the background it streams to ElevenLabs' realtime STT and runs detect+refine lines over the live transcript for any question. A fast answer appears within ~1-2s of the question completing, with a more complete one auto-filling in a few seconds later underneath — no live transcript view by design, the point is not having to watch this tab. See its own section below.
- **Technical** — a 1-on-1 technical Q&A cheat-sheet, for when a friend is actively asking you something and you want substantive, specific, technically-correct answer points surfacing as they talk — NOT the "stay vague/safe" framing Lazy uses for a meeting audience. Same tab-audio-share capture as Lazy, but single-pass (no detect/refine split — nearly everything your friend says is worth processing, so there's no "is this worth answering" gate to speed up) and keeps a running, append-only list of entries instead of one superseded alert card, since you're actively in the conversation and scrollback has value. See its own section below.

Each tab has its own results panel — running one tab never overwrites another's last output, since they track unrelated recurring use cases.

## Meet 連結 tab — Google Drive download

Paste a Google Drive share link for a Google Meet recording (any of the `/file/d/<id>/view`, `?id=<id>`, or `uc?id=<id>&export=download` shapes) instead of uploading a file. `/transcribe-meet-url` in `server.py` pulls the id out with a regex, downloads via `gdown` (handles Drive's large-file "can't scan for viruses" confirmation flow automatically, which a plain `requests.get` can't), and feeds the raw bytes straight into the same `get_diarized_transcript` the Meeting tab uses — no local audio extraction step, since ElevenLabs Scribe accepts video containers (mp4/webm/mov/...) directly as the upload.

- **The file must be shared with download allowed.** This uses no Google account/OAuth at all — it's an anonymous download via `gdown` — so a link still scoped to "only you" or "specific people" fails outright. Confirmed against a real recording: plain "Anyone with the link" **Viewer** access was NOT enough — Drive has a separate per-file toggle (share dialog → gear icon → "viewers and commenters can download, print, and copy") independent of view access, and in testing that toggle wasn't exposed/working for a Meet recording; switching the link to **Editor** access did work. Editor access means anyone with the link can also modify/delete the file, so don't leave it set that way permanently — open it to Editor right before pasting the link here, then revert.
- No Cloudflare-tunnel upload-size cap applies here (the heavy transfer is server→Google, never through the browser) — capped instead at 2GB (`MAX_DRIVE_DOWNLOAD_BYTES` in `server.py`), well inside ElevenLabs' own 5GB/15h ceiling.
- The endpoint streams newline-delimited JSON progress events (`{"type": "status"|"error"|"done", ...}`) instead of one plain JSON response, so the status line updates through real stages (downloading → downloaded, transcribing → done) rather than sitting on one static "working" message for the whole multi-minute operation. No byte-level/percentage progress — `gdown` doesn't expose a progress callback, only the coarse stage transitions above.
- Downloads straight to a per-request temp directory (cleaned up after), never left on disk.

## Lazy tab — architecture + setup

The odd one out: every other tab is "upload or record something, get one response back." Lazy is a long-lived session — browser and backend stay connected over a WebSocket for the whole meeting, with the backend itself holding open a second WebSocket to ElevenLabs the entire time.

```
browser (getDisplayMedia, tab audio only) ──(WS, PCM16 chunks)──► /ws/lazy
                                                                      │
                                                                      ├─► ElevenLabs realtime STT (WS, keyterm-biased)
                                                                      │     │
                                                                      │     ├─ partial_transcript (question-shaped?) ─► detection (speculative)
                                                                      │     └─ committed_transcript ──────────────────► detection (normal)
                                                                      │
                                                                      ├─► detection line (fast) — summary + last 5 min,【新】-marked
                                                                      │    → topic + level(high/maybe/none) + suggestions
                                                                      │    → on high/maybe: auto-spawns ↓
                                                                      │
                                                                      ├─► refine line (accurate) — summary + FULL retained transcript
                                                                      │    → same question, more grounded suggestions, arrives seconds later
                                                                      │
                                                                      └─► compression line — ~every 5 min
                                                                           (old summary + content aging out of window)
                                                                           → new summary, ≤300 chars, old entries pruned
                                                                      │
browser (fast answer, then accurate answer below it) ◄──(WS, JSON)───┘
```

**Audio source**: `getDisplayMedia({audio:true})`, sharing the **Chrome Tab** that has the meeting open (not Window/Screen), with "Share tab audio" checked in the picker. Deliberately not a microphone — Google Meet's own audio output excludes your own voice by default (no local echo), so this naturally captures "everyone but me" without any extra filtering. Chrome/Edge desktop only — Safari's `getDisplayMedia` audio support is weak to nonexistent, this tab won't work there.

**Design goal**: be a proxy you don't have to think about — when a real question lands, get a decent, roughly-correct answer in the shortest possible time, full stop. That reframing drove a full rewrite of the detection logic (see `lazy_assistant.py`'s module docstring for the complete rationale):

- **Speculative fast-path on partial transcripts** — the single biggest latency lever available. ElevenLabs' VAD needs a beat of silence before it'll commit a sentence as final; a question's wording is usually stable well before that happens. So as soon as an *uncommitted* partial transcript already looks question-shaped (cheap heuristic — contains `?`/`？` or a common Chinese interrogative marker like 嗎/呢/什麼/怎麼), the detection line fires early on that partial instead of waiting for the commit. At most one speculative fire per partial "session" (resets when the sentence actually commits).
- **Detection line (fast)** — fires on every committed sentence, and (speculatively) on question-shaped partials. Sees the current summary (background only — explicitly told not to trust any numbers/dates in it, since the summary is itself LLM-generated and can drift) + the last 5 minutes of raw transcript with only the newest line(s) marked 【新】. Outputs a topic string and a **three-tier `level`** — `high` (a complete, clear question appeared), `maybe` (question-shaped but incomplete/ambiguous), `none` — instead of a boolean, because "probably but not sure" is a real, common case a yes/no can't express. The prompt explicitly biases toward `maybe` over `none` when uncertain: missing a real question defeats the entire point of a proxy, so a few extra false alarms are the right trade. Alert card only shows for `high`/`maybe`.
- **Refine line (accurate)** — auto-fires (no button needed) the instant ANY alert fires, using the full transcript still retained in memory (not just the 5-minute slice) + the summary. Arrives a few seconds later and fills in a second "更完整的版本" field below the fast answer. You just glance at both and use whichever is good enough — no attempt is made to auto-merge or auto-replace one with the other. Each alert carries a monotonic `seq`; the refine result carries the same `seq` so a late-arriving refine for a question that's since been superseded by a newer alert gets silently dropped client-side instead of appearing under the wrong question.
- **Compression line** — unchanged: fires roughly every 5 minutes, folds whatever's aged out of the 5-minute window into the running summary (capped at 300 chars), prunes those raw entries from memory. This is what keeps the whole thing bounded over an hours-long meeting.
- **Manual buttons, now both secondary**: **問我了嗎？** re-runs full detection on demand (the original escape hatch, floor of `maybe`). **🔄 重新分析** retries just the accurate pass for whatever's currently on screen — useful if the auto-fired one wasn't good enough — and sends the exact `seq`/question text the browser currently has displayed, rather than trusting server-side "last question" state that may have moved on.
- **Design note on an earlier approach that didn't pan out**: detection originally tried to judge "was this addressed to me specifically," using name-matching against the configured names as a signal. Dropped in favor of flagging *any* question, after discovering `keyterms` wasn't reliably biasing ElevenLabs' realtime recognition toward the configured names (see `test_keyterms.py`) — made name-based targeting unreliable. Flagging every question is the right trade specifically because these meetings have few questions overall, so the false-positive cost is low.

**Setup** — three more env vars beyond `ELEVENLABS_API_KEY`, all with real defaults baked in already (not placeholders — override via `docker-compose.yml`'s environment if this ever needs to run as someone else):

```bash
export ANTHROPIC_API_KEY='<your key>'               # required
export LAZY_MY_NAMES='翔鈞'                          # optional, default already set
export LAZY_MY_CONTEXT='我負責的是後端工程。'          # optional, default already set
export LAZY_KEYTERMS='readii,翔鈞,柏儒,家瑋'          # optional, default already set — ElevenLabs keyterm bias, +20% realtime cost while active
```

`LAZY_MY_NAMES`/`LAZY_MY_CONTEXT`/`LAZY_KEYTERMS` aren't `:?required` — missing them degrades gracefully (semantic-only detection, no name bias) rather than breaking the tab.

On top of `LAZY_KEYTERMS`, both Lazy and Technical also pull in the shared keyterms gist's "common" list (same one Meeting uses — see `transcribe.fetch_gist_keyterms`), re-fetched on every ElevenLabs reconnect and merged with `LAZY_KEYTERMS` (deduped, capped at the realtime endpoint's 50-term ceiling). Falls back to just `LAZY_KEYTERMS` if the fetch fails.

**Use**: open the Lazy tab → **開始監聽** → pick the meeting's Chrome tab in the share picker, tick "share tab audio" → leave it running. A `high` alert gets the full honey-bordered card; a `maybe` alert gets the same card with a muted border and a "不太確定" note in the title — both carry the question + 3 reply candidates, with a more complete version auto-filling in underneath a few seconds later. **問我了嗎？** forces a fresh detection pass if you suspect something was missed; **🔄 重新分析** retries just the accurate pass on what's currently shown.

**Known gaps, carried over from this being a fast-moving first build**:
- No persistent transcript/summary log to disk (kept in memory for the session only — there's no volume mounted in `stt`'s compose, and adding that wasn't in scope for this pass).
- Long-lived WebSocket behavior through Cloudflare Tunnel over a full meeting hasn't been tested end-to-end — unlike the HTTP timeout documented below for the other tabs, there's no confirmed ceiling for `/ws/lazy`, just untested.
- ElevenLabs realtime (streaming) STT is billed differently from the batch endpoint the other tabs use, and keyterms add a further +20% while active — check current realtime pricing before relying on this for long/frequent meetings. Speculative firing + auto-refine roughly doubles the Haiku call count per real question (worst case ~4 calls: speculative + committed detection, each potentially spawning a refine) versus the earlier single-call design — still comfortably cheap on Haiku pricing, but worth knowing if usage patterns change.
- The question-shaped heuristic gating speculative fire (`_looks_like_question`) is deliberately loose (plain substring checks) — it only decides whether to bother with an extra cheap Haiku call, not whether to actually alert, so false positives there are harmless and uncounted against the "decent answer, fast" goal.
- Privacy: this streams a live meeting's audio (everyone in it, not just you) through your own ElevenLabs + Anthropic accounts, and the running summary + transcript briefly hold whatever was said. Being a participant generally makes this fine consent-wise, but weigh it against any confidentiality expectations on the meetings you'd use it for.

## Technical tab — architecture

Same shape as Lazy (share a call's tab audio → ElevenLabs realtime STT → Claude) but solves a differently-shaped problem, hence a separate module (`technical_assistant.py`) instead of reusing `LazySession`:

- **No detect/refine split, no "is this worth processing" gate.** Lazy's two-tier design exists because real questions are RARE against a mostly-silent meeting backdrop — worth spending a cheap classification pass to decide whether to bother. In a 1-on-1 where a friend is actively asking you things, nearly everything they say either IS a question or leads straight to one, so that gate is close to a no-op — dropped entirely. One model call per committed sentence (default Sonnet — `TECH_MODEL` — since there's no separate cheap pass to protect, quality is the whole point).
- **Answers are specific and technically substantive, not vague/safe.** Lazy's suggestions are deliberately hedge-y ("I'll follow up later") because that's the right register for a meeting audience you don't want to over-commit in front of. With a friend, a vague non-answer is useless — `TECH_SYSTEM`'s prompt explicitly tells the model to be specific, use real terminology/numbers/examples, not hedge.
- **Append-only list, not a superseded alert card.** You're actively in this conversation and will want to glance back at earlier answers — unlike Lazy, where showing history was deliberately rejected since the whole point there is NOT watching the tab.
- **No diarization needed.** Same "no local echo" property Lazy relies on (the shared tab's audio output excludes your own voice) means this tab's input stream is always just "whatever your friend said" — no speaker separation required.
- **No compression/summary line.** Sessions here are assumed shorter than a full meeting, so unbounded in-memory history for the session was an acceptable first-cut simplification rather than building a second compression mechanism. Revisit if that assumption breaks (very long technical sessions).
- **Broader speculative-fire heuristic** (`_looks_actionable` vs Lazy's `_looks_like_question`) — also matches on confusion-signaling phrases ("不懂", "什麼意思") since a statement of confusion is just as actionable here as a grammatical question.

**Setup**: no new required env vars beyond what Lazy already needs (`ELEVENLABS_API_KEY`, `ANTHROPIC_API_KEY`); reuses `LAZY_MY_CONTEXT`/`LAZY_KEYTERMS` for the same profile info. `TECH_MODEL` optionally overrides the single-pass model (default `claude-sonnet-5-5`).

**Use**: open the Technical tab → **開始監聽** → pick the call's Chrome tab, tick "share tab audio". Each processed turn appends a card (timestamp + recognized question + 2-4 answer points) to the top of a running list. **手動處理** force-processes whatever's been said so far if auto-processing missed something — same escape-hatch role as Lazy's manual trigger, no hint field needed since there's no "which question" ambiguity to steer.

## Setup

Get an API key at https://elevenlabs.io/app/settings/api-keys. Export in the shell that runs docker compose:

```bash
export ELEVENLABS_API_KEY='<your key>'
```

## Deploy

```bash
docker compose up -d --build
```

Access via the cloudflared tunnel subdomain. **If migrating from the old `deepgram-transcribe` name**: the public subdomain itself doesn't need to change, but the Cloudflare Zero Trust dashboard's Public Hostname route for it points at `http://deepgram-transcribe:8000` — go to Networks → Tunnels → (this tunnel) → Public Hostname → edit that route's Service URL to `http://stt:8000`. This has to be done manually in the CF dashboard; nothing in this repo encodes that mapping (tunnel is `TUNNEL_TOKEN`-based, remote-managed).

## Use

**Fri seminar / Meeting** (file upload):

1. Open the web UI, pick the tab
2. Click / drop an audio file (m4a, mp3, wav, opus, ogg, flac, webm — up to 100 MB, matches CF free tier body cap)
3. Pick language (中文 / English) — controls both Scribe's recognition and the language of the LLM correction prompt + speaker label
4. (Meeting tab only) optionally type the exact speaker count
5. Click **Transcribe** (10-60s depending on length — longer files risk hitting Cloudflare's own request timeout since this is a synchronous call; see "Known limitation" below)
6. Click **Copy** on the LLM Correction Prompt card → paste into Claude / ChatGPT / whatever

Raw transcript has its own copy button too if you don't want the prompt wrapper.

**Dictate** (mic recording):

1. Open the Dictate tab, pick language
2. Click the mic button — browser asks for mic permission the first time
3. Talk. Click the mic button again to stop
4. It uploads + transcribes automatically; plain text appears below, click **Copy**

Needs a secure context (`https://` or `localhost`) for `getUserMedia` to work at all — fine via the cloudflared tunnel, won't work over a bare `http://` LAN IP.

**Record** (keep the audio, no transcription):

1. Open the Record tab, click the mic button, talk, click again to stop
2. MP3 downloads automatically and also appears in the Recordings list below with its own play/download controls — list is session-only (reloading the page clears it, the downloaded file is the only thing that survives)

## Chinese output (Traditional vs Simplified)

ElevenLabs' `language_code` only accepts generic `zh` — there's no `zh-TW`/`zh-CN` variant at the API level, so Scribe's output script isn't guaranteed. `transcribe.py` runs every 中文 transcript through [OpenCC](https://github.com/BYVoid/OpenCC) (`s2t` config) unconditionally before returning it — a no-op if Scribe already emitted Traditional, a fix if it emitted Simplified. This keeps the 中文 button's output stable regardless of what the model actually produces.

## Known limitation: long recordings may time out

Both endpoints block synchronously on ElevenLabs' response. For a long recording (e.g. a 90-minute seminar), two things can time it out before a result ever comes back:

1. Scribe's own processing time scales with audio length
2. Cloudflare Tunnel's free-tier request timeout (~100s) applies per-request

ElevenLabs' API supports an async `webhook` mode (returns 202 immediately, calls back on completion) that would fix this properly, but it needs a second endpoint here to receive the callback — not wired up yet. If long recordings start failing, that's the fix.

## CLI fallback

`transcribe.py` runs standalone without the server, via `uv`:

```bash
uv run transcribe.py my_audio.m4a                    # zh-TW, auto speaker count
uv run transcribe.py my_audio.m4a en                 # English
uv run transcribe.py my_audio.m4a zh-TW 4             # zh-TW, exactly 4 speakers
```

Writes `my_audio_correction_prompt.txt` next to the input. Same `ELEVENLABS_API_KEY` env var.

## Model + language

Hardcoded to ElevenLabs `scribe_v3` in `transcribe.py` (`STT_MODEL`) for batch, `scribe_v3_live` in `lazy_assistant.py` (`STT_REALTIME_MODEL`) for Lazy/Technical's realtime sessions. Two languages exposed: `zh-TW` (default) and `en`. Adding another language: extend `LANGUAGES` in `transcribe.py` (needs an ElevenLabs `language_code` + a speaker-segment label), add a case in `build_correction_prompt`, and add a button to both `.lang-select` blocks in `index.html`.

## Parameters not currently wired up (ElevenLabs Scribe v3 supports these)

- **`keyterms`** — bias list of proper nouns / jargon (up to 1000 terms/50 chars each on batch, 100 terms/1000 chars total on realtime — v3 Live's realtime cap, up from v2 Realtime's 50/20). Meeting, Lazy, and Technical all use this now (see `transcribe.fetch_gist_keyterms` — a shared gist-sourced "common" term list, fetched live with no redeploy needed to edit it); Fri seminar and Dictate still don't, since those don't currently have a name/jargon list worth biasing toward.
- **`numbers_format` / `infer_speaker_names` / `secondary_language_codes`** — new in v3's batch model (digits vs words for numbers, inferring speaker names from the conversation itself instead of generic "Speaker N" labels, mixed-language audio hinting). Not wired up yet — `infer_speaker_names` in particular could be a nice upgrade for Meeting's speaker labels, worth a look later.
- **`use_multi_channel`** — if a recording has one speaker per audio channel (e.g. a Zoom per-participant export), this diarizes by channel instead of ML-guessing — much more accurate when available.
- **`tag_audio_events`** — currently forced `False`. If enabled, tags laughter/applause/etc. inline as `(laughter)` — would need UI + correction-prompt handling to not look like noise.
- **`diarization_threshold`** (0.1–0.4, only applies when `num_speakers` is unset) — tunes auto-detect sensitivity. Not exposed; default has been fine so far.
- **`source_url`** — transcribe directly from a URL (including a Zoom cloud recording link) instead of uploading. Convenient, but means the server fetches an arbitrary URL you paste in — fine for a single-user tool, worth a second thought before ever exposing this to more than one trusted user.
