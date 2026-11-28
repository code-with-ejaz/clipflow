"""
ClipFlow - Input Manager & Media Retriever
Validates video sources and fetches YouTube metadata, subtitles and
stream URLs WITHOUT downloading the full video. Local uploads are still
saved to disk as before.
"""

import re
import shutil
from pathlib import Path
from typing import Dict, Any, Optional, Tuple

import yt_dlp

from backend.config import DOWNLOADS_DIR, SUBTITLES_DIR
from backend.metadata_analyzer import MetadataAnalyzer
from backend import nodownload

YOUTUBE_REGEX = re.compile(
    r'^(https?://)?(www\.|m\.)?(youtube\.com/watch\?v=|youtu\.be/|youtube\.com/shorts/)([a-zA-Z0-9_-]{11})'
)

class InputManager:
    @staticmethod
    def is_valid_youtube_url(url: str) -> bool:
        if not url:
            return False
        return bool(YOUTUBE_REGEX.match(url.strip()))

    @staticmethod
    def check_disk_space(required_mb: int = 500) -> bool:
        """Verifies sufficient disk storage is available on target drive."""
        try:
            total, used, free = shutil.disk_usage(str(DOWNLOADS_DIR))
            free_mb = free / (1024 * 1024)
            return free_mb >= required_mb
        except Exception:
            return True

    @staticmethod
    def fetch_youtube_nodownload(url: str, job_id: str, language: str = "auto") -> Dict[str, Any]:
        """No-download YouTube fetch: metadata + subtitles only.

        Returns {"metadata", "words", "vtt_path", "video_url", "audio_url"}.
        Raises a clear error when the video has no usable captions.
        No full video file is ever downloaded by this path.
        """
        result = nodownload.fetch_metadata_and_subs(url, job_id, language=language)
        resolved = nodownload.get_stream_urls(url)
        result["video_url"] = resolved["video_url"]
        result["audio_url"] = resolved["audio_url"]
        return result

    @staticmethod
    def retrieve_youtube_media(url: str, job_id: str, progress_callback=None) -> Tuple[Path, Dict[str, Any]]:
        """Backwards-compatible entry point, now no-download.

        Returns (vtt_path, metadata) instead of a downloaded video file.
        NOTE: the stream URLs from fetch_youtube_nodownload are only a
        snapshot — signed YouTube URLs go stale, so the range fetch
        resolves fresh URLs itself immediately before fetching (see
        nodownload.fetch_ranges_parallel). Do not reuse old URLs for ranges.
        Kept so existing call sites keep working; the full-download
        implementation has been removed.
        """
        result = InputManager.fetch_youtube_nodownload(url, job_id)
        if progress_callback:
            progress_callback(100.0, "Metadata and subtitles fetched (no full download).")
        return result["vtt_path"], result["metadata"]

    @staticmethod
    def handle_local_upload(file_obj, filename: str, job_id: str) -> Tuple[Path, Dict[str, Any]]:
        """
        Saves uploaded file stream to disk and extracts technical metadata.
        Uses chunk-based streaming to prevent memory exhaustion on long podcasts.
        """
        if not InputManager.check_disk_space():
            raise RuntimeError("Insufficient disk space to store uploaded media file.")

        ext = Path(filename).suffix.lower()
        if ext not in [".mp4", ".mov", ".mkv", ".webm", ".avi", ".ts", ".flv"]:
            raise ValueError(f"Unsupported video file format '{ext}'. Supported: MP4, MOV, MKV, WEBM, AVI, TS")

        safe_filename = f"{job_id}_{Path(filename).stem[:40]}{ext}"
        destination = DOWNLOADS_DIR / safe_filename

        with open(destination, "wb") as buffer:
            while chunk := file_obj.read(1024 * 1024 * 4):  # 4MB chunks
                buffer.write(chunk)

        # Inspect stream metadata
        metadata = MetadataAnalyzer.probe_media(destination)
        if not metadata["has_video"]:
            destination.unlink(missing_ok=True)
            raise ValueError("Uploaded file does not contain a valid video stream.")

        metadata["title"] = Path(filename).stem
        metadata["channel"] = "Local User"
        return destination, metadata
