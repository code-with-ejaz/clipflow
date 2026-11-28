"""
ClipFlow - No-download YouTube pipeline.

Fetches ONLY metadata + subtitles for a YouTube URL (kilobytes), scores
20-60s windows heuristically from the caption word timings, and fetches
only the chosen clip ranges from the stream URLs (stream-copy).

No full video download anywhere in this module, and no audio download
for transcription: if no captions exist, that is a clear error.
"""

import html
import json
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

import yt_dlp

from backend.config import DOWNLOADS_DIR, SUBTITLES_DIR, settings

# yt-dlp options shared by every no-download call. The egress proxy needs
# --no-check-certificate (same as the OpenShorts setup).
BASE_YDL_OPTS: Dict[str, Any] = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "nocheckcertificate": True,
    "socket_timeout": 20,
    "retries": 3,
}

HYPE = {
    "wow", "crazy", "insane", "bro", "oh", "what", "damn", "holy",
    "god", "way", "let's", "go", "yeah", "look", "wait", "stop",
    "help", "run", "shoot", "kill", "dead", "tiger", "zombie",
    "plane", "boat", "yacht", "robbery", "police", "money",
}
MARKERS = {"[laughter]", "[screaming]", "[applause]", "[cheering]", "[music]"}

MIN_SEPARATION_S = 90.0


def _ts_to_s(t: str) -> float:
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def parse_vtt(path: Path) -> List[Tuple[float, float, str]]:
    """Parse a VTT file into (start, end, word) using <c> word timings
    where present, falling back to whole-cue text otherwise."""
    text = Path(path).read_text(encoding="utf-8", errors="ignore")
    words: List[Tuple[float, float, str]] = []
    cue_re = re.compile(
        r"(\d+:\d+:\d+\.\d+) --> (\d+:\d+:\d+\.\d+)[^\n]*\n(.*?)(?=\n\n|\Z)",
        re.S,
    )
    for m in cue_re.finditer(text):
        cs, ce = _ts_to_s(m.group(1)), _ts_to_s(m.group(2))
        body = m.group(3)
        wt = re.findall(r"<(\d+:\d+:\d+\.\d+)><c>(.*?)</c>", body, re.S)
        if wt:
            for i, (t, w) in enumerate(wt):
                w = html.unescape(re.sub(r"<[^>]+>", "", w)).strip()
                if not w:
                    continue
                ws = _ts_to_s(t)
                we = _ts_to_s(wt[i + 1][0]) if i + 1 < len(wt) else min(ws + 0.4, ce)
                words.append((ws, max(we, ws + 0.05), w))
        else:
            clean = html.unescape(re.sub(r"<[^>]+>", " ", body)).strip()
            clean = re.sub(r"\s+", " ", clean)
            if clean:
                words.append((cs, ce, clean))
    words = [(s, e, w) for s, e, w in words if w.strip()]
    words.sort(key=lambda x: x[0])
    return words


def _score_window(words: List[Tuple[float, float, str]], start: float, end: float):
    """Heuristic score for the speech inside [start, end)."""
    seg = [w for w in words if w[0] >= start and w[0] < end]
    if not seg:
        return -1.0, ""
    text = " ".join(w[2] for w in seg)
    dur = end - start
    wps = len(seg) / dur
    score = 0.0
    score += text.count("?") * 3.0
    score += text.count("!") * 2.0
    low = text.lower()
    for mk in MARKERS:
        score += low.count(mk) * 3.0
    for h in HYPE:
        score += low.split().count(h) * 0.7
    for sent in re.split(r"[.?!]", text):
        n = len(sent.split())
        if 2 <= n <= 6:
            score += 0.6
    if wps > 2.2:
        score += 2.0
    if wps > 3.0:
        score += 1.5
    prev = start
    for s, e, _ in seg:
        if s - prev > 3.0:
            score -= 2.0
        prev = max(prev, e)
    if 25 <= dur <= 55:
        score += 1.0
    return score, text


def pick_moments(
    words: List[Tuple[float, float, str]],
    max_clips: int = 3,
    target_duration: int = 30,
    min_duration: float = 20.0,
    max_duration: float = 60.0,
) -> List[Dict[str, Any]]:
    """Score 20-60s windows, greedily pick the top non-overlapping ones
    (at least 90s apart). Returns moments with per-clip word lists."""
    if not words:
        raise RuntimeError("No caption words found: cannot pick moments from empty subtitles.")
    total_dur = words[-1][1]
    lengths = [25, 35, 45, 55, 60]
    if target_duration and min_duration <= target_duration <= max_duration:
        lengths = sorted(set(lengths + [target_duration]))
    cands = []
    t = 5.0
    while t < total_dur - min_duration:
        for length in lengths:
            if t + length > total_dur:
                continue
            sc, text = _score_window(words, t, t + length)
            if sc > 0:
                cands.append((sc, t, t + length, text))
        t += 5.0
    cands.sort(reverse=True, key=lambda x: x[0])
    picked = []
    for sc, s, e, text in cands:
        if all(abs(s - p[1]) >= MIN_SEPARATION_S for p in picked):
            picked.append((sc, s, e, text))
        if len(picked) == max_clips:
            break
    picked.sort(key=lambda x: x[1])
    moments: List[Dict[str, Any]] = []
    for i, (sc, s, e, text) in enumerate(picked, 1):
        seg = [w for w in words if w[0] >= s and w[0] < e]
        if not seg:
            continue
        s2, e2 = seg[0][0], seg[-1][1]
        seg_words = [[round(w[0], 2), round(w[1], 2), w[2]] for w in seg]
        clean = re.sub(r"\s+", " ", text).strip()
        moments.append({
            "clip_index": i,
            "score": round(sc, 1),
            "viral_score": round(sc, 1),
            "start_time": round(s2, 2),
            "end_time": round(e2, 2),
            "duration": round(e2 - s2, 2),
            "text": clean[:600],
            "transcript_text": clean,
            "words": seg_words,
            "score_breakdown": {
                "heuristic_caption_score": round(sc, 1),
                "speech_density": round(len(seg) / max(e2 - s2, 0.01), 2),
            },
        })
    if not moments:
        raise RuntimeError("No viable moments found in the captions.")
    return moments


def fetch_metadata_and_subs(url: str, job_id: str, language: str = "auto") -> Dict[str, Any]:
    """Fetch metadata + subtitles only (no media download). Returns metadata
    plus the parsed word list and the local VTT path.

    Raises RuntimeError naming the missing-captions case explicitly when
    the video has no usable subtitles.
    """
    t0 = time.monotonic()
    SUBTITLES_DIR.mkdir(parents=True, exist_ok=True)
    sub_base = str(SUBTITLES_DIR / f"{job_id}")
    lang = None if language in (None, "", "auto") else language
    ydl_opts = {
        **BASE_YDL_OPTS,
        "skip_download": True,
        "writeautomaticsub": True,
        "writesubtitles": True,
        "subtitleslangs": [lang] if lang else ["en.*", "en"],
        "subtitlesformat": "vtt/best",
        "outtmpl": sub_base,
    }
    # YouTube intermittently gates this egress IP with a "sign in to
    # confirm you're not a bot" check, then lets the next identical request
    # through, so retry a few times before giving up. Both calls below are
    # metadata/subtitles only: skip_download is set, so no media is fetched.
    info = None
    last_err = None
    for attempt in range(1, 4):
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                ydl.download([url])  # downloads the subtitle files only
            break
        except yt_dlp.utils.DownloadError as e:
            last_err = e
            if attempt < 3:
                time.sleep(15)
    if info is None:
        raise RuntimeError(f"Could not fetch subtitles for this video: {last_err}")
    elapsed = time.monotonic() - t0

    vtt_files = sorted(SUBTITLES_DIR.glob(f"{job_id}*.vtt"))
    if not vtt_files:
        raise RuntimeError(
            "No captions available for this video: YouTube reports no subtitles "
            "or auto-captions for it (in the requested language), so moments "
            "cannot be picked without downloading audio for transcription, "
            "which this pipeline does not do."
        )
    vtt_path = vtt_files[0]
    words = parse_vtt(vtt_path)
    if not words:
        raise RuntimeError(
            f"No captions available for this video: the subtitle file {vtt_path.name} "
            "was fetched but contains no usable caption words."
        )
    metadata = {
        "title": info.get("title", "Untitled Video"),
        "duration": info.get("duration", 0),
        "channel": info.get("uploader", "Unknown Creator"),
        "thumbnail": info.get("thumbnail"),
        "description": (info.get("description") or "")[:500],
        "webpage_url": info.get("webpage_url", url),
        "width": info.get("width"),
        "height": info.get("height"),
        "vtt_path": str(vtt_path),
        "subs_fetch_seconds": round(elapsed, 2),
    }
    return {"metadata": metadata, "words": words, "vtt_path": vtt_path}


def get_stream_urls(url: str) -> Tuple[str, str]:
    """Return direct (video, audio) stream URLs via yt-dlp -g (no download).
    Prefers AVC itag 299 (1080p) over AV1 so ffmpeg can decode it cheaply."""
    ydl_opts = {
        **BASE_YDL_OPTS,
        "format": "299+bestaudio/bestvideo[height<=1080][vcodec^=avc]+bestaudio/best[height<=1080]",
    }
    info = None
    last_err = None
    for attempt in range(1, 4):
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
            break
        except yt_dlp.utils.DownloadError as e:
            last_err = e
            if attempt < 3:
                time.sleep(10)
    if info is None:
        raise RuntimeError(f"Could not resolve stream URLs for this video: {last_err}")
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        formats = info.get("formats") or []
        video_url = audio_url = None
        # Prefer itag 299 video, then any AVC video <=1080p.
        for fmt in formats:
            if fmt.get("vcodec") not in (None, "none") and fmt.get("acodec") == "none":
                if fmt.get("format_id") == "299":
                    video_url = fmt["url"]
                    break
        if not video_url:
            for fmt in formats:
                vcodec = fmt.get("vcodec") or ""
                if vcodec.startswith("avc") and fmt.get("acodec") == "none" and (fmt.get("height") or 0) <= 1080:
                    if video_url is None or (fmt.get("height") or 0) > 0:
                        video_url = fmt["url"]
        for fmt in formats:
            if fmt.get("acodec") not in (None, "none") and fmt.get("vcodec") == "none":
                audio_url = fmt["url"]
                break
        if not video_url or not audio_url:
            # Fallback: let yt-dlp resolve the combined format itself.
            req = info.get("requested_formats") or []
            for fmt in req:
                if fmt.get("vcodec") not in (None, "none") and not video_url:
                    video_url = fmt["url"]
                if fmt.get("acodec") not in (None, "none") and not audio_url:
                    audio_url = fmt["url"]
        if not video_url:
            raise RuntimeError("Could not resolve a video stream URL for this video.")
        if not audio_url:
            raise RuntimeError("Could not resolve an audio stream URL for this video.")
        return video_url, audio_url


def _clean_stderr(stderr: str) -> str:
    """ffmpeg echoes the signed stream URL in its errors; never log it.
    Redact any URL, keep only the short reason (e.g. 'Server returned
    403 Forbidden')."""
    clean = re.sub(r"https?://\S+", "<stream-url>", stderr or "")
    return clean.strip()[-500:]


def fetch_range(
    video_url: str,
    audio_url: str,
    start: float,
    end: float,
    out_path: Path,
    pad: float = 2.0,
) -> Path:
    """Fetch ONLY [start, end] (+pad each side) from the stream URLs,
    stream-copy (no re-encode). Returns the range file path."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dur = end - start
    fetch_start = max(start - pad, 0.0)
    cmd = [
        settings.ffmpeg_binary, "-y", "-v", "error",
        "-ss", f"{fetch_start:.2f}", "-i", video_url,
        "-ss", f"{fetch_start:.2f}", "-i", audio_url,
        "-t", f"{dur + 2 * pad:.2f}",
        "-map", "0:v", "-map", "1:a",
        "-c", "copy", str(out_path),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise RuntimeError(
            f"Range fetch failed for {start:.1f}-{end:.1f}s: {_clean_stderr(r.stderr)}"
        )
    if not out_path.exists() or out_path.stat().st_size < 1000:
        raise RuntimeError(f"Range fetch produced no usable file for {start:.1f}-{end:.1f}s.")
    return out_path


class _UrlStore:
    """Holds the current (video, audio) stream URLs and refreshes them on
    demand. YouTube's signed stream URLs go stale (ffmpeg gets 403
    Forbidden) if too much time passes between resolving them and using
    them, or if the network address changes, so they are resolved fresh
    immediately before the range fetch and refreshed on a 403."""

    def __init__(self, url: str):
        self._url = url
        self._lock = threading.Lock()
        self.video_url, self.audio_url = get_stream_urls(url)

    def refresh(self) -> None:
        with self._lock:
            self.video_url, self.audio_url = get_stream_urls(self._url)

    def pair(self) -> Tuple[str, str]:
        with self._lock:
            return self.video_url, self.audio_url


def fetch_ranges_parallel(
    url: str,
    moments: List[Dict[str, Any]],
    job_id: str,
    workers: int = 3,
) -> List[Path]:
    """Fetch the chosen ranges in parallel (one worker per clip).

    Stream URLs are resolved fresh here, immediately before fetching —
    never reuse URLs resolved minutes earlier (e.g. during subtitle
    fetching), because YouTube rejects stale signed URLs with 403. If a
    range fetch still gets a 403, the URLs are refreshed once and that
    range is retried."""
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    store = _UrlStore(url)

    def _one(m: Dict[str, Any]) -> Path:
        out = DOWNLOADS_DIR / f"{job_id}_range{m['clip_index']}.mp4"
        video_url, audio_url = store.pair()
        try:
            return fetch_range(video_url, audio_url, m["start_time"], m["end_time"], out)
        except RuntimeError as e:
            if "403" in str(e) or "Forbidden" in str(e):
                store.refresh()
                video_url, audio_url = store.pair()
                return fetch_range(video_url, audio_url, m["start_time"], m["end_time"], out)
            raise

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_one, moments))


def fmt_ass_time(s: float) -> str:
    h = int(s // 3600)
    m = int((s % 3600) // 60)
    sec = s % 60
    return f"{h}:{m:02d}:{sec:05.2f}"


def build_ass(words: List[List], clip_start: float, out_path: Path,
              pip_position: str = "bottom_right") -> Path:
    """Word-level timings -> line-level ASS captions, MarginV 420 so they
    sit above the source video's own burned-in subtitles at the bottom.
    When the facecam PiP sits at the bottom of the frame, the captions are
    lifted to MarginV 760 so long lines cannot run underneath the PiP
    (frame-checked: with MarginV 420 a long line was hidden behind it)."""
    margin_v = 760 if pip_position in ("bottom_right", "bottom_left") else 420
    kept = []
    for item in words:
        s, e, w = float(item[0]), float(item[1]), str(item[2]).strip()
        if not w or w == ">>" or (w.startswith("[") and w.endswith("]")):
            continue
        key = re.sub(r"[^a-z0-9]", "", w.lower())
        if kept and key and key == kept[-1][2] and s - kept[-1][0] < 0.8:
            continue
        kept.append((s - clip_start, e - clip_start, w))
    lines, cur = [], []
    for item in kept:
        cur.append(item)
        txt = " ".join(x[2] for x in cur)
        if len(txt) >= 30 or (cur[-1][1] - cur[0][0]) >= 1.8 or re.search(r"[.?!]$", item[2]):
            lines.append(cur)
            cur = []
    if cur:
        lines.append(cur)
    ass = [
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920",
        "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Cap,Arial,72,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,4,0,2,120,120,"
        f"{margin_v},1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for ln in lines:
        s, e = ln[0][0], ln[-1][1]
        txt = " ".join(x[2] for x in ln).replace("{", "").replace("}", "")
        ass.append(f"Dialogue: 0,{fmt_ass_time(max(s, 0))},{fmt_ass_time(e)},Cap,,0,0,0,,{txt}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(ass) + "\n", encoding="utf-8")
    return out_path
