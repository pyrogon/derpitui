"""Browse Derpibooru in a split-pane terminal."""
import argparse
from base64 import b64decode, b64encode
import curses
from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
import fcntl
from getpass import getpass
from hashlib import sha256
from http.client import HTTPException
from io import BytesIO
import json
import locale
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import textwrap
from time import monotonic
import traceback
from unicodedata import combining, east_asian_width
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from PIL import Image, ImageDraw, ImageOps

VERSION = "1.0.0"
SITE = "https://derpibooru.org"
ACCOUNT_URL = f"{SITE}/registrations/edit"
VIDEO_FORMATS = {"webm", "mp4"}
INLINE_UNSUPPORTED = "This console does not support inline multimedia. Enter opens the file."
FEEDS = {
    "h": ("Home", "*", "created_at"),
    "t": ("Trending", "created_at.gte:3 days ago", "score"),
    "w": ("Watched", "my:watched", "created_at"),
    "u": ("Favorites", "my:faves", "created_at"),
}
ACCOUNT_FEEDS = {"Watched", "Favorites"}
SORT_LABELS = {
    "created_at": "Upload date",
    "score": "Score",
    "faves": "Favorites",
    "comments": "Comments",
    "wilson_score": "Wilson score",
    "_score": "Search relevance",
    "width": "Width",
    "height": "Height",
}
SORTS = tuple(SORT_LABELS)
MAX_PAGE_SIZE = 50
PAGE_SIZES = range(1, MAX_PAGE_SIZE + 1)
MPV_FULLSCREEN_BINDINGS = b"""LEFT playlist-prev
RIGHT playlist-next
z enable-section derpitui-zoom; show-text "Zoom: = in, - out, arrows pan, z or Esc exits"
z {derpitui-zoom} set video-zoom 0; set video-pan-x 0; set video-pan-y 0; disable-section derpitui-zoom
ESC {derpitui-zoom} set video-zoom 0; set video-pan-x 0; set video-pan-y 0; disable-section derpitui-zoom
= {derpitui-zoom} add video-zoom 0.321928
- {derpitui-zoom} add video-zoom -0.321928
LEFT {derpitui-zoom} add video-pan-x 0.08
RIGHT {derpitui-zoom} add video-pan-x -0.08
UP {derpitui-zoom} add video-pan-y 0.08
DOWN {derpitui-zoom} add video-pan-y -0.08
"""
ZOOM_PAN_KEYS = {
    curses.KEY_LEFT: (-1, 0),
    curses.KEY_RIGHT: (1, 0),
    curses.KEY_UP: (0, -1),
    curses.KEY_DOWN: (0, 1),
}
ORDER_LABELS = {"asc": "Ascending", "desc": "Descending"}
OPTIONS = ("Sort", "Order", "Filter", "Page item limit", "Account", "Choose download folder",
           "Results view", "Loop videos", "Animate GIF thumbnails")
KEY_FILE = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "derpitui" / "api-key"
LOG = logging.getLogger("derpitui")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False


HELP_ROWS = (
    (None, "Browsing"),
    ("↑ / ↓, k / j", "Move up and down the browser"),
    ("← / →", "Move left and right on the browser (Changes page in list view)"),
    ("PgUp / PgDn", "Previous / next page"),
    ("p", "Jump to a page by number"),
    ("h / t / w", "Home, Trending, or Watched"),
    ("u", "Browse your Derpibooru favorites"),
    ("r", "Reload media"),
    ("q", "quit"),
    (None, ""),
    (None, "Search and options"),
    ("/", "Search posts"),
    ("o", "Open additional options menu"),
    (None, ""),
    (None, "Media controls"),
    ("d", "View image details"),
    ("c (in Details)", "Read or close post comments"),
    ("f", "Enter full view mode"),
    ("F", "Enter fullscreen mode"),
    ("s", "Save image"),
    ("m", "Mute/unmute webm content"),
    ("v", "Adjusts webm volume"),
    ("Enter", "Open content in your default media viewer"),
    (None, ""),
    (None, "Fullscreen controls"),
    ("← / →", "jump to next image"),
    ("z", "toggle zoom in"),
    ("= / -", "zoom in and out of an image (with zoom toggled)"),
    ("↑ / ↓ / ← / →", "pan (zoom mode toggled)"),
)


def wrapped_help_rows(cols):
    rows = []
    for key, description in HELP_ROWS:
        if key is None:
            rows.append((None, description))
        else:
            first, *rest = textwrap.wrap(description, max(1, cols - 24))
            rows.append((key, first))
            rows.extend(("", line) for line in rest)
    return rows


class RequestError(Exception):
    code = "error"

    def __init__(self, message, *, code=None):
        super().__init__(message)
        if code is not None:
            self.code = code


class TemporaryRequestError(RequestError):
    pass


class MediaLimitError(RequestError):
    code = "limit"


class DebugLogHandler(RotatingFileHandler):
    def _open(self):
        def private_open(path, flags):
            fd = os.open(path, flags | os.O_NOFOLLOW, 0o600)
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                os.close(fd)
                raise
            return fd

        return open(self.baseFilename, self.mode, encoding=self.encoding, errors=self.errors,
                    opener=private_open)

    def handleError(self, record):
        # A log write failure should not print into the curses display.
        pass


def open_debug_log():
    path = KEY_FILE.with_name("debug.log")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handler = DebugLogHandler(path, maxBytes=2 * 1024 * 1024, backupCount=2,
                                  encoding="utf-8")
    except OSError as error:
        print(f"derpitui: could not open the debug log: {error}", file=sys.stderr)
        return None
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(process)d:%(threadName)s] %(message)s"
    ))
    LOG.setLevel(logging.DEBUG)
    LOG.addHandler(handler)
    return handler


def log_target(url):
    if not isinstance(url, str):
        return None
    try:
        parsed = urlparse(url)
        return f"{parsed.hostname or ''}{parsed.path}"
    except ValueError:
        return "<invalid URL>"


def log_unexpected(action, error):
    frames = traceback.extract_tb(error.__traceback__)
    stack = " > ".join(f"{Path(frame.filename).name}:{frame.lineno} {frame.name}" for frame in frames)
    LOG.error("%s failed type=%s stack=%s", action, type(error).__name__, stack)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_url(url):
    request = Request(url, headers={"User-Agent": f"derpitui/{VERSION} (terminal browser)"})
    return build_opener(NoRedirect()).open(request, timeout=8)


def fetch(url, limit, *, progress=None):
    target = log_target(url)
    started = monotonic()
    LOG.debug("http start target=%r limit=%d", target, limit)
    try:
        with open_url(url) as response:
            headers = response.headers
            LOG.debug("http headers target=%r status=%s type=%r length=%r", target,
                      getattr(response, "status", None), headers.get("Content-Type"),
                      headers.get("Content-Length"))
            if progress is None:
                data = response.read(limit + 1)
            else:
                length = headers.get("Content-Length", "")
                total = int(length) if length.isdecimal() else None
                progress.append((0, total))
                buffer = BytesIO()
                while buffer.tell() <= limit:
                    chunk = response.read1(min(64 * 1024, limit + 1 - buffer.tell()))
                    if not chunk:
                        break
                    buffer.write(chunk)
                    progress.append((buffer.tell(), total))
                data = buffer.getvalue()
    except HTTPError as error:
        code = error.code
        headers = error.headers or {}
        error.close()
        LOG.warning("http failed target=%r status=%d redirect=%r elapsed=%.3fs",
                    target, code, log_target(headers.get("Location")), monotonic() - started)
        hint = {400: " Check the query and filter.", 429: " Wait before retrying."}
        error_type = TemporaryRequestError if code in (408, 429) or 500 <= code < 600 else RequestError
        raise error_type(f"Derpibooru returned HTTP {code}." + hint.get(code, ""),
                         code=str(code)) from None
    except OSError as error:
        reason = getattr(error, "reason", error)
        LOG.warning("http failed target=%r type=%s reason=%s errno=%s elapsed=%.3fs", target,
                    type(error).__name__, type(reason).__name__, getattr(reason, "errno", None),
                    monotonic() - started)
        if isinstance(error, TimeoutError) or isinstance(reason, TimeoutError):
            raise TemporaryRequestError("Derpibooru request timed out.", code="timeout") from None
        raise TemporaryRequestError("Could not reach Derpibooru.", code="network") from None
    except HTTPException as error:
        LOG.warning("http interrupted target=%r type=%s elapsed=%.3fs", target,
                    type(error).__name__, monotonic() - started)
        raise
    LOG.debug("http received target=%r bytes=%d elapsed=%.3fs", target, len(data),
              monotonic() - started)
    if len(data) > limit:
        LOG.warning("http size limit exceeded target=%r limit=%d", target, limit)
        raise MediaLimitError("Response exceeds the size limit.")
    return data, headers


@dataclass(frozen=True)
class Search:
    query: str = "*"
    sort: str = "created_at"
    order: str = "desc"
    filter_id: int | None = None
    page: int = 1
    per_page: int = MAX_PAGE_SIZE
    feed: str = "Home"


@dataclass
class FilterPicker:
    kind: str = "system"
    page: int = 1
    query: str = ""
    selected: int = 0
    entries: list[tuple[int | None, str]] = field(default_factory=list)
    request: Future | None = None
    message: str = ""


COMMENTS_PAGE_SIZE = 20


@dataclass
class CommentsPanel:
    post_id: int
    request: Future | None = None
    entries: list = field(default_factory=list)
    next_page: int | None = 1
    offset: int = 0
    error: str = ""


class API:
    def __init__(self, key=""):
        self.key = key
        self.cache = {}

    def get(self, endpoint, **params):
        LOG.debug("api request endpoint=%s page=%s per_page=%s filter=%s authenticated=%s",
                  endpoint, params.get("page"), params.get("per_page"), params.get("filter_id"),
                  bool(self.key))
        if self.key:
            params["key"] = self.key
        cache_key = (endpoint, tuple(params.items()))
        cached = self.cache.get(cache_key)
        if cached and cached[0] > monotonic():
            LOG.debug("api cache hit endpoint=%s", endpoint)
            return cached[1]
        data, headers = fetch(f"{SITE}/api/v1/json/{endpoint}?{urlencode(params)}", 8_000_000)
        try:
            result = json.loads(data)
        except (UnicodeError, ValueError):
            LOG.warning("api invalid JSON endpoint=%s bytes=%d", endpoint, len(data))
            raise RequestError("Derpibooru returned invalid JSON.") from None
        if not isinstance(result, dict):
            LOG.warning("api unexpected response endpoint=%s type=%s", endpoint, type(result).__name__)
            raise RequestError("Derpibooru returned an unexpected response.")
        control = headers.get("Cache-Control", "").lower()
        ttl = re.search(r"\bmax-age=(\d+)", control)
        if ttl and "no-store" not in control and "no-cache" not in control:
            if len(self.cache) >= 32:
                self.cache.pop(next(iter(self.cache)), None)
            self.cache[cache_key] = (monotonic() + min(int(ttl[1]), 300), result)
        return result

    def search(self, search):
        params = dict(q=search.query, sf=search.sort, sd=search.order,
                      page=search.page, per_page=search.per_page)
        if search.filter_id is not None:
            params["filter_id"] = search.filter_id
        result = self.get("search/images", **params)
        if not isinstance(result.get("images"), list) or not isinstance(result.get("total"), int):
            raise RequestError("Search results are missing from the response.")
        return result["images"], result["total"]

    def comments(self, post_id, page):
        result = self.get("search/comments", q=f"image_id:{post_id}",
                          page=page, per_page=COMMENTS_PAGE_SIZE)
        comments, total = result.get("comments"), result.get("total")
        if not isinstance(comments, list) or type(total) is not int:
            raise RequestError("Comments are missing from the response.")
        if any(not isinstance(comment, dict) or comment.get("image_id") != post_id
               for comment in comments):
            raise RequestError("Derpibooru returned comments for a different post.")
        return comments, total


    def filters(self, kind, page, query=""):
        if query:
            result = self.get("search/filters", q=query, page=page)
        else:
            result = self.get(f"filters/{kind}", page=page)
        if not isinstance(result.get("filters"), list):
            raise RequestError("Filters are missing from the response.")
        return result["filters"]


def write_private_file(destination, data):
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent,
                                     delete=False) as output:
        path = Path(output.name)
        try:
            output.write(data)
            output.close()
            path.replace(destination)
        finally:
            path.unlink(missing_ok=True)


def save_key(key):
    write_private_file(KEY_FILE, key + "\n")


def load_last_query():
    try:
        return KEY_FILE.with_name("last-search").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""


def load_download_folder():
    try:
        folder = Path(KEY_FILE.with_name("download-folder").read_text(encoding="utf-8").strip())
        if folder.is_absolute():
            return folder
    except (OSError, ValueError):
        pass
    return Path.home() / "Downloads" / "Derpitui"


def save_download_folder(value):
    folder = Path(value).expanduser().absolute()
    folder.mkdir(parents=True, exist_ok=True)
    write_private_file(KEY_FILE.with_name("download-folder"), str(folder) + "\n")
    return folder


def load_options():
    try:
        data = json.loads(KEY_FILE.with_name("options.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    choices = {
        "sort": SORTS,
        "order": tuple(ORDER_LABELS),
        "per_page": PAGE_SIZES,
        "grid_view": (True, False),
        "loop_videos": (True, False),
        "animate_gif_thumbnails": (True, False),
    }
    return {name: data[name] for name, values in choices.items()
            if name in data and type(data[name]) is type(values[0]) and data[name] in values}


def filter_preference_path(key):
    profile = sha256(key.encode("utf-8")).hexdigest() if key else "guest"
    return KEY_FILE.with_name(f"filter-{profile}.json")


def load_filter_preference(key):
    try:
        data = json.loads(filter_preference_path(key).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, ""
    if isinstance(data, dict):
        filter_id, name = data.get("id"), data.get("name")
        if type(filter_id) is int and filter_id > 0 and isinstance(name, str):
            return filter_id, name
    return None, ""


def save_filter_preference(key, filter_id, name):
    path = filter_preference_path(key)
    if filter_id is None:
        path.unlink(missing_ok=True)
    else:
        write_private_file(path, json.dumps({"id": filter_id, "name": name}) + "\n")


def sign_in(key):
    api = API(key)
    api.filters("user", 1)
    save_key(key)
    return api


def load_key():
    override = os.environ.get("DERPIBOORU_API_KEY", "").strip()
    if override:
        return override
    try:
        return KEY_FILE.read_text().strip()
    except FileNotFoundError:
        return ""


@dataclass(frozen=True)
class PreviewImage:
    size: tuple[int, int]
    frames: list[tuple[str, int]]
    loops: int
    video: bool = False
    sixel: str = ""
    picture: Image.Image | None = field(default=None, repr=False, compare=False)


def thumbnail(url, fallback=None, max_size=900, stream_large_gif=False, *, progress=None):
    try:
        return decode_media(url, max_size=max_size, progress=progress)
    except RequestError as error:
        if stream_large_gif and isinstance(error, MediaLimitError):
            raise
        if fallback and media_url(fallback):
            LOG.debug("preview fallback target=%r fallback=%r code=%s",
                      log_target(url), log_target(fallback), error.code)
            if progress is not None:
                progress.append((0, None))
            return decode_media(fallback, animate=False, progress=progress)
        raise


PREVIEW_BYTE_LIMIT = 12_000_000


def decode_media(url, animate=True, max_size=900, *, sixel_bounds=None, original=False,
                 sixel_source=False, progress=None, badge=None, data=None):
    if data is None:
        data, _ = fetch(url, 40_000_000 if original else PREVIEW_BYTE_LIMIT, progress=progress)
    target = log_target(url)
    try:
        with Image.open(BytesIO(data)) as source:
            LOG.debug("decode source target=%r format=%s size=%s animate=%s original=%s badge=%s",
                      target, source.format, source.size, animate, original, bool(badge))
            area = source.width * source.height
            pixel_limit = 64_000_000 if original else (24_000_000 if max_size > 900 else 4_000_000)
            if area > pixel_limit:
                raise MediaLimitError("Thumbnail exceeds the pixel limit.")
            if sixel_source:
                picture = ImageOps.exif_transpose(source).convert("RGB")
                picture.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
                LOG.debug("decode ready target=%r format=sixel-source size=%s", target, picture.size)
                return PreviewImage(picture.size, [], loops=1, picture=picture)
            if sixel_bounds is not None:
                picture = ImageOps.exif_transpose(source).convert("RGB")
                picture.thumbnail(sixel_bounds, Image.Resampling.LANCZOS)
                if badge:
                    picture = add_thumbnail_badge(picture, *badge)
                LOG.debug("decode ready target=%r format=sixel size=%s", target, picture.size)
                return PreviewImage(picture.size, [], loops=1, sixel=encode_sixel(picture), picture=picture)
            animated = animate and source.format == "GIF" and source.is_animated
            loops = source.info.get("loop")
            # GIF counts repeats after the initial play. Kitty counts full plays.
            plays = 1 if loops is None else loops + 1
            kitty_loops = 1 if loops == 0 else plays + 1
            frames = []
            payload_size = 0
            index = 0
            while True:
                picture = ImageOps.exif_transpose(source).convert("RGBA")
                limit = 360 if animated else max_size
                picture.thumbnail((limit, limit), Image.Resampling.LANCZOS)
                if badge:
                    picture = add_thumbnail_badge(picture, *badge)
                png = BytesIO()
                picture.save(png, format="PNG")
                payload = b64encode(png.getvalue()).decode("ascii")
                payload_size += len(payload)
                if payload_size > 16_000_000:
                    raise MediaLimitError("Media exceeds the preloaded preview limit.")
                frames.append((payload, max(20, source.info.get("duration") or 100)))
                if not animated:
                    break
                index += 1
                try:
                    source.seek(index)
                except EOFError:
                    break
                if index >= 300 or index * area > 100_000_000:
                    raise MediaLimitError("Animation exceeds the preloaded preview limit.")
            LOG.debug("decode ready target=%r format=png size=%s frames=%d encoded_bytes=%d",
                      target, picture.size, len(frames), payload_size)
            return PreviewImage(picture.size, frames, kitty_loops)
    except Image.DecompressionBombError:
        LOG.warning("decode exceeded Pillow pixel limit target=%r", target)
        raise MediaLimitError("Thumbnail exceeds the pixel limit.") from None
    except MediaLimitError as error:
        LOG.warning("decode limit target=%r detail=%s", target, error)
        raise
    except (OSError, ValueError) as error:
        LOG.warning("decode failed target=%r bytes=%d type=%s", target, len(data), type(error).__name__)
        raise RequestError("Thumbnail format could not be decoded.", code="decode") from None


def add_thumbnail_badge(picture, label, bounds):
    size = fit_media(*picture.size, *bounds)
    picture = picture.resize(size, Image.Resampling.LANCZOS)
    left, top, right, bottom = ImageDraw.Draw(picture).textbbox((0, 0), label)
    badge = Image.new(picture.mode, (right - left + 6, bottom - top + 4), "#212121")
    ImageDraw.Draw(badge).text((3 - left, 2 - top), label, fill="white")
    badge.thumbnail(picture.size, Image.Resampling.LANCZOS)
    picture.paste(badge, (picture.width - badge.width, picture.height - badge.height))
    return picture


SIXEL_CHARS = bytes(range(63, 127)) + bytes(192)
SIXEL_RUN = re.compile(r"(.)\1{3,}")


def encode_sixel(picture):
    # Quantize once, then encode six horizontal rows per Sixel band.
    indexed = picture.quantize(colors=64, method=Image.Quantize.FASTOCTREE,
                               dither=Image.Dither.NONE)
    width, height = indexed.size
    palette = indexed.getpalette()
    pixels = indexed.tobytes()
    parts = [f'\x1bP0;1;0q"1;1;{width};{height}']
    for _, color in indexed.getcolors():
        rgb = [round(channel * 100 / 255) for channel in palette[color * 3:color * 3 + 3]]
        parts.append(f"#{color};2;{rgb[0]};{rgb[1]};{rgb[2]}")
    for y in range(0, height, 6):
        masks = {}
        for bit in range(min(6, height - y)):
            start = (y + bit) * width
            mask = 1 << bit
            for x, color in enumerate(pixels[start:start + width]):
                columns = masks.get(color)
                if columns is None:
                    masks[color] = columns = bytearray(width)
                columns[x] |= mask
        band = []
        for color, columns in masks.items():
            chars = columns.rstrip(b"\0").translate(SIXEL_CHARS).decode("ascii")
            runs = SIXEL_RUN.sub(lambda match: f"!{len(match[0])}{match[1]}", chars)
            band.append(f"#{color}{runs}")
        parts.append("$".join(band))
        if y + 6 < height:
            parts.append("-")
    parts.append("\x1b\\")
    return "".join(parts)


@dataclass(frozen=True)
class ThumbnailFailure:
    retry_at: float | None
    attempts: int
    code: str


@dataclass(frozen=True)
class CachedThumbnail:
    still: PreviewImage
    animation: PreviewImage | None = None
    gif: bytes | None = field(default=None, repr=False)


def decode_thumbnail(url, bounds, badge, animate, cached):
    data = cached.gif if cached is not None else fetch(url, PREVIEW_BYTE_LIMIT)[0]
    options = dict(max_size=320, sixel_bounds=bounds, badge=badge, data=data)
    if animate:
        try:
            image = decode_media(url, **options)
        except RequestError as error:
            LOG.debug("thumbnail animation unavailable target=%r code=%s", log_target(url), error.code)
        else:
            if len(image.frames) <= 1:
                return CachedThumbnail(image)
            still = cached.still if cached is not None else replace(image, frames=image.frames[:1])
            return CachedThumbnail(still, animation=image)
    still = cached.still if cached is not None else decode_media(url, animate=False, **options)
    # Keep the GIF bytes until an animation is requested so toggling can reuse the download.
    gif = data if not animate and bounds is None and is_gif({}, url) else None
    return CachedThumbnail(still, gif=gif)


class Thumbnails:
    def __init__(self):
        self.executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="thumbnail")
        self.pending = {}
        self.cache = OrderedDict()

    def collect(self):
        for key, (future, attempts, queued_at) in list(self.pending.items()):
            if not future.done():
                continue
            del self.pending[key]
            target, elapsed = log_target(key[0]), monotonic() - queued_at
            try:
                image = future.result()
            except (RequestError, HTTPException) as error:
                retryable = isinstance(error, (TemporaryRequestError, HTTPException)) and attempts < 3
                delay = (5 if attempts == 1 else 15) if retryable else None
                code = error.code if isinstance(error, RequestError) else "read err"
                self.cache[key] = ThumbnailFailure(
                    monotonic() + delay if delay is not None else None, attempts, code
                )
                LOG.warning("thumbnail failed target=%r code=%s attempt=%d retry_in=%s elapsed=%.3fs",
                            target, code, attempts, delay, elapsed)
            except Exception as error:
                log_unexpected(f"thumbnail target={target!r}", error)
                self.cache[key] = ThumbnailFailure(None, attempts, "error")
            else:
                self.cache[key] = image
                LOG.debug("thumbnail ready target=%r size=%s frames=%d attempt=%d elapsed=%.3fs",
                          target, image.still.size, len((image.animation or image.still).frames),
                          attempts, elapsed)
            if len(self.cache) > 128:
                self.cache.popitem(last=False)

    def get(self, url, bounds=None, *, foreground=False, badge=None, animate=False):
        if url is None:
            return None
        animate = animate and bounds is None and is_gif({}, url)
        key = (url, bounds, badge)
        cached = self.cache.get(key)
        attempts = 0
        if cached is not None:
            self.cache.move_to_end(key)
        if isinstance(cached, ThumbnailFailure):
            if cached.retry_at is None or monotonic() < cached.retry_at:
                return None
            attempts = cached.attempts
            cached = None
        if cached is not None and (not animate or cached.gif is None):
            return (cached.animation or cached.still) if animate else cached.still
        # Reserve a worker for the highlighted result while the grid is loading.
        if key not in self.pending and len(self.pending) < (3 if foreground else 2):
            queued_at = monotonic()
            LOG.debug("thumbnail queued target=%r bounds=%s foreground=%s animate=%s "
                      "attempt=%d pending=%d", log_target(url), bounds, foreground, animate,
                      attempts + 1, len(self.pending))
            future = self.executor.submit(decode_thumbnail, url, bounds, badge, animate, cached)
            self.pending[key] = (future, attempts + 1, queued_at)
        return cached.still if cached is not None else None

    def tile_status(self, url, bounds, badge):
        if url is None:
            return "no img"
        key = (url, bounds, badge)
        failure = self.cache.get(key)
        if key not in self.pending and isinstance(failure, ThumbnailFailure):
            return failure.code
        return "load"

    def retry_failures(self):
        failed = [key for key, image in self.cache.items() if isinstance(image, ThumbnailFailure)]
        for key in failed:
            del self.cache[key]
        LOG.debug("thumbnail retry reset failures=%d", len(failed))

    def close(self):
        LOG.debug("thumbnail pool closing pending=%d cached=%d", len(self.pending), len(self.cache))
        self.executor.shutdown(wait=False, cancel_futures=True)


class VideoStream:
    def __init__(self, url, executor, size, muted, position=0, loop=False, *, sixel=False,
                 still=False, volume=100):
        player = shutil.which("mpv")
        if not player:
            raise RequestError("Install mpv for inline media.")
        width, height = size
        LOG.debug("mpv preview start target=%r size=%s muted=%s volume=%d loop=%s sixel=%s still=%s",
                  log_target(url), size, muted, volume, loop, sixel, still)
        self.frames = deque(maxlen=1)
        self.size = size
        self.position = position
        self.started = False
        self.paused_for_cache = False
        self.buffer_percent = None
        self.messages = b""
        self.sixel = sixel
        self.still = still
        self.control = None
        child = None
        playback = ["--frames=1", "--no-audio"] if still else [
            "--vf=lavfi=[fps=15]", f"--start={position:.3f}",
        ]
        try:
            if not still:
                self.control, child = socket.socketpair()
                self.control.setblocking(False)
                fd = child.fileno()
                playback.append(f"--input-ipc-client=fd://{fd}")
            self.process = subprocess.Popen(
                [player, "--no-config", "--no-terminal", "--no-input-terminal",
                 "--no-load-scripts", "--no-ytdl", "--no-autoload-files", "--no-osc",
                 f"--mute={'yes' if muted else 'no'}", f"--volume={volume}",
                 "--audio-fallback-to-null=yes", "--no-sub", "--osd-level=0", "--network-timeout=8",
                 "--tls-verify=yes", "--vo=kitty", "--vo-kitty-alt-screen=no",
                 "--vo-kitty-config-clear=no", "--vo-kitty-cols=40", "--vo-kitty-rows=20",
                 f"--vo-kitty-width={width}", f"--vo-kitty-height={height}", *playback,
                 *(["--loop-file=inf"] if loop else []), "--", url],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                pass_fds=(child.fileno(),) if child is not None else (),
            )
        except OSError:
            if self.control is not None:
                self.control.close()
            raise RequestError("Could not start mpv. Press Enter for the external player.") from None
        finally:
            if child is not None:
                child.close()
        if self.control is not None:
            try:
                self.send_command("observe_property", 1, "time-pos")
                self.send_command("observe_property", 2, "paused-for-cache")
                self.send_command("observe_property", 3, "cache-buffering-state")
            except OSError:
                self.close()
                self.process.stdout.close()
                self.process.wait()
                raise RequestError("Could not connect mpv preview controls.") from None
        self.reader = executor.submit(self.read_frames)

    def send_command(self, *args):
        command = json.dumps({"command": args}) + "\n"
        self.control.sendall(command.encode("ascii"))

    def playback_position(self):
        if self.control is None:
            return self.position
        try:
            chunk = self.control.recv(65536)
        except OSError:
            return self.position
        messages = (self.messages + chunk).split(b"\n")
        self.messages = messages.pop()[-65536:]
        for message in messages:
            try:
                event = json.loads(message)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict) or event.get("event") != "property-change":
                continue
            name, value = event.get("name"), event.get("data")
            if name == "paused-for-cache":
                paused = value is True
                if paused != self.paused_for_cache:
                    LOG.debug("mpv cache paused=%s position=%.3fs cache_percent=%s",
                              paused, self.position, self.buffer_percent)
                    self.paused_for_cache = paused
            elif name == "cache-buffering-state":
                self.buffer_percent = (
                    int(value) if type(value) in (int, float) and 0 <= value <= 100 else None
                )
            elif name == "time-pos" and isinstance(value, (int, float)) and math.isfinite(value):
                self.position = max(0, value)
        return self.position

    def set_property(self, name, value):
        if self.control is None:
            return
        LOG.debug("mpv set property=%s value=%r", name, value)
        try:
            self.send_command("set_property", name, value)
        except (BrokenPipeError, ConnectionResetError):
            # A preview can end between checking its state and sending a command.
            return
        except OSError:
            if self.control.fileno() >= 0 and self.process.poll() is None:
                raise RequestError("Could not change the preview setting.") from None

    def read_frames(self):
        try:
            with self.process.stdout as pipe:
                for frame in self.frames_from_mpv(pipe, self.size, sixel=self.sixel, still=self.still):
                    # Keep the latest frame so a busy terminal cannot delay the audio.
                    self.frames.append(frame)
                    if self.still:
                        break
        finally:
            self.close()
            exit_code = self.process.wait()
            LOG.debug("mpv preview ended status=%s size=%s", exit_code, self.size)

    @staticmethod
    def frames_from_mpv(pipe, expected_size, *, sixel=False, still=False):
        # mpv writes Kitty commands to a private pipe. Consume only RGB image data.
        pending = b""
        pixels = bytearray()
        dimensions = None
        while chunk := pipe.read1(16384):
            packets = (pending + chunk).split(b"\x1b\\")
            pending = packets.pop()[-8192:]
            for packet in packets:
                _, marker, command = packet.rpartition(b"\x1b_G")
                options, separator, payload = command.partition(b";")
                if not marker or not separator:
                    continue
                keys = dict(field.split(b"=", 1) for field in options.split(b",") if b"=" in field)
                if keys.get(b"a") == b"T":
                    pixels.clear()
                    width, height = keys.get(b"s", b""), keys.get(b"v", b"")
                    dimensions = None
                    if keys.get(b"f") == b"24" and width.isdigit() and height.isdigit():
                        size = (int(width), int(height))
                        if size == expected_size:
                            dimensions = size
                elif b"a" in keys:
                    dimensions = None
                if dimensions is None:
                    continue
                pixels.extend(payload)
                length = dimensions[0] * dimensions[1] * 3
                expected = ((length + 2) // 3) * 4
                if len(pixels) < expected and keys.get(b"m") == b"1":
                    continue
                if len(pixels) == expected:
                    try:
                        picture = Image.frombytes("RGB", dimensions, b64decode(pixels, validate=True))
                    except ValueError:
                        pass
                    else:
                        if sixel:
                            yield PreviewImage(picture.size, [], loops=1, video=not still,
                                               sixel=encode_sixel(picture), picture=picture)
                        else:
                            png = BytesIO()
                            picture.save(png, format="PNG", compress_level=1)
                            frame = b64encode(png.getvalue()).decode("ascii")
                            yield PreviewImage(picture.size, [(frame, 0)], loops=1, video=True)
                dimensions = None

    def close(self):
        if self.control is not None:
            self.control.close()
        if self.process.poll() is None:
            self.process.kill()


def is_video(post, url):
    format_name = str(post.get("format", "")).lower()
    if format_name in VIDEO_FORMATS or str(post.get("mime_type", "")).startswith("video/"):
        return True
    return bool(media_url(url) and Path(urlparse(url).path).suffix.lower()[1:] in VIDEO_FORMATS)


def is_gif(post, url):
    return (str(post.get("format", "")).lower() == "gif"
            or post.get("mime_type") == "image/gif"
            or bool(media_url(url) and urlparse(url).path.lower().endswith(".gif")))


def thumbnail_label(post):
    url = original_media_url(post)
    if is_gif(post, url):
        return "GIF"
    if is_video(post, url):
        extension = Path(urlparse(url).path).suffix.lower()[1:] if url else ""
        formats = (str(post.get("format", "")).lower(),
                   str(post.get("mime_type", "")).lower().removeprefix("video/"), extension)
        labels = {"webm": "WebM", "mp4": "MP4"}
        return next((labels[fmt] for fmt in formats if fmt in labels), "Video")
    return None


def media_url(url):
    if not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
    except ValueError:
        return False
    return parsed.scheme == "https" and (
        host in {"derpicdn.net", "derpibooru.org"} or host.endswith(".derpicdn.net")
    )


def original_media_url(post):
    urls = ((post.get("representations") or {}).get("full"), post.get("view_url"))
    return next((url for url in urls if media_url(url)), None)


def download_media(post, folder, progress=None):
    url = original_media_url(post)
    if url is None:
        raise RequestError("Original media URL is unavailable.")
    post_id = post.get("id")
    if type(post_id) is not int or post_id < 1:
        raise RequestError("The selected post has no valid image ID.")
    LOG.debug("download start post=%d target=%r", post_id, log_target(url))
    suffix = Path(urlparse(url).path).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        format_name = str(post.get("format", "")).lower()
        suffix = f".{format_name}" if re.fullmatch(r"[a-z0-9]{1,8}", format_name) else ".bin"
    destination = folder / f"{post_id}{suffix}"
    folder.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise RequestError(f"{destination.name} already exists.")
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".derpitui-", suffix=".part", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            received = 0
            with open_url(url) as response:
                if response.headers.get_content_type() in {"text/html", "application/json"}:
                    raise RequestError("The server returned a page instead of the media file.")
                length = response.headers.get("Content-Length", "")
                total = int(length) if length.isdecimal() else None
                LOG.debug("download headers post=%d bytes=%s", post_id, total)
                if progress is not None:
                    progress.append((received, total))
                for chunk in iter(lambda: response.read1(64 * 1024), b""):
                    handle.write(chunk)
                    received += len(chunk)
                    if progress is not None:
                        progress.append((received, total))
            if not received or (total is not None and received != total):
                raise RequestError("Download incomplete. Press s to retry.")
            handle.close()
            # Reserve the name exclusively, then publish the complete file in one rename.
            try:
                with destination.open("xb"):
                    pass
            except FileExistsError:
                raise RequestError(f"{destination.name} already exists.") from None
            try:
                temporary.replace(destination)
            except OSError:
                destination.unlink(missing_ok=True)
                raise
        except HTTPError as error:
            code = error.code
            error.close()
            raise RequestError(f"Download failed. Derpibooru returned HTTP {code}.",
                               code=str(code)) from None
        except HTTPException:
            raise RequestError("Download interrupted. Press s to retry.") from None
        finally:
            temporary.unlink(missing_ok=True)
    LOG.debug("download complete post=%d bytes=%d", post_id, received)
    return destination


@dataclass(frozen=True)
class WindowFullscreen:
    address: str
    internal: int
    client: int

    @classmethod
    def active_terminal(cls):
        try:
            window = json.loads(hyprctl("-j", "activewindow"))
        except ValueError:
            raise RequestError("Could not read the active Hyprland window.") from None
        if not isinstance(window, dict):
            raise RequestError("No active Hyprland window.")
        address, pid = window.get("address"), window.get("pid")
        internal, client = window.get("fullscreen"), window.get("fullscreenClient")
        if not isinstance(address, str) or not re.fullmatch(r"0x[0-9a-fA-F]+", address):
            raise RequestError("No active Hyprland window.")
        if not terminal_owns_window(pid):
            raise RequestError("Focus Derpitui’s terminal before entering fullscreen.")
        if any(type(state) is not int or state not in range(4) for state in (internal, client)):
            raise RequestError("Could not read the terminal’s fullscreen state.")
        return cls(address, internal, client)

    def apply(self):
        command = (
            'hl.dsp.window.fullscreen_state({window="address:' + self.address + '", '
            f'internal={self.internal}, client={self.client}, action="set"}})'
        )
        if hyprctl("dispatch", command).strip() != "ok":
            raise RequestError("Hyprland could not change the terminal’s fullscreen state.")


def hyprctl(*args):
    try:
        return subprocess.run(["hyprctl", *args], capture_output=True, text=True, check=True,
                              timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        raise RequestError("Could not reach the Hyprland window manager.") from None


def terminal_owns_window(window_pid):
    if type(window_pid) is not int or window_pid <= 1:
        return False
    if os.environ.get("KITTY_PID") == str(window_pid):
        return True
    pid = os.getppid()
    while pid > 1:
        if pid == window_pid:
            return True
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            pid = int(fields[1])
        except (OSError, IndexError, ValueError):
            break
    return False


@dataclass(frozen=True)
class TerminalInfo:
    name: str
    term: str | None
    program: str | None
    multiplexer: str | None


def detect_terminal(environment=None) -> TerminalInfo:
    """Identify the terminal emulator and multiplexer from session variables."""
    environment = os.environ if environment is None else environment
    term = environment.get("TERM")
    program = environment.get("TERM_PROGRAM")
    term_name = (term or "").lower()
    term_family = term_name.partition("-")[0]
    if environment.get("TMUX") or term_family == "tmux":
        multiplexer = "tmux"
    elif environment.get("STY"):
        multiplexer = "GNU Screen"
    elif term_family == "screen":
        multiplexer = "screen-compatible"
    else:
        multiplexer = None

    # Generic terminal types such as xterm-256color are shared by several emulators.
    names_by_term = {
        "xterm-kitty": "Kitty",
        "xterm-ghostty": "Ghostty",
        "wezterm": "WezTerm",
        "foot": "foot",
        "foot-extra": "foot",
        "alacritty": "Alacritty",
        "alacritty-direct": "Alacritty",
    }
    names_by_program = {
        "kitty": "Kitty",
        "ghostty": "Ghostty",
        "wezterm": "WezTerm",
        "iterm.app": "iTerm2",
        "apple_terminal": "macOS Terminal",
        "vscode": "VS Code",
        "alacritty": "Alacritty",
    }
    name = names_by_term.get(term_name) or names_by_program.get((program or "").lower())
    if name is None:
        names_by_variable = {
            "KITTY_PID": "Kitty",
            "KONSOLE_VERSION": "Konsole",
            "WEZTERM_PANE": "WezTerm",
            "GHOSTTY_RESOURCES_DIR": "Ghostty",
            "ALACRITTY_WINDOW_ID": "Alacritty",
            "XTERM_VERSION": "xterm",
        }
        matches = {emulator for variable, emulator in names_by_variable.items() if environment.get(variable)}
        # Shells can inherit variables from the terminal that launched the current one.
        if len(matches) == 1:
            name = matches.pop()
    return TerminalInfo(name or "Unknown", term, program, multiplexer)


def cell_pixels():
    try:
        rows, cols, pixels_x, pixels_y = struct.unpack(
            "HHHH", fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, bytes(8))
        )
        if rows and cols and pixels_x and pixels_y:
            return pixels_x / cols, pixels_y / rows
    except OSError:
        pass
    return 8, 16


def fit_media(width, height, max_width, max_height):
    if not (isinstance(width, int) and width > 0 and isinstance(height, int) and height > 0):
        width, height = 16, 9
    scale = min(max_width / width, max_height / height)
    return max(2, round(width * scale)), max(2, round(height * scale))


def zoom_geometry(size, bounds, zoom, pan=(0, 0)):
    width, height = size
    max_width, max_height = bounds
    scale = min(max_width / width, max_height / height) * zoom
    crop_width = min(width, max(1, round(max_width / scale)))
    crop_height = min(height, max(1, round(max_height / scale)))
    x = round((width - crop_width) * (pan[0] + 1) / 2)
    y = round((height - crop_height) * (pan[1] + 1) / 2)
    output = (min(max_width, max(1, round(crop_width * scale))),
              min(max_height, max(1, round(crop_height * scale))))
    return (x, y, x + crop_width, y + crop_height), output


class KittyPreview:
    def __init__(self):
        self.supported = False
        self.animation = False
        self.sixel_available = False
        self.image_ids = secrets.SystemRandom().sample(range(1, 2**31), 2)
        self.image_id = self.image_ids[0]
        self.placement = None

    def probe(self, screen, terminal=None):
        terminal = terminal or detect_terminal()
        still_id, animation_id = self.image_ids
        pixel = "s=1,v=1,f=24,t=d;AAAA"
        sys.stdout.write(f"\x1b_Ga=q,i={still_id},{pixel}\x1b\\"
                         f"\x1b_Ga=t,i={animation_id},q=2,{pixel}\x1b\\"
                         f"\x1b_Ga=f,i={animation_id},{pixel}\x1b\\"
                         f"\x1b_Ga=d,d=I,i={animation_id},q=2;\x1b\\"
                         "\x1b[c")
        sys.stdout.flush()

        # Some terminals can return device attributes before the graphics replies.
        # Give any late replies a short window before deciding what is supported.
        attributes = re.compile(r"\x1b\[\?([0-9;]*)c")
        graphics = re.compile(r"\x1b_G([^;\x1b]*);([^\x1b]*)\x1b\\")
        deadline = monotonic() + 0.35
        replies = ""
        keys = []
        received_attributes = False
        while (remaining := deadline - monotonic()) > 0:
            screen.timeout(max(1, round(remaining * 1000)))
            try:
                key = screen.get_wch()
            except curses.error:
                break
            if isinstance(key, str):
                replies += key
                if not received_attributes and attributes.search(replies):
                    received_attributes = True
                    deadline = min(deadline, monotonic() + 0.12)
            else:
                keys.append(key)

        acknowledged = set()
        for match in graphics.finditer(replies):
            options, status = match.groups()
            if status == "OK":
                acknowledged.update(options.split(","))
        konsole = terminal.name == "Konsole" and terminal.multiplexer is None
        self.supported = f"i={still_id}" in acknowledged or konsole
        self.animation = self.supported and f"i={animation_id}" in acknowledged
        reply = attributes.search(replies)
        self.sixel_available = bool(reply and "4" in reply[1].split(";")[1:])
        LOG.debug("terminal probe kitty=%s animation=%s sixel=%s konsole=%s",
                  f"i={still_id}" in acknowledged, self.animation, self.sixel_available, konsole)

        # Keep any keys typed while the terminal was answering the probe.
        keys.extend(attributes.sub("", graphics.sub("", replies)))
        for key in reversed(keys):
            try:
                curses.unget_wch(key) if isinstance(key, str) else curses.ungetch(key)
            except curses.error:
                break

    def clear(self):
        if self.placement is not None:
            LOG.debug("kitty clear image_id=%d", self.image_id)
            self.delete(self.image_id)
            sys.stdout.flush()
            self.placement = None

    def delete(self, image_id):
        sys.stdout.write(f"\x1b_Ga=d,d=I,i={image_id},q=2;\x1b\\")

    def show(self, image, y, x, width, height, *, zoom=1, pan=(0, 0), damaged_rows=()):
        cell_width, cell_height = cell_pixels()
        bounds = (max(1, width * cell_width), max(1, height * cell_height))
        (left, top, right, bottom), (pixels_w, pixels_h) = zoom_geometry(image.size, bounds, zoom, pan)
        columns = max(1, round(pixels_w / cell_width))
        lines = max(1, round(pixels_h / cell_height))
        x += (width - columns) // 2
        y += (height - lines) // 2
        crop = ""
        if (left, top, right, bottom) != (0, 0, *image.size):
            crop = f",x={left},y={top},w={right - left},h={bottom - top}"
        placement = (id(image), y, x, columns, lines, crop)
        if placement == self.placement:
            if damaged_rows and any(row in damaged_rows for row in range(y, y + lines)):
                # WezTerm attaches graphics to text cells. Replace damaged cells
                # using the cached image data, including any animation frames.
                sys.stdout.write(f"\x1b7\x1b[{y + 1};{x + 1}H"
                                 f"\x1b_Ga=p,i={self.image_id},q=2,C=1,c={columns},r={lines}{crop};\x1b\\"
                                 "\x1b8")
                sys.stdout.flush()
            return
        if image.video:
            first, _ = image.frames[0]
            self.show_video_frame(first, y, x, columns, lines, crop)
            self.placement = placement
            return
        self.clear()
        sys.stdout.write(f"\x1b7\x1b[{y + 1};{x + 1}H")
        first, duration = image.frames[0]
        self.transmit(f"a=T,C=1,c={columns},r={lines}{crop}", first)
        sys.stdout.write("\x1b8")
        if len(image.frames) > 1:
            sys.stdout.write(f"\x1b_Ga=a,i={self.image_id},q=2,r=1,z={duration};\x1b\\")
            for frame, duration in image.frames[1:]:
                self.transmit(f"a=f,z={duration}", frame)
            sys.stdout.write(f"\x1b_Ga=a,i={self.image_id},q=2,s=3,v={image.loops};\x1b\\")
        sys.stdout.flush()
        self.placement = placement
        LOG.debug("kitty placement sent image_id=%d size=%s row=%d col=%d cells=%dx%d frames=%d",
                  self.image_id, image.size, y, x, columns, lines, len(image.frames))

    def show_video_frame(self, data, y, x, columns, lines, crop):
        previous = self.image_id if self.placement is not None else None
        first, second = self.image_ids
        self.image_id = second if previous == first else first
        # Upload separately, then swap placements without exposing a blank frame.
        self.transmit("a=t", data)
        sys.stdout.write(f"\x1b7\x1b[{y + 1};{x + 1}H"
                         f"\x1b_Ga=p,i={self.image_id},q=2,C=1,c={columns},r={lines}{crop};\x1b\\")
        if previous is not None:
            self.delete(previous)
        sys.stdout.write("\x1b8")
        sys.stdout.flush()
        if previous is None:
            LOG.debug("kitty video placement sent image_id=%d row=%d col=%d cells=%dx%d",
                      self.image_id, y, x, columns, lines)

    def transmit(self, action, data):
        command, separator, details = action.partition(",")
        options = f"{command},f=100,t=d,i={self.image_id},q=2,"
        if separator:
            options += f"{details},"
        for offset in range(0, len(data), 4096):
            more = int(offset + 4096 < len(data))
            sys.stdout.write(f"\x1b_G{options}m={more};{data[offset:offset + 4096]}\x1b\\")
            options = "q=2,"


class SixelPreview:
    supported = True
    animation = False

    def __init__(self):
        self.image = None
        self.area = None

    def clear(self):
        if self.area is None:
            return
        y, x, columns, rows = self.area
        LOG.debug("sixel clear area=%s", self.area)
        commands = [f"\x1b[{row + 1};{x + 1}H\x1b[{columns}X" for row in range(y, y + rows)]
        sys.stdout.write("\x1b7" + "".join(commands) + "\x1b8")
        sys.stdout.flush()
        self.image = self.area = None

    def show(self, image, y, x, width, height, *, zoom=1, pan=(0, 0)):
        cell_width, cell_height = cell_pixels()
        payload = image.sixel
        size = image.size
        bounds = (max(1, math.floor(width * cell_width)),
                  max(1, math.floor(height * cell_height)))
        if image.picture is not None and (not payload or zoom != 1
                                          or size[0] > bounds[0] or size[1] > bounds[1]):
            crop, size = zoom_geometry(image.size, bounds, zoom, pan)
        else:
            crop = None
        columns = math.ceil(size[0] / cell_width)
        rows = math.ceil(size[1] / cell_height)
        if (not payload and crop is None) or columns > width or rows > height:
            self.clear()
            return
        y += (height - rows) // 2
        x += (width - columns) // 2
        area = (y, x, columns, rows)
        if area != self.area:
            self.clear()
        if image is self.image and crop == self.crop and size == self.size:
            return
        if crop is not None:
            picture = image.picture.resize(size, Image.Resampling.LANCZOS, box=crop)
            payload = encode_sixel(picture)
        sys.stdout.write(f"\x1b7\x1b[{y + 1};{x + 1}H{payload}\x1b8")
        sys.stdout.flush()
        if not image.video or self.area is None:
            LOG.debug("sixel placement sent area=%s size=%s bytes=%d", area, size, len(payload))
        self.image = image
        self.area = area
        self.crop = crop
        self.size = size


VIEWER_MEDIA_ROW = 5


def viewer_height(rows):
    return max(1, rows - VIEWER_MEDIA_ROW - 2)



def results_width(cols):
    return min(42, cols * 2 // 5)


def grid_columns(width):
    return max(1, width // 10)


def thumbnail_url(post, keys):
    representations = post.get("representations") or {}
    for key in keys:
        url = representations.get(key)
        if media_url(url) and not is_video({}, url):
            return url
    return None


def grid_thumbnail_url(post):
    if post.get("thumbnails_generated") is False:
        return None
    sizes = ("thumb_small", "thumb_tiny", "thumb")
    still = thumbnail_url(post, (*sizes, "small"))
    if still:
        return still

    # Philomena serves a GIF alongside each downscaled WebM thumbnail.
    representations = post.get("representations") or {}
    for size in sizes:
        url = representations.get(size)
        if not media_url(url):
            continue
        parsed = urlparse(url)
        directory, _, filename = parsed.path.rpartition("/")
        if filename in (f"{size}.webm", f"{size}.mp4"):
            return parsed._replace(path=f"{directory}/{size}.gif").geturl()
        if size == "thumb_tiny" and filename == "full.webm":
            # A video within 50x50 has only the server's rendered still.
            return parsed._replace(path=f"{directory}/rendered.png").geturl()
    return None


def clean(value):
    return "".join(c if c.isprintable() else " " for c in str(value))


def char_cells(char):
    if combining(char):
        return 0
    return 2 if east_asian_width(char) in ("F", "W") else 1


def clip_cells(value, width):
    remaining = width
    value = clean(value)
    for index, char in enumerate(value):
        remaining -= char_cells(char)
        if remaining < 0:
            return value[:index]
    return value


def put(screen, y, x, value, width, style=0):
    rows, cols = screen.getmaxyx()
    width = min(width, cols - x - 1)
    if 0 <= y < rows and width > 0:
        # A Unicode wide character can still hit the edge after clipping.
        try:
            screen.addstr(y, x, clean(value)[:width], style)
        except curses.error:
            pass


class Browser:
    def __init__(self, screen, api, search, executor, *, options=None):
        options = load_options() if options is None else options
        self.screen = screen
        self.api = api
        self.executor = executor
        self.images = []
        self.total = 0
        self.selected = 0
        self.offset = 0
        self.grid_offset = 0
        self.grid_view = options.get("grid_view", False)
        self.animate_gif_thumbnails = options.get("animate_gif_thumbnails", False)
        self.grid_tiles = {}
        self.logged_grid = None
        self.thumbnails = Thumbnails()
        self.status = ""
        self.request = None
        self.account_request = None
        self.download_folder = load_download_folder()
        self.download = None
        self.download_progress = deque(maxlen=1)
        self.filter_picker = None
        self.options_selection = None
        self.option_selection = None
        self.filter_names = {}
        self.search = self.restore_filter(search)
        self.last_query = load_last_query() if search.feed else search.query
        self.retry_remember_filter = False
        self.retry_anchor = None
        self.preview = None
        self.video_stream = None
        self.video_attempted = False
        self.stream_gif = False
        self.sixel_target = None
        self.video_muted = True
        self.video_volume = 100
        self.volume_mode = False
        self.loop_videos = options.get("loop_videos", True)
        self.preview_video = False
        self.preview_gif = False
        self.full_view = False
        self.zoom_mode = False
        self.zoom_steps = 0
        self.zoom_pan = (0, 0)
        self.desktop_fullscreen = None
        self.full_preview = None
        self.full_image = None
        self.preview_url = None
        self.preview_image = None
        self.preview_complete = False
        self.preview_error = ""
        self.preview_at = self.still_started = 0
        self.still_stage = 0
        self.image_load_progress = None
        self.full_load_progress = None
        self.terminal = detect_terminal()
        self.graphics = KittyPreview()
        self.wezterm_graphics = False
        self.previous_text_rows = ()
        self.damaged_graphics_rows = set()
        self.players = []
        self.help = False
        self.help_offset = 0
        self.details_offset = None
        self.drawn_dock = None
        self.comments_panel = None

    def restore_filter(self, search):
        filter_id, name = load_filter_preference(self.api.key)
        if filter_id is not None and name:
            self.filter_names[filter_id] = name
        return search if search.filter_id is not None else replace(search, filter_id=filter_id)

    def submit(self, search, *, remember_filter=False, anchor=None):
        if self.request is None:
            LOG.debug("search queued page=%d per_page=%d sort=%s order=%s filter=%s feed=%s "
                      "query_length=%d anchor=%s", search.page, search.per_page, search.sort,
                      search.order, search.filter_id, search.feed, len(search.query), anchor)
            self.status = "Loading search…"
            self.request = (search, self.executor.submit(self.api.search, search), remember_filter, anchor)

    def change_account(self, api):
        LOG.debug("account changed authenticated=%s", bool(api.key))
        self.close_comments()
        if self.request is not None:
            self.request[1].cancel()
            self.request = None
        self.close_filter_picker()
        self.options_selection = None
        self.option_selection = None
        self.filter_names.clear()
        self.api = api
        self.images = []
        self.total = self.selected = self.offset = self.grid_offset = 0
        search = self.restore_filter(replace(self.search, filter_id=None, page=1))
        if search.feed in ACCOUNT_FEEDS and not api.key:
            search = replace(search, query="*", sort="created_at", order="desc", feed="Home")
        self.submit(search)

    def change_sign_in(self):
        if self.account_request is not None:
            return
        if self.api.key:
            try:
                KEY_FILE.unlink(missing_ok=True)
            except OSError:
                self.status = "Could not remove the saved API key."
                return
            self.change_account(API())
            return
        api_key = self.prompt("API key: ", "", secret=True, note=f"Account: {ACCOUNT_URL}")
        if api_key is None:
            return
        if not api_key:
            self.status = "Enter your Derpibooru API key."
            return
        LOG.debug("account sign-in requested")
        self.account_request = self.executor.submit(sign_in, api_key)

    def load_filter_page(self, kind=None, page=1, query=""):
        self.close_filter_picker()
        if kind is None:
            kind = "user" if self.api.key else "system"
        picker = FilterPicker(kind, page, query)
        picker.entries.append((None, "Use account filter" if self.api.key else "Use site default"))
        LOG.debug("filters queued kind=%s page=%d query_length=%d", kind, page, len(query))
        picker.request = self.executor.submit(self.api.filters, kind, page, query)
        self.filter_picker = picker

    def close_filter_picker(self):
        if self.filter_picker is not None and self.filter_picker.request is not None:
            self.filter_picker.request.cancel()
        self.filter_picker = None

    def update_filter_picker(self):
        picker = self.filter_picker
        if picker is None or picker.request is None or not picker.request.done():
            return
        future, picker.request = picker.request, None
        try:
            filters = future.result()
        except RequestError as error:
            LOG.warning("filters failed page=%d code=%s detail=%s", picker.page, error.code, error)
            picker.message = f"{error} Press r to retry."
            return
        LOG.debug("filters ready page=%d results=%d", picker.page, len(filters))
        for entry in filters:
            if not isinstance(entry, dict):
                continue
            filter_id, name = entry.get("id"), entry.get("name")
            if type(filter_id) is int and isinstance(name, str) and name.strip():
                picker.entries.append((filter_id, name))
                self.filter_names[filter_id] = name
        if len(picker.entries) == 1:
            picker.message = "No filters on this page."
        elif picker.query:
            picker.selected = 1
        for index, (filter_id, _) in enumerate(picker.entries):
            if filter_id == self.search.filter_id and (filter_id is not None or not picker.query):
                picker.selected = index
                break

    def filter_command(self, key):
        picker = self.filter_picker
        if key == "\x1b":
            self.close_filter_picker()
        elif key in (curses.KEY_UP, "k"):
            picker.selected = max(0, picker.selected - 1)
        elif key in (curses.KEY_DOWN, "j"):
            picker.selected = min(len(picker.entries) - 1, picker.selected + 1)
        elif key in ("\n", "\r", curses.KEY_ENTER):
            if self.request is not None:
                picker.message = "Wait for the current search to finish."
                return
            filter_id, _ = picker.entries[picker.selected]
            self.close_filter_picker()
            self.options_selection = None
            self.submit(replace(self.search, filter_id=filter_id, page=1), remember_filter=True)
        elif key == "/":
            query = self.prompt("Filter name: ", picker.query)
            if query is not None:
                self.load_filter_page(query=query)
        elif picker.request is None:
            if key == curses.KEY_LEFT and picker.page > 1:
                self.load_filter_page(picker.kind, picker.page - 1, picker.query)
            elif key == curses.KEY_RIGHT and len(picker.entries) > 1:
                self.load_filter_page(picker.kind, picker.page + 1, picker.query)
            elif key == "r":
                self.load_filter_page(picker.kind, picker.page, picker.query)

    def update(self):
        self.players = [process for process in self.players if process.poll() is None]
        if self.request and self.request[1].done():
            search, future, remember_filter, anchor = self.request
            self.request = None
            try:
                images, total = future.result()
            except RequestError as error:
                LOG.warning("search failed page=%d code=%s detail=%s", search.page, error.code, error)
                self.status = str(error) + "  Press r to retry."
                self.retry = search
                self.retry_remember_filter = remember_filter
                self.retry_anchor = anchor
            else:
                LOG.debug("search ready page=%d results=%d total=%d thumbnail_requests_pending=%d",
                          search.page, len(images), total, len(self.thumbnails.pending))
                self.search = search
                self.retry = search
                self.images, self.total = images, total
                self.selected = self.offset = self.grid_offset = 0
                if anchor is not None and images:
                    post_id, index = anchor
                    self.selected = next((i for i, post in enumerate(images) if post["id"] == post_id),
                                         min(index, len(images) - 1))
                self.status = "" if images else "No images matched."
                self.retry_remember_filter = False
                self.retry_anchor = None
                if remember_filter:
                    try:
                        save_filter_preference(self.api.key, search.filter_id,
                                               self.filter_names.get(search.filter_id, ""))
                    except OSError:
                        self.status = "Filter applied for this session. Could not save your choice."
        if self.account_request is not None and self.account_request.done():
            future, self.account_request = self.account_request, None
            try:
                self.change_account(future.result())
            except RequestError as error:
                LOG.warning("account sign-in failed code=%s detail=%s", error.code, error)
                self.status = f"Sign-in failed. {error}"
            except OSError as error:
                LOG.warning("account key save failed errno=%s", error.errno)
                self.status = "Could not save the API key."
        if self.download is not None and self.download[1].done():
            _, future = self.download
            self.download = None
            try:
                destination = future.result()
                self.status = f"Saved {destination.name} to {destination.parent}"
            except RequestError as error:
                LOG.warning("download failed code=%s detail=%s", error.code, error)
                self.status = str(error)
            except OSError as error:
                LOG.warning("download failed errno=%s", error.errno)
                self.status = f"Download failed. {error.strerror or str(error)}"
        self.update_filter_picker()
        self.update_comments()
        self.thumbnails.collect()
        post = self.images[self.selected] if self.images else {}
        representations = post.get("representations") or {}
        still = (representations.get("small") or representations.get("thumb")
                 or thumbnail_url(post, ("thumb_small", "thumb_tiny")))
        original = original_media_url(post)
        sixel = isinstance(self.graphics, SixelPreview)
        video = media_url(original) and is_video(post, original)
        url = original if video else still
        video = video or is_video({}, still)
        self.preview_video = video
        gif = self.preview_gif = is_gif(post, original)
        if gif:
            candidates = (still, representations.get("medium"), representations.get("full"),
                          post.get("view_url"))
            url = next((candidate for candidate in candidates
                        if media_url(candidate) and urlparse(candidate).path.lower().endswith(".gif")),
                       still)
        if sixel and url is None:
            url = original
        if not (video or gif):
            self.update_still_preview(post, original, sixel)
            return
        if url != self.preview_url:
            self.reset_preview(url)
            self.preview_at += 0.16
            self.stream_gif = gif and not self.graphics.animation
            LOG.debug("viewer animated post=%s target=%r video=%s gif=%s streamed_gif=%s",
                      post.get("id"), log_target(url), video, gif, self.stream_gif)
        if self.preview and self.preview[1].done():
            previous_url, future = self.preview
            self.preview = None
            self.image_load_progress = None
            if previous_url == url:
                self.preview_complete = True
                try:
                    self.preview_image = future.result()
                except MediaLimitError as error:
                    LOG.warning("viewer animation limited target=%r detail=%s", log_target(url), error)
                    if gif and not self.video_attempted:
                        self.stream_gif = True
                    else:
                        self.preview_error = str(error)
                except (RequestError, HTTPException) as error:
                    LOG.warning("viewer animation failed target=%r type=%s code=%s",
                                log_target(url), type(error).__name__, getattr(error, "code", None))
                    self.preview_error = str(error)
        if not self.graphics.supported or not url:
            return
        if self.preview_image is None:
            fast_url = thumbnail_url(post, ("thumb", "thumb_small", "thumb_tiny"))
            if fast_url != url:
                bounds = None
                if sixel:
                    rows, cols = self.screen.getmaxyx()
                    cell_width, cell_height = cell_pixels()
                    bounds = (max(1, math.floor((cols - results_width(cols) - 3) * cell_width)),
                              max(1, math.floor(viewer_height(rows) * cell_height)))
                self.preview_image = self.thumbnails.get(fast_url, bounds, foreground=True)
        if monotonic() < self.preview_at:
            return
        if not media_url(url):
            self.preview_error = "Thumbnail URL is unavailable."
            return
        playable = video or self.stream_gif or sixel
        if playable:
            fallback = still if still != url and media_url(still) and not is_video({}, still) else None
            stream_url = original if self.stream_gif and media_url(original) else url
            rows, cols = self.screen.getmaxyx()
            cell_width, cell_height = cell_pixels()
            if self.full_view:
                bounds = (cols * cell_width, (rows - 1) * cell_height)
                if sixel and original:
                    stream_url = original
            else:
                bounds = (min(720, (cols - results_width(cols) - 3) * cell_width),
                          min(720, viewer_height(rows) * cell_height))
            bounds = tuple(max(2, math.floor(bound)) for bound in bounds)
            size = fit_media(post.get("width"), post.get("height"), *bounds)
            current = self.video_stream
            position = current.playback_position() if current is not None else 0
            if sixel:
                target = (stream_url, size)
                if target != self.sixel_target:
                    if current is not None:
                        current.close()
                    self.video_stream = None
                    self.video_attempted = False
                    self.preview_error = ""
                    self.sixel_target = target
            elif current is not None and current.size != size and not current.reader.done():
                current.close()
                self.video_stream = None
                self.video_attempted = False
            if not self.video_attempted:
                self.video_attempted = True
                try:
                    options = {"loop": self.stream_gif or (video and self.loop_videos)}
                    if sixel:
                        options.update(sixel=True, still=not (gif or video))
                    self.video_stream = VideoStream(stream_url, self.executor, size, self.video_muted,
                                                    position, volume=self.video_volume, **options)
                except RequestError as error:
                    LOG.warning("viewer stream failed target=%r detail=%s", log_target(stream_url), error)
                    if sixel or fallback is None:
                        self.preview_error = str(error)
            if self.video_stream is not None:
                try:
                    self.preview_image = self.video_stream.frames.popleft()
                    if not self.video_stream.started:
                        LOG.debug("viewer stream first frame target=%r size=%s",
                                  log_target(stream_url), self.preview_image.size)
                    self.video_stream.started = True
                    self.preview_complete = True
                except IndexError:
                    if self.video_stream.reader.done():
                        self.video_stream.close()
                        self.video_stream = None
                if self.video_stream is not None or self.preview_complete:
                    return
        elif self.full_view and media_url(original) and original != url:
            if self.full_preview is None and self.preview is None:
                rows, cols = self.screen.getmaxyx()
                cell_width, cell_height = cell_pixels()
                limit = max(900, round(max(cols * cell_width, (rows - 1) * cell_height)))
                self.full_load_progress = deque(maxlen=1) if gif else None
                LOG.debug("viewer fullscreen media queued post=%s target=%r", post.get("id"),
                          log_target(original))
                self.full_preview = self.executor.submit(
                    thumbnail, original, url, limit, stream_large_gif=gif,
                    progress=self.full_load_progress,
                )
            if self.full_preview is not None and self.full_preview.done() and self.full_image is None:
                self.full_load_progress = None
                try:
                    self.full_image = self.full_preview.result()
                except MediaLimitError:
                    if gif:
                        self.stream_gif = True
                    else:
                        self.full_image = self.preview_image
                except (RequestError, HTTPException):
                    self.full_image = self.preview_image

        if self.preview is not None or self.preview_complete or self.preview_error:
            return
        if sixel:
            if self.preview_image is None:
                self.preview_error = "Inline Sixel playback failed. Enter opens the external player."
            return
        if playable:
            if fallback is None:
                self.preview_error = "Media could not be streamed. Press Enter for the external player."
                return
            self.preview = (url, self.executor.submit(thumbnail, fallback))
        else:
            fallback = still if still != url else None
            self.image_load_progress = deque(maxlen=1) if gif else None
            self.preview = (url, self.executor.submit(
                thumbnail, url, fallback, stream_large_gif=gif, progress=self.image_load_progress,
            ))

    def reset_preview(self, key):
        post_id = self.images[self.selected].get("id") if self.images else None
        LOG.debug("viewer reset post=%s target=%r", post_id, log_target(key))
        self.volume_mode = False
        if self.video_stream is not None:
            self.video_stream.close()
            self.video_stream = None
        if self.preview is not None:
            self.preview[1].cancel()
            self.preview = None
        if self.full_preview is not None:
            self.full_preview.cancel()
        self.video_attempted = False
        self.sixel_target = None
        self.stream_gif = False
        self.full_preview = self.full_image = None
        self.preview_url = key
        self.graphics.clear()
        self.preview_image = None
        self.preview_complete = False
        self.preview_error = ""
        self.preview_at = self.still_started = monotonic()
        self.still_stage = 0
        self.image_load_progress = None
        self.full_load_progress = None

    def update_still_preview(self, post, original, sixel):
        representations = post.get("representations") or {}
        thumb = thumbnail_url(post, ("thumb", "thumb_small", "thumb_tiny"))
        small = representations.get("small")
        stages = {}
        for url, delay, limit in ((thumb, 0, 900), (small, 0.35, 1200), (original, 1.2, 2560)):
            if media_url(url):
                stages.setdefault(url, (delay, limit))
        key = (post.get("id"), tuple(stages)) if stages else None
        if self.preview_url != key:
            self.reset_preview(key)
            self.preview_at += 0.08
        if not self.graphics.supported or not stages:
            return

        now = monotonic()
        if self.preview is not None:
            _, future = self.preview
            if not future.done():
                return
            self.preview = None
            self.image_load_progress = None
            try:
                self.preview_image = future.result()
                self.preview_error = ""
                self.preview_at = max(self.preview_at, now + 0.15)
            except (RequestError, HTTPException) as error:
                LOG.warning("viewer still failed post=%s type=%s code=%s",
                            post.get("id"), type(error).__name__, getattr(error, "code", None))
                if self.preview_image is None:
                    self.preview_error = str(error)
        if self.still_stage >= len(stages):
            return

        url, (delay, limit) = list(stages.items())[self.still_stage]
        if now < self.preview_at or (self.still_stage and not self.full_view
                                      and now < self.still_started + delay):
            return
        if url == original:
            self.image_load_progress = deque(maxlen=1)
        LOG.debug("viewer still queued post=%s stage=%d target=%r original=%s",
                  post.get("id"), self.still_stage + 1, log_target(url), url == original)
        self.preview = (key, self.executor.submit(
            decode_media, url, animate=False, max_size=limit, original=url == original,
            sixel_source=sixel, progress=self.image_load_progress,
        ))
        self.still_stage += 1

    def present_media(self, placements, **view):
        if not self.wezterm_graphics:
            self.screen.refresh()
            for renderer, image, area in placements:
                renderer.show(image, *area, **view)
            return

        rows, cols = self.screen.getmaxyx()
        text_rows = tuple(self.screen.instr(y, 0, cols) for y in range(rows))
        damaged = {y for y, row in enumerate(text_rows)
                   if y >= len(self.previous_text_rows) or row != self.previous_text_rows[y]}
        damaged.update(self.damaged_graphics_rows)
        self.damaged_graphics_rows.clear()
        self.previous_text_rows = text_rows
        # Batch curses' text writes and the graphics repairs for one repaint.
        sync = bool(placements) and (bool(damaged) or any(
            renderer.placement is None or renderer.placement[0] != id(image)
            for renderer, image, _ in placements
        ))
        if sync:
            sys.stdout.write("\x1b[?2026h")
            sys.stdout.flush()
        try:
            self.screen.refresh()
            for renderer, image, area in placements:
                renderer.show(image, *area, damaged_rows=damaged, **view)
        finally:
            if sync:
                sys.stdout.write("\x1b[?2026l")
                sys.stdout.flush()

    def draw(self):
        screen = self.screen
        screen.erase()
        rows, cols = screen.getmaxyx()
        if (not self.grid_view or self.full_view or self.help
                or self.filter_picker is not None or self.options_selection is not None
                or rows < 14 or cols < 55):
            self.clear_grid()
        if rows < 14 or cols < 55:
            self.graphics.clear()
            put(screen, 0, 0, "Resize to at least 55 columns × 14 rows. q quits.", cols)
            screen.refresh()
            return
        if self.filter_picker is not None:
            self.draw_filter_picker(rows, cols)
            return
        if self.options_selection is not None:
            self.draw_options(rows, cols)
            return
        if self.full_view and not self.help:
            self.draw_full_view(rows, cols)
            return
        if self.help:
            self.draw_help(rows, cols)
            return
        left = results_width(cols)
        right = left + 2
        width = cols - right - 1
        search = self.search
        filter_name = self.filter_names.get(search.filter_id, search.filter_id)
        if filter_name is None:
            filter_name = "account" if self.api.key else "site default"
        put(screen, 0, 0, f"Derpibooru  |  {search.feed or search.query}", cols, curses.A_BOLD)
        put(screen, 1, 0, f"{search.sort} {search.order}  ·  Filter {filter_name}  ·  "
            f"{'Signed in' if self.api.key else 'Guest'}", cols)
        put(screen, 2, 0, "h Home  t Trending  w Watched  u Favorites", cols)
        page_label = f"Page {search.page}/{self.page_count}"
        result_count = f"  ·  {self.total:,} results"
        if len(page_label + result_count) <= left:
            page_label += result_count
        put(screen, 3, 0, page_label, left, curses.A_BOLD)
        for y in range(3, rows - 2):
            put(screen, y, left, "│", 1, curses.A_DIM)
        tiles = self.draw_grid(rows, left) if self.grid_view else []
        if not self.grid_view:
            self.draw_results(rows, left)
        placement = self.draw_viewer(self.images[self.selected], right, width, rows) if self.images else None
        status = "Signing in…" if self.account_request is not None else self.status
        if self.download is not None:
            status = f"Saving #{self.download[0]}…"
        put(screen, rows - 2, 0, status, cols, curses.A_BOLD)
        footer = "/ Search  o Options  s Save  F Fullscreen"
        help_hint = "  ? Help"
        extras = []
        if self.preview_video:
            mute_label = "Unmute" if self.video_muted else "Mute"
            extras.extend(("v Volume", f"m {mute_label}"))
        extras.append("Enter Play")
        for shortcut in extras:
            if len(footer) + len(shortcut) + 2 + len(help_hint) < cols:
                footer += f"  {shortcut}"
        self.draw_footer(rows, cols, footer + help_hint)
        if placement:
            tiles.append((self.graphics, self.preview_image, placement))
        self.present_media(tiles)
        if not placement:
            self.graphics.clear()

    def clear_grid(self):
        if self.logged_grid is not None:
            LOG.debug("grid closed placements=%d", len(self.grid_tiles))
            self.logged_grid = None
        for renderer in self.grid_tiles.values():
            renderer.clear()
        self.grid_tiles.clear()

    def draw_grid(self, rows, width):
        columns = grid_columns(width)
        tile_width = width // columns
        tile_height = 5
        visible = max(1, (rows - 6) // tile_height)
        selected_row = self.selected // columns
        self.grid_offset = max(0, min(self.grid_offset, selected_row), selected_row - visible + 1)
        start = self.grid_offset * columns
        tiles = {}
        states = []
        sixel = isinstance(self.graphics, SixelPreview)
        animate = self.animate_gif_thumbnails and self.graphics.animation
        cell_width, cell_height = cell_pixels()
        tile_bounds = (max(2, math.floor((tile_width - 1) * cell_width)),
                       max(2, math.floor((tile_height - 1) * cell_height)))
        bounds = tile_bounds if sixel else None
        for slot, post in enumerate(self.images[start:start + visible * columns]):
            y = 4 + slot // columns * tile_height
            x = slot % columns * tile_width
            selected = start + slot == self.selected
            marker = ">" if selected else " "
            put(self.screen, y + tile_height - 1, x, f"{marker} #{post['id']}", tile_width - 1,
                curses.A_BOLD if selected else curses.A_DIM)
            url = grid_thumbnail_url(post)
            label = thumbnail_label(post)
            badge = (label, tile_bounds) if label else None
            image = self.thumbnails.get(url, bounds, badge=badge, animate=animate)
            if image is not None:
                area = (y, x, tile_width - 1, tile_height - 1)
                tiles[(post["id"], url, area)] = image
                status = "ready"
            else:
                status = self.thumbnails.tile_status(url, bounds, badge)
                style = curses.A_DIM if status == "load" else curses.A_BOLD
                put(self.screen, y + (tile_height - 2) // 2, x,
                    status.center(tile_width - 1), tile_width - 1, style)
            states.append((post["id"], status))
        grid = (self.search.page, start, tuple(states))
        if grid != self.logged_grid:
            LOG.debug("grid state page=%d first_index=%d pending=%d tiles=%r",
                      self.search.page, start, len(self.thumbnails.pending), states)
            self.logged_grid = grid
        for key in self.grid_tiles.keys() - tiles.keys():
            LOG.debug("grid hide post=%s area=%s", key[0], key[2])
            self.grid_tiles.pop(key).clear()
        output = []
        for key, image in tiles.items():
            renderer = self.grid_tiles.get(key)
            if renderer is None:
                renderer = SixelPreview() if sixel else KittyPreview()
                self.grid_tiles[key] = renderer
                LOG.debug("grid bind post=%s target=%r area=%s renderer=%s image_id=%s",
                          key[0], log_target(key[1]), key[2], type(renderer).__name__,
                          getattr(renderer, "image_id", None))
            output.append((renderer, image, key[2]))
        return output

    def draw_results(self, rows, width):
        visible = rows - 7
        self.offset = max(0, min(self.offset, self.selected), self.selected - visible + 1)
        posts = self.images[self.offset:self.offset + visible]
        scores = [f"{post.get('score', 0):+d}" for post in posts]
        score_width = max((len(score) for score in scores), default=0)
        score_width = max(5, score_width)
        type_x, type_width = 2, 4
        artist_x = type_x + type_width + 1
        artist_width = max(6, min(width // 3, width - artist_x - score_width - 6))
        score_x = artist_x + artist_width + 1
        tags_x = score_x + score_width + 1
        tags_width = width - tags_x
        put(self.screen, 4, type_x, "Type", type_width, curses.A_DIM)
        put(self.screen, 4, artist_x, "Artist", artist_width, curses.A_DIM)
        put(self.screen, 4, score_x, "Score", score_width, curses.A_DIM)
        put(self.screen, 4, tags_x, "Tags", tags_width, curses.A_DIM)
        for index, (post, score) in enumerate(zip(posts, scores), self.offset):
            tags = post.get("tags") or []
            artists = ", ".join(tag[7:] for tag in tags if tag.startswith("artist:"))
            other_tags = ", ".join(tag for tag in tags if not tag.startswith("artist:"))
            y = 5 + index - self.offset
            style = curses.A_BOLD if index == self.selected else 0
            if index == self.selected:
                put(self.screen, y, 0, ">", 1, style)
            url = original_media_url(post)
            media_type = "[I]"
            if is_gif(post, url):
                media_type = "[G]"
            elif is_video(post, url):
                media_type = "[V]"
            put(self.screen, y, type_x, media_type, type_width, style)
            put(self.screen, y, artist_x, clip_cells(artists or "—", artist_width), artist_width, style)
            put(self.screen, y, score_x, score.rjust(score_width), score_width, style)
            put(self.screen, y, tags_x, clip_cells(other_tags, tags_width), tags_width, style)

    def draw_help(self, rows, cols):
        self.graphics.clear()
        screen = self.screen
        visible = rows - 4
        help_rows = wrapped_help_rows(cols)
        self.help_offset = min(self.help_offset, max(0, len(help_rows) - visible))
        put(screen, 0, 0, "Derpitui help", cols, curses.A_BOLD)
        for y, (key, description) in enumerate(
            help_rows[self.help_offset:self.help_offset + visible], 2
        ):
            if key is None:
                if description:
                    put(screen, y, 0, description, cols, curses.A_BOLD)
            else:
                if key:
                    put(screen, y, 2, key, 19)
                put(screen, y, 23, description, cols - 24)
        footer = "Esc or ? Back"
        if len(help_rows) > visible:
            footer += "   ↑/↓ Scroll   PgUp/PgDn Page"
        self.draw_footer(rows, cols, footer)
        screen.refresh()

    def scroll_help(self, key):
        if key == "\x1b":
            self.help = False
            return
        rows, cols = self.screen.getmaxyx()
        visible = max(1, rows - 4)
        end = max(0, len(wrapped_help_rows(cols)) - visible)
        offsets = {
            curses.KEY_UP: -1, "k": -1, curses.KEY_DOWN: 1, "j": 1,
            curses.KEY_PPAGE: -visible, curses.KEY_NPAGE: visible,
            curses.KEY_HOME: -end, curses.KEY_END: end,
        }
        self.help_offset = max(0, min(end, self.help_offset + offsets.get(key, 0)))

    def draw_picker_entries(self, entries, selected_index, active_value, rows, cols):
        visible = rows - 5
        start = max(0, selected_index - visible + 1)
        for index, (value, label) in enumerate(entries[start:start + visible], start):
            selected = index == selected_index
            marker = ">" if selected else " "
            active = " (active)" if value == active_value else ""
            put(self.screen, 3 + index - start, 0, f"{marker} {label}{active}", cols,
                curses.A_BOLD if selected else 0)

    def option_choices(self):
        search = self.request[0] if self.request is not None else self.search
        option = OPTIONS[self.options_selection]
        if option == "Sort":
            return list(SORT_LABELS.items()), search.sort
        if option == "Order":
            return list(ORDER_LABELS.items()), search.order
        if option == "Loop videos":
            return [(True, "Yes"), (False, "No")], self.loop_videos
        if option == "Animate GIF thumbnails":
            return [(True, "Yes"), (False, "No")], self.animate_gif_thumbnails
        return [(False, "List"), (True, "Thumbnail grid")], self.grid_view

    def draw_options(self, rows, cols):
        self.graphics.clear()
        if self.option_selection is None:
            account = "Sign out" if self.api.key else "Sign in"
            entries = [(option, account if option == "Account" else option) for option in OPTIONS]
            title, selected, active = "Options", self.options_selection, None
        else:
            title = OPTIONS[self.options_selection]
            entries, active = self.option_choices()
            selected = self.option_selection
        put(self.screen, 0, 0, title, cols, curses.A_BOLD)
        self.draw_picker_entries(entries, selected, active, rows, cols)
        self.draw_footer(rows, cols, "↑/↓ Select  Enter Confirm  Esc Back")
        self.screen.refresh()

    def draw_filter_picker(self, rows, cols):
        self.graphics.clear()
        screen = self.screen
        picker = self.filter_picker
        category = "Site filters" if picker.kind == "system" else "Saved filters"
        if picker.query:
            category = f"Search: {picker.query}"
        put(screen, 0, 0, f"{category}  ·  Page {picker.page}", cols, curses.A_BOLD)
        self.draw_picker_entries(picker.entries, picker.selected, self.search.filter_id, rows, cols)
        message = "Loading filters…" if picker.request is not None else picker.message
        put(screen, rows - 2, 0, message, cols)
        self.draw_footer(rows, cols, "↑/↓ Select  ←/→ Page  Esc Back")
        screen.refresh()

    @staticmethod
    def progress_bar(label, percent):
        if percent is None:
            cursor = int(monotonic() * 8) % 8
            return f"{label} [{' ' * cursor}#{' ' * (7 - cursor)}]"
        filled = percent * 8 // 100
        return f"{label} [{'#' * filled}{'-' * (8 - filled)}] {percent}%"

    def draw_footer(self, rows, cols, footer):
        if self.volume_mode and not (self.help or self.options_selection is not None):
            muted = " (muted)" if self.video_muted else ""
            footer = f"Volume {self.video_volume}%{muted}  ↑/↓ Adjust  v/Esc Back"
        progress = ""
        if self.download is not None:
            try:
                received, total = self.download_progress[-1]
            except IndexError:
                progress = "Saving…"
            else:
                progress = f"{min(100, 100 * received // total)}%" if total else f"{received:,} B"
        loading = ""
        load_progress = self.full_load_progress if self.full_view else None
        if load_progress is None:
            load_progress = self.image_load_progress
        label = "GIF" if self.preview_gif else "Video" if self.preview_video else "Image"
        if load_progress is not None:
            received, total = load_progress[-1] if load_progress else (0, None)
            percent = min(100, 100 * received // total) if total else None
            loading = self.progress_bar(label, percent)
            if total is None and received:
                loading += f" {received:,} B"
        elif (self.preview_video or self.preview_gif) and self.video_stream is not None:
            stream = self.video_stream
            if not stream.started or stream.paused_for_cache:
                percent = stream.buffer_percent
                loading = self.progress_bar(label, percent if percent != 100 or stream.paused_for_cache else None)
        if loading:
            progress = f"Save {progress}  {loading}" if progress else loading
        width = cols - 1 - len(progress)
        put(self.screen, rows - 1, 0, footer, width - 2 if progress else width)
        if progress:
            put(self.screen, rows - 1, width, progress, len(progress), curses.A_BOLD)

    def draw_full_view(self, rows, cols):
        back = "Esc Back" if self.desktop_fullscreen is not None else "Esc Back  F Fullscreen"
        zoom = "=/- Zoom  ↑↓←→ Pan  z/Esc Back" if self.zoom_mode else "←/→ Browse  z Zoom"
        footer = f"{back}  {zoom}  s Save"
        if self.preview_video and not self.zoom_mode:
            footer += "  v Volume"
        mute_label = "Unmute" if self.video_muted else "Mute"
        playback = f"  m {mute_label}  Enter Play"
        if len(footer + playback) < cols:
            footer += playback
        if self.status:
            footer += f"  ·  {self.status}"
        self.draw_footer(rows, cols, footer)
        media_bottom = self.draw_details(rows, cols, 0, rows - 1)
        image = self.full_image or self.preview_image
        if image is None:
            put(self.screen, 0, 0, self.preview_error or "Loading media…", cols)
        placement = [(self.graphics, image, (0, 0, cols, media_bottom))] if image is not None else []
        self.present_media(placement, zoom=1.25 ** self.zoom_steps, pan=self.zoom_pan)
        if not placement:
            self.graphics.clear()

    def draw_viewer(self, post, x, width, rows):
        artists = ", ".join(tag[7:] for tag in (post.get("tags") or []) if tag.startswith("artist:"))
        put(self.screen, 3, x, clip_cells(f"Artist: {artists or '—'}", width), width, curses.A_BOLD)
        stats = f"Score {post.get('score', 0)}  Favorites {post.get('faves', 0)}"
        if self.preview_video:
            stats += "  ·  Muted" if self.video_muted else f"  ·  Volume {self.video_volume}%"
        put(self.screen, 4, x, stats, width)
        media_bottom = self.draw_details(rows, width, x, rows - 2)
        if not self.graphics.supported:
            for row, line in enumerate(textwrap.wrap(INLINE_UNSUPPORTED, width), VIEWER_MEDIA_ROW):
                if row >= media_bottom:
                    break
                put(self.screen, row, x, line, width)
            return None
        if self.preview_image:
            return VIEWER_MEDIA_ROW, x, width, media_bottom - VIEWER_MEDIA_ROW
        if self.video_stream is not None:
            message = "Connecting to video…"
        else:
            message = self.preview_error or ("Loading media…" if self.preview_url else "Media unavailable.")
        put(self.screen, VIEWER_MEDIA_ROW, x, message, width)
        return None

    def detail_lines(self, cols):
        if not self.images:
            return ["No post selected."]
        post = self.images[self.selected]
        sources = post.get("source_urls") or [post.get("source_url") or "—"]
        tags = ", ".join(post.get("tags") or []) or "—"
        lines = [
            f"URL: {SITE}/images/{post['id']}",
            *(f"Source: {source}" for source in sources),
            f"Resolution: {post.get('width', '?')}×{post.get('height', '?')}",
            f"Tags: {tags}",
        ]
        return [part for line in lines for part in textwrap.wrap(clean(line), max(1, cols - 1))]

    @staticmethod
    def comment_layout(rows, width):
        title = "Comments  ↑ / ↓ Scroll   c Close comments   d Close details window"
        title_lines = textwrap.wrap(title, max(1, width - 1))
        return title_lines, max(1, rows // 3 + 1 - len(title_lines))

    def draw_details(self, rows, width, x, bottom):
        if self.details_offset is None:
            self.redraw_dock(bottom, bottom, ())
            return bottom
        panel = self.comments_panel
        if panel is None:
            lines = self.detail_lines(width)
            visible = min(len(lines), rows // 3)
            self.details_offset = min(self.details_offset, len(lines) - visible)
            offset = self.details_offset
            title = "Details  c Comments"
            if len(lines) > visible:
                title += "  ↑/↓"
            title_lines = [title]
        else:
            lines = self.comment_lines(width - 1)
            title_lines, visible = self.comment_layout(rows, width)
            panel.offset = min(panel.offset, max(0, len(lines) - visible))
            offset = panel.offset
        top = bottom - visible - len(title_lines)
        visible_lines = tuple(lines[offset:offset + visible])
        self.redraw_dock(top, bottom, (*title_lines, *visible_lines))
        for row, line in enumerate(title_lines, top):
            put(self.screen, row, x, line, width, curses.A_BOLD)
        for row, line in enumerate(visible_lines, top + len(title_lines)):
            put(self.screen, row, x, line, width)
        return top

    def redraw_dock(self, top, bottom, lines):
        if not self.grid_view or self.full_view:
            self.drawn_dock = None
            return
        previous = self.drawn_dock
        current = (top, lines) if lines else None
        if previous == current:
            return
        self.drawn_dock = current
        start = min(top, previous[0]) if previous else top
        if start >= bottom:
            return
        # A terminal scroll region spans both panes and moves graphics with the text.
        self.screen.redrawln(start, bottom - start)
        if self.wezterm_graphics:
            self.damaged_graphics_rows.update(range(start, bottom))
        if isinstance(self.graphics, SixelPreview):
            for renderer in self.grid_tiles.values():
                if renderer.area is not None:
                    y, _, _, height = renderer.area
                    if y < bottom and y + height > start:
                        renderer.clear()

    def load_comments(self):
        panel = self.comments_panel
        LOG.debug("comments queued post=%s page=%s", panel.post_id, panel.next_page)
        panel.request = self.executor.submit(self.api.comments, panel.post_id, panel.next_page)

    def open_comments(self):
        self.graphics.clear()
        self.volume_mode = False
        self.comments_panel = CommentsPanel(self.images[self.selected]["id"])
        self.load_comments()

    def close_comments(self):
        if self.comments_panel is not None:
            LOG.debug("comments closed post=%s", self.comments_panel.post_id)
            if self.comments_panel.request is not None:
                self.comments_panel.request.cancel()
        self.comments_panel = None

    def update_comments(self):
        panel = self.comments_panel
        if panel is None:
            return
        if not self.images or self.images[self.selected]["id"] != panel.post_id:
            self.graphics.clear()
            self.close_comments()
            return
        if panel.request is None or not panel.request.done():
            return
        future, panel.request = panel.request, None
        try:
            entries, total = future.result()
        except (RequestError, HTTPException) as error:
            LOG.warning("comments failed post=%s page=%s type=%s code=%s",
                        panel.post_id, panel.next_page, type(error).__name__, getattr(error, "code", None))
            panel.error = str(error)
            panel.next_page = None
            return
        LOG.debug("comments ready post=%s page=%s results=%d total=%d",
                  panel.post_id, panel.next_page, len(entries), total)
        existing_ids = {entry.get("id") for entry in panel.entries}
        panel.entries.extend(entry for entry in entries if entry.get("id") not in existing_ids)
        more = bool(entries) and panel.next_page * COMMENTS_PAGE_SIZE < total
        panel.next_page = panel.next_page + 1 if more else None

    def comment_lines(self, width):
        panel = self.comments_panel
        lines = []
        for comment in panel.entries:
            if lines:
                lines.append("")
            author = comment.get("author") or "Anonymous"
            lines.extend(textwrap.wrap(clean(author), width))
            body = comment.get("body") or "Comment unavailable."
            for paragraph in body.splitlines():
                lines.extend(textwrap.wrap(clean(paragraph), width) or [""])
        if panel.request is not None:
            lines.append("Loading comments…")
        elif panel.error:
            lines.extend(textwrap.wrap(clean(panel.error), width))
        return lines or ["No comments."]

    def comments_command(self, key):
        if key == "c":
            self.graphics.clear()
            self.close_comments()
        elif key in ("d", "D", "\x1b"):
            self.toggle_details()
        elif key in (curses.KEY_UP, curses.KEY_DOWN):
            panel = self.comments_panel
            rows, cols = self.screen.getmaxyx()
            width = cols if self.full_view else cols - results_width(cols) - 3
            _, visible = self.comment_layout(rows, width)
            end = max(0, len(self.comment_lines(width - 1)) - visible)
            if key == curses.KEY_DOWN and panel.offset >= end:
                if panel.request is None and panel.next_page is not None:
                    self.load_comments()
            else:
                step = -1 if key == curses.KEY_UP else 1
                panel.offset = max(0, min(end, panel.offset + step))

    def toggle_details(self):
        self.graphics.clear()
        self.close_comments()
        self.volume_mode = False
        self.details_offset = 0 if self.details_offset is None else None

    def scroll_details(self, key):
        rows, cols = self.screen.getmaxyx()
        width = cols if self.full_view else cols - results_width(cols) - 3
        visible = max(1, rows // 3)
        step = {curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                curses.KEY_PPAGE: -visible, curses.KEY_NPAGE: visible}[key]
        end = max(0, len(self.detail_lines(width)) - visible)
        self.details_offset = max(0, min(end, self.details_offset + step))

    def toggle_mute(self):
        muted = not self.video_muted
        if self.video_stream is not None and not self.video_stream.reader.done():
            try:
                self.video_stream.set_property("mute", muted)
            except RequestError as error:
                self.status = str(error)
                return
        self.video_muted = muted
        self.status = "Preview audio muted." if muted else "Preview audio enabled."

    def open_media(self, *, fullscreen=False):
        post = self.images[self.selected]
        url = original_media_url(post)
        if url is None:
            self.status = "Original media URL is unavailable."
            return
        urls = [url]
        fullscreen_options = []
        if fullscreen:
            entries = [(index, media) for index, entry in enumerate(self.images)
                       if (media := original_media_url(entry)) is not None]
            start = next(index for index, (selection, _) in enumerate(entries)
                         if selection == self.selected)
            urls = [media for _, media in entries]
            fullscreen_options = ["--fullscreen", "--keep-open=always", f"--playlist-start={start}"]
        preference = "" if fullscreen else os.environ.get("DERPITUI_PLAYER", "")
        try:
            command = shlex.split(preference) if preference else [
                "mpv", "--no-terminal", "--force-window=yes", "--keep-open=yes",
                *fullscreen_options, "--",
            ]
        except ValueError:
            self.status = "DERPITUI_PLAYER is not a valid command."
            return
        if not command or not shutil.which(command[0]):
            self.status = ("Fullscreen playback requires mpv." if fullscreen else
                           "Media player not found. Set DERPITUI_PLAYER to your player command.")
            LOG.warning("external player unavailable post=%s fullscreen=%s", post.get("id"), fullscreen)
            return
        LOG.debug("external playback post=%s player=%r fullscreen=%s playlist_size=%d",
                  post.get("id"), Path(command[0]).name, fullscreen, len(urls))
        try:
            with (tempfile.TemporaryFile() if fullscreen else nullcontext()) as controls:
                pass_fds = ()
                if controls is not None:
                    controls.write(MPV_FULLSCREEN_BINDINGS)
                    controls.seek(0)
                    fd = controls.fileno()
                    command.insert(1, f"--input-conf=/dev/fd/{fd}")
                    pass_fds = (fd,)
                process = subprocess.Popen(
                    [*command, *urls],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True, pass_fds=pass_fds,
                )
        except OSError as error:
            LOG.warning("external player failed post=%s errno=%s", post.get("id"), error.errno)
            self.status = "Could not start the media player."
            return
        self.players.append(process)
        if is_video(post, url) and not self.video_muted:
            self.toggle_mute()

    def change_download_folder(self):
        value = self.prompt("Save folder: ", str(self.download_folder),
                            note="Enter a folder path. Ctrl+U clears it. Esc cancels.")
        if value is None:
            return
        if not value:
            self.status = "Enter a folder path, or press Esc to cancel."
            return
        try:
            self.download_folder = save_download_folder(value)
        except (OSError, RuntimeError, ValueError) as error:
            LOG.warning("download folder update failed type=%s errno=%s",
                        type(error).__name__, getattr(error, "errno", None))
            detail = error.strerror if isinstance(error, OSError) else str(error)
            self.status = f"Could not set save folder. {detail}"
            return
        LOG.debug("download folder updated")
        self.status = f"Save folder set to {self.download_folder}"

    def save_selected_media(self):
        if self.download is not None:
            return
        if not self.images:
            self.status = "Select a post to save."
            return
        post = self.images[self.selected]
        self.download_progress.clear()
        future = self.executor.submit(download_media, post, self.download_folder, self.download_progress)
        self.download = (post["id"], future)

    def leave_full_view(self):
        if self.desktop_fullscreen is not None:
            try:
                self.desktop_fullscreen.apply()
            except RequestError as error:
                self.status = str(error)
                return
            self.desktop_fullscreen = None
        if isinstance(self.graphics, SixelPreview):
            self.graphics.clear()
        LOG.debug("fullscreen left")
        self.full_view = False
        self.volume_mode = False
        self.zoom_mode = False
        self.zoom_steps = 0
        self.zoom_pan = (0, 0)
        self.status = ""

    def enter_full_view(self):
        if isinstance(self.graphics, SixelPreview):
            self.graphics.clear()
        LOG.debug("fullscreen entered desktop=%s", self.desktop_fullscreen is not None)
        self.full_view = True
        if self.video_stream is None and self.preview_image and self.preview_image.video:
            self.video_attempted = False
        self.status = ""

    def toggle_desktop_fullscreen(self):
        if self.desktop_fullscreen is not None:
            self.leave_full_view()
            return
        if not (self.graphics.supported and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
                and shutil.which("hyprctl")):
            self.open_media(fullscreen=True)
            return
        try:
            window = WindowFullscreen.active_terminal()
            if window.internal not in (2, 3):
                replace(window, internal=2, client=2).apply()
        except RequestError as error:
            self.status = str(error)
            return
        self.desktop_fullscreen = window
        self.enter_full_view()

    def prompt(self, label, value, *, secret=False, note=None):
        LOG.debug("prompt opened label=%r", label)
        screen = self.screen
        screen.timeout(-1)
        cursor = len(value)
        start = 0
        try:
            try:
                curses.curs_set(1)
            except curses.error:
                pass
            while True:
                rows, cols = screen.getmaxyx()
                if note and rows >= 3:
                    screen.move(rows - 3, 0)
                    screen.clrtoeol()
                    put(screen, rows - 3, 0, note, cols)
                screen.move(rows - 2, 0)
                screen.clrtoeol()
                visible = max(1, cols - len(label) - 2)
                shown = "*" * len(value) if secret else clean(value)
                start = min(cursor, start)
                cursor_x = sum(map(char_cells, shown[start:cursor]))
                while start < cursor and cursor_x > visible:
                    cursor_x -= char_cells(shown[start])
                    start += 1
                line = label + clip_cells(shown[start:], visible)
                put(screen, rows - 2, 0, line, cols)
                screen.move(rows - 2, min(len(label) + cursor_x, cols - 1))
                screen.refresh()
                key = screen.get_wch()
                if key in ("\n", "\r", curses.KEY_ENTER):
                    LOG.debug("prompt submitted label=%r", label)
                    return value.strip()
                if key == "\x1b":
                    LOG.debug("prompt cancelled label=%r", label)
                    return None
                if key in ("\b", "\x7f", curses.KEY_BACKSPACE) and cursor:
                    value = value[:cursor - 1] + value[cursor:]
                    cursor -= 1
                elif key == curses.KEY_DC:
                    value = value[:cursor] + value[cursor + 1:]
                elif key == curses.KEY_LEFT:
                    cursor = max(0, cursor - 1)
                elif key == curses.KEY_RIGHT:
                    cursor = min(len(value), cursor + 1)
                elif key in (curses.KEY_HOME, "\x01"):
                    cursor = 0
                elif key in (curses.KEY_END, "\x05"):
                    cursor = len(value)
                elif key == "\x15":
                    value = ""
                    cursor = 0
                elif isinstance(key, str) and key.isprintable() and len(value) < 2048:
                    value = value[:cursor] + key + value[cursor:]
                    cursor += 1
        except curses.error:
            LOG.warning("prompt interrupted label=%r", label)
            return None
        finally:
            self.previous_text_rows = ()
            try:
                curses.curs_set(0)
            except curses.error:
                pass
            screen.timeout(100)

    def save_option(self, name, value):
        LOG.debug("option applied name=%s value=%r", name, value)
        options = load_options()
        options[name] = value
        try:
            write_private_file(KEY_FILE.with_name("options.json"), json.dumps(options) + "\n")
        except OSError:
            self.status = "Option applied for this session. Could not save your choice."

    def options_command(self, key):
        choosing_value = self.option_selection is not None
        if choosing_value:
            entries, _ = self.option_choices()
            selected, count = self.option_selection, len(entries)
        else:
            selected, count = self.options_selection, len(OPTIONS)
        if key == "\x1b":
            if choosing_value:
                self.option_selection = None
            else:
                self.options_selection = None
        elif key in (curses.KEY_UP, "k", curses.KEY_DOWN, "j"):
            step = -1 if key in (curses.KEY_UP, "k") else 1
            selected = max(0, min(count - 1, selected + step))
            if choosing_value:
                self.option_selection = selected
            else:
                self.options_selection = selected
        elif key in ("\n", "\r", curses.KEY_ENTER):
            option = OPTIONS[self.options_selection]
            if choosing_value:
                value = entries[selected][0]
                self.options_selection = self.option_selection = None
                if option == "Sort":
                    self.replace_pending_search(sort=value, page=1)
                    self.save_option("sort", value)
                elif option == "Order":
                    self.replace_pending_search(order=value, page=1)
                    self.save_option("order", value)
                elif option == "Loop videos":
                    self.change_video_loop(value)
                elif option == "Animate GIF thumbnails":
                    self.animate_gif_thumbnails = value
                    self.save_option("animate_gif_thumbnails", value)
                else:
                    if value and not self.graphics.supported:
                        self.status = INLINE_UNSUPPORTED
                    else:
                        self.grid_view = value
                        self.save_option("grid_view", value)
            elif option == "Page item limit":
                self.options_selection = None
                value = self.prompt_number("Items per page", MAX_PAGE_SIZE)
                if value is not None:
                    self.change_page_size(value)
                    self.save_option("per_page", value)
            elif option == "Filter":
                self.load_filter_page()
            elif option == "Account":
                self.options_selection = None
                self.change_sign_in()
            elif option == "Choose download folder":
                self.options_selection = None
                self.change_download_folder()
            else:
                entries, active = self.option_choices()
                self.option_selection = next(
                    (index for index, (value, _) in enumerate(entries) if value == active), 0
                )

    def command(self, key):
        search = self.search
        if self.filter_picker is not None:
            self.filter_command(key)
        elif self.options_selection is not None:
            self.options_command(key)
        elif key == "?":
            self.help = not self.help
            if self.help:
                self.help_offset = 0
        elif self.help:
            self.scroll_help(key)
        elif self.comments_panel is not None:
            self.comments_command(key)
        elif key == "c" and self.details_offset is not None and self.images:
            self.open_comments()
        elif ((key in ("d", "D") and self.images)
              or (key == "\x1b" and self.details_offset is not None
                  and not (self.zoom_mode or self.volume_mode))):
            self.toggle_details()
        elif self.details_offset is not None and not (self.zoom_mode or self.volume_mode) and key in (
            curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE,
        ):
            self.scroll_details(key)
        elif self.volume_mode and key in ("v", "\x1b", curses.KEY_UP, curses.KEY_DOWN):
            self.volume_command(key)
        elif key == "v" and self.preview_video and not self.zoom_mode:
            self.volume_mode = True
        elif key == "m":
            self.toggle_mute()
        elif key == "s":
            self.save_selected_media()
        elif key in ("\n", "\r", curses.KEY_ENTER) and self.images:
            self.open_media()
        elif key == "F" and self.images:
            self.toggle_desktop_fullscreen()
        elif key == "f" and self.images:
            if self.full_view:
                self.leave_full_view()
            elif self.graphics.supported:
                self.enter_full_view()
            else:
                self.status = INLINE_UNSUPPORTED
        elif self.full_view:
            if self.zoom_mode:
                self.zoom_command(key)
            elif key in (curses.KEY_LEFT, curses.KEY_RIGHT) and self.images:
                self.move_image(key)
            elif key == "z":
                self.volume_mode = False
                self.zoom_mode = True
            elif key == "\x1b":
                self.leave_full_view()
        elif key == "o":
            self.options_selection = 0
        elif self.grid_view and key in (curses.KEY_LEFT, curses.KEY_RIGHT) and self.images:
            self.move_image(key)
        elif key in (curses.KEY_UP, "k") and self.images:
            step = grid_columns(results_width(self.screen.getmaxyx()[1])) if self.grid_view else 1
            self.selected = max(0, self.selected - step)
        elif key in (curses.KEY_DOWN, "j") and self.images:
            step = grid_columns(results_width(self.screen.getmaxyx()[1])) if self.grid_view else 1
            self.selected = min(len(self.images) - 1, self.selected + step)
        elif key == "p":
            self.jump_to_page()
        elif key in (curses.KEY_LEFT, curses.KEY_PPAGE) and search.page > 1:
            self.submit(replace(search, page=search.page - 1))
        elif key in (curses.KEY_RIGHT, curses.KEY_NPAGE) and search.page * search.per_page < self.total:
            self.submit(replace(search, page=search.page + 1))
        elif key == "r":
            self.preview_error = ""
            self.thumbnails.retry_failures()
            self.preview_url = None
            self.submit(self.retry, remember_filter=self.retry_remember_filter, anchor=self.retry_anchor)
        elif key in FEEDS:
            self.change_feed(key)
        elif key == "/":
            self.change_search()

    def volume_command(self, key):
        if key in ("v", "\x1b"):
            self.volume_mode = False
            return
        step = 10 if key == curses.KEY_UP else -10
        volume = max(0, min(100, self.video_volume + step))
        if self.video_stream is not None and not self.video_stream.reader.done():
            try:
                self.video_stream.set_property("volume", volume)
                if self.video_muted:
                    self.video_stream.set_property("mute", False)
            except RequestError as error:
                self.status = str(error)
                self.volume_mode = False
                return
        self.video_volume = volume
        self.video_muted = False

    def change_video_loop(self, enabled):
        if self.preview_video and self.video_stream is not None and not self.video_stream.reader.done():
            try:
                self.video_stream.set_property("loop-file", "inf" if enabled else "no")
            except RequestError as error:
                self.status = str(error)
                return
        self.loop_videos = enabled
        self.save_option("loop_videos", enabled)

    def move_image(self, key):
        search = self.search
        if key == curses.KEY_LEFT:
            if self.selected > 0:
                self.selected -= 1
            elif search.page > 1:
                self.submit(replace(search, page=search.page - 1),
                            anchor=(None, search.per_page - 1))
        elif self.selected < len(self.images) - 1:
            self.selected += 1
        elif search.page * search.per_page < self.total:
            self.submit(replace(search, page=search.page + 1))

    def zoom_command(self, key):
        if key in ("z", "\x1b"):
            self.zoom_mode = False
            self.zoom_steps = 0
            self.zoom_pan = (0, 0)
        elif key in ("=", "-"):
            step = 1 if key == "=" else -1
            self.zoom_steps = max(-3, min(8, self.zoom_steps + step))
            if self.zoom_steps <= 0:
                self.zoom_pan = (0, 0)
        elif key in ZOOM_PAN_KEYS and self.zoom_steps > 0:
            x, y = self.zoom_pan
            dx, dy = ZOOM_PAN_KEYS[key]
            self.zoom_pan = (max(-1, min(1, x + dx * 0.25)),
                             max(-1, min(1, y + dy * 0.25)))

    @property
    def page_count(self):
        per_page = self.search.per_page
        return max(1, (self.total + per_page - 1) // per_page)

    def prompt_number(self, label, maximum):
        response = self.prompt(f"{label} (1–{maximum}): ", "")
        if response is None:
            return None
        if response.isdecimal() and 1 <= (value := int(response)) <= maximum:
            return value
        self.status = f"Enter a whole number from 1 to {maximum}."
        return None

    def jump_to_page(self):
        if self.request is not None:
            self.status = "Wait for the current search to finish."
            return
        page = self.prompt_number("Jump to page", self.page_count)
        if page is not None and page != self.search.page:
            self.submit(replace(self.search, page=page))

    def change_page_size(self, per_page):
        current = self.request[0] if self.request is not None else self.search
        page, anchor = 1, None
        if self.images and replace(current, per_page=self.search.per_page,
                                   page=self.search.page) == self.search:
            rank = (self.search.page - 1) * self.search.per_page + self.selected
            index = rank % per_page
            page = rank // per_page + 1
            anchor = (self.images[self.selected]["id"], index)
        self.replace_pending_search(per_page=per_page, page=page, anchor=anchor)

    def change_feed(self, key):
        feed, query, sort = FEEDS[key]
        if feed in ACCOUNT_FEEDS and not self.api.key:
            self.status = f"Open Options (o) to sign in and browse {feed.lower()}."
            return
        self.replace_pending_search(query=query, sort=sort, order="desc", page=1, feed=feed)

    def replace_pending_search(self, *, anchor=None, **changes):
        search = self.search
        remember_filter = False
        if self.request is not None:
            search, future, remember_filter, _ = self.request
            future.cancel()
            self.request = None
        self.submit(replace(search, **changes), remember_filter=remember_filter, anchor=anchor)

    def change_search(self):
        value = self.prompt("Search: ", self.last_query)
        if value is not None:
            self.last_query = value
            self.replace_pending_search(query=value or "*", page=1, feed="")
            try:
                write_private_file(KEY_FILE.with_name("last-search"), value + "\n")
            except OSError:
                self.status = "Searching. Could not save the query for next launch."

    def run(self):
        if curses.has_colors():
            try:
                # Keep ncurses pair zero on the terminal’s own foreground and background.
                curses.use_default_colors()
            except curses.error:
                pass
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.graphics.probe(self.screen, self.terminal)
        if not self.graphics.supported and self.graphics.sixel_available:
            self.graphics = SixelPreview()
        if not self.graphics.supported:
            self.grid_view = False
        self.wezterm_graphics = (
            isinstance(self.graphics, KittyPreview) and self.graphics.supported
            and self.terminal.name == "WezTerm"
        )
        if self.wezterm_graphics:
            self.screen.idlok(False)
            self.screen.idcok(False)
        LOG.info("browser started terminal=%r terminal_program=%r emulator=%r multiplexer=%r "
                 "size=%s cell_pixels=%s "
                 "renderer=%s supported=%s grid=%s authenticated=%s",
                 self.terminal.term, self.terminal.program, self.terminal.name, self.terminal.multiplexer,
                 self.screen.getmaxyx(),
                 cell_pixels(), type(self.graphics).__name__, self.graphics.supported,
                 self.grid_view, bool(self.api.key))
        self.screen.timeout(100)
        self.retry = self.search
        self.submit(self.search)
        quit_after_download = False
        try:
            while True:
                self.update()
                if quit_after_download and self.download is None:
                    return
                self.draw()
                self.screen.timeout(25 if self.video_stream is not None else 100)
                try:
                    key = self.screen.get_wch()
                except curses.error:
                    continue
                post_id = self.images[self.selected].get("id") if self.images else None
                LOG.debug("action key=%r page=%d post=%s grid=%s fullscreen=%s",
                          key, self.search.page, post_id, self.grid_view, self.full_view)
                if key == "q":
                    if self.download is None:
                        return
                    quit_after_download = True
                    continue
                if key == curses.KEY_RESIZE:
                    LOG.debug("terminal resized size=%s cell_pixels=%s", self.screen.getmaxyx(),
                              cell_pixels())
                    self.clear_grid()
                    self.previous_text_rows = ()
                    if isinstance(self.graphics, SixelPreview):
                        self.graphics.clear()
                        self.screen.clearok(True)
                self.command(key)
        finally:
            self.thumbnails.close()
            self.close_comments()
            if self.video_stream is not None:
                self.video_stream.close()
            try:
                self.clear_grid()
                self.graphics.clear()
            finally:
                if self.desktop_fullscreen is not None:
                    self.leave_full_view()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"Derpitui {VERSION}")
    commands = parser.add_subparsers(dest="command")
    browse = commands.add_parser("browse", help="open the terminal browser (default)")
    browse.add_argument("query", nargs="?", default="*", help="Derpibooru search expression")
    browse.add_argument("--sort", choices=SORTS)
    browse.add_argument("--order", choices=("asc", "desc"))
    browse.add_argument("--filter-id", type=int)
    browse.add_argument("--per-page", type=int, choices=PAGE_SIZES, metavar=f"1-{MAX_PAGE_SIZE}")
    commands.add_parser("login", help="validate and save an API key")
    commands.add_parser("logout", help="remove the saved API key")
    filters = commands.add_parser("filters", help="list Derpibooru filters with their IDs")
    filters.add_argument("kind", choices=("system", "user"), nargs="?", default="system")
    filters.add_argument("--page", type=int, default=1)
    args = parser.parse_args(argv)
    log_handler = open_debug_log()
    LOG.info("session started command=%s version=%s python=%s platform=%s", args.command or "browse",
             VERSION, sys.version.split()[0], sys.platform)
    try:
        if args.command == "login":
            if not sys.stdin.isatty():
                parser.error("login requires a terminal for hidden input")
            print(f"Sign in on Derpibooru, then get your API key from {ACCOUNT_URL}")
            key = getpass("API key: ").strip()
            if not key:
                parser.error("an API key is required")
            sign_in(key)
            print("Signed in. API key saved.")
        elif args.command == "logout":
            KEY_FILE.unlink(missing_ok=True)
            print("Saved API key removed.")
            if os.environ.get("DERPIBOORU_API_KEY"):
                print("DERPIBOORU_API_KEY is still set in your environment.")
        elif args.command == "filters":
            if args.page < 1:
                parser.error("--page must be positive")
            key = load_key()
            if args.kind == "user" and not key:
                parser.error("sign in to list your account filters")
            entries = API(key).filters(args.kind, args.page)
            for entry in entries:
                print(f"{entry['id']:>8}  {clean(entry.get('name', ''))}")
            if not entries:
                print("No filters on this page.")
        else:
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                parser.error("browse requires an interactive terminal")
            options = load_options()
            search = Search(**{name: options[name] for name in ("sort", "order", "per_page")
                               if name in options})
            if args.command == "browse":
                if args.filter_id is not None and args.filter_id < 1:
                    parser.error("--filter-id must be positive")
                search = replace(search, query=args.query or "*", sort=args.sort or search.sort,
                                 order=args.order or search.order, filter_id=args.filter_id,
                                 per_page=args.per_page or search.per_page,
                                 feed="Home" if args.query == "*" else "")
            api = API(load_key())
            locale.setlocale(locale.LC_ALL, "")
            executor = ThreadPoolExecutor(max_workers=3)
            try:
                curses.wrapper(
                    lambda screen: Browser(screen, api, search, executor, options=options).run()
                )
            finally:
                executor.shutdown(wait=False, cancel_futures=True)
        sys.stdout.flush()
    except KeyboardInterrupt:
        LOG.info("session interrupted")
        return 130
    except BrokenPipeError:
        LOG.info("output pipe closed")
        # Avoid a second write to a closed pipe at interpreter shutdown.
        try:
            with open(os.devnull, "w") as sink:
                os.dup2(sink.fileno(), sys.stdout.fileno())
        except (OSError, ValueError):
            pass
        return 0
    except (OSError, RequestError, curses.error) as error:
        if isinstance(error, RequestError):
            LOG.warning("command failed code=%s detail=%s", error.code, error)
        else:
            log_unexpected("command", error)
        print(f"derpitui: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        log_unexpected("command", error)
        raise
    finally:
        LOG.info("session ended")
        if log_handler is not None:
            LOG.removeHandler(log_handler)
            log_handler.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
