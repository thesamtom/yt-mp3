"""A small Windows downloader for YouTube audio you own or may download."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import importlib
import importlib.metadata
import importlib.util
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from itertools import islice
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    import tkinter as tk
    from tkinter import messagebox, ttk
except ImportError:
    tk = None

TITLE = "YouTube to MP3 Downloader"
LOG = logging.getLogger("youtube_downloader")
DEFAULT_MIX_LIMIT = 25
APP_DIR = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData/Local") / "YouTubeToMP3"
PACKAGES = APP_DIR / f"py{sys.version_info.major}{sys.version_info.minor}"
FFMPEG_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
WATCH = "https://www.youtube.com/watch?v="
PLAYLIST = "https://www.youtube.com/playlist?list="
VIDEO_ID = re.compile(r"[\w-]{11}", re.ASCII)
RESERVED = re.compile(r"(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", re.IGNORECASE)
RATE_LIMIT = re.compile(r"\b429\b|too many requests|rate[ -]limit(?:ed|ing)?\b", re.IGNORECASE)
RESTRICTED = {"private", "subscriber_only", "premium_only", "needs_auth"}


def parse_url(text: str) -> tuple[str | None, str | None]:
    """Return IDs only. Always build fresh YouTube URLs from the validated IDs."""
    text = text.strip()
    if not text:
        raise ValueError("Paste a YouTube video or playlist link first.")
    invalid = ValueError("Enter a valid YouTube video or playlist URL.")
    if any(c.isspace() or ord(c) < 32 for c in text):
        raise invalid
    try:
        url = urlsplit(text if "://" in text else "https://" + text)
        query = parse_qs(url.query, keep_blank_values=True, max_num_fields=80)
    except ValueError:
        raise invalid from None
    host = url.netloc.lower()
    if url.scheme not in ("http", "https") or any(len(query.get(k, [])) > 1 for k in ("v", "list")):
        raise invalid
    path = url.path.rstrip("/")
    playlist = query.get("list", [None])[0]
    video = None
    if host in ("youtu.be", "www.youtu.be"):
        video = path.removeprefix("/")
    elif host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
        if path in ("/watch", "/playlist"):
            video = query.get("v", [None])[0]
            if not playlist and (path == "/playlist" or not video):
                raise invalid
        elif re.fullmatch(r"/(shorts|live|embed)/[^/]+", path):
            video = path.split("/")[-1]
        else:
            raise invalid
    else:
        raise invalid
    if video is not None and not VIDEO_ID.fullmatch(video):
        raise invalid
    if playlist is not None and not re.fullmatch(r"[\w-]{2,150}", playlist, re.ASCII):
        raise invalid
    return video, playlist


def source_kind(playlist: str | None) -> str:
    if not playlist:
        return "video"
    return "mix" if playlist.startswith("RD") else "playlist"


def mix_url(video: str | None, playlist: str) -> str:
    """Mix share links can encode the starting video in the list ID itself."""
    if not video:
        seed = re.fullmatch(r"RD(?:AMVM|MM)?([\w-]{11})", playlist, re.ASCII)
        if not seed:
            raise ValueError(
                "This Mix link has no starting video. Open the Mix on YouTube and paste "
                "the full watch URL containing both v= and list=."
            )
        video = seed[1]
    if playlist == "RD":
        playlist += video
    return f"{WATCH}{video}&list={playlist}&start_radio=1"


def downloads_dir() -> Path:
    """Ask the shell for FOLDERID_Downloads, including redirected folders."""
    if os.name != "nt":
        return Path.home() / "Downloads"
    guid = uuid.UUID("374DE290-123F-4565-9164-39C4925E467B")
    path = ctypes.c_wchar_p()
    try:
        # KF_FLAG_DONT_VERIFY also returns the path when it needs creating.
        result = ctypes.windll.shell32.SHGetKnownFolderPath(
            guid.bytes_le, 0x4000, None, ctypes.byref(path)
        )
        if result == 0 and path.value:
            return Path(path.value)
    finally:
        ctypes.windll.ole32.CoTaskMemFree(path)
    import winreg

    key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as folders:
        value = winreg.QueryValueEx(folders, "{" + str(guid) + "}")[0]
        return Path(os.path.expandvars(value))


def units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def truncate_name(text: str, limit: int) -> str:
    return text.encode("utf-16-le")[: limit * 2].decode("utf-16-le", "ignore").rstrip(". ")


def safe_name(title: str, limit: int = 251) -> str:
    """Keep Unicode and count Windows path lengths in UTF-16 code units."""
    if limit < 1:
        raise ValueError("The Downloads path is too long for this filename.")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title or "").strip().rstrip(". ")
    name = truncate_name(name, limit)
    if not name:
        raise ValueError("The title has no usable filename characters.")
    if RESERVED.fullmatch(name.partition(".")[0].rstrip()):
        name = truncate_name("_" + name, limit)
    return name


class Stopped(Exception):
    """The window is closing."""


def check_stop(stop: threading.Event) -> None:
    if stop.is_set():
        raise Stopped


def error_hint(exc: Exception, text: str) -> str:
    lower = text.lower()
    if getattr(exc, "errno", None) == errno.ENOSPC or any(
        s in lower for s in ("no space left", "not enough space", "disk full", "winerror 112")
    ):
        return "There isn't enough disk space. Free some space and try again."
    if isinstance(exc, PermissionError) or "permission denied" in lower or "access is denied" in lower:
        return "Access denied. Check folder permissions and close any file in use."
    if RATE_LIMIT.search(text):
        return "YouTube is limiting requests. Please try again later."
    if "bytes, expected" in lower:
        return "The audio download was interrupted. Retry the track."
    if "private video" in lower or "private playlist" in lower:
        return "This video or playlist is private."
    if any(t in lower for t in ("sign in", "login required", "403: forbidden", "drm")):
        return "This content requires sign-in or has restricted access."
    if "requested format is not available" in lower:
        return "No accessible audio-only stream is available."
    if any(t in lower for t in ("video unavailable", "not available", "has been removed")):
        return "This video or playlist is unavailable."
    if isinstance(exc, (ConnectionError, TimeoutError, urllib.error.URLError)) or any(
        s in lower for s in ("timed out", "getaddrinfo", "network is unreachable", "connection reset",
                             "unable to download", "failed to establish", "name resolution")
    ):
        return "Couldn't connect. Check your internet connection and try again."
    return ""


def explain(exc: Exception) -> str:
    """Keep the extractor's reason visible, including wrapped or unfamiliar errors."""
    reasons = []
    cause = exc
    for _ in range(5):
        text = re.sub(r"\x1b\[[0-9;]*m", "", str(cause))
        text = " ".join(text.split()).removeprefix("ERROR:").strip()
        if text and not any(text in previous for previous in reasons):
            reasons.append(text)
        info = getattr(cause, "exc_info", None)
        cause = cause.__cause__ or (info and info[1]) or getattr(cause, "cause", None)
        if not isinstance(cause, BaseException):
            break
    detail = " — ".join(reasons) or type(exc).__name__
    hint = error_hint(exc, detail)
    if len(detail) > 800:
        detail = detail[:480] + " … " + detail[-300:]
    return f"{hint}\n{detail}" if hint and hint != detail else detail


def run_tool(args: list, stop: threading.Event, failure: str, timeout: int = 60) -> str:
    """Run a helper without a console window and reap it on cancellation."""
    check_stop(stop)
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as proc:
        try:
            while True:
                check_stop(stop)
                if time.monotonic() > deadline:
                    raise RuntimeError(f"{failure} The operation timed out.")
                try:
                    output, errors = proc.communicate(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
    if proc.returncode:
        detail = errors.decode("utf-8", "replace").strip()
        detail = detail or output.decode("utf-8", "replace").strip() or "No error text was returned."
        LOG.error("%s exited with code %s\n%s", Path(args[0]).name, proc.returncode, detail)
        raise RuntimeError(f"{failure} {detail[-600:]}")
    return output.decode("utf-8", "replace")


@dataclass(frozen=True)
class Tools:
    ffmpeg: Path
    ffprobe: Path
    javascript: dict


def install_packages(target: Path, package: str, stop: threading.Event) -> None:
    """Install PyPI wheels under LocalAppData. pip checks the index's file hashes."""
    python = [sys.executable, "-B"]
    if not importlib.util.find_spec("pip"):
        run_tool([*python, "-m", "ensurepip", "--user"], stop,
                 "Python's built-in package installer is unavailable.")
    run_tool(
        [*python, "-m", "pip", "--isolated", "--disable-pip-version-check", "install",
         "--index-url", "https://pypi.org/simple", "--only-binary=:all:",
         "--no-warn-script-location", "--upgrade", "--target", target, package],
        stop, f"Couldn't install {package}. Check internet access to PyPI and try again.", 600,
    )
    importlib.invalidate_caches()


def python_packages_ready() -> bool:
    try:
        version = importlib.metadata.version("yt-dlp")
        required = importlib.metadata.requires("yt-dlp") or []
        ejs = importlib.metadata.version("yt-dlp-ejs")
        return (
            tuple(map(int, version.split(".")[:3])) >= (2026, 10, 21)
            and any(r.split(";")[0].strip() == "yt-dlp-ejs==" + ejs for r in required)
            and all(importlib.util.find_spec(p) for p in ("yt_dlp", "yt_dlp_ejs"))
        )
    except (importlib.metadata.PackageNotFoundError, ValueError):
        return False


def find_binary(name: str, folder: Path) -> Path | None:
    local = folder / (name + ".exe")
    if local.is_file():
        return local
    exe = shutil.which(name + ".exe")
    return Path(exe) if exe else None


def find_runtime(stop: threading.Event) -> dict:
    for name, minimum in (("deno", (2, 3)), ("node", (22, 0))):
        exe = find_binary(name, APP_DIR / "runtime/bin")
        if not exe:
            continue
        try:
            version = run_tool([exe, "--version"], stop, "Runtime check failed.", 10)
            match = re.search(r"(\d+)\.(\d+)", version)
            if match and tuple(map(int, match.groups())) >= minimum:
                LOG.info("JavaScript runtime: %s %s (%s)", name, version.splitlines()[0], exe)
                return {name: {"path": str(exe)}}
            LOG.warning("Incompatible %s version at %s: %s", name, exe, version.strip())
        except (OSError, RuntimeError):
            LOG.exception("Could not check %s", exe)
            continue
    return {}


def media_tools(stop: threading.Event) -> tuple[Path, Path] | None:
    ffmpeg = find_binary("ffmpeg", APP_DIR)
    ffprobe = find_binary("ffprobe", APP_DIR)
    if ffmpeg and ffprobe:
        try:
            encoders = run_tool([ffmpeg, "-hide_banner", "-encoders"], stop, "FFmpeg check failed.", 15)
            probe = run_tool([ffprobe, "-version"], stop, "FFprobe check failed.", 15)
            if "libmp3lame" in encoders and "ffprobe version" in probe:
                LOG.info("FFmpeg: %s (libmp3lame available) | %s", ffmpeg, probe.splitlines()[0])
                return ffmpeg, ffprobe
        except (OSError, RuntimeError):
            LOG.exception("FFmpeg or FFprobe validation failed")
    return None


def fetch_ffmpeg(stop: threading.Event, report) -> None:
    """Verify Gyan's entire release ZIP before extracting only the two programs."""
    with tempfile.TemporaryDirectory(dir=APP_DIR) as temp:
        archive = Path(temp) / "tools.zip"
        for attempt in range(3):
            check_stop(stop)
            try:
                report("Checking the FFmpeg release…", 30)
                with urllib.request.urlopen(FFMPEG_URL + ".sha256", timeout=25) as response:
                    expected = response.read(1024).decode("ascii").strip().partition(" ")[0].lower()
                    if not re.fullmatch("[0-9a-f]{64}", expected):
                        raise RuntimeError("The FFmpeg download has no valid published checksum.")
                digest = hashlib.sha256()
                with urllib.request.urlopen(FFMPEG_URL, timeout=35) as response, archive.open("wb") as out:
                    size = int(response.headers.get("Content-Length", 0))
                    while chunk := response.read(256 * 1024):
                        check_stop(stop)
                        digest.update(chunk)
                        out.write(chunk)
                        done = out.tell()
                        report(f"Downloading FFmpeg and FFprobe   ·   {done / 1e6:.1f} MB",
                               30 + (60 * done / size if size else 0))
                if digest.hexdigest() != expected:
                    raise RuntimeError("The FFmpeg checksum didn't match. No files were installed.")
                break
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt == 2:
                    raise
                if stop.wait(2 ** attempt):
                    raise Stopped from None
        report("Installing verified media tools…", 92)
        with zipfile.ZipFile(archive) as bundle:
            for name in ("ffmpeg.exe", "ffprobe.exe"):
                check_stop(stop)
                member = next((n for n in bundle.namelist() if n.endswith("/bin/" + name)), None)
                if not member:
                    raise RuntimeError(f"The FFmpeg release is missing {name}.")
                path = Path(temp) / name
                with bundle.open(member) as source, path.open("wb") as out:
                    shutil.copyfileobj(source, out, 1024 * 1024)
                path.replace(APP_DIR / name)


def setup(stop: threading.Event, report) -> Tools:
    check_stop(stop)
    LOG.info("Python %s (%s)", sys.version.split()[0], sys.executable)
    report("Checking dependencies…", 3)
    APP_DIR.mkdir(parents=True, exist_ok=True)
    if str(PACKAGES) not in sys.path:
        sys.path.insert(0, str(PACKAGES))
    if not python_packages_ready():
        report("Installing yt-dlp and its Python packages…", 10)
        install_packages(PACKAGES, "yt-dlp[default]>=2026.10.21", stop)
        if not python_packages_ready():
            raise RuntimeError("The installed yt-dlp and yt-dlp-ejs versions are incompatible.")
    try:
        importlib.import_module("yt_dlp")
        importlib.import_module("yt_dlp_ejs")
    except ImportError as exc:
        raise RuntimeError("Python couldn't load yt-dlp. Please retry setup.") from exc
    LOG.info("yt-dlp %s | yt-dlp-ejs %s", importlib.metadata.version("yt-dlp"),
             importlib.metadata.version("yt-dlp-ejs"))
    report("Checking the JavaScript runtime…", 20)
    js = find_runtime(stop)
    if not js:
        report("Installing Deno for yt-dlp…", 24)
        install_packages(APP_DIR / "runtime", "deno>=2.9.8", stop)
        js = find_runtime(stop)
        if not js:
            raise RuntimeError("The JavaScript runtime could not start.")
    programs = media_tools(stop)
    if not programs:
        fetch_ffmpeg(stop, report)
        programs = media_tools(stop)
        if not programs:
            raise RuntimeError("The downloaded media tools couldn't run on this Windows installation.")
    report("Ready", 100)
    return Tools(*programs, js)


def probe_mp3(path: Path, tools: Tools, stop: threading.Event, duration=None) -> dict:
    """Check real MP3 packets, since a truncated file may still have a duration header."""
    failure = "The MP3 is incomplete or invalid."
    raw = run_tool(
        [tools.ffprobe, "-v", "error", "-protocol_whitelist", "file", "-select_streams", "a:0",
         "-count_packets", "-show_entries",
         "stream=codec_name,sample_rate,nb_read_packets:format_tags=title,artist,youtube_id",
         "-of", "json", path],
        stop, failure, 180,
    )
    data = json.loads(raw)
    streams = data.get("streams") or []
    if not streams or streams[0].get("codec_name") != "mp3":
        raise RuntimeError(failure)
    stream = streams[0]
    rate = int(stream.get("sample_rate") or 0)
    packets = int(stream.get("nb_read_packets") or 0)
    if not rate or not packets:
        raise RuntimeError(failure)
    seconds = packets * (1152 if rate >= 32000 else 576) / rate
    if duration and abs(seconds - duration) > max(2.0, duration * 0.01):
        raise RuntimeError("The MP3 duration doesn't match the video.")
    return data.get("format", {}).get("tags", {})


def convert(source: Path, target: Path, info: dict, tools: Tools, stop: threading.Event) -> None:
    staged = source.parent / "encoded.mp3"
    artist = info.get("artist") or info.get("uploader") or info.get("channel") or ""
    command = [
        tools.ffmpeg, "-nostdin", "-v", "error", "-xerror", "-n", "-protocol_whitelist", "file",
        "-i", source, "-map", "0:a:0", "-vn", "-map_metadata", "-1",
        # Preserve compatible sample rates. Lower MPEG-2 rates cap MP3 at 160 kbps.
        "-af", "aformat=sample_rates=48000|44100|32000",
        "-c:a", "libmp3lame", "-b:a", "192k", "-id3v2_version", "3",
        "-metadata", "title=" + info["title"], "-metadata", "artist=" + artist,
        "-metadata", "youtube_id=" + info["id"], staged,
    ]
    run_tool(command, stop, "FFmpeg couldn't convert the audio. Please retry the track.", 7200)
    probe_mp3(staged, tools, stop, info.get("duration"))
    check_stop(stop)
    try:
        # Both files are on the same volume. Windows rename never replaces a destination.
        if os.name == "nt":
            staged.rename(target)
        else:
            os.link(staged, target)
    except FileExistsError as exc:
        raise RuntimeError(f'Filename collision. "{target.name}" already exists.') from exc


def retry_details(error: Exception) -> tuple[bool, float] | None:
    """Recognize temporary failures, including errors wrapped by yt-dlp."""
    status, retry_after = None, None
    cause = error
    for _ in range(8):
        status = getattr(cause, "status", None) or getattr(cause, "code", None)
        if isinstance(status, int) and status >= 400:
            response = getattr(cause, "response", None) or cause
            retry_after = (getattr(response, "headers", None) or {}).get("Retry-After")
            break
        info = getattr(cause, "exc_info", None)
        cause = (info and info[1]) or getattr(cause, "cause", None) or cause.__context__
        if not isinstance(cause, BaseException):
            break
    text = str(error).lower()
    limited = status == 429 or bool(RATE_LIMIT.search(text))
    temporary = limited or status in (408, 500, 502, 503, 504) or isinstance(
        error, (TimeoutError, ConnectionError)
    ) or any(term in text for term in (
        "timed out", "connection reset", "temporarily unavailable", "getaddrinfo failed",
        "network is unreachable", "remote end closed", "incomplete read", "bytes read", "bytes, expected",
        "unable to connect", "connection refused", "connection aborted", "http error 50",
        "http error 408", "name resolution", "connection broken", "connection timed out",
    ))
    if not temporary:
        return None
    delay = 0.0
    if retry_after:
        try:
            delay = float(retry_after)
        except ValueError:
            with suppress(ValueError, TypeError, OverflowError):
                delay = parsedate_to_datetime(retry_after).timestamp() - time.time()
    return limited, max(0.0, delay)


@dataclass
class Results:
    folder: Path
    saved: int = 0
    skipped: int = 0
    failed: int = 0
    details: list[str] = field(default_factory=list)

    @property
    def completed(self) -> int:
        return self.saved + self.skipped + self.failed


class DownloadJob:
    """One job owns its concurrency limits, filename reservations and results."""

    def __init__(self, tools: Tools, folder: Path, parallel: int, stop: threading.Event, events,
                 mix_limit: int = DEFAULT_MIX_LIMIT):
        self.tools = tools
        self.result = Results(folder)
        self.limit = parallel
        self.mix_limit = mix_limit
        self.stop = stop
        self.events = events
        self.condition = threading.Condition()
        self.pause_until = 0.0
        self.active = 0
        self.converters = threading.Semaphore(2)
        self.claimed: dict[Path, str] = {}

    def send(self, *message):
        self.events.put(message)

    @contextmanager
    def network_slot(self):
        with self.condition:
            while self.active >= self.limit or time.monotonic() < self.pause_until:
                check_stop(self.stop)
                self.condition.wait(0.25)
            check_stop(self.stop)
            self.active += 1
            self.send("active", self.active)
        try:
            yield
        finally:
            with self.condition:
                self.active -= 1
                self.send("active", self.active)
                self.condition.notify_all()

    def network(self, operation):
        for attempt in range(4):
            with self.network_slot():
                try:
                    return operation()
                except Exception as exc:
                    check_stop(self.stop)
                    retry = retry_details(exc)
                    if not retry:
                        raise
                    limited, requested = retry
                    delay = max(requested, (10 if limited else 1) * 2 ** attempt)
                    if limited or requested:
                        with self.condition:
                            if limited:
                                self.limit = max(1, self.limit // 2)
                            self.pause_until = max(self.pause_until, time.monotonic() + delay)
                    if attempt == 3:
                        raise
                    reason = "Server requested a pause" if limited or requested else "Connection interrupted"
                    LOG.warning("%s. Retry %d/3 in %.1f s, limit %d", reason, attempt + 1,
                                delay, self.limit, exc_info=True)
                    self.send("status", f"{reason}. Retrying in {delay:.0f} s.")
            if self.stop.wait(delay):
                raise Stopped


    def downloader(self, **options):
        from yt_dlp import YoutubeDL

        # A separate instance per track prevents any shared yt-dlp state or paths.
        return YoutubeDL({
            "quiet": True, "no_warnings": False, "noprogress": True,
            "geo_bypass": False, "allow_unplayable_formats": False,
            "socket_timeout": 15, "retries": 0, "extractor_retries": 0,
            "fragment_retries": 0, "skip_unavailable_fragments": False,
            "ffmpeg_location": str(self.tools.ffmpeg),
            "js_runtimes": self.tools.javascript,
            "logger": self,
            **options,
        })

    # yt-dlp log callbacks also give us cancellation points during playlist extraction.
    def debug(self, message):
        check_stop(self.stop)
        if not message.startswith("[debug] "):
            LOG.info("%s", message)

    def warning(self, message):
        check_stop(self.stop)
        LOG.warning("%s", message)

    def error(self, message):
        check_stop(self.stop)
        LOG.error("%s", message)

    def read_mix(self, url: str) -> tuple[str, list]:
        """Take a bounded snapshot without asking YouTube for a final playlist length."""
        if not 1 <= self.mix_limit <= sys.maxsize:
            raise ValueError("Enter a positive whole number for Maximum Mix tracks.")
        entries = []
        with self.downloader(noplaylist=False, extract_flat="in_playlist") as ydl:
            # Leave inline entries lazy and detect a single-video fallback before yt-dlp
            # resolves it. Asking for one more item can trigger an entire extra page.
            data = ydl.extract_info(url, download=False, process=False) or {}
            if data.get("availability") in RESTRICTED:
                raise ValueError(f"YouTube marked this Mix as {data['availability'].replace('_', ' ')}.")
            if data.get("entries") is None:
                raise ValueError(
                    "YouTube didn't return a Mix for this link. It may be unavailable without "
                    "sign-in. No video was downloaded."
                )
            try:
                for entry in islice(data["entries"], self.mix_limit):
                    check_stop(self.stop)
                    entries.append(entry)
                    if len(entries) == 1 or len(entries) % 25 == 0:
                        self.send("status", f"Reading Mix  ·  {len(entries)} found, limit {self.mix_limit}")
            except Stopped:
                raise
            except Exception as exc:
                if not entries or retry_details(exc):
                    raise
                LOG.exception("Mix listing stopped after %d entries", len(entries))
                self.result.details.append(f"Mix listing stopped after {len(entries)} entries. {explain(exc)}")
        return data.get("title") or "YouTube Mix", entries

    def playlist(self, playlist_id: str, video: str | None = None) -> list:
        if source_kind(playlist_id) == "mix":
            title, entries = self.read_mix(mix_url(video, playlist_id))
        else:
            with self.downloader(extract_flat="in_playlist") as ydl:
                data = ydl.extract_info(PLAYLIST + playlist_id, download=False) or {}
                title = data.get("title")
                entries = list(data.get("entries") or [])
        if not entries:
            raise ValueError(f"This {source_kind(playlist_id)} is empty or isn't accessible.")
        parent = self.result.folder
        folder = parent / safe_name(title, 190 - units(str(parent)))
        if folder.exists() and not folder.is_dir():
            raise ValueError(f'Cannot create playlist folder. A file named "{folder.name}" exists.')
        folder.mkdir(exist_ok=True)
        if not folder.resolve().is_relative_to(parent.resolve()):
            raise ValueError("The playlist folder points outside Downloads.")
        self.result.folder = folder
        return entries

    def target(self, title: str) -> Path:
        folder = self.result.folder
        return folder / (safe_name(title, 254 - units(str(folder))) + ".mp3")

    def existing(self, path: Path, info: dict) -> str | None:
        if not os.path.lexists(path):
            return None
        conflict = f'Filename collision. "{path.name}"'
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"{conflict} is already in use.")
        try:
            tags = probe_mp3(path, self.tools, self.stop, info.get("duration"))
        except (RuntimeError, ValueError) as exc:
            raise ValueError(f"{conflict} could not be verified. Move it and retry.") from exc
        original = tags.get("youtube_id")
        if original == info["id"]:
            return ""
        if not original and tags.get("title", info["title"]) == info["title"]:
            return f"{conflict} is a valid MP3 with no source ID. Kept the existing file."
        raise ValueError(f"{conflict} belongs to a different track. Move it and retry.")

    def download(self, key: int, request: dict, work: Path):
        last_update = 0.0

        def hook(status):
            nonlocal last_update
            check_stop(self.stop)
            now = time.monotonic()
            if status.get("status") != "downloading" or now - last_update < 0.15:
                return
            last_update = now
            total = status.get("total_bytes") or status.get("total_bytes_estimate")
            fraction = min(1, (status.get("downloaded_bytes") or 0) / total) if total else 0
            self.send("progress", key, 0.9 * fraction, status.get("speed") or 0)

        with self.downloader(
            noplaylist=True, format="bestaudio", progress_hooks=[hook],
            paths={"home": str(work)}, outtmpl="audio.%(ext)s",
            continuedl=True, overwrites=False, fixup="never",
        ) as ydl:
            # Reuse the selected stream on a transfer retry. process_info mutates its
            # input, so keep a clean copy while resuming the same .part file.
            if "media" not in request:
                request["media"] = ydl.extract_info(WATCH + request["id"], download=False)
            info = dict(request["media"] or {})
            check_stop(self.stop)
            if not info or info.get("id") != request["id"]:
                raise ValueError("The requested video is unavailable.")
            if info.get("availability") in RESTRICTED:
                raise ValueError("This video is private or has restricted access.")
            if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
                raise ValueError("This stream hasn't finished yet.")
            if info.get("has_drm") or info.get("vcodec") != "none":
                raise ValueError("No accessible audio-only stream is available.")
            target = self.target(info.get("title"))
            with self.condition:
                owner = self.claimed.setdefault(target, request["id"])
                if owner != request["id"]:
                    raise ValueError(f'Filename collision. Two tracks use "{target.name}".')
            reason = self.existing(target, info)
            if reason is not None:
                self.finish(key, "skipped", reason)
                return None
            self.send("status", "Downloading  ·  " + info["title"])
            # Use the already resolved audio format without re-extracting the video.
            ydl.process_info(info)
            check_stop(self.stop)
            source = Path(info.get("filepath") or ydl.prepare_filename(info))
            if not source.is_file() or source.stat().st_size == 0:
                raise RuntimeError("The audio download did not finish. Please retry.")
            return source, target, info

    def finish(self, key: int, outcome: str, detail: str = ""):
        with self.condition:
            result = self.result
            setattr(result, outcome, getattr(result, outcome) + 1)
            if detail:
                result.details.append(f"{outcome.capitalize()} — {detail}")
                LOG.warning("Item %s %s: %s", key + 1, outcome, detail)
            self.send("complete", key, result.completed)

    def track(self, item):
        key, entry = item
        label = entry.get("title") or f"Track {key + 1}"
        try:
            check_stop(self.stop)
            if entry.get("title"):
                target = self.target(label)
                if target.is_file():
                    # A matching playlist entry can skip even the per-video metadata call.
                    reason = self.existing(target, entry)
                    if reason is not None:
                        self.finish(key, "skipped", reason)
                        return
            with tempfile.TemporaryDirectory(prefix=".yt-", dir=self.result.folder) as tmp:
                request = {"id": entry["id"]}
                audio = self.network(lambda: self.download(key, request, Path(tmp)))
                if audio is None:
                    return
                source, target, info = audio
                self.send("progress", key, 0.9, 0)
                with self.converters:
                    check_stop(self.stop)
                    self.send("status", "Converting  ·  " + info["title"])
                    convert(source, target, info, self.tools, self.stop)
            self.finish(key, "saved")
        except Stopped:
            raise
        except Exception as exc:
            LOG.exception("Track %d failed (%s, %s)", key + 1, entry["id"], label)
            self.finish(key, "failed", f"{label} — {explain(exc)}")

    def run(self, video: str | None, playlist: str | None) -> Results:
        check_stop(self.stop)
        self.result.folder.mkdir(parents=True, exist_ok=True)
        kind = source_kind(playlist)
        LOG.info("Starting %s, video=%s, list=%s, parallel downloads=%d, Mix limit=%s",
                 kind, video, playlist, self.limit, self.mix_limit if kind == "mix" else "n/a")
        if playlist:
            self.send("status", "Reading the Mix…" if kind == "mix" else "Reading the playlist…")
            entries = self.network(lambda: self.playlist(playlist, video))
        else:
            entries = [{"id": video}]
        LOG.info("Found %d entries. Saving to %s", len(entries), self.result.folder)
        self.send("batch", len(entries), self.result.folder)
        seen = set()
        tasks = []
        for key, entry in enumerate(entries):
            check_stop(self.stop)
            if not isinstance(entry, dict):
                self.finish(key, "failed", f"Track {key + 1} is unavailable.")
                continue
            vid = entry.get("id")
            availability = entry.get("availability")
            label = entry.get("title") or f"Track {key + 1}"
            if availability in RESTRICTED or entry.get("has_drm"):
                reason = "DRM-protected" if entry.get("has_drm") else availability.replace("_", " ")
                self.finish(key, "failed", f"{label} — {reason}.")
            elif not isinstance(vid, str) or not VIDEO_ID.fullmatch(vid):
                self.finish(key, "failed", f"{label} — YouTube returned no usable video ID.")
            elif vid in seen:
                self.finish(key, "skipped")
            else:
                seen.add(vid)
                tasks.append((key, entry))
        if tasks:
            self.send("status", "Getting audio information…")
            if len(tasks) == 1:
                self.track(tasks[0])
            else:
                # Two extra slots allow encoding while all network slots stay busy.
                workers = min(len(tasks), self.limit + 2)
                pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="track")
                try:
                    for _ in pool.map(self.track, tasks):
                        check_stop(self.stop)
                finally:
                    pool.shutdown(wait=True, cancel_futures=True)
        check_stop(self.stop)
        LOG.info("Finished %s: %d downloaded, %d skipped, %d failed",
                 kind, self.result.saved, self.result.skipped, self.result.failed)
        return self.result


# Only the main thread touches Tk. Workers post small messages to App.events.
class App:
    ink = "#191d26"
    muted = "#5e6879"
    accent = "#cf2436"

    def __init__(self, root: tk.Tk):
        self.root = root
        root.withdraw()
        root.title(TITLE)
        root.configure(bg="white")
        root.resizable(False, False)
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.closing = False
        self.busy = False
        self.tools = None
        self.folder = None
        self.scale = root.winfo_fpixels("1i") / 96
        self.style()
        self.page = ttk.Frame(root, padding=self.px(28))
        self.page.pack(fill="both", expand=True)
        self.page.columnconfigure(0, weight=1)
        self.heading()
        self.status = tk.StringVar(value="Checking dependencies…")
        self.percent = tk.StringVar(value="0%")
        self.progress_area(3)
        self.size_window(center=True)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(80, self.poll)
        self.start_setup()

    def px(self, value):
        return round(value * self.scale)

    def style(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        border = "#cbd0d9"
        style.configure(".", background="white", foreground=self.ink, font=("Segoe UI", 10))
        style.configure("Heading.TLabel", font=("Segoe UI Semibold", 18))
        style.configure("Label.TLabel", font=("Segoe UI Semibold", 10))
        style.configure("Muted.TLabel", font=("Segoe UI", 9), foreground=self.muted)
        style.configure("TSeparator", background="#e3e6ec")
        style.configure("TButton", font=("Segoe UI Semibold", 10),
                        padding=(self.px(14), self.px(8)), bordercolor=border,
                        lightcolor="white", darkcolor="white", focuscolor=border)
        style.map("TButton", background=[("active", "#f1f3f7")])
        style.configure("Primary.TButton", background=self.accent, foreground="white",
                        bordercolor=self.accent, lightcolor=self.accent, darkcolor=self.accent,
                        focuscolor=self.accent)
        colors = [("disabled", "#e59ba4"), ("pressed", "#a91d2b"), ("active", "#b72030")]
        style.map("Primary.TButton", background=colors, bordercolor=colors,
                  darkcolor=colors, lightcolor=colors, foreground=[("disabled", "white")])
        for widget in ("TEntry", "TCombobox"):
            style.configure(widget, padding=self.px(8), bordercolor=border,
                            fieldbackground="white", lightcolor="white", darkcolor="white")
            style.map(widget, bordercolor=[("focus", "#68758b")],
                      fieldbackground=[("disabled", "#f4f5f7"), ("readonly", "white")])
        style.configure("Horizontal.TProgressbar", troughcolor="#eceff3",
                        background=self.accent, borderwidth=0, thickness=self.px(7),
                        lightcolor=self.accent, darkcolor=self.accent,
                        bordercolor="#eceff3")

    def heading(self):
        row = ttk.Frame(self.page)
        row.grid(row=0, column=0, sticky="ew")
        size = self.px(40)
        mark = tk.PhotoImage(width=size, height=size)
        # A simple play mark also serves as the Windows taskbar icon.
        for y in range(size):
            h = (y + 0.5) / size - 0.5
            margin = 0.5 - (0.25 - h * h) ** 0.5
            mark.put(self.accent, to=(round(size * margin), y, size - round(size * margin), y + 1))
            if abs(h) < 0.22:
                mark.put("white", to=(round(size * 0.38), y,
                                      max(round(size * (0.73 - 1.55 * abs(h))), round(size * 0.38) + 1), y + 1))
        self.root.iconphoto(True, mark)
        self.icon = mark
        ttk.Label(row, image=mark).pack(side="left", padx=(0, self.px(12)))
        ttk.Label(row, text=TITLE, style="Heading.TLabel").pack(side="left")

    def progress_area(self, row):
        frame = ttk.Frame(self.page)
        frame.grid(row=row, column=0, sticky="ew", pady=(self.px(22), 0))
        frame.columnconfigure(0, weight=1)
        self.status_label = ttk.Label(frame, textvariable=self.status, style="Label.TLabel", width=1)
        self.status_label.grid(row=0, column=0, sticky="ew")
        ttk.Label(frame, textvariable=self.percent, style="Label.TLabel").grid(
            row=0, column=1, padx=(self.px(12), 0))
        self.bar = ttk.Progressbar(frame, maximum=100)
        self.bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(self.px(10), 0))

    def controls(self):
        self.note = ttk.Label(self.page, style="Muted.TLabel",
                              text="Only download content you own or have permission to download.")
        self.note.grid(row=1, column=0, sticky="w", pady=(self.px(9), 0))
        form = ttk.Frame(self.page)
        form.grid(row=2, column=0, sticky="ew", pady=(self.px(24), 0))
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="YouTube Video or Playlist URL", style="Label.TLabel").grid(
            row=0, column=0, columnspan=3, sticky="w")
        self.url_text = tk.StringVar()
        self.url = ttk.Entry(form, textvariable=self.url_text, font=("Segoe UI", 11))
        self.url.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(self.px(7), self.px(16)))
        self.url.bind("<Return>", lambda event: self.start_download())
        ttk.Label(form, text="Parallel Downloads", style="Label.TLabel").grid(row=2, column=0)
        self.parallel = ttk.Combobox(form, state="readonly", width=4, values=(1, 2, 4, 8),
                                     font=("Segoe UI", 10))
        self.parallel.set("4")
        self.parallel.grid(row=2, column=1, sticky="w", padx=self.px(12))
        self.button = ttk.Button(form, text="Download", style="Primary.TButton", width=16,
                                 command=self.start_download, cursor="hand2")
        self.button.grid(row=2, column=2, sticky="e")
        self.mix_options = ttk.Frame(form)
        self.mix_options.grid(row=3, column=0, columnspan=3, sticky="w", pady=(self.px(12), 0))
        ttk.Label(self.mix_options, text="Maximum Mix tracks", style="Label.TLabel").pack(side="left")
        self.mix_limit = tk.StringVar(value=str(DEFAULT_MIX_LIMIT))
        self.mix_input = ttk.Entry(self.mix_options, textvariable=self.mix_limit, width=6,
                                   font=("Segoe UI", 10))
        self.mix_input.pack(side="left", padx=self.px(12))
        self.mix_options.grid_remove()
        self.url_text.trace_add("write", self.update_mix_options)
        ttk.Separator(form).grid(row=4, column=0, columnspan=3, sticky="ew", pady=(self.px(22), 0))

        stats = ttk.Frame(self.page)
        stats.grid(row=4, column=0, sticky="ew", pady=(self.px(10), 0))
        self.count = tk.StringVar(value="Completed   0 / 0")
        self.active = tk.StringVar(value="Active   0")
        self.speed = tk.StringVar(value="0.00 MB/s")
        for column, (variable, anchor) in enumerate(
            ((self.count, "w"), (self.active, "center"), (self.speed, "e"))
        ):
            stats.columnconfigure(column, weight=1, uniform="stats")
            ttk.Label(stats, textvariable=variable, style="Muted.TLabel").grid(
                row=0, column=column, sticky=anchor if anchor != "center" else "")
        self.summary = ttk.Label(self.page, style="Label.TLabel")
        self.path = ttk.Label(self.page, style="Muted.TLabel", wraplength=self.px(524))
        self.path.grid(row=7, column=0, sticky="w", pady=(self.px(21), self.px(9)))
        self.path.configure(text=str(self.folder))
        self.open_button = ttk.Button(self.page, text="Open Download Folder",
                                      command=self.open_folder, cursor="hand2")
        self.open_button.grid(row=8, column=0, sticky="ew")
        self.size_window(center=True)
        self.url.focus_set()

    def update_mix_options(self, *_):
        try:
            _, playlist = parse_url(self.url_text.get())
        except ValueError:
            playlist = None
        show = source_kind(playlist) == "mix"
        if show != bool(self.mix_options.grid_info()):
            if show:
                self.mix_options.grid()
            else:
                self.mix_options.grid_remove()
            self.size_window()

    def size_window(self, center=False):
        self.root.update_idletasks()
        width = max(self.px(580), self.root.winfo_reqwidth())
        height = self.root.winfo_reqheight()
        geometry = f"{width}x{height}"
        if center:
            x = (self.root.winfo_screenwidth() - width) // 2
            y = (self.root.winfo_screenheight() - height) // 2
            geometry += f"+{max(0, x)}+{max(0, y)}"
        self.root.geometry(geometry)
        if center:
            self.root.deiconify()


    def launch(self, work, success: str):
        self.busy = True

        def background():
            try:
                self.events.put((success, work()))
            except Stopped:
                LOG.info("Operation stopped by user")
            except Exception as exc:
                LOG.exception("%s failed", "Download" if self.tools else "Setup")
                self.events.put(("error", explain(exc)))

        self.worker = threading.Thread(target=background, name="downloader")
        self.worker.start()

    def start_setup(self):
        def prepare():
            def report(text, value):
                self.events.put(("setup", text, value))

            return setup(self.stop, report), downloads_dir()

        self.launch(prepare, "ready")

    def start_download(self):
        if self.busy or self.closing:
            return
        try:
            video, playlist = parse_url(self.url.get())
        except ValueError as exc:
            messagebox.showerror(TITLE, str(exc), parent=self.root)
            self.url.focus_set()
            return
        if video and playlist:
            mix = source_kind(playlist) == "mix"
            choice = messagebox.askyesnocancel(
                "Video or Mix?" if mix else "Video or playlist?",
                "Download this Mix?" if mix else "Download the entire playlist?",
                detail=("Choose Yes for the Mix up to your track limit or No for just this video."
                        if mix else "Choose Yes for the whole playlist or No for just this video."),
                parent=self.root,
            )
            if choice is None:
                return
            if not choice:
                playlist = None
            elif not mix:
                video = None
        mix = source_kind(playlist) == "mix"
        limit = DEFAULT_MIX_LIMIT
        if mix:
            text = self.mix_limit.get().strip()
            if not text.isdecimal() or len(text) > 19 or not 1 <= int(text) <= sys.maxsize:
                messagebox.showerror(TITLE, "Enter a positive whole number for Maximum Mix tracks.",
                                     parent=self.root)
                self.mix_input.focus_set()
                return
            limit = int(text)
        self.button.configure(state="disabled")
        self.url.configure(state="disabled")
        self.mix_input.configure(state="disabled")
        self.parallel.configure(state="disabled")
        self.summary.grid_remove()
        self.folder = self.downloads
        self.path.configure(text=str(self.folder))
        self.open_button.configure(state="disabled" if playlist else "normal")
        self.size_window()
        self.status.set("Getting ready…")
        self.count.set("Completed   0 / 0")
        self.set_progress(0)
        if mix:
            self.count.set(f"Mix limit   {limit}")
            self.percent.set("…")
        self.total = self.completed = 0
        self.partial = {}
        self.started = time.monotonic()
        job = DownloadJob(self.tools, self.folder, int(self.parallel.get()), self.stop, self.events,
                          mix_limit=limit)
        self.launch(lambda: job.run(video, playlist), "done")

    def set_progress(self, value):
        value = min(100, value)
        self.bar.configure(value=value)
        self.percent.set(f"{int(value)}%")

    def idle(self):
        self.busy = False
        self.active.set("Active   0")
        self.speed.set("0.00 MB/s")
        self.parallel.configure(state="readonly")
        self.url.configure(state="normal")
        self.mix_input.configure(state="normal")
        self.open_button.configure(state="normal")
        self.button.configure(state="normal")

    def show_result(self, result: Results):
        self.idle()
        elapsed = round(time.monotonic() - self.started)
        minutes, seconds = divmod(elapsed, 60)
        self.status.set(f"Finished in {minutes}:{seconds:02d}")
        self.set_progress(100)
        self.summary.configure(
            text=f"Downloaded   {result.saved}       Skipped   {result.skipped}       Failed   {result.failed}"
        )
        self.summary.grid(row=5, column=0, sticky="w", pady=(self.px(15), 0))
        self.size_window()
        if result.details:
            details = tk.Toplevel(self.root)
            details.title("Download details")
            details.transient(self.root)
            details.geometry(f"+{self.root.winfo_x() + self.px(15)}+{self.root.winfo_y() + self.px(50)}")
            body = ttk.Frame(details, padding=self.px(16))
            body.pack(fill="both", expand=True)
            bar = ttk.Scrollbar(body)
            content = tk.Text(body, width=58, height=min(15, 2 + 3 * len(result.details)),
                              wrap="word", relief="flat", font=("Segoe UI", 10), fg=self.ink,
                              yscrollcommand=bar.set)
            bar.configure(command=content.yview)
            bar.pack(side="right", fill="y")
            content.pack(side="left", fill="both", expand=True)
            content.insert("1.0", "\n\n".join(result.details))
            content.configure(state="disabled")
            details.bind("<Escape>", lambda event: details.destroy())

    def handle(self, kind, *args):
        if kind == "setup":
            self.status.set(args[0])
            self.set_progress(args[1])
        elif kind == "ready":
            self.tools, self.downloads = args[0]
            self.folder = self.downloads
            self.busy = False
            self.status.set("Ready to download")
            self.set_progress(0)
            self.controls()
        elif kind == "status":
            text = " ".join(args[0].split())
            self.status.set(text if len(text) <= 58 else text[:57] + "…")
        elif kind == "batch":
            self.total, self.folder = args
            self.path.configure(text=str(self.folder))
            self.open_button.configure(state="normal")
            self.size_window()
        elif kind == "active":
            self.active.set(f"Active   {args[0]}")
        elif kind == "progress":
            key, fraction, speed = args
            self.partial[key] = (fraction, speed, time.monotonic())
        elif kind == "complete":
            key, self.completed = args
            self.partial.pop(key, None)
            self.count.set(f"Completed   {self.completed} / {self.total}")
        elif kind == "done":
            self.show_result(args[0])
        elif kind == "error":
            if not self.tools:
                self.busy = False
                self.status.set("Setup failed")
                if messagebox.askretrycancel("Setup failed", args[0], parent=self.root):
                    self.start_setup()
                else:
                    self.closing = True
            else:
                self.idle()
                if not self.total:
                    self.set_progress(0)
                    self.count.set("Completed   0 / 0")
                self.status.set("Download couldn't start")
                messagebox.showerror(TITLE, args[0], parent=self.root)

    def poll(self):
        if self.closing:
            if not self.worker.is_alive():
                self.root.destroy()
                return
        else:
            for _ in range(300):
                try:
                    message = self.events.get_nowait()
                except queue.Empty:
                    break
                self.handle(*message)
            if self.busy and self.tools and self.total:
                now = time.monotonic()
                fraction = sum(item[0] for item in self.partial.values())
                speed = sum(v for _, v, ts in self.partial.values() if now - ts < 2)
                self.set_progress(100 * (self.completed + fraction) / self.total)
                self.speed.set(f"{speed / 1e6:.2f} MB/s")
                self.count.set(f"Completed   {self.completed} / {self.total}")
        self.root.after(80, self.poll)

    def open_folder(self):
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(self.folder))
        except OSError as exc:
            LOG.exception("Could not open folder %s", self.folder)
            messagebox.showerror(TITLE, explain(exc), parent=self.root)

    def close(self):
        if self.closing:
            return
        if self.busy and not messagebox.askyesno(
            TITLE, "Stop the current operation and close?", parent=self.root,
            detail="Completed MP3 files will be kept."
        ):
            return
        self.closing = True
        self.stop.set()
        self.status.set("Stopping safely…")


def main():
    if sys.stderr is not None:
        logging.basicConfig(level=logging.INFO, datefmt="%H:%M:%S",
                            format="%(asctime)s %(levelname)s [%(threadName)s] %(message)s")
    else:  # pythonw.exe has no console. Errors still reach the GUI.
        LOG.addHandler(logging.NullHandler())
    if os.name == "nt":
        ctypes.windll.user32.SetProcessDPIAware()
    root = None
    if tk:
        with suppress(tk.TclError):
            root = tk.Tk()
    if root is None:
        error = "Tkinter could not start. Repair Python with the Tcl/Tk component enabled."
        if os.name == "nt":
            ctypes.windll.user32.MessageBoxW(None, error, TITLE, 0x10)
        else:
            sys.exit(error)
        return
    if sys.version_info < (3, 10) or os.name != "nt":
        root.withdraw()
        messagebox.showerror(TITLE, "Run this app on Windows 10 or 11 with Python 3.10 or newer.")
        root.destroy()
        return
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
