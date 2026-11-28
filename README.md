# ClipFlow by Ejaz

**ClipFlow** turns any long-form YouTube video — a podcast, interview, lecture, or stream — into short vertical clips ready for TikTok, YouTube Shorts, and Instagram Reels. Paste a link, pick your settings, and download the best moments as 9:16 MP4s with a facecam picture-in-picture and word-level captions.

[![Platform: Windows](https://img.shields.io/badge/Platform-Windows%2010%2F11-brightgreen.svg)]()
[![Platform: Linux](https://img.shields.io/badge/Platform-Linux-blue.svg)]()
[![Python: 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)]()
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-purple.svg)](LICENSE)

---

## How it works

```
PASTE LINK ➔ TRANSCRIPT FIRST ➔ BEST MOMENTS RANKED ➔ ONLY CLIP RANGES FETCHED ➔ FACECAM PiP + CAPTIONS ➔ 9:16 CLIPS
```

1. **Paste a link** — a YouTube URL, or upload a local video file (MP4, MOV, MKV, WEBM).
2. **Transcript first** — ClipFlow reads the video's transcript and analyses the *words* to find hooks, strong statements, and self-contained moments. There is no heavy speech-to-text model to download and no full source-video download.
3. **Only clip ranges are fetched** — once the best moments are picked, only those short time ranges are pulled from YouTube and rendered. A 2-hour podcast costs a few minutes of download, not the whole file.
4. **Facecam picture-in-picture** — the speaker's face is detected and shown as a PiP overlay on the vertical clip, in the corner you choose.
5. **9:16 reels up to 60s** — clips are reframed to vertical 1080×1920 with word-level animated captions burned in, ready to post.

## Key features

- **Transcript-first moment detection** — hooks, retention, and virality scoring from the transcript, no Whisper model needed.
- **Facecam PiP** — five positions: top right, top left, bottom right (default), bottom left, side right.
- **Word-level captions** — Dynamic Highlight, Bold Podcast, Minimal Clean, and Modern Creator styles, with RTL support for Urdu/Arabic script.
- **Smart reframing** — face tracking with smoothing, safe headroom, and 9:16 / 1:1 / 16:9 output.
- **Languages** — auto-detect, English, Urdu, Hindi, and code-switching.
- **Clip settings** — target duration ~20s / ~30s / ~45s / ~60s, Top 3 or Top 5 clips.
- **Studio UI** — React + TypeScript frontend with live WebSocket progress, clip previews, explainable score breakdowns, one-click MP4 download, download-all as ZIP, and job history.
- **Runs locally** — FastAPI backend + FFmpeg; nothing is uploaded to a third-party service.

---

## Install

### Windows (one click)

1. Download and extract this repo.
2. Double-click **`setup.bat`**. It automatically:
   - Checks for Python 3.10+ (or installs it via winget)
   - Checks for FFmpeg (or installs it via winget)
   - Creates an isolated `.venv` virtual environment
   - Installs the Python dependencies
   - Creates a **ClipFlow** shortcut on your Desktop
3. Double-click the **ClipFlow** shortcut, or run **`start.bat`**. Your browser opens automatically at `http://127.0.0.1:8000`.

### Linux / macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python run_app.py
```

Then open `http://127.0.0.1:8000` in your browser. FFmpeg must be installed and on your `PATH` (`sudo apt install ffmpeg` on Debian/Ubuntu).

---

## Usage

1. Paste a YouTube link (or switch to the **Upload Local File** tab and pick a video).
2. Choose your settings:
   - **Duration** — ~20s, ~30s (default), ~45s, or ~60s per clip.
   - **Output ratio** — 9:16 (TikTok/Shorts, default), 16:9, or 1:1.
   - **Clips** — Top 3 (default) or Top 5.
   - **Captions** — style, or off.
   - **Language** — auto-detect, English, Urdu, or Hindi.
   - **Facecam position** — top right, top left, bottom right (default), bottom left, or side right.
3. Click **Analyze & Generate Viral Clips** and watch the live progress.
4. Preview each clip in the studio, check its score breakdown, and download the MP4s (or all of them as a ZIP).

> Only use videos you have the right to clip — your own recordings, or content the creator has allowed you to reuse.

---

## API

The backend is a FastAPI app (`backend/main.py`) served on `http://127.0.0.1:8000`, with the built frontend served from the same origin.

| Endpoint | Method | Description |
|---|---|---|
| `/api/jobs/youtube` | POST | Start a job from a YouTube URL. Body: `{url, target_duration, aspect_ratio, max_clips, enable_captions, caption_style, language, pip_position}` |
| `/api/jobs/upload` | POST | Start a job from an uploaded video file (multipart form, same settings as fields) |
| `/api/jobs` | GET | List jobs |
| `/api/jobs/{job_id}` | GET | Job details, including clips (`title`, `hook_headline`, `file_path`, scores) |
| `/api/jobs/{job_id}/cancel` | POST | Cancel a running job |
| `/api/clips/{clip_id}/download` | GET | Download one clip |
| `/api/jobs/{job_id}/download-all` | GET | Download all clips as a ZIP |
| `/api/system/status` | GET | FFmpeg / hardware status |
| `/ws` | WebSocket | Live `job_progress`, `job_completed`, `job_failed` broadcasts |

`pip_position` is one of `top_right`, `top_left`, `bottom_right` (default), `bottom_left`, `side_right`.

### Developing the frontend

```bash
cd frontend
npm install
npm run dev      # dev server with hot reload
npm run build    # type-check + production build into frontend/dist
```

`run_app.py` serves the built frontend from `frontend/dist` when it exists.

---

## Project layout

```
clipflow/
├── backend/            FastAPI app: job engine, transcript analysis, rendering
├── frontend/           React 19 + TypeScript + Vite + Tailwind studio UI
│   ├── src/            App, VideoInput, ClipGrid, ClipCard, ProcessingProgress…
│   └── dist/           Production build (served by run_app.py)
├── data/               Job outputs: downloads, audio, clips, subtitles, cache
├── requirements.txt    Python dependencies
├── run_app.py          Launcher: starts the server, opens the browser
├── setup.bat           Windows one-click setup
├── start.bat           Windows one-click launch
└── LICENSE             Apache License 2.0
```

---

## License

ClipFlow is released under the **Apache License 2.0** — see [LICENSE](LICENSE).

*Based on NextRise Clipper AI (Apache 2.0).*
