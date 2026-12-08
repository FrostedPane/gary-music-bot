"""
YouTube music bot for Discord.

Slash commands:
  /play <song name or URL>   search YouTube or play a video / playlist link
  /skip /pause /resume /stop /queue /nowplaying /remove /shuffle /loop /volume /leave

Hardened against abuse from server members:
  - only YouTube links are accepted, and yt-dlp / FFmpeg are restricted to YouTube / HTTPS
  - nothing the bot posts can ping anyone, and titles can't inject markdown or masked links
  - controlling playback requires being in the bot's voice channel
  - per-user /play cooldown and a queue size cap
"""

import asyncio
import logging
import os
import random
import re
import shlex
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

import discord
import yt_dlp
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import HTTPError, TransportError
from discord import app_commands
from discord.utils import escape_markdown
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ.pop("DISCORD_TOKEN", None)  # removed from the environment so no child process
                                                # (FFmpeg, YouTube's JS solver) ever inherits it
GUILD_ID = os.getenv("GUILD_ID")  # optional: makes slash commands appear instantly in one server
IDLE_TIMEOUT = 300                # seconds to wait with an empty queue before leaving
MAX_PLAYLIST = 100                # max tracks added from one playlist link
MAX_QUEUE = 500                   # max tracks waiting in one server's queue
PLAY_COOLDOWN = 3.0               # seconds between /play uses, per user
SEARCH_RESULTS = 5                # how many results /play offers to pick from
PICK_TIMEOUT = 60                 # seconds the person has to pick a search result
PREUNLOCK = 3                     # while search results are shown, unlock this many top results early

log = logging.getLogger("musicbot")

# ---------------------------------------------------------------- yt-dlp

# Only these hosts are accepted as links in /play
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}

_YDL_COMMON = {
    "quiet": True,
    "no_warnings": True,
    "socket_timeout": 15,
    "source_address": "0.0.0.0",  # IPv4 only: IPv6 connections time out in the container, causing stalls
    # Only YouTube extractors: no "generic" extractor, so yt-dlp can't be pointed at arbitrary sites
    "allowed_extractors": [r"youtube(:.*)?"],
}
YDL_SEARCH_OPTS = {
    **_YDL_COMMON,
    "format": "bestaudio/best",
    "noplaylist": True,
    "default_search": "ytsearch",
}
YDL_PLAYLIST_OPTS = {
    **_YDL_COMMON,
    "extract_flat": "in_playlist",
    "playlistend": MAX_PLAYLIST,
}
# Fast search: list results without opening each video (~1 s for 5 results)
YDL_FLAT_SEARCH_OPTS = {
    **_YDL_COMMON,
    "extract_flat": "in_playlist",
}
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
FFMPEG_OPTS = {
    # yt-dlp does the downloading and pipes the audio in, so FFmpeg never touches the network
    # or the filesystem: the only input it is allowed to open is that pipe.
    "before_options": "-protocol_whitelist pipe,fd",
    "options": "-vn",
}
START_TIMEOUT = 60                # seconds to wait for a track's audio to start arriving
PREFETCH = 3                      # prepare at most this many upcoming songs ahead of time
# RAM budget for audio, per server. The playing song may buffer up to CURRENT_SHARE of it ahead of
# playback (32 MB = ~30 minutes of audio); the next PREFETCH songs share the rest (see prepare_ahead).
# Already-played audio is freed as it goes, so this is a hard ceiling whatever the songs' lengths.
RAM_BUDGET = 64 * 1024 * 1024
CURRENT_SHARE = RAM_BUDGET // 2
CHUNK_BYTES = 1024 * 1024         # fetch audio from YouTube in pieces of this size (~1 minute each)
START_BYTES = 32 * 1024           # start playing once this much of the song has arrived
LIVE_BUFFER = 4 * 1024 * 1024     # livestreams: buffer at most this much (~45 s)
# Cap on all YouTube downloads together. Still ~60x faster than playback, but the bot shares your
# internet connection with Discord voice, and unthrottled bursts can make voice stutter.
DOWNLOAD_RATE = 1024 * 1024       # bytes per second
URGENT_BYTES = 1024 * 1024        # the playing song ignores the cap while it has less than this buffered
# livestreams have no audio-only format: take the 360p one (128 kbps audio) and drop the video
LIVE_FORMAT = "bestaudio/best[height<=360][acodec!=none]/worst[acodec!=none]"


class BadLink(Exception):
    """A URL that isn't a YouTube link."""


@dataclass
class Track:
    title: str
    url: str            # YouTube page URL (stream URLs expire, so we resolve at play time)
    duration: int | None
    requester: str      # already markdown-escaped
    requester_id: int = 0
    is_live: bool = False
    failed: bool = False                 # known to be unplayable: don't keep trying to prepare it
    stream: dict | None = field(default=None, repr=False, compare=False)  # last stream link (see Download)
    unlocking: Future | None = field(default=None, repr=False, compare=False)  # early unlock (see /play)

    def pretty(self) -> str:
        title = escape_markdown(self.title)
        if self.is_live:
            return f"**{title}** (🔴 LIVE)"
        if length := _fmt_duration(self.duration):
            return f"**{title}** ({length})"
        return f"**{title}**"


def _fmt_duration(seconds) -> str:
    if not seconds:
        return ""
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


def _is_url(query: str) -> bool:
    return "://" in query or query.lower().startswith(("http:", "https:"))


def _is_youtube_url(url: str) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and (p.hostname or "").lower() in YOUTUBE_HOSTS


def _is_playlist_url(query: str) -> bool:
    return "list=" in query and "watch?v=" not in query


def _lookup(query: str, requester: str) -> list[Track]:
    """Blocking: turn a YouTube video URL or YouTube playlist URL into Tracks."""
    if not _is_youtube_url(query):
        raise BadLink(query)
    if _is_playlist_url(query):
        with yt_dlp.YoutubeDL(YDL_PLAYLIST_OPTS) as ydl:
            info = ydl.extract_info(query, download=False)
        tracks = []
        for e in info.get("entries") or []:
            if not e or not VIDEO_ID.fullmatch(e.get("id") or ""):
                continue
            url = f"https://www.youtube.com/watch?v={e['id']}"
            tracks.append(Track(e.get("title") or url, url, e.get("duration"), requester))
        return tracks

    with yt_dlp.YoutubeDL(YDL_SEARCH_OPTS) as ydl:
        info = ydl.extract_info(query, download=False)
    page = info.get("webpage_url") or ""
    if not _is_youtube_url(page):
        return []
    return [Track(info.get("title", "Unknown"), page, info.get("duration"), requester,
                  is_live=bool(info.get("is_live")))]


@dataclass
class SearchResult:
    track: Track
    channel: str


def _search(query: str, requester: str, n: int = SEARCH_RESULTS) -> list[SearchResult]:
    """Blocking: search YouTube and return the top n results."""
    with yt_dlp.YoutubeDL(YDL_FLAT_SEARCH_OPTS) as ydl:
        info = ydl.extract_info(f"ytsearch{n}:{query}", download=False)
    results = []
    for e in info.get("entries") or []:
        if not e or not VIDEO_ID.fullmatch(e.get("id") or ""):
            continue
        url = f"https://www.youtube.com/watch?v={e['id']}"
        track = Track(e.get("title") or "Unknown", url, e.get("duration"), requester,
                      is_live=e.get("live_status") == "is_live")
        results.append(SearchResult(track, e.get("channel") or e.get("uploader") or ""))
    return results[:n]


def _why_unplayable(error: str) -> str:
    """Turn a yt-dlp error into a short reason people in the channel can act on."""
    e = error.lower()
    if "livestream" in e:
        return "it's a livestream, which I can't play"
    if "confirm your age" in e or "age-restricted" in e or "inappropriate for some users" in e:
        return "it's age-restricted on YouTube. Try a different upload of the song"
    if "not a bot" in e:
        return "YouTube is blocking me right now. Try again in a bit"
    if "private video" in e:
        return "it's a private video"
    if "country" in e or "region" in e:
        return "it's blocked in this country"
    if "members-only" in e or "join this channel" in e:
        return "it's members-only"
    if "premiere" in e or "will begin" in e or "upcoming" in e:
        return "it hasn't been released yet"
    if "unavailable" in e or "removed" in e or "terminated" in e:
        return "the video is unavailable"
    return "YouTube wouldn't give me the audio"


class _Cancelled(Exception):
    pass


class _RateLimiter:
    """Shared download speed cap: each caller waits for its turn at `rate` bytes per second."""

    def __init__(self, rate: int):
        self.rate = rate
        self._lock = threading.Lock()
        self._next = time.monotonic()

    def take(self, n: int):
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + n / self.rate
        if start > now:
            time.sleep(start - now)


_DOWNLOADS = _RateLimiter(DOWNLOAD_RATE)


def _unlock(ydl, track: Track) -> dict:
    """Blocking: ask YouTube for the track's audio stream. Remembers the result on the track."""
    if not _is_youtube_url(track.url):
        raise BadLink(track.url)
    info = ydl.extract_info(track.url, download=False)
    if info.get("live_status") == "is_upcoming":
        raise RuntimeError("upcoming premiere")
    live = bool(info.get("is_live"))
    if not live and (not info.get("url") or info.get("protocol") not in ("https", "http")):
        raise RuntimeError("unsupported stream type")
    track.is_live = live
    # keep just what's needed to fetch the audio later, including when YouTube's ad timer ends
    track.stream = {k: info.get(k) for k in ("url", "http_headers", "filesize", "protocol", "ext", "available_at")}
    track.stream["is_live"] = live
    return track.stream


# Early unlocks for search results run here: at most this many at once across the whole bot
_UNLOCK_POOL = ThreadPoolExecutor(max_workers=PREUNLOCK, thread_name_prefix="preunlock")


def _preunlock(track: Track):
    """Blocking: unlock a search result before anyone picks it, so YouTube's ad timer starts early."""
    with yt_dlp.YoutubeDL(YDL_SEARCH_OPTS) as ydl:
        _unlock(ydl, track)


def _cancel_preunlocks(results: "list[SearchResult]", keep: Track | None = None):
    """Cancel early unlocks that haven't started yet (ones already running just finish)."""
    for r in results:
        if r.track is not keep and r.track.unlocking is not None:
            r.track.unlocking.cancel()


def _stream_still_valid(stream: dict | None) -> bool:
    """YouTube stream links carry their expiry time (~6 hours after unlocking)."""
    if not stream or not stream.get("url"):
        return False
    expire = parse_qs(urlparse(stream["url"]).query).get("expire", ["0"])[0]
    return expire.isdigit() and int(expire) > time.time() + 300


class Download:
    """Fetches one track's audio in small pieces on a background thread into a RAM buffer.

    The buffer only ever holds audio that hasn't been played yet, up to `limit` bytes: once it's
    full the download pauses, and every piece FFmpeg consumes is freed. So memory stays bounded no
    matter how long the video is (an 8-hour video uses no more than a 3-minute song), while the
    buffer still runs far enough ahead of playback that it never runs dry and stutters."""

    def __init__(self, track: Track, limit: int, on_size=None, info: dict | None = None, on_error=None):
        self.track = track
        self.limit = limit
        if info is None and _stream_still_valid(track.stream):
            info = track.stream           # reuse the link from last time: no unlock or ad wait (e.g. /back, loop)
        self.info = info                  # YouTube's stream details; pass a previous one to skip unlocking
        self.size: int | None = (info or {}).get("filesize")
        self.error: Exception | None = None
        self.started = threading.Event()  # enough audio buffered to start playing (or it failed)
        self._on_size = on_size           # called (from this thread) once the size is known
        self._on_error = on_error         # called (from this thread) if the track turns out unplayable
        self._chunks: deque[bytes] = deque()
        self._buffered = 0
        self._eof = False
        self._released = False
        self._proc: subprocess.Popen | None = None   # livestreams only
        self._playing = limit >= CURRENT_SHARE       # created for the playing song (vs. preparing ahead)
        self._cond = threading.Condition()
        threading.Thread(target=self._run, daemon=True, name="download").start()

    # ---- producer (background thread)

    def _unlock(self, ydl) -> dict:
        return _unlock(ydl, self.track)

    def _run(self):
        try:
            if not _is_youtube_url(self.track.url):
                raise BadLink(self.track.url)
            with yt_dlp.YoutubeDL(YDL_SEARCH_OPTS) as ydl:
                if self.info is None and (early := self.track.unlocking) is not None:
                    self.track.unlocking = None
                    try:
                        early.result(timeout=START_TIMEOUT)  # still running? wait for it; failed? same error
                    except CancelledError:
                        pass
                    if _stream_still_valid(self.track.stream):
                        self.info = self.track.stream
                        self.size = self.info.get("filesize")
                if self.info is None:
                    self.info = self._unlock(ydl)
                    self.size = self.info.get("filesize")
                    if self.size and self._on_size:
                        self._on_size()
                if self.info.get("is_live"):
                    self._stream_live()
                else:
                    self._fetch(ydl, self.info)
        except _Cancelled:
            pass
        except Exception as e:
            if not self._released:
                self.error = e
        finally:
            with self._cond:
                self._eof = True
                self._cond.notify_all()
            self.started.set()
            if self.error and self._on_error:
                self._on_error(self)

    def _sleep(self, seconds: float):
        with self._cond:
            if self._cond.wait_for(lambda: self._released, timeout=seconds):
                raise _Cancelled()

    def _fetch(self, ydl, info: dict):
        # YouTube only releases the audio after the length of the video's pre-roll ad (usually a few
        # seconds), and refuses earlier requests. yt-dlp's own downloader waits for this too.
        wait = (info.get("available_at") or 0) - time.time()
        if wait > 0:
            self._sleep(min(wait, 60))
        pos, failures, refreshed = 0, 0, False
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._released or self._buffered < self.limit)
                if self._released:
                    raise _Cancelled()
                room = self.limit - self._buffered
            end = pos + max(64 * 1024, min(CHUNK_BYTES, room)) - 1
            if self.size:
                if pos >= self.size:
                    return
                end = min(end, self.size - 1)
            headers = {**(info.get("http_headers") or {}),
                       "Accept-Encoding": "identity",          # YouTube refuses compressed requests
                       "Range": f"bytes={pos}-{end}"}
            try:
                resp = ydl.urlopen(Request(info["url"], headers=headers))
                got = 0
                while data := resp.read(65536):
                    # don't flood the connection voice uses; but the playing song never waits when low
                    if not (self._playing and self._buffered < URGENT_BYTES):
                        _DOWNLOADS.take(len(data))
                    self._push(data)
                    got += len(data)
                    pos += len(data)
                resp.close()
            except _Cancelled:
                raise
            except HTTPError as e:
                if e.status == 416:                          # asked past the end: we're done
                    return
                if e.status == 403 and not refreshed:        # stream links expire after ~6 hours
                    info = self.info = self._unlock(ydl)
                    refreshed = True
                    continue
                raise
            except (TransportError, OSError) as e:           # network blip: retry from where we were
                failures += 1
                if failures > 5:
                    raise
                log.info("Retrying %s after network error: %s", self.track.url, e)
                self._sleep(failures)
                continue
            failures, refreshed = 0, False
            if got == 0:
                return
            if not self.size:                                # learn the total from "bytes a-b/total"
                total = (resp.headers.get("Content-Range") or "").rpartition("/")[2]
                if total.isdigit():
                    self.size = int(total)
                    if self._on_size:
                        self._on_size()

    def _stream_live(self):
        """Livestreams never end and come in YouTube's segmented live format, so yt-dlp's own live
        downloader streams them into a small buffer instead of fetching byte ranges."""
        # a livestream waiting in the queue doesn't connect until it's the playing song
        with self._cond:
            self._cond.wait_for(lambda: self._released or self._playing)
            if self._released:
                raise _Cancelled()
        proc = self._proc = subprocess.Popen(
            [sys.executable, "-m", "yt_dlp", "--ignore-config", "--quiet", "--no-warnings", "--no-progress",
             "--no-playlist", "--use-extractors", r"youtube(:.*)?", "--force-ipv4", "--socket-timeout", "15",
             "-f", LIVE_FORMAT, "-o", "-", "--", self.track.url],   # "--": the URL can't be read as an option
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        errors = deque(maxlen=20)                  # keep the last few error lines; never let stderr fill up
        threading.Thread(target=lambda: errors.extend(proc.stderr), daemon=True, name="live-stderr").start()
        try:
            got = 0
            while True:
                with self._cond:
                    self._cond.wait_for(lambda: self._released or self._buffered < min(self.limit, LIVE_BUFFER))
                    if self._released:
                        raise _Cancelled()
                data = proc.stdout.read1(65536)
                if not data:
                    break
                self._push(data)
                got += len(data)
            if proc.wait() != 0 and not got:
                raise RuntimeError(b"".join(errors).decode(errors="replace").strip()[-300:] or "live stream failed")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def _push(self, data: bytes):
        with self._cond:
            if self._released:
                raise _Cancelled()
            self._chunks.append(data)
            self._buffered += len(data)
            self._cond.notify_all()
        if self._buffered >= START_BYTES:
            self.started.set()

    # ---- consumer

    def set_limit(self, limit: int):
        with self._cond:
            self.limit = limit
            self._cond.notify_all()

    def promote(self):
        """This prepared song is now the one playing: give it the playing song's share."""
        with self._cond:
            self._playing = True
            self.limit = CURRENT_SHARE
            self._cond.notify_all()

    def wait_started(self, timeout: float):
        """Blocking: wait for the first audio. Raises the download's error if it failed."""
        if not self.started.wait(timeout):
            raise TimeoutError(f"no audio after {timeout}s")
        if self.error and not self._chunks:
            raise self.error

    def read(self, n: int) -> bytes:
        """Blocking: up to n bytes of audio, or b"" once the whole track has been delivered."""
        with self._cond:
            self._cond.wait_for(lambda: self._chunks or self._eof or self._released)
            if self._released or not self._chunks:
                return b""
            chunk = self._chunks.popleft()
            if len(chunk) > n:
                self._chunks.appendleft(chunk[n:])
                chunk = chunk[:n]
            self._buffered -= len(chunk)
            self._cond.notify_all()                         # room freed: download may continue
            return chunk

    def open_stream(self) -> int:
        """Return the read end of a pipe that is fed this track's audio."""
        r, w = os.pipe()
        threading.Thread(target=self._feed, args=(w,), daemon=True, name="feed").start()
        return r

    def _feed(self, w: int):
        try:
            with os.fdopen(w, "wb") as out:
                while data := self.read(65536):
                    out.write(data)                         # blocks while FFmpeg is busy
                    out.flush()
        except (OSError, ValueError):
            pass                                            # FFmpeg was stopped (song ended / skipped)

    def release(self):
        """Stop downloading and free the buffer."""
        with self._cond:
            self._released = True
            self._chunks.clear()
            self._buffered = 0
            self._cond.notify_all()
        if self._proc is not None and self._proc.poll() is None:
            self._proc.kill()                       # livestream downloader


class TrackAudio(discord.FFmpegPCMAudio):
    """FFmpeg decoding a Download through an OS pipe. Counts frames so we know the playback
    position, can start partway into the song (for /seek), and releases the download with the song.

    (Not FFmpegPCMAudio(pipe=True): its copy thread in discord.py 2.7.1 crashes when a song is skipped.)"""

    def __init__(self, download: Download, start: float = 0.0):
        self._download = download
        self.start = start
        self.frames = 0
        self._last_read: float | None = None   # playback timing check (see read / cleanup)
        self._late = 0
        self._worst = 0.0
        # -ss before -i on a pipe: FFmpeg decodes and throws away audio up to `start`
        seek = ["-ss", f"{start:.2f}"] if start > 0 else []
        args = [*shlex.split(FFMPEG_OPTS["before_options"]), *seek, "-i", "pipe:0",
                "-f", "s16le", "-ar", "48000", "-ac", "2", "-loglevel", "warning",
                *shlex.split(FFMPEG_OPTS["options"]), "pipe:1"]
        with os.fdopen(download.open_stream(), "rb") as stdin:   # FFmpeg keeps its own copy
            discord.FFmpegAudio.__init__(self, "-", executable="ffmpeg", args=args, stdin=stdin)

    @property
    def position(self) -> float:
        """Seconds into the song."""
        return self.start + self.frames * 0.02

    def read(self) -> bytes:
        # discord.py asks for a frame every 20 ms; a much longer gap means the bot itself fell behind
        now = time.perf_counter()
        if self._last_read is not None:
            gap = now - self._last_read
            if gap > 0.06:
                self._late += 1
                self._worst = max(self._worst, gap)
        self._last_read = now
        data = super().read()
        if data:
            self.frames += 1
        return data

    def cleanup(self) -> None:
        if self.frames > 50 and not getattr(self, "_reported", False):
            self._reported = True
            if self._late:
                log.info("Playback timing: bot fell behind %d time(s), worst gap %.0f ms (over %.0f s of audio)",
                         self._late, self._worst * 1000, self.frames * 0.02)
            else:
                log.info("Playback timing: steady, the bot never fell behind (%.0f s of audio)", self.frames * 0.02)
        super().cleanup()
        self._download.release()


# ---------------------------------------------------------------- per-server player

class GuildPlayer:
    def __init__(self, bot: "MusicBot", guild: discord.Guild):
        self.bot = bot
        self.guild = guild
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.history: deque[Track] = deque(maxlen=20)   # recently played, for /back
        self.volume = 0.5
        self.loop = False
        self.skip_requested = False
        self.skip_votes: set[int] = set()               # user ids voting to skip the current song
        self.text_channel: discord.abc.Messageable | None = None
        self._going_back = False
        self._idle_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()   # stops two /play calls from starting playback at once
        self._prepared: dict[int, Download] = {}   # upcoming songs already downloading, by id(track)

    @property
    def vc(self) -> discord.VoiceClient | None:
        return self.guild.voice_client  # type: ignore[return-value]

    def busy(self) -> bool:
        vc = self.vc
        return bool(vc and (vc.is_playing() or vc.is_paused()))

    def position(self) -> float | None:
        """Seconds into the current song, if one is playing."""
        audio = getattr(getattr(self.vc, "source", None), "original", None)
        return audio.position if isinstance(audio, TrackAudio) else None

    async def play_next(self):
        async with self._lock:
            vc = self.vc
            if not vc or not vc.is_connected() or self.busy():
                return
            replay = self.loop and self.current and not self.skip_requested
            if self.current and not replay and not self._going_back:
                self.history.append(self.current)
            if replay:
                self.queue.appendleft(self.current)
            self.skip_requested = False
            self._going_back = False

            # loop (not recursion) so a long run of unplayable tracks can't overflow the stack
            while self.queue:
                track = self.queue.popleft()
                self.current = track
                dl = self._take_prepared(track)
                # (upcoming songs are prepared only once this one is playing, so they don't slow it down)
                try:
                    await asyncio.to_thread(dl.wait_started, START_TIMEOUT)
                except Exception as e:
                    dl.release()
                    log.warning("Could not load %s: %s", track.url, e)
                    await self._say(f"⚠️ Couldn't play {track.pretty()}: {_why_unplayable(str(e))}. Skipping.")
                    continue
                if not vc.is_connected():
                    dl.release()
                    break
                try:
                    source = discord.PCMVolumeTransformer(TrackAudio(dl), volume=self.volume)
                except Exception as e:
                    dl.release()
                    log.error("Could not start FFmpeg: %s", e)
                    await self._say(f"⚠️ Couldn't play {track.pretty()}, skipping.")
                    continue
                self._cancel_idle_timer()

                def after(err: Exception | None):
                    # TrackAudio.cleanup() has already released the download at this point
                    if err:
                        log.warning("Player error: %s", err)
                    asyncio.run_coroutine_threadsafe(self.play_next(), self.bot.loop)

                conn = getattr(vc, "_connection", None)
                log.info("Playing %s (voice encryption ready: %s)", track.url, getattr(conn, "can_encrypt", "?"))
                vc.play(source, after=after)
                self.skip_votes.clear()
                await self._say(f"🎶 Now playing {track.pretty()} — requested by {track.requester}")
                self.prepare_ahead()          # now get the next songs (or this one's replay, in loop mode) ready
                return

            self.current = None
            self.prepare_ahead()              # nothing queued: frees any leftover downloads
            self._start_idle_timer()

    # ---- preparing upcoming songs within the RAM budget

    def _take_prepared(self, track: Track) -> Download:
        """The track's already-started download (now allowed the playing song's share), or a new one."""
        dl = self._prepared.pop(id(track), None)
        if dl is not None and dl.track is track:
            dl.promote()
            return dl
        if dl is not None:
            dl.release()
        return Download(track, CURRENT_SHARE)

    def prepare_ahead(self):
        """Keep the next PREFETCH songs downloading, and free downloads no longer coming up.
        Call this whenever the queue, the current song or loop mode changes."""
        upcoming: list[Track] = []
        if self.loop and self.current:
            upcoming.append(self.current)       # it'll be replayed next
        for t in self.queue:
            if len(upcoming) >= PREFETCH:
                break
            if all(t is not u for u in upcoming):
                upcoming.append(t)
        upcoming = [t for t in upcoming if not t.failed]
        wanted = {id(t) for t in upcoming}
        for key in [k for k in self._prepared if k not in wanted]:
            self._prepared.pop(key).release()
        for t in upcoming:
            if id(t) not in self._prepared:
                self._prepared[id(t)] = Download(t, START_BYTES, on_size=self._size_learned,
                                                 on_error=self._prepare_failed)
        self._rebalance()

    def _prepare_failed(self, dl: Download):
        # called from a download thread when a song coming up turns out to be unplayable
        asyncio.run_coroutine_threadsafe(self._drop_unplayable(dl), self.bot.loop)

    async def _drop_unplayable(self, dl: Download):
        """Remove a queued song we already know can't play, instead of failing when it comes up."""
        if self._prepared.get(id(dl.track)) is not dl:
            return                                   # no longer coming up (skipped, removed, ...)
        del self._prepared[id(dl.track)]
        dl.track.failed = True
        if any(t is dl.track for t in self.queue):
            self.queue = deque(t for t in self.queue if t is not dl.track)
            log.info("Removed unplayable %s from the queue: %s", dl.track.url, dl.error)
            await self._say(f"⚠️ Removed {dl.track.pretty()} from the queue: {_why_unplayable(str(dl.error))}.")
        self.prepare_ahead()

    def _size_learned(self):
        # called from a download thread once it knows how big its song is
        self.bot.loop.call_soon_threadsafe(self._rebalance)

    def _rebalance(self):
        """Split the upcoming songs' part of the RAM budget between them. Songs are checked in
        size order: one that fits in an equal share gets exactly what it needs (so it's preloaded
        completely), and whatever it leaves over is shared among the bigger ones, which get their
        first part preloaded and the rest fetched as they play."""
        downloads = sorted(self._prepared.values(), key=lambda d: d.size or float("inf"))
        remaining = RAM_BUDGET - CURRENT_SHARE
        for i, dl in enumerate(downloads):
            share = remaining // (len(downloads) - i)
            limit = max(min(dl.size, share) if dl.size else share, START_BYTES)
            dl.set_limit(limit)
            remaining -= limit

    # ---- skip features

    async def skip_to(self, position: int) -> Track | None:
        """Drop the songs before `position` (1-based) in the queue and play that one next."""
        async with self._lock:        # if a song is still loading, let it finish first, then skip it
            if position > len(self.queue):
                return None
            for _ in range(position - 1):
                self.queue.popleft()
            target = self.queue[0]
            self._restart()
            return target

    async def go_back(self) -> Track | None:
        """Play the previous song again; the current one plays after it."""
        async with self._lock:
            if not self.history:
                return None
            previous = self.history.pop()
            if self.current:
                self.queue.appendleft(self.current)
            self.queue.appendleft(previous)
            self._going_back = True
            self._restart()
            return previous

    def _restart(self):
        """End the current song now and move on to the front of the queue."""
        self.skip_requested = True
        self.prepare_ahead()
        if self.busy():
            self.vc.stop()            # after() -> play_next
        else:
            self.bot.loop.create_task(self.play_next())

    async def seek(self, seconds: float) -> str | None:
        """Restart the current song `seconds` in. Returns a problem to report, or None."""
        async with self._lock:
            vc, track = self.vc, self.current
            if not vc or not track or not self.busy():
                return "Nothing is playing."
            playing = getattr(vc.source, "original", None)
            info = playing._download.info if isinstance(playing, TrackAudio) else None
            dl = Download(track, CURRENT_SHARE, info=info)   # same stream: no unlock or ad wait again
            try:
                await asyncio.to_thread(dl.wait_started, START_TIMEOUT)
            except Exception as e:
                dl.release()
                return f"Couldn't jump there: {_why_unplayable(str(e))}."
            if self.current is not track or not self.busy():
                dl.release()
                return "The song changed before I could jump."
            new = discord.PCMVolumeTransformer(TrackAudio(dl, start=seconds), volume=self.volume)
            old, paused = vc.source, vc.is_paused()
            try:
                vc.source = new       # swaps audio without ending the song (no after() call)
            except (ValueError, TypeError):
                new.cleanup()
                return "The song ended before I could jump."
            if paused:
                vc.pause()
            if old is not None:
                await asyncio.to_thread(old.cleanup)
            return None

    # ---- misc

    async def _say(self, msg: str):
        if self.text_channel:
            try:
                await self.text_channel.send(msg)
            except discord.HTTPException:
                pass

    def _start_idle_timer(self):
        self._cancel_idle_timer()
        self._idle_task = self.bot.loop.create_task(self._idle_disconnect())

    def _cancel_idle_timer(self):
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()
        self._idle_task = None

    async def _idle_disconnect(self):
        await asyncio.sleep(IDLE_TIMEOUT)
        if self.vc and not self.vc.is_playing() and not self.queue:
            await self._say("👋 Queue's been empty for a while, leaving the channel.")
            await self.disconnect()

    async def disconnect(self):
        self.queue.clear()
        self.current = None
        self.loop = False
        self.history.clear()
        self.skip_votes.clear()
        self.prepare_ahead()   # frees all prepared downloads
        self._cancel_idle_timer()
        if self.vc:
            await self.vc.disconnect(force=True)


# ---------------------------------------------------------------- bot

class MusicBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()  # includes voice_states; no message content needed
        # Nothing the bot sends can ping anyone (video titles or names containing @everyone, roles, users)
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.tree = app_commands.CommandTree(self)
        self.players: dict[int, GuildPlayer] = {}

    def player(self, guild: discord.Guild) -> GuildPlayer:
        if guild.id not in self.players:
            self.players[guild.id] = GuildPlayer(self, guild)
        return self.players[guild.id]

    async def setup_hook(self):
        if GUILD_ID:
            g = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=g)
            await self.tree.sync(guild=g)
        else:
            await self.tree.sync()

    async def on_ready(self):
        log.info("Logged in as %s (%s)", self.user, self.user.id)

    async def on_voice_state_update(self, member, before, after):
        # leave if everyone else left the bot's channel
        vc = member.guild.voice_client
        if vc and vc.channel and before.channel == vc.channel:
            if not [m for m in vc.channel.members if not m.bot]:
                await self.player(member.guild).disconnect()


bot = MusicBot()


async def _reply(inter: discord.Interaction, msg: str, ephemeral: bool = True):
    if inter.response.is_done():
        await inter.followup.send(msg, ephemeral=ephemeral)
    else:
        await inter.response.send_message(msg, ephemeral=ephemeral)


@bot.tree.error
async def on_app_command_error(inter: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CommandOnCooldown):
        msg = f"Slow down, try again in {error.retry_after:.0f}s."
    else:
        log.error("Command /%s failed", inter.command.name if inter.command else "?", exc_info=error)
        msg = "Something went wrong with that command."
    try:
        await _reply(inter, msg)
    except discord.HTTPException:
        pass


def _voice_problem(inter: discord.Interaction) -> str | None:
    """Why the caller can't add music right now, or None if they can."""
    user_voice = getattr(inter.user, "voice", None)
    if not user_voice or not user_voice.channel:
        return "Join a voice channel first."
    vc = inter.guild.voice_client
    p = bot.players.get(inter.guild_id)
    # don't let someone drag the bot away from people who are listening
    if vc and vc.channel != user_voice.channel and p and (p.busy() or p.queue):
        return f"I'm already playing in {vc.channel.mention}. Join that channel to add songs."
    return None


async def _join_caller(inter: discord.Interaction) -> tuple[GuildPlayer | None, str | None]:
    """Join (or move to) the caller's voice channel. Returns (player, None) or (None, reason)."""
    if problem := _voice_problem(inter):
        return None, problem
    channel = inter.user.voice.channel
    p = bot.player(inter.guild)
    try:
        if p.vc is None:
            await channel.connect(self_deaf=True)
        elif p.vc.channel != channel:
            await p.vc.move_to(channel)
    except (discord.ClientException, discord.Forbidden, asyncio.TimeoutError) as e:
        log.warning("Couldn't join %s: %r", channel, e)
        return None, (f"I couldn't join {channel.mention}. Make sure I have the **Connect** and "
                      "**Speak** permissions there.")
    p.text_channel = inter.channel
    return p, None


async def _enqueue(inter: discord.Interaction, p: GuildPlayer, tracks: list[Track]):
    """Add tracks to the queue, announce it publicly, and start playing if idle."""
    room = MAX_QUEUE - len(p.queue)
    if room <= 0:
        return await inter.followup.send(f"❌ The queue is full ({MAX_QUEUE} songs).", ephemeral=True)
    cut = len(tracks) > room
    tracks = tracks[:room]
    p.queue.extend(tracks)
    log.info("%s queued %s", inter.user, ", ".join(t.url for t in tracks[:3]) + (" ..." if len(tracks) > 3 else ""))
    if p.busy():
        p.prepare_ahead()   # if idle, play_next starts the first one right away and prepares the rest after
    if len(tracks) == 1:
        who = tracks[0].requester
        msg = (f"➕ {who} added {tracks[0].pretty()} to the queue" if p.busy()
               else f"▶️ {who} requested {tracks[0].pretty()}")
    else:
        msg = f"➕ {tracks[0].requester} queued **{len(tracks)}** tracks from a playlist."
    if cut:
        msg += f" (queue is capped at {MAX_QUEUE})"
    await inter.followup.send(msg)
    if not p.busy():
        await p.play_next()


class SearchPicker(discord.ui.View):
    """Numbered buttons for the top search results. Only the person who searched can use them."""

    def __init__(self, owner_id: int, results: list[SearchResult]):
        super().__init__(timeout=PICK_TIMEOUT)
        self.owner_id = owner_id
        self.results = results
        self.message: discord.WebhookMessage | None = None
        for i, r in enumerate(results, 1):
            self.add_item(PickButton(i, r.track))
        self.add_item(CancelButton())

    async def interaction_check(self, inter: discord.Interaction) -> bool:
        if inter.user.id != self.owner_id:
            await inter.response.send_message("That's someone else's search. Use /play to search yourself.",
                                              ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        _cancel_preunlocks(self.results)
        if self.message:
            try:
                await self.message.edit(content="⌛ Search expired. Use /play again.", embed=None, view=None)
            except discord.HTTPException:
                pass

    async def on_error(self, inter: discord.Interaction, error: Exception, item: discord.ui.Item):
        log.error("Search picker failed", exc_info=error)
        try:
            await _reply(inter, "Something went wrong picking that song.")
        except discord.HTTPException:
            pass


class PickButton(discord.ui.Button["SearchPicker"]):
    def __init__(self, number: int, track: Track):
        super().__init__(label=str(number), style=discord.ButtonStyle.primary)
        self.track = track

    async def callback(self, inter: discord.Interaction):
        early = self.track.unlocking
        if early is not None and early.done() and not early.cancelled() and early.exception():
            self.disabled = True
            self.style = discord.ButtonStyle.secondary
            return await inter.response.edit_message(
                content=f"⚠️ #{self.label} can't be played: {_why_unplayable(str(early.exception()))}. "
                        "Pick another one.", view=self.view)
        self.view.stop()
        _cancel_preunlocks(self.view.results, keep=self.track)
        await inter.response.edit_message(content=f"✅ You picked {self.track.pretty()}", embed=None, view=None)
        p, problem = await _join_caller(inter)   # re-checked now: they may have left voice meanwhile
        if problem:
            return await inter.followup.send(problem, ephemeral=True)
        await _enqueue(inter, p, [self.track])


class CancelButton(discord.ui.Button["SearchPicker"]):
    def __init__(self):
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, inter: discord.Interaction):
        self.view.stop()
        _cancel_preunlocks(self.view.results)
        await inter.response.edit_message(content="Search cancelled.", embed=None, view=None)


def _results_embed(query: str, results: list[SearchResult]) -> discord.Embed:
    lines = []
    for i, r in enumerate(results, 1):
        title = escape_markdown(r.track.title[:90])
        length = "🔴 LIVE" if r.track.is_live else _fmt_duration(r.track.duration)
        extra = " · ".join(x for x in (escape_markdown(r.channel[:40]), length) if x)
        lines.append(f"**{i}.** {title}\n   {extra}" if extra else f"**{i}.** {title}")
    return discord.Embed(
        title=f"Results for “{escape_markdown(query[:80])}”",
        description="\n".join(lines),
        color=0xE53935,
    ).set_footer(text=f"Pick a number within {PICK_TIMEOUT} seconds.")


async def _require_player(inter: discord.Interaction) -> GuildPlayer | None:
    """For playback controls: the bot must be connected and the caller must be in its channel."""
    p = bot.players.get(inter.guild_id)
    if not p or not p.vc:
        await inter.response.send_message("I'm not in a voice channel.", ephemeral=True)
        return None
    user_voice = getattr(inter.user, "voice", None)
    if not user_voice or user_voice.channel != p.vc.channel:
        await inter.response.send_message(
            f"Join {p.vc.channel.mention} to control the music.", ephemeral=True)
        return None
    return p


@bot.tree.command(description="Search YouTube and pick from the top results, or paste a YouTube link")
@app_commands.describe(query="Song name to search for, or a YouTube video / playlist link")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, PLAY_COOLDOWN, key=lambda i: (i.guild_id, i.user.id))
async def play(inter: discord.Interaction, query: app_commands.Range[str, 1, 300]):
    query = query.strip()
    is_link = _is_url(query)
    # Search results are shown only to the person searching; links are announced to everyone.
    await inter.response.defer(thinking=True, ephemeral=not is_link)
    if problem := _voice_problem(inter):
        return await inter.followup.send(problem, ephemeral=True)
    requester = escape_markdown(inter.user.display_name)

    if is_link:
        try:
            tracks = await asyncio.to_thread(_lookup, query, requester)
        except BadLink:
            return await inter.followup.send("❌ Only YouTube links are supported. Or just type a song name.")
        except Exception as e:
            log.warning("Lookup failed for %r: %s", query, e)
            return await inter.followup.send("❌ Couldn't load that link.")
        if not tracks:
            return await inter.followup.send("❌ Nothing playable at that link.")
        for t in tracks:
            t.requester_id = inter.user.id
        p, problem = await _join_caller(inter)
        if problem:
            return await inter.followup.send(problem)
        return await _enqueue(inter, p, tracks)

    try:
        results = await asyncio.to_thread(_search, query, requester)
    except Exception as e:
        log.warning("Search failed for %r: %s", query, e)
        return await inter.followup.send("❌ Search failed. Try again in a moment.", ephemeral=True)
    if not results:
        return await inter.followup.send("❌ No results. Try different words.", ephemeral=True)
    for r in results:
        r.track.requester_id = inter.user.id
    # Start YouTube's ad timer on the top results while the person is still choosing
    for r in results[:PREUNLOCK]:
        r.track.unlocking = _UNLOCK_POOL.submit(_preunlock, r.track)
    view = SearchPicker(inter.user.id, results)
    view.message = await inter.followup.send(embed=_results_embed(query, results), view=view,
                                             ephemeral=True, wait=True)


def _listeners(p: GuildPlayer) -> list[discord.Member]:
    return [m for m in p.vc.channel.members if not m.bot]


def _is_dj(member: discord.Member, channel) -> bool:
    """Moderators (Manage Channels / Move Members) and anyone with a role called "DJ"."""
    perms = channel.permissions_for(member)
    return perms.manage_channels or perms.move_members or any(r.name.lower() == "dj" for r in member.roles)


def _can_force(inter: discord.Interaction, p: GuildPlayer, *, requester_ok: bool = False) -> bool:
    """Whether the caller may skip / jump without a vote."""
    if len(_listeners(p)) <= 2 or _is_dj(inter.user, p.vc.channel):
        return True
    return requester_ok and p.current is not None and p.current.requester_id == inter.user.id


FORCE_RULE = ("the person who requested the song, a DJ (moderators, or a role named **DJ**), "
              "or anyone when 2 or fewer people are listening")


def _parse_time(text: str) -> tuple[float, bool] | None:
    """'1:30' / '90' -> (90, False); '+30' / '-15' -> (30, True) / (-15, True). None if invalid."""
    text = text.strip().lower().removesuffix("s")
    relative = text[:1] in "+-" and text[:1] != ""
    sign = -1 if text.startswith("-") else 1
    body = text.lstrip("+-")
    parts = body.split(":")
    if not body or len(parts) > 3 or not all(x.isdigit() for x in parts):
        return None
    seconds = 0
    for x in parts:
        seconds = seconds * 60 + int(x)
    return sign * seconds, relative


def _progress_bar(pos: float, total: float | None, width: int = 16) -> str:
    if not total:
        return f"`{_fmt_duration(pos) or '0:00'}`"
    filled = min(width - 1, int(pos / total * width))
    bar = "▬" * filled + "🔘" + "▬" * (width - filled - 1)
    return f"{bar} `{_fmt_duration(pos) or '0:00'} / {_fmt_duration(total)}`"


@bot.tree.command(description="Skip the current song (votes are needed when several people are listening)")
@app_commands.guild_only()
async def skip(inter: discord.Interaction):
    if not (p := await _require_player(inter)):
        return
    if not p.busy() or not p.current:
        return await inter.response.send_message("Nothing is playing.", ephemeral=True)
    if not _can_force(inter, p, requester_ok=True):
        listeners = _listeners(p)
        present = {m.id for m in listeners}
        p.skip_votes = {v for v in p.skip_votes if v in present}   # votes of people who left don't count
        if inter.user.id in p.skip_votes:
            return await inter.response.send_message("You've already voted to skip this song.", ephemeral=True)
        p.skip_votes.add(inter.user.id)
        needed = len(listeners) // 2 + 1                            # a majority of listeners
        if len(p.skip_votes) < needed:
            return await inter.response.send_message(
                f"🗳️ {escape_markdown(inter.user.display_name)} voted to skip {p.current.pretty()} "
                f"(**{len(p.skip_votes)}/{needed}** votes). Use /skip to vote too.")
        msg = f"⏭️ Vote passed ({len(p.skip_votes)}/{needed}). Skipped {p.current.pretty()}."
    else:
        msg = f"⏭️ Skipped {p.current.pretty()}."
    log.info("%s skipped %s", inter.user, p.current.url)
    p.skip_requested = True   # so a looped song actually gets skipped
    p.vc.stop()               # triggers after() -> play_next
    await inter.response.send_message(msg)


@bot.tree.command(description="Jump to a song in the queue, skipping everything before it")
@app_commands.describe(position="Number shown in /queue")
@app_commands.guild_only()
async def skipto(inter: discord.Interaction, position: app_commands.Range[int, 1]):
    if not (p := await _require_player(inter)):
        return
    if position > len(p.queue):
        return await inter.response.send_message(f"There's no song #{position} in the queue.", ephemeral=True)
    if position > 1 and not _can_force(inter, p):
        return await inter.response.send_message(
            "Skipping past other people's songs needs a DJ (moderators, or a role named **DJ**), "
            "or 2 or fewer people listening. Use /skip to vote on the current song instead.", ephemeral=True)
    if position == 1 and not _can_force(inter, p, requester_ok=True):
        return await inter.response.send_message(f"Only {FORCE_RULE} can do that. Use /skip to vote.",
                                                 ephemeral=True)
    await inter.response.defer()
    if not (target := await p.skip_to(position)):
        return await inter.followup.send("The queue changed. Check /queue and try again.", ephemeral=True)
    skipped = f" ({position - 1} song{'s' if position != 2 else ''} skipped)" if position > 1 else ""
    await inter.followup.send(f"⏩ Jumping to {target.pretty()}{skipped}.")


@bot.tree.command(description="Play the previous song again")
@app_commands.guild_only()
async def back(inter: discord.Interaction):
    if not (p := await _require_player(inter)):
        return
    if not p.history:
        return await inter.response.send_message("There's no previous song to go back to.", ephemeral=True)
    if not _can_force(inter, p, requester_ok=True):
        return await inter.response.send_message(f"Only {FORCE_RULE} can do that.", ephemeral=True)
    await inter.response.defer()
    if not (previous := await p.go_back()):
        return await inter.followup.send("There's no previous song to go back to.", ephemeral=True)
    await inter.followup.send(f"⏮️ Going back to {previous.pretty()}.")


@bot.tree.command(description="Jump within the current song: 1:30 to go there, +30 / -15 to skip ahead / back")
@app_commands.describe(time="e.g. 1:30, 90, +30 or -15")
@app_commands.guild_only()
async def seek(inter: discord.Interaction, time: app_commands.Range[str, 1, 12]):
    if not (p := await _require_player(inter)):
        return
    if not p.busy() or not p.current:
        return await inter.response.send_message("Nothing is playing.", ephemeral=True)
    if p.current.is_live:
        return await inter.response.send_message("You can't jump around in a livestream.", ephemeral=True)
    if not _can_force(inter, p, requester_ok=True):
        return await inter.response.send_message(f"Only {FORCE_RULE} can do that.", ephemeral=True)
    parsed = _parse_time(time)
    if parsed is None:
        return await inter.response.send_message("Use a time like `1:30`, `90`, `+30` or `-15`.", ephemeral=True)
    amount, relative = parsed
    target = max(0.0, (p.position() or 0) + amount if relative else amount)
    total = p.current.duration
    if total and target >= total - 1:
        return await inter.response.send_message(
            f"That's past the end of the song ({_fmt_duration(total)}). Use /skip instead.", ephemeral=True)
    await inter.response.defer(thinking=True)
    if problem := await p.seek(target):
        return await inter.followup.send(f"❌ {problem}")
    await inter.followup.send(f"⏩ Jumped to `{_fmt_duration(target) or '0:00'}` in {p.current.pretty()}.")


@bot.tree.command(description="Pause playback")
@app_commands.guild_only()
async def pause(inter: discord.Interaction):
    if not (p := await _require_player(inter)):
        return
    if p.vc.is_playing():
        p.vc.pause()
        return await inter.response.send_message("⏸️ Paused.")
    await inter.response.send_message("Nothing is playing.", ephemeral=True)


@bot.tree.command(description="Resume playback")
@app_commands.guild_only()
async def resume(inter: discord.Interaction):
    if not (p := await _require_player(inter)):
        return
    if p.vc.is_paused():
        p.vc.resume()
        return await inter.response.send_message("▶️ Resumed.")
    await inter.response.send_message("I'm not paused.", ephemeral=True)


@bot.tree.command(description="Stop playback and clear the queue")
@app_commands.guild_only()
async def stop(inter: discord.Interaction):
    if not (p := await _require_player(inter)):
        return
    p.queue.clear()
    p.loop = False
    p.prepare_ahead()
    p.vc.stop()
    await inter.response.send_message("⏹️ Stopped and cleared the queue.")


@bot.tree.command(description="Show the queue")
@app_commands.guild_only()
async def queue(inter: discord.Interaction):
    p = bot.players.get(inter.guild_id)
    if not p or (not p.current and not p.queue):
        return await inter.response.send_message("The queue is empty.", ephemeral=True)
    lines = []
    if p.current:
        lines.append(f"**Now:** {p.current.pretty()}" + ("  🔁" if p.loop else ""))
    for i, t in enumerate(list(p.queue)[:15], 1):
        lines.append(f"`{i}.` {t.pretty()} — {t.requester}")
    if len(p.queue) > 15:
        lines.append(f"…and {len(p.queue) - 15} more")
    await inter.response.send_message(
        embed=discord.Embed(title="Queue", description="\n".join(lines), color=0xE53935))


@bot.tree.command(name="nowplaying", description="Show the current song")
@app_commands.guild_only()
async def nowplaying(inter: discord.Interaction):
    p = bot.players.get(inter.guild_id)
    if not p or not p.current:
        return await inter.response.send_message("Nothing is playing.", ephemeral=True)
    pos = p.position()
    progress = f"\n{_progress_bar(pos, p.current.duration)}" if pos is not None else ""
    await inter.response.send_message(
        f"🎶 {p.current.pretty()} — requested by {p.current.requester}{progress}\n<{p.current.url}>")


@bot.tree.command(description="Remove a song from the queue by its number")
@app_commands.describe(position="Number shown in /queue")
@app_commands.guild_only()
async def remove(inter: discord.Interaction, position: app_commands.Range[int, 1]):
    if not (p := await _require_player(inter)):
        return
    if position > len(p.queue):
        return await inter.response.send_message("No song at that position.", ephemeral=True)
    t = p.queue[position - 1]
    del p.queue[position - 1]
    p.prepare_ahead()
    await inter.response.send_message(f"🗑️ Removed {t.pretty()}")


@bot.tree.command(description="Shuffle the queue")
@app_commands.guild_only()
async def shuffle(inter: discord.Interaction):
    if not (p := await _require_player(inter)):
        return
    if len(p.queue) < 2:
        return await inter.response.send_message("Not enough songs to shuffle.", ephemeral=True)
    items = list(p.queue)
    random.shuffle(items)
    p.queue = deque(items)
    p.prepare_ahead()
    await inter.response.send_message("🔀 Shuffled.")


@bot.tree.command(description="Toggle looping the current song")
@app_commands.guild_only()
async def loop(inter: discord.Interaction):
    if not (p := await _require_player(inter)):
        return
    p.loop = not p.loop
    p.prepare_ahead()
    await inter.response.send_message("🔁 Loop on." if p.loop else "➡️ Loop off.")


@bot.tree.command(description="Set volume (1-100)")
@app_commands.guild_only()
async def volume(inter: discord.Interaction, percent: app_commands.Range[int, 1, 100]):
    if not (p := await _require_player(inter)):
        return
    p.volume = percent / 100
    if isinstance(p.vc.source, discord.PCMVolumeTransformer):
        p.vc.source.volume = p.volume
    await inter.response.send_message(f"🔊 Volume set to {percent}%.")


@bot.tree.command(description="Leave the voice channel")
@app_commands.guild_only()
async def leave(inter: discord.Interaction):
    if not (p := await _require_player(inter)):
        return
    await p.disconnect()
    await inter.response.send_message("👋 Bye!")


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Set DISCORD_TOKEN in a .env file next to bot.py (see .env.example).")
    # root_logger=True so the bot's own "musicbot" messages (e.g. "Logged in as ...") are shown too
    if os.getenv("VOICE_DEBUG"):   # detailed voice connection / encryption logs for troubleshooting
        for name in ("discord.voice_state", "discord.gateway", "discord.player"):
            logging.getLogger(name).setLevel(logging.DEBUG)
    bot.run(TOKEN, log_level=logging.INFO, root_logger=True)
