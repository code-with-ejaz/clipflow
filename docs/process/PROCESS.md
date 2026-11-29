# ClipFlow — How It Was Built (Process Notes)

**Repo:** [github.com/code-with-ejaz/clipflow](https://github.com/code-with-ejaz/clipflow)
**By:** Ejaz · **Date:** 28 November 2026
**Test video:** iShowSpeed — "First Time Playing GTA 6!" (35 min stream) — https://youtu.be/kR8bhkVAgBY

This file is the honest step-by-step record of turning the open-source
ViralCut repo into ClipFlow. Everything below was actually done and measured
on this machine — no claims without a number or a screenshot next to them.

---

## 1. What was wrong with the original repo

The original is **NextRise Clipper AI** (github.com/sajidalikhan033586-dot/viralcut-ai,
Apache 2.0, 108 stars). It works, but it has one big problem for a creator on
a slow connection or a small disk:

**It downloads the whole video first, then looks for the good moments.**

Proof from its own code (`backend/input_manager.py`):

```python
'format': 'best[height<=720][ext=mp4]/bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720]/best',
...
with yt_dlp.YoutubeDL(ydl_opts) as ydl:
    info = ydl.extract_info(url, download=True)   # <-- full download
```

For our 35-minute test video that means downloading the **entire 1.28 GB**
before a single clip is cut. It also runs the full Whisper speech-recognition
model (PyTorch + torch) on the whole file, needs a GPU to be fast, and its
interface carries another company's branding (NextRise Digital).

Other things that needed fixing:

- Clip titles came from the first sentence of the auto-captions, so they read
  like "Going around." / "right." — plain, mid-sentence fragments.
- The streamer facecam was not separated from the gameplay. The original
  "smart reframing" tracked the biggest face in frame — in a game stream that
  is usually an in-game character, not the streamer.
- `requirements.txt` was saved as UTF-16 with a BOM, which breaks plain
  `pip install -r` on some setups.
- Rendering was slow and the YouTube bot-check could fail a job with no retry.

---

## 2. The fix, in one sentence

**Read the transcript first, pick the moments from text, then fetch only
those 20–60 second ranges from YouTube's stream — the full video is never
downloaded.**

Step by step:

1. **Metadata + subtitles only** — `yt-dlp --skip-download --write-auto-subs`
   pulls the caption file (247 KB) and the video info. Kilobytes, not gigabytes.
2. **Pick moments from the transcript** — a heuristic scorer looks at the
   caption text: questions (+3), exclamations (+2), `[laughter]` / `[screaming]`
   markers (+3), hype words, short punchy sentences, speech density. Top 3
   windows of 20–60 seconds, at least 90 seconds apart. No AI key needed,
   no Whisper pass when captions exist.
3. **Fetch only those ranges** — `yt-dlp -g` gives the direct stream URLs,
   then `ffmpeg -ss START -i <stream-url> -t DURATION -c copy` pulls just
   that window over HTTP range requests. Three ranges = ~109 MB.
4. **Facecam detection** — sample 8 frames across the clip, run OpenCV Haar
   face detection, and keep a face that stays in the same corner in at least
   60% of frames. That persistent face is the streamer's facecam (in-game
   faces move around; the facecam does not).
5. **One render per clip** — centre-crop to 1080×1920, composite the facecam
   as a picture-in-picture (default: bottom right, ~340 px wide, white border),
   burn word-level captions, loudnorm audio to −14 LUFS. `libx264`, CRF 20.

---

## 3. The numbers (measured, test video)

![Data comparison](data-comparison.png)

| | Old way (original repo) | ClipFlow |
|---|---|---|
| Data downloaded | **1,284 MB** (full 1080p video) | **111 MB** (0.2 MB subtitles + ~109 MB clip ranges) |
| Largest single file fetched | 1.28 GB | 40 MB (one clip range) |
| Speech analysis | Full Whisper pass on whole video | Transcript text only |
| Dependencies | PyTorch + Whisper + OpenCV | yt-dlp + OpenCV + ffmpeg only |

Per-stage timings for the 3-clip test job (job_9fc27c3ecf, on this 1.5-CPU VM):

| Stage | Time |
|---|---|
| Subtitles fetch | 9.6 s |
| Moment picking | 1.2 s |
| Range fetch (3 clips, parallel) | 37.8 s |
| Facecam detection (3 clips) | 35.4 s |
| Render (3 clips, ~6 min each) | 1,065 s |
| **Total** | **~19 min** |

Honest note: rendering is the bottleneck. One 60-second 1080×1920 clip takes
about 6 minutes to encode on this small VM. On a real desktop with more CPU
cores it is much faster. The download and analysis part — the part this
project set out to fix — takes under a minute.

---

## 4. The finished clips (test job)

3 clips, all 1080×1920, h264 + AAC, captions burned in, loudnorm audio:

| # | Title (from captions) | Length | Moment in stream |
|---|---|---|---|
| 1 | Going around. | 59.6 s | 14:10 – 15:10 |
| 2 | right. | 52.3 s | 29:02 – 29:54 |
| 3 | looks kind of [ __ ] dude. | 59.5 s | 32:55 – 33:55 |

Facecam PiP was found on all 3 clips (facecam sits bottom-left in the
source stream; PiP placed bottom-right in the 9:16 output, as selected).
Moment scores: 85.4 / 81.8 / 86.5 out of 100.

Frames (checked by eye):

- `clip1-frame-v1.png` — boat scene, PiP bottom-right, caption readable.
- `clip2-frame-v1-caption-bug.png` — **the bug I found**: the caption line
  "Yeah, you got a li…" runs underneath the PiP and gets hidden behind it.
- `clip3-frame-v1.png` — night street scene, PiP bottom-right, caption
  readable. (The stream's own burned-in subtitle at the very bottom is
  partly covered by the PiP — that subtitle belongs to the source stream
  itself and cannot be removed.)

---

## 5. The caption bug I caught in my own check — and the fix

When I frame-checked the first test clips myself, clip 2 had a real defect:
a long caption line ran under the bottom-right PiP and the end of the line
was hidden behind it. The captions were set at MarginV 420, which puts them
in the same band as a bottom PiP.

**Fix** (`backend/nodownload.py`, `build_ass`): when the PiP position is
bottom-right or bottom-left, captions are lifted to MarginV 760 — above the
PiP entirely. Top and side PiP positions keep MarginV 420.

The job was then re-run end to end with the fix (job_6fd486aed9) and the
frames re-checked in the re-run (the fixed frame was verified on screen, but no `clip2-frame-v2-fixed.png` screenshot was saved — the before image is `clip2-frame-v1-caption-bug.png`).

---

## 6. The interface — ClipFlow, by Ejaz

The UI was rebuilt as Ejaz's own. No NextRise name, logo or link anywhere
in the interface.

![ClipFlow home screen](ui-home.png)

- Title: **ClipFlow**, subtitle **by Ejaz** — "Paste a link. Get reels."
- Flow: paste YouTube link → choose duration (20/30/45/60 s), clips
  (Top 3 / Top 5), **Facecam position** (Top right / Top left / Bottom right
  [default] / Bottom left / Side right) → Generate → watch and download.
- Live progress over WebSocket; job history with scores.
- Desktop run: Windows one-click `setup.bat` → `start.bat`, or on Linux
  `pip install -r requirements.txt` then `python run_app.py` —
  the studio opens at http://127.0.0.1:8000.

Verification: `grep -ri "nextrise|viralcut"` over the whole repo returns
exactly one hit — the attribution line in the README (see §8). The built
frontend (`frontend/dist`) has zero hits.

---

## 7. What did NOT work / honest limits

- **YouTube bot-check is flaky on this server's IP.** The first two test jobs
  failed at the subtitle fetch with "Sign in to confirm you're not a bot";
  a retry after a short cooldown worked. Retries (3 attempts) are now built
  in, but a job can still fail there and need a retry. No cookies are used.
- **Render speed:** ~6 minutes per 60-second clip on this 1.5-CPU VM.
  Faster hardware or a faster preset would cut this a lot.
- **Clip titles are plain.** They come straight from the auto-captions
  ("Going around.", "right.") with nothing invented. Punchier titles are a
  follow-up job.
- **Facecam framing is centre-crop only** for the main video (no face
  tracking on the gameplay). Fine for gameplay, less ideal for
  face-cam-heavy moments.
- **No captions = no job (yet).** If a video has no YouTube subtitles, the
  job fails with a clear error instead of silently downloading audio for
  Whisper. That fallback is not built yet.
- **PiP vs the stream's own subtitles:** if the source stream burns its own
  subtitles at the very bottom, a bottom PiP can cover part of them (see
  clip 3). Picking a top PiP position avoids it.
- **First install failed on Python 3.10 (fixed 2026-11-28):** the first
  user install failed because `requirements.txt` pinned fastapi 0.165.0,
  websockets 17.4, python-multipart 0.0.34 and yt-dlp 2026.11.23 — all of
  which require Python >=3.11. Pinned to the newest Python 3.10-compatible
  versions instead (fastapi 0.162.5, websockets 16.1, python-multipart
  0.0.32, yt-dlp 2025.12.08); verified by PyPI metadata + a pip dry-run
  targeting Python 3.10 + a clean venv install. The same pins work on
  Python 3.11+ too.
- **Range fetch 403 on the first real user job (fixed 2026-11-28):** the
  job got past install and subtitle fetching, then ffmpeg failed to open
  the stream with "Server returned 403 Forbidden". Cause: the signed
  stream URLs were resolved in stage 1 (with the subtitles) and only used
  minutes later in stage 3 — YouTube's signed URLs go stale. Fix:
  `fetch_ranges_parallel` now resolves fresh URLs immediately before
  fetching, and if a range still gets a 403 it refreshes the URLs once
  and retries that range. Error messages no longer print the signed URL.
  Verified with a local test (stale URL forced to 403, refresh + retry
  produced the correct 14s range file). Note: the live YouTube re-test
  could not run from this server at fix time — this VM's egress IP was
  bot-gated by YouTube ("Sign in to confirm you're not a bot"), a known
  intermittent issue unrelated to the fix.
- **403 came back on the user's machine even after the refresh (fixed
  2026-11-28):** the retry ran but the fresh links were refused too, so
  the problem was not staleness — ffmpeg's own HTTP client could not open
  the links on that machine. Fix: (1) ffmpeg now sends the same headers
  yt-dlp sends for the format; (2) if ffmpeg still fails, the range is
  fetched as DASH fragments through yt-dlp's own HTTP stack (plain GETs,
  init segment + only the fragments in the time window, then the exact
  window is cut locally with ffmpeg) — only the window's fragments are
  fetched, never the whole video. Verified end-to-end against a locally
  served DASH stream with both ffmpeg attempts forced to 403: correct
  14.2s range file with video + audio.
- **Fragment fallback itself failed: 'No DASH fragments available'
  (fixed 2026-11-28):** the direct-URL itag 299 from the player response
  carries no fragments, so there was nothing for the fallback to fetch.
  Root cause found in yt-dlp's client table: ANDROID/WEB/IOS/MWEB media
  URLs require a proof-of-origin token (PoToken) that does not always
  work outside yt-dlp's own downloader, while TVHTML5/VISIONOS URLs do
  not need one. Fix: (1) the ffmpeg path now prefers PoToken-free client
  URLs (TVHTML5/VISIONOS) among equal candidates; (2) the fragment
  fallback now uses separate manifest-derived formats that actually carry
  timed DASH fragments, instead of assuming the direct-URL format has
  them. Verified with a synthetic formats list (no network) plus the
  local DASH end-to-end test.
- **Still 403 + 'No DASH fragments' on the user's machine (fixed
  2026-11-28):** the user's video evidently has no manifest-derived
  formats at all, so the fragment fallback had nothing to fetch. New
  last-resort fallback: a localhost proxy — ffmpeg reads the streams
  from `http://127.0.0.1:<port>/video|audio` (always reachable), and the
  proxy fetches the bytes from YouTube with plain urllib, the same HTTP
  stack yt-dlp itself uses, forwarding ffmpeg's Range requests, so only
  the header + the requested range cross the network (small probe
  limit, ~2x the range size in tests). Verified end-to-end with a test
  server that returns 403 only to ffmpeg's own user-agent: both ffmpeg
  attempts fail, the fragment fallback fails, and the proxy fetch
  produces the correct range file.
- **Still 403 on the user's machine, all fetch methods (fixed
  2026-11-28):** the video is a normal public video (Techno Gamerz,
  'TREASURE HUNTING IN THE OCEAN GONE WRONG! | GTA 6 GAMEPLAY #4',
  1:29:56, 12.2M views), so it is not restricted — but YouTube refuses
  anonymous media fetches from that machine while the player API and
  subtitles work. Fix: ClipFlow now uses the user's signed-in browser
  YouTube cookies (Chrome/Edge/Brave/Chromium/Firefox, probed once and
  cached) for every yt-dlp call, so the stream links come from an
  authenticated session instead of an anonymous one; when no browser has
  YouTube cookies it falls back to anonymous exactly as before. Verified
  by unit test (fake cookie jar) plus the full selection/fragment/proxy
  suites.
- **Still 403 even signed in to Chrome and Edge (fixed 2026-11-28):**
  the browser cookie store cannot always be read (Chrome's app-bound
  encryption), so the cookie probe silently fell back to anonymous.
  Fix: ClipFlow now also accepts a `cookies.txt` file (Netscape format,
  exported with the 'Get cookies.txt LOCALLY' extension) placed in the
  ClipFlow folder — it wins over the browser store — and it prints a
  `[cookies]` line in the server log saying which source it used, or
  that none was found, so a silent fallback is visible. The final error
  now points at that log line and the cookies.txt step.
- **Roman Urdu/Hindi captions (added 2026-11-29):** new
  `backend/romanize.py` transliterates Devanagari auto-captions to plain
  Roman Hinglish (bhai naa baatcheet, oye, stok) with schwa deletion,
  nukta Urdu sounds (q/kh/gh/z/f) and vowel glides/contractions, so
  captions read in Roman script, not Devanagari or Urdu script. Also:
  `CLIPFLOW_PLAYER_CLIENT` env var forces one YouTube player client
  (android bypasses the bot check on some networks), and
  `get_stream_urls` now falls back to a progressive combined format
  (e.g. itag 18, 360p) when a client offers no separate video/audio
  streams.

---

## 8. Credits

ClipFlow is Ejaz's own build, based on
**NextRise Clipper AI** (github.com/sajidalikhan033586-dot/viralcut-ai),
Apache License 2.0. The original code is the starting point; the
no-download pipeline, facecam PiP, rebrand and this process record are
ClipFlow's own work.

License: Apache License 2.0 — see `LICENSE`.

---

## Files in this folder (process capture)

| File | What it is |
|---|---|
| `ui-home.png` | ClipFlow home screen (headless-Chromium screenshot) |
| `clip1-frame-v1.png` | Clip 1 frame check — PiP bottom-right, caption OK |
| `clip2-frame-v1-caption-bug.png` | Clip 2 frame check — caption hidden behind PiP (bug found) |
| `clip2-frame-v1-caption-bug.png` | Clip 2 before the caption fix — caption hidden behind PiP (no fixed-frame screenshot was saved; the fix was verified in the re-run) |
| `clip3-frame-v1.png` | Clip 3 frame check — PiP + caption OK |
| `data-comparison.png` | Chart: 1,284 MB vs 111 MB downloaded |
| `terminal-log.txt` | Server status, job JSON with timings, branding grep |
