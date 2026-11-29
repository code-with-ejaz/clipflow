"""
ClipFlow - No-download YouTube pipeline.

Fetches ONLY metadata + subtitles for a YouTube URL (kilobytes), scores
20-60s windows heuristically from the caption word timings, and fetches
only the chosen clip ranges from the stream URLs (stream-copy).

No full video download anywhere in this module, and no audio download
for transcription: if no captions exist, that is a clear error.
"""

import html
import http.server
import json
import re
import socketserver
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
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

# YouTube sometimes refuses anonymous media fetches (403) from a machine
# even though the player API and subtitles work — the media servers want
# a signed-in session. The browser the user watches YouTube in already
# has that session, so use its cookies when available. Probed once and
# cached; when no browser has YouTube cookies this is False and yt-dlp
# runs exactly as before (anonymous).
_COOKIES_BROWSER: Optional[Any] = None


def _cookies_browser() -> Optional[str]:
    global _COOKIES_BROWSER
    if _COOKIES_BROWSER is not None:
        return _COOKIES_BROWSER or None
    _COOKIES_BROWSER = False
    try:
        from yt_dlp.cookies import extract_cookies_from_browser
    except Exception:
        return None
    for name in ("chrome", "edge", "brave", "chromium", "firefox"):
        try:
            jar = extract_cookies_from_browser(name)
            if any("youtube" in (getattr(c, "domain", "") or "") for c in jar):
                _COOKIES_BROWSER = name
                return name
        except Exception:
            continue
    return None


def _cookies_file() -> Optional[str]:
    """A cookies.txt file (Netscape format, exported from the browser
    with the 'Get cookies.txt LOCALLY' extension) is the most reliable
    way to pass a signed-in YouTube session: it works even when the
    browser's own cookie store cannot be read (Chrome's app-bound
    encryption). Looked for in the project root, the working directory,
    and CLIPFLOW_COOKIES_FILE."""
    import os
    candidates = []
    env = os.environ.get("CLIPFLOW_COOKIES_FILE")
    if env:
        candidates.append(env)
    here = Path(__file__).resolve()
    candidates.append(str(here.parent.parent / "cookies.txt"))
    candidates.append(str(Path.cwd() / "cookies.txt"))
    for c in candidates:
        if c and Path(c).is_file():
            return c
    return None


def _ydl_opts(extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """BASE_YDL_OPTS plus the user's signed-in YouTube session when one
    is available (fixes anonymous 403s on media). A cookies.txt file
    wins over the browser store, because the browser store cannot always
    be read. Prints which source is used so it is visible in the server
    log; when neither is available yt-dlp runs anonymous as before.
    CLIPFLOW_PLAYER_CLIENT forces one YouTube player client (e.g.
    android) when the default clients are bot-gated on this network."""
    opts = dict(BASE_YDL_OPTS)
    import os
    client = os.environ.get("CLIPFLOW_PLAYER_CLIENT")
    if client:
        opts["extractor_args"] = {"youtube": {"player_client": [client]}}
    cfile = _cookies_file()
    if cfile:
        opts["cookiefile"] = cfile
        print(f"[cookies] using cookies.txt: {cfile}", flush=True)
    else:
        browser = _cookies_browser()
        if browser:
            opts["cookiesfrombrowser"] = (browser,)
            print(f"[cookies] using {browser} browser cookies", flush=True)
        else:
            print("[cookies] no YouTube cookies found (no cookies.txt, "
                  "no signed-in browser) — running anonymous", flush=True)
    if extra:
        opts.update(extra)
    return opts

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
    ydl_opts = _ydl_opts({
        "skip_download": True,
        "writeautomaticsub": True,
        "writesubtitles": True,
        "subtitleslangs": [lang] if lang else ["en.*", "en"],
        "subtitlesformat": "vtt/best",
        "outtmpl": sub_base,
    })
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


def _client_param(url: str) -> Optional[str]:
    """The `c` (client) parameter of a YouTube stream URL, e.g. ANDROID,
    WEB, TVHTML5, VISIONOS. Clients ANDROID / WEB / IOS / MWEB require a
    proof-of-origin token (PoToken) to fetch their media, and that token
    does not always work outside yt-dlp's own downloader; TVHTML5 and
    VISIONOS do not require one, so their URLs are the most likely to
    open in ffmpeg."""
    try:
        return urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("c", [None])[0]
    except Exception:
        return None


def _pot_free(url: Optional[str]) -> bool:
    return _client_param(url or "") in ("TVHTML5", "VISIONOS")


def _fragments_list(fmt: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Materialize a format's DASH fragments (a list, a LazyList, or a
    callable returning one) into a plain list; [] when there are none."""
    frags = fmt.get("fragments")
    if frags is None:
        return []
    try:
        if callable(frags):
            frags = frags()
        return list(frags)
    except Exception:
        return []


def _has_timed_fragments(fmt: Dict[str, Any]) -> bool:
    """True when the format has DASH fragments with time durations (the
    manifest-derived kind the fragment fallback needs). Byte-chunk
    'dashy' fragments carry no durations and cannot be selected by time."""
    frags = _fragments_list(fmt)
    return len(frags) > 1 and any(f.get("duration") is not None for f in frags[1:])


def get_stream_urls(url: str) -> Dict[str, Any]:
    """Return direct (video, audio) stream URLs via yt-dlp (no download),
    plus the chosen format dicts (needed for headers and DASH fragments).
    Prefers AVC itag 299 (1080p) over AV1 so ffmpeg can decode it cheaply.
    Among equal candidates it prefers URLs from PoToken-free clients
    (TVHTML5/VISIONOS), whose media opens in ffmpeg without a token.
    Returns {"video_url", "audio_url", "video_fmt", "audio_fmt",
    "video_fmt_frag", "audio_fmt_frag"} — the *_frag formats are the ones
    with timed DASH fragments, used only by the fragment fallback."""
    ydl_opts = _ydl_opts({
        "format": "299+bestaudio/bestvideo[height<=1080][vcodec^=avc]+bestaudio/best[height<=1080]",
    })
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

        def _best(cands: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
            """Prefer PoToken-free client URLs, then keep yt-dlp's order."""
            if not cands:
                return None
            for c in cands:
                if _pot_free(c.get("url")):
                    return c
            return cands[0]

        video_fmt = audio_fmt = None
        # Prefer itag 299 video, then any AVC video <=1080p.
        cands = [f for f in formats
                 if f.get("vcodec") not in (None, "none") and f.get("acodec") == "none"
                 and f.get("format_id") == "299"]
        video_fmt = _best(cands)
        if not video_fmt:
            cands = [f for f in formats
                     if (f.get("vcodec") or "").startswith("avc")
                     and f.get("acodec") == "none" and (f.get("height") or 0) <= 1080]
            # Highest resolution first, PoToken-free first within it.
            cands.sort(key=lambda f: (-(f.get("height") or 0), not _pot_free(f.get("url"))))
            video_fmt = cands[0] if cands else None
        audio_cands = [f for f in formats
                       if f.get("acodec") not in (None, "none") and f.get("vcodec") == "none"]
        audio_fmt = _best(audio_cands)
        if not video_fmt or not audio_fmt:
            # Fallback: let yt-dlp resolve the combined format itself.
            req = info.get("requested_formats") or []
            for fmt in req:
                if fmt.get("vcodec") not in (None, "none") and not video_fmt:
                    video_fmt = fmt
                if fmt.get("acodec") not in (None, "none") and not audio_fmt:
                    audio_fmt = fmt
        if not video_fmt or not audio_fmt:
            # Last resort: a progressive (combined video+audio) format,
            # e.g. itag 18, the only stream some clients offer. Use the
            # same URL for both inputs; ffmpeg opens it twice.
            combined = [f for f in formats
                        if f.get("vcodec") not in (None, "none")
                        and f.get("acodec") not in (None, "none")]
            combined.sort(key=lambda f: (-(f.get("height") or 0),))
            if combined:
                if not video_fmt:
                    video_fmt = combined[0]
                if not audio_fmt:
                    audio_fmt = combined[0]
        if not video_fmt:
            raise RuntimeError("Could not resolve a video stream URL for this video.")
        if not audio_fmt:
            raise RuntimeError("Could not resolve an audio stream URL for this video.")

        # Fragment-capable formats (manifest-derived, timed DASH
        # fragments) for the fragment fallback. These are often DIFFERENT
        # entries from the direct-URL formats above: the direct-URL itag
        # 299 from the player response carries no fragments at all.
        def _frag_fmt(is_video: bool) -> Optional[Dict[str, Any]]:
            pool = []
            for f in formats:
                if is_video:
                    if f.get("vcodec") in (None, "none") or f.get("acodec") != "none":
                        continue
                    if not ((f.get("format_id") == "299") or
                            ((f.get("vcodec") or "").startswith("avc") and (f.get("height") or 0) <= 1080)):
                        continue
                else:
                    if f.get("acodec") in (None, "none") or f.get("vcodec") != "none":
                        continue
                if _has_timed_fragments(f):
                    pool.append(f)
            if not pool:
                return None
            # Prefer the same itag as the primary format, then PoToken-free.
            primary_id = (video_fmt if is_video else audio_fmt).get("format_id")
            same = [f for f in pool if f.get("format_id") == primary_id]
            return _best(same) or _best(pool)

        return {
            "video_url": video_fmt["url"],
            "audio_url": audio_fmt["url"],
            "video_fmt": video_fmt,
            "audio_fmt": audio_fmt,
            "video_fmt_frag": _frag_fmt(True),
            "audio_fmt_frag": _frag_fmt(False),
        }


def _clean_stderr(stderr: str) -> str:
    """ffmpeg echoes the signed stream URL in its errors; never log it.
    Redact any URL, keep only the short reason (e.g. 'Server returned
    403 Forbidden')."""
    clean = re.sub(r"https?://\S+", "<stream-url>", stderr or "")
    return clean.strip()[-500:]


def _headers_arg(headers: Optional[Dict[str, str]]) -> List[str]:
    """Format a headers dict for ffmpeg's -headers option (one
    'Key: Value\\r\\n' line per header). These are the same headers yt-dlp
    itself would send for this format, so the request looks identical to
    yt-dlp's own download."""
    if not headers:
        return []
    text = "".join(
        f"{k}: {v}\r\n" for k, v in headers.items() if isinstance(v, str)
    )
    return ["-headers", text] if text else []


def fetch_range(
    video_url: str,
    audio_url: str,
    start: float,
    end: float,
    out_path: Path,
    pad: float = 2.0,
    headers: Optional[Tuple[Optional[Dict[str, str]], Optional[Dict[str, str]]]] = None,
) -> Path:
    """Fetch ONLY [start, end] (+pad each side) from the stream URLs,
    stream-copy (no re-encode). Returns the range file path."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dur = end - start
    fetch_start = max(start - pad, 0.0)
    video_headers, audio_headers = headers or (None, None)
    cmd = [
        settings.ffmpeg_binary, "-y", "-v", "error",
        "-ss", f"{fetch_start:.2f}",
        *_headers_arg(video_headers), "-i", video_url,
        "-ss", f"{fetch_start:.2f}",
        *_headers_arg(audio_headers), "-i", audio_url,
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


def _http_get_bytes(url: str, headers: Optional[Dict[str, str]], timeout: int = 120) -> bytes:
    """GET a URL with plain Python urllib — the same HTTP stack yt-dlp
    uses for extraction, so it behaves like yt-dlp's own download, not
    like ffmpeg's separate HTTP client. Retries a few times. Never puts
    the URL in the error message (it is a signed URL)."""
    hdrs = dict(headers or {})
    hdrs.setdefault("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
    last_err = None
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(url, headers=hdrs, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = e
            if attempt < 3:
                time.sleep(2 * attempt)
    raise RuntimeError(f"fragment download failed: {last_err}")


def _fragment_url(fragment: Dict[str, Any], fmt: Dict[str, Any]) -> str:
    """A DASH fragment has 'url', or 'path' resolved against the format's
    fragment_base_url."""
    if fragment.get("url"):
        return fragment["url"]
    base = fmt.get("fragment_base_url") or ""
    return urllib.parse.urljoin(base, fragment.get("path") or "")


def _select_fragments(
    fragments: List[Dict[str, Any]], fetch_start: float, fetch_end: float
) -> Tuple[Optional[str], List[Tuple[Dict[str, Any], float]], float]:
    """Pick the DASH fragments covering [fetch_start, fetch_end].

    yt-dlp's DASH formats list the initialization segment FIRST (a URL
    with no duration), then media segments in time order, each with a
    'duration' in seconds. Returns (init_url, [(fragment, seg_start)],
    first_media_start). Raises if the fragments carry no timing info."""
    frags = fragments() if callable(fragments) else list(fragments or [])
    init_url = None
    media: List[Dict[str, Any]] = []
    for f in frags:
        if f.get("duration") is None and init_url is None and not media:
            init_url = f.get("url") or f.get("path")
            continue
        media.append(f)
    if not media or any(f.get("duration") is None for f in media):
        raise RuntimeError("DASH fragments carry no timing info, cannot select by time.")
    selected: List[Tuple[Dict[str, Any], float]] = []
    first_start = fetch_start
    t = 0.0
    for f in media:
        dur = float(f["duration"])
        if t + dur > fetch_start and t < fetch_end:
            if not selected:
                first_start = t
            selected.append((f, t))
        t += dur
    if not selected:
        raise RuntimeError("No DASH fragments cover the requested time range.")
    return init_url, selected, first_start


def _download_fragments(
    fmt: Dict[str, Any], fetch_start: float, fetch_end: float, out_path: Path
) -> float:
    """Download the DASH fragments for one format covering [fetch_start,
    fetch_end] and concatenate init + media segments into out_path.
    Returns the start time of the first media fragment downloaded, so the
    caller can seek to fetch_start inside the concatenated file."""
    fragments = fmt.get("fragments")
    if not fragments:
        raise RuntimeError("No DASH fragments available for this format.")
    init_url, selected, first_start = _select_fragments(fragments, fetch_start, fetch_end)
    if not init_url:
        raise RuntimeError("DASH format has no initialization segment.")
    if init_url.startswith("http"):
        init_full = init_url
    else:
        init_full = urllib.parse.urljoin(fmt.get("fragment_base_url") or "", init_url)
    headers = fmt.get("http_headers") or {}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "wb") as fh:
        fh.write(_http_get_bytes(init_full, headers))
        for frag, _seg_start in selected:
            fh.write(_http_get_bytes(_fragment_url(frag, fmt), headers))
    if out_path.stat().st_size < 1000:
        raise RuntimeError("Fragment download produced no usable data.")
    return first_start


def fetch_range_fragments(
    video_fmt: Dict[str, Any],
    audio_fmt: Dict[str, Any],
    start: float,
    end: float,
    out_path: Path,
    pad: float = 2.0,
) -> Path:
    """Fetch ONLY [start, end] (+pad) by downloading the DASH fragments
    for that time window through yt-dlp's own HTTP stack (plain GETs, no
    Range header, same headers as yt-dlp's download), then cutting the
    exact window locally with ffmpeg. Used when ffmpeg cannot open the
    stream URLs directly (403 even after a refresh). Only the fragments
    in the window are fetched — never the whole video."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dur = end - start
    fetch_start = max(start - pad, 0.0)
    fetch_end = fetch_start + dur + 2 * pad
    v_tmp = out_path.with_name(out_path.stem + "_v.frag")
    a_tmp = out_path.with_name(out_path.stem + "_a.frag")
    try:
        v_first = _download_fragments(video_fmt, fetch_start, fetch_end, v_tmp)
        a_first = _download_fragments(audio_fmt, fetch_start, fetch_end, a_tmp)
        cmd = [
            settings.ffmpeg_binary, "-y", "-v", "error",
            "-ss", f"{fetch_start - v_first:.2f}", "-i", str(v_tmp),
            "-ss", f"{fetch_start - a_first:.2f}", "-i", str(a_tmp),
            "-t", f"{dur + 2 * pad:.2f}",
            "-map", "0:v", "-map", "1:a",
            "-c", "copy", str(out_path),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f"local fragment merge failed: {_clean_stderr(r.stderr)}")
    finally:
        for tmp in (v_tmp, a_tmp):
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    if not out_path.exists() or out_path.stat().st_size < 1000:
        raise RuntimeError(f"Fragment fetch produced no usable file for {start:.1f}-{end:.1f}s.")
    return out_path


def _probe_remote_size(url: str, headers: Optional[Dict[str, str]]) -> Tuple[int, str]:
    """Learn a remote file's total size (and content type) with a 1-byte
    Range probe, so the proxy can advertise a correct Content-Length
    without downloading anything. Never puts the URL in the error."""
    hdrs = dict(headers or {})
    hdrs.setdefault("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
    hdrs["Range"] = "bytes=0-0"
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            ctype = resp.headers.get("Content-Type", "video/mp4")
            crange = resp.headers.get("Content-Range", "")
            if "/" in crange:
                return int(crange.rsplit("/", 1)[1]), ctype
            length = resp.headers.get("Content-Length")
            if length:
                return int(length), ctype
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError):
        pass
    # Fallback: a HEAD request for Content-Length.
    req = urllib.request.Request(url, headers={k: v for k, v in hdrs.items() if k != "Range"}, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            length = resp.headers.get("Content-Length")
            if length:
                return int(length), resp.headers.get("Content-Type", "video/mp4")
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError):
        pass
    raise RuntimeError("could not learn the remote file size (no Content-Length)")


class _RangeProxyHandler(http.server.BaseHTTPRequestHandler):
    """Serves one remote stream URL from localhost. ffmpeg connects here
    (always reachable), and this handler fetches from YouTube with plain
    Python urllib — the same HTTP stack yt-dlp uses — forwarding ffmpeg's
    Range requests. Only the bytes ffmpeg actually reads are transferred;
    the handler stops the moment ffmpeg closes the connection.
    (self.server is the ThreadingTCPServer holding .routes and
    .bytes_served.)"""

    def log_message(self, *args):
        pass

    def _route(self) -> Optional[Dict[str, Any]]:
        path = urllib.parse.urlparse(self.path).path
        return self.server.routes.get(path)

    def do_HEAD(self):
        route = self._route()
        if route is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", route["content_type"])
        self.send_header("Content-Length", str(route["filesize"]))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()

    def do_GET(self):
        route = self._route()
        if route is None:
            self.send_error(404)
            return
        range_hdr = self.headers.get("Range")
        hdrs = dict(route["headers"] or {})
        hdrs.setdefault("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
        if range_hdr:
            hdrs["Range"] = range_hdr
        req = urllib.request.Request(route["url"], headers=hdrs, method="GET")
        try:
            resp = urllib.request.urlopen(req, timeout=120)
        except urllib.error.HTTPError as e:
            # Forward the upstream error status (e.g. 403) as-is.
            body = b""
            try:
                body = e.read()
            except Exception:
                pass
            self.send_response(e.code)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            self.send_error(502, f"upstream fetch failed: {e}")
            return
        try:
            status = resp.status
            self.send_response(status)
            self.send_header("Content-Type", resp.headers.get("Content-Type", route["content_type"]))
            if status == 206:
                self.send_header("Content-Range", resp.headers.get("Content-Range", ""))
                self.send_header("Content-Length", resp.headers.get("Content-Length", "0"))
            else:
                # Plain GET: advertise the full size, stream lazily and
                # stop as soon as ffmpeg disconnects.
                self.send_header("Content-Length", str(route["filesize"]))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                self.server.bytes_served += len(chunk)
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
        finally:
            try:
                resp.close()
            except Exception:
                pass


class _RangeProxy:
    """A tiny localhost HTTP server that re-serves remote stream URLs.
    Used only as a fetch transport: ffmpeg talks to localhost (which it
    can always open), and the proxy fetches from YouTube with urllib."""

    def __init__(self, routes: Dict[str, Dict[str, Any]]):
        self.routes = routes
        for route in routes.values():
            size, ctype = _probe_remote_size(route["url"], route.get("headers"))
            route["filesize"] = size
            route["content_type"] = ctype
        self._httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _RangeProxyHandler)
        self._httpd.daemon_threads = True
        self._httpd.routes = routes  # type: ignore
        self._httpd.bytes_served = 0  # type: ignore
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self.port = self._httpd.server_address[1]

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()
        self._httpd.server_close()
        return False

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    @property
    def served(self) -> int:
        # Bytes the handler actually read from upstream.
        return self._httpd.bytes_served  # type: ignore


def fetch_range_proxy(
    video_url: str,
    audio_url: str,
    start: float,
    end: float,
    out_path: Path,
    pad: float = 2.0,
    headers: Optional[Tuple[Optional[Dict[str, str]], Optional[Dict[str, str]]]] = None,
) -> Path:
    """Fetch ONLY [start, end] (+pad) by letting ffmpeg read the streams
    through a localhost proxy. ffmpeg opens localhost (never 403), and
    the proxy fetches the real bytes from YouTube with urllib — the same
    HTTP stack yt-dlp itself uses, with the format's headers. Only the
    bytes ffmpeg reads (header + the range) cross the network."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dur = end - start
    fetch_start = max(start - pad, 0.0)
    video_headers, audio_headers = headers or (None, None)
    routes = {
        "/video": {"url": video_url, "headers": video_headers},
        "/audio": {"url": audio_url, "headers": audio_headers},
    }
    with _RangeProxy(routes) as proxy:
        cmd = [
            settings.ffmpeg_binary, "-y", "-v", "error",
            # Keep probing small: the header (moov) is ~100 KB, and a
            # 5 MB default probe per input would pull megabytes ffmpeg
            # never uses from a multi-gigabyte file.
            "-probesize", "1048576", "-analyzeduration", "1000000",
            "-ss", f"{fetch_start:.2f}", "-i", proxy.url("/video"),
            "-ss", f"{fetch_start:.2f}", "-i", proxy.url("/audio"),
            "-t", f"{dur + 2 * pad:.2f}",
            "-map", "0:v", "-map", "1:a",
            "-c", "copy", str(out_path),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(
                f"Proxy range fetch failed for {start:.1f}-{end:.1f}s: {_clean_stderr(r.stderr)}"
            )
    if not out_path.exists() or out_path.stat().st_size < 1000:
        raise RuntimeError(f"Proxy range fetch produced no usable file for {start:.1f}-{end:.1f}s.")
    return out_path


class _UrlStore:
    """Holds the current (video, audio) stream URLs and format dicts and
    refreshes them on demand. YouTube's signed stream URLs go stale
    (ffmpeg gets 403 Forbidden) if too much time passes between resolving
    them and using them, or if the network address changes, so they are
    resolved fresh immediately before the range fetch and refreshed on
    a 403."""

    def __init__(self, url: str):
        self._url = url
        self._lock = threading.Lock()
        self._resolved = get_stream_urls(url)

    def refresh(self) -> None:
        with self._lock:
            self._resolved = get_stream_urls(self._url)

    def pair(self) -> Tuple[str, str]:
        with self._lock:
            return self._resolved["video_url"], self._resolved["audio_url"]

    def formats(self) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        with self._lock:
            return self._resolved["video_fmt"], self._resolved["audio_fmt"]

    def frag_formats(self) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        with self._lock:
            return self._resolved.get("video_fmt_frag"), self._resolved.get("audio_fmt_frag")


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
    range is retried; if ffmpeg still cannot open them, the range is
    fetched as DASH fragments through yt-dlp's own HTTP stack instead;
    as a last resort ffmpeg reads the streams through a localhost proxy
    that fetches the bytes with urllib (yt-dlp's HTTP stack)."""
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    store = _UrlStore(url)

    def _one(m: Dict[str, Any]) -> Path:
        out = DOWNLOADS_DIR / f"{job_id}_range{m['clip_index']}.mp4"
        video_url, audio_url = store.pair()
        video_fmt, audio_fmt = store.formats()
        headers = (video_fmt.get("http_headers"), audio_fmt.get("http_headers"))
        try:
            return fetch_range(video_url, audio_url, m["start_time"], m["end_time"], out, headers=headers)
        except RuntimeError as e:
            if "403" not in str(e) and "Forbidden" not in str(e):
                raise
            store.refresh()
            video_url, audio_url = store.pair()
            video_fmt, audio_fmt = store.formats()
            headers = (video_fmt.get("http_headers"), audio_fmt.get("http_headers"))
            try:
                return fetch_range(video_url, audio_url, m["start_time"], m["end_time"], out, headers=headers)
            except RuntimeError as e2:
                # ffmpeg still cannot open the stream (403 or anything
                # else): try the DASH fragments through yt-dlp's own
                # HTTP stack, then a localhost proxy that fetches the
                # bytes with urllib while ffmpeg reads from localhost.
                # Use the fragment-capable (manifest-derived) formats
                # when there are any; the direct-URL formats usually
                # carry no fragments at all.
                vf, af = store.frag_formats()
                try:
                    return fetch_range_fragments(
                        vf or video_fmt, af or audio_fmt,
                        m["start_time"], m["end_time"], out)
                except RuntimeError as e3:
                    try:
                        return fetch_range_proxy(
                            video_url, audio_url,
                            m["start_time"], m["end_time"], out, headers=headers)
                    except RuntimeError as e4:
                        raise RuntimeError(
                            f"Range fetch failed for {m['start_time']:.1f}-{m['end_time']:.1f}s: "
                            "YouTube refused the stream (403) even after refreshing the links, "
                            f"the fragment download failed ({e3}), and the proxy fetch failed ({e4}). "
                            "YouTube is refusing downloads from this machine even though the video "
                            "is public. Check the server log for the '[cookies]' line: if it says "
                            "no cookies were found, export your YouTube cookies with the 'Get "
                            "cookies.txt LOCALLY' browser extension, save the file as cookies.txt "
                            "in the ClipFlow folder, and retry. Otherwise try a VPN / different "
                            "network, then retry the job."
                        ) from e4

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
