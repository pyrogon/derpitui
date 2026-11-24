"""Browse Derpibooru in a split-pane terminal."""
import argparse
from base64 import b64decode, b64encode
import curses
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
import fcntl
from getpass import getpass
from hashlib import sha256
from http.client import HTTPException
from io import BytesIO
import json
import locale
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
from unicodedata import combining, east_asian_width
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
import webbrowser

from PIL import Image, ImageOps

SITE = "https://derpibooru.org"
ACCOUNT_URL = f"{SITE}/registrations/edit"
VIDEO_FORMATS = {"webm", "mp4"}
INLINE_UNSUPPORTED = "This console does not support inline multimedia. Enter opens the file."
FEEDS = {
    "h": ("Home", "*", "created_at"),
    "t": ("Trending", "created_at.gte:3 days ago", "score"),
    "w": ("Watched", "my:watched", "created_at"),
}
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
KEY_FILE = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "derpitui" / "api-key"


HELP_SECTIONS = (
    ("Navigation", (
        ("↑ / ↓, k / j", "Select a result"),
        ("← / →, p / n", "Previous / next page"),
        ("h / t / w", "Home / Trending / Watched"),
        ("l / L", "Sign in / sign out"),
        ("r", "Reload or retry"),
        ("q", "Quit Derpitui"),
    )),
    ("Search and Filters", (
        ("/", "Search posts"),
        ("s / d", "Sort field / reverse order"),
        ("f", "Open the filter picker"),
        ("Tab in picker", "Switch site and saved lists"),
        ("/ in picker", "Find a filter by name"),
        ("Enter in picker", "Apply the highlighted filter"),
    )),
    ("Media Playback and Functions", (
        ("v", "Toggle full-terminal view"),
        ("V", "Toggle display fullscreen"),
        ("m", "Mute or unmute inline video"),
        ("Enter", "Open media in external player"),
        ("b", "Open the Derpibooru post"),
        ("S", "Save full-resolution media"),
        ("D", "Choose the download folder"),
    )),
)
HELP_ROWS = [
    row
    for heading, shortcuts in HELP_SECTIONS
    for row in (("", heading), *shortcuts, ("", ""))
][:-1]


class RequestError(Exception):
    pass


class MediaLimitError(RequestError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_url(url):
    request = Request(url, headers={"User-Agent": "derpitui/0.1 (terminal browser)"})
    return build_opener(NoRedirect()).open(request, timeout=8)


def fetch(url, limit):
    try:
        with open_url(url) as response:
            data = response.read(limit + 1)
            headers = response.headers
    except HTTPError as error:
        code = error.code
        error.close()
        hint = {400: " Check the query and filter.", 429: " Wait before retrying."}
        raise RequestError(f"Derpibooru returned HTTP {code}." + hint.get(code, "")) from None
    except OSError:
        raise RequestError("Could not reach Derpibooru.") from None
    if len(data) > limit:
        raise MediaLimitError("Response exceeds the size limit.")
    return data, headers


@dataclass(frozen=True)
class Search:
    query: str = "*"
    sort: str = "created_at"
    order: str = "desc"
    filter_id: int | None = None
    page: int = 1
    per_page: int = 20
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


class API:
    def __init__(self, key=""):
        self.key = key
        self.cache = {}

    def get(self, endpoint, **params):
        if self.key:
            params["key"] = self.key
        cache_key = (endpoint, tuple(params.items()))
        cached = self.cache.get(cache_key)
        if cached and cached[0] > monotonic():
            return cached[1]
        data, headers = fetch(f"{SITE}/api/v1/json/{endpoint}?{urlencode(params)}", 8_000_000)
        try:
            result = json.loads(data)
        except (UnicodeError, ValueError):
            raise RequestError("Derpibooru returned invalid JSON.") from None
        if not isinstance(result, dict):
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


def thumbnail(url, fallback=None, max_size=900, stream_large_gif=False):
    try:
        return decode_media(url, max_size=max_size)
    except RequestError as error:
        if stream_large_gif and isinstance(error, MediaLimitError):
            raise
        if fallback and media_url(fallback):
            return decode_media(fallback, animate=False)
        raise


def decode_media(url, animate=True, max_size=900):
    data, _ = fetch(url, 12_000_000)
    try:
        with Image.open(BytesIO(data)) as source:
            area = source.width * source.height
            if area > (24_000_000 if max_size > 900 else 4_000_000):
                raise MediaLimitError("Thumbnail exceeds the pixel limit.")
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
                png = BytesIO()
                picture.save(png, format="PNG")
                payload = b64encode(png.getvalue()).decode("ascii")
                payload_size += len(payload)
                if payload_size > 16_000_000:
                    raise MediaLimitError("Animation exceeds the preloaded preview limit.")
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
            return PreviewImage(picture.size, frames, kitty_loops)
    except Image.DecompressionBombError:
        raise MediaLimitError("Thumbnail exceeds the pixel limit.") from None
    except (OSError, ValueError):
        raise RequestError("Thumbnail format could not be decoded.") from None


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


class VideoStream:
    def __init__(self, url, executor, size, muted, position=0, loop=False, *, sixel=False,
                 still=False):
        player = shutil.which("mpv")
        if not player:
            raise RequestError("Install mpv for inline media.")
        self.frames = deque(maxlen=1)
        self.size = size
        self.position = position
        self.messages = b""
        self.sixel = sixel
        self.still = still
        self.control = None
        child = None
        width, height = size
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
                 f"--mute={'yes' if muted else 'no'}", "--audio-fallback-to-null=yes",
                 "--no-sub", "--osd-level=0", "--network-timeout=8",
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
            if isinstance(event, dict) and event.get("name") == "time-pos":
                position = event.get("data")
                if isinstance(position, (int, float)) and math.isfinite(position):
                    self.position = max(0, position)
        return self.position

    def set_muted(self, muted):
        if self.control is None:
            return
        try:
            self.send_command("set_property", "mute", muted)
        except OSError:
            raise RequestError("Could not change the preview audio.") from None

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
            self.process.wait()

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
                            yield PreviewImage(dimensions, [], loops=1, video=not still,
                                               sixel=encode_sixel(picture))
                        else:
                            png = BytesIO()
                            picture.save(png, format="PNG", compress_level=1)
                            frame = b64encode(png.getvalue()).decode("ascii")
                            yield PreviewImage(dimensions, [(frame, 0)], loops=1, video=True)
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


def download_media(post, folder):
    url = original_media_url(post)
    if url is None:
        raise RequestError("Original media URL is unavailable.")
    post_id = post.get("id")
    if type(post_id) is not int or post_id < 1:
        raise RequestError("The selected post has no valid image ID.")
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
                for chunk in iter(lambda: response.read(1024 * 1024), b""):
                    handle.write(chunk)
                    received += len(chunk)
            if not received or (length.isdecimal() and received != int(length)):
                raise RequestError("Download incomplete. Press S to retry.")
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
            raise RequestError(f"Download failed. Derpibooru returned HTTP {code}.") from None
        except HTTPException:
            raise RequestError("Download interrupted. Press S to retry.") from None
        finally:
            temporary.unlink(missing_ok=True)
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


class KittyPreview:
    def __init__(self):
        self.supported = False
        self.animation = False
        self.sixel_available = False
        self.image_ids = secrets.SystemRandom().sample(range(1, 2**31), 2)
        self.image_id = self.image_ids[0]
        self.placement = None

    def probe(self, screen):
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
        konsole = bool(os.environ.get("KONSOLE_VERSION")) and not (
            os.environ.get("TMUX") or os.environ.get("STY")
        )
        self.supported = f"i={still_id}" in acknowledged or konsole
        self.animation = self.supported and f"i={animation_id}" in acknowledged
        reply = attributes.search(replies)
        self.sixel_available = bool(reply and "4" in reply[1].split(";")[1:])

        # Keep any keys typed while the terminal was answering the probe.
        keys.extend(attributes.sub("", graphics.sub("", replies)))
        for key in reversed(keys):
            try:
                curses.unget_wch(key) if isinstance(key, str) else curses.ungetch(key)
            except curses.error:
                break

    def clear(self):
        if self.placement is not None:
            self.delete(self.image_id)
            sys.stdout.flush()
            self.placement = None

    def delete(self, image_id):
        sys.stdout.write(f"\x1b_Ga=d,d=I,i={image_id},q=2;\x1b\\")

    def show(self, image, y, x, width, height):
        cell_width, cell_height = cell_pixels()
        image_width, image_height = image.size
        scale = min(width * cell_width / image_width, height * cell_height / image_height)
        columns = max(1, round(image_width * scale / cell_width))
        lines = max(1, round(image_height * scale / cell_height))
        x += (width - columns) // 2
        y += (height - lines) // 2
        placement = (id(image), y, x, columns, lines)
        if placement == self.placement:
            return
        if image.video:
            first, _ = image.frames[0]
            self.show_video_frame(first, y, x, columns, lines)
            self.placement = placement
            return
        self.clear()
        sys.stdout.write(f"\x1b7\x1b[{y + 1};{x + 1}H")
        first, duration = image.frames[0]
        self.transmit(f"a=T,C=1,c={columns},r={lines}", first)
        sys.stdout.write("\x1b8")
        if len(image.frames) > 1:
            sys.stdout.write(f"\x1b_Ga=a,i={self.image_id},q=2,r=1,z={duration};\x1b\\")
            for frame, duration in image.frames[1:]:
                self.transmit(f"a=f,z={duration}", frame)
            sys.stdout.write(f"\x1b_Ga=a,i={self.image_id},q=2,s=3,v={image.loops};\x1b\\")
        sys.stdout.flush()
        self.placement = placement

    def show_video_frame(self, data, y, x, columns, lines):
        previous = self.image_id if self.placement is not None else None
        first, second = self.image_ids
        self.image_id = second if previous == first else first
        # Upload separately, then swap placements without exposing a blank frame.
        self.transmit("a=t", data)
        sys.stdout.write(f"\x1b7\x1b[{y + 1};{x + 1}H"
                         f"\x1b_Ga=p,i={self.image_id},q=2,C=1,c={columns},r={lines};\x1b\\")
        if previous is not None:
            self.delete(previous)
        sys.stdout.write("\x1b8")
        sys.stdout.flush()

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
        commands = [f"\x1b[{row + 1};{x + 1}H\x1b[{columns}X" for row in range(y, y + rows)]
        sys.stdout.write("\x1b7" + "".join(commands) + "\x1b8")
        sys.stdout.flush()
        self.image = self.area = None

    def show(self, image, y, x, width, height):
        cell_width, cell_height = cell_pixels()
        columns = math.ceil(image.size[0] / cell_width)
        rows = math.ceil(image.size[1] / cell_height)
        if not image.sixel or columns > width or rows > height:
            self.clear()
            return
        y += (height - rows) // 2
        x += (width - columns) // 2
        area = (y, x, columns, rows)
        if area != self.area:
            self.clear()
        if image is self.image:
            return
        sys.stdout.write(f"\x1b7\x1b[{y + 1};{x + 1}H{image.sixel}\x1b8")
        sys.stdout.flush()
        self.area = area
        self.image = image


def preview_height(rows):
    return max(1, min(rows - 12, int((rows - 9) * 0.76)))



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
    def __init__(self, screen, api, search, executor):
        self.screen = screen
        self.api = api
        self.executor = executor
        self.images = []
        self.total = 0
        self.selected = 0
        self.offset = 0
        self.status = ""
        self.request = None
        self.account_request = None
        self.download_folder = load_download_folder()
        self.download = None
        self.filter_picker = None
        self.sort_selection = None
        self.filter_names = {}
        self.search = self.restore_filter(search)
        self.last_query = load_last_query() if search.feed else search.query
        self.retry_remember_filter = False
        self.preview = None
        self.video_stream = None
        self.video_attempted = False
        self.stream_gif = False
        self.sixel_target = None
        self.video_muted = True
        self.full_view = False
        self.desktop_fullscreen = None
        self.full_preview = None
        self.full_image = None
        self.preview_url = None
        self.preview_image = None
        self.preview_error = ""
        self.preview_at = 0
        self.graphics = KittyPreview()
        self.players = []
        self.help = False
        self.help_offset = 0

    def restore_filter(self, search):
        filter_id, name = load_filter_preference(self.api.key)
        if filter_id is not None and name:
            self.filter_names[filter_id] = name
        return search if search.filter_id is not None else replace(search, filter_id=filter_id)

    def submit(self, search, *, remember_filter=False):
        if self.request is None:
            self.status = "Loading search…"
            self.request = (search, self.executor.submit(self.api.search, search), remember_filter)

    def change_account(self, api):
        if self.request is not None:
            self.request[1].cancel()
            self.request = None
        self.close_filter_picker()
        self.sort_selection = None
        self.filter_names.clear()
        self.api = api
        self.images = []
        self.total = self.selected = self.offset = 0
        search = self.restore_filter(replace(self.search, filter_id=None, page=1))
        if search.feed == "Watched" and not api.key:
            search = replace(search, query="*", sort="created_at", order="desc", feed="Home")
        self.submit(search)

    def account_command(self, key):
        if self.account_request is not None:
            return
        if key == "L":
            if not self.api.key:
                self.status = "You are already browsing as a guest."
                return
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
        self.account_request = self.executor.submit(sign_in, api_key)

    def load_filter_page(self, kind=None, page=1, query=""):
        self.close_filter_picker()
        if kind is None:
            kind = "user" if self.api.key else "system"
        picker = FilterPicker(kind, page, query)
        picker.entries.append((None, "Use account filter" if self.api.key else "Use site default"))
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
            picker.message = f"{error} Press r to retry."
            return
        for entry in filters:
            if not isinstance(entry, dict):
                continue
            filter_id, name = entry.get("id"), entry.get("name")
            if type(filter_id) is int and isinstance(name, str) and name.strip():
                picker.entries.append((filter_id, name))
                self.filter_names[filter_id] = name
        if len(picker.entries) == 1:
            picker.message = "No filters on this page. Press / to search by name."
        elif picker.query:
            picker.selected = 1
        for index, (filter_id, _) in enumerate(picker.entries):
            if filter_id == self.search.filter_id and (filter_id is not None or not picker.query):
                picker.selected = index
                break

    def filter_command(self, key):
        picker = self.filter_picker
        if key == "\x1b" or key == "f":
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
            self.submit(replace(self.search, filter_id=filter_id, page=1), remember_filter=True)
        elif key == "/":
            query = self.prompt("Filter name: ", picker.query)
            if query is not None:
                self.load_filter_page(query=query)
        elif key == "\t" and (self.api.key or picker.query):
            if picker.query:
                self.load_filter_page()
            else:
                self.load_filter_page("user" if picker.kind == "system" else "system")
        elif picker.request is None:
            if key in (curses.KEY_LEFT, "p") and picker.page > 1:
                self.load_filter_page(picker.kind, picker.page - 1, picker.query)
            elif key in (curses.KEY_RIGHT, "n") and len(picker.entries) > 1:
                self.load_filter_page(picker.kind, picker.page + 1, picker.query)
            elif key == "r":
                self.load_filter_page(picker.kind, picker.page, picker.query)

    def update(self):
        self.players = [process for process in self.players if process.poll() is None]
        if self.request and self.request[1].done():
            search, future, remember_filter = self.request
            self.request = None
            try:
                images, total = future.result()
            except RequestError as error:
                self.status = str(error) + "  Press r to retry."
                self.retry = search
                self.retry_remember_filter = remember_filter
            else:
                self.search = search
                self.retry = search
                self.images, self.total = images, total
                self.selected = self.offset = 0
                self.status = "" if images else "No images matched."
                self.retry_remember_filter = False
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
                self.status = f"Sign-in failed. {error}"
            except OSError:
                self.status = "Could not save the API key."
        if self.download is not None and self.download[1].done():
            _, future = self.download
            self.download = None
            try:
                destination = future.result()
                self.status = f"Saved {destination.name} to {destination.parent}"
            except RequestError as error:
                self.status = str(error)
            except OSError as error:
                self.status = f"Download failed. {error.strerror or str(error)}"
        self.update_filter_picker()
        post = self.images[self.selected] if self.images else {}
        representations = post.get("representations") or {}
        still = representations.get("small") or representations.get("thumb")
        original = original_media_url(post)
        sixel = isinstance(self.graphics, SixelPreview)
        video = media_url(original) and is_video(post, original)
        url = original if video else still
        video = video or is_video({}, still)
        gif = (str(post.get("format", "")).lower() == "gif"
               or post.get("mime_type") == "image/gif"
               or (media_url(original) and urlparse(original).path.lower().endswith(".gif")))
        if gif:
            candidates = (still, representations.get("medium"), representations.get("full"),
                          post.get("view_url"))
            url = next((candidate for candidate in candidates
                        if media_url(candidate) and urlparse(candidate).path.lower().endswith(".gif")),
                       still)
        if sixel and url is None:
            url = original
        if url != self.preview_url:
            if self.video_stream is not None:
                self.video_stream.close()
                self.video_stream = None
            self.video_attempted = False
            self.sixel_target = None
            self.stream_gif = gif and not self.graphics.animation
            self.full_preview = self.full_image = None
            self.preview_url = url
            self.graphics.clear()
            self.preview_image = None
            self.preview_error = ""
            self.preview_at = monotonic() + 0.16
        if self.preview and self.preview[1].done():
            previous_url, future = self.preview
            self.preview = None
            if previous_url == url:
                try:
                    self.preview_image = future.result()
                except MediaLimitError as error:
                    if gif and not self.video_attempted:
                        self.stream_gif = True
                    else:
                        self.preview_error = str(error)
                except RequestError as error:
                    self.preview_error = str(error)
        if not self.graphics.supported or not url or monotonic() < self.preview_at:
            return
        if not media_url(url):
            self.preview_error = "Thumbnail URL is unavailable."
            return
        playable = video or self.stream_gif or sixel
        if playable:
            stream_url = original if self.stream_gif and media_url(original) else url
            rows, cols = self.screen.getmaxyx()
            cell_width, cell_height = cell_pixels()
            bounds = (cols * cell_width, (rows - 1) * cell_height) if self.full_view else (320, 320)
            if sixel:
                if self.full_view and original:
                    stream_url = original
                elif not self.full_view:
                    right = min(42, cols * 2 // 5) + 2
                    bounds = (min(320, (cols - right - 1) * cell_width),
                              min(320, preview_height(rows) * cell_height))
                bounds = (math.floor(bounds[0]), math.floor(bounds[1]))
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
                    options = {"loop": True} if self.stream_gif else {}
                    if sixel:
                        options.update(sixel=True, still=not (gif or video))
                    self.video_stream = VideoStream(stream_url, self.executor, size, self.video_muted,
                                                    position, **options)
                except RequestError as error:
                    if sixel or still == url or not media_url(still):
                        self.preview_error = str(error)
            if self.video_stream is not None:
                try:
                    self.preview_image = self.video_stream.frames.popleft()
                except IndexError:
                    if self.video_stream.reader.done():
                        self.video_stream = None
                if self.video_stream is not None or self.preview_image is not None:
                    return
        elif self.full_view and media_url(original) and original != url:
            if self.full_preview is None and self.preview is None:
                rows, cols = self.screen.getmaxyx()
                cell_width, cell_height = cell_pixels()
                limit = max(900, round(max(cols * cell_width, (rows - 1) * cell_height)))
                self.full_preview = self.executor.submit(thumbnail, original, url, limit,
                                                         stream_large_gif=gif)
            if self.full_preview is not None and self.full_preview.done() and self.full_image is None:
                try:
                    self.full_image = self.full_preview.result()
                except MediaLimitError:
                    if gif:
                        self.stream_gif = True
                    else:
                        self.full_image = self.preview_image
                except RequestError:
                    self.full_image = self.preview_image

        if self.preview is not None or self.preview_image is not None or self.preview_error:
            return
        if sixel:
            self.preview_error = "Inline Sixel playback failed. Enter opens the external player."
            return
        if playable:
            if still == url or not media_url(still):
                self.preview_error = "Media could not be streamed. Press Enter for the external player."
                return
            self.preview = (url, self.executor.submit(thumbnail, still))
        else:
            fallback = still if still != url else None
            self.preview = (url, self.executor.submit(thumbnail, url, fallback, stream_large_gif=gif))

    def draw(self):
        screen = self.screen
        screen.erase()
        rows, cols = screen.getmaxyx()
        if rows < 14 or cols < 55:
            self.graphics.clear()
            put(screen, 0, 0, "Resize to at least 55 columns × 14 rows. q quits.", cols)
            screen.refresh()
            return
        if self.filter_picker is not None:
            self.draw_filter_picker(rows, cols)
            return
        if self.sort_selection is not None:
            self.draw_sort_picker(rows, cols)
            return
        if self.full_view and not self.help:
            self.draw_full_view(rows, cols)
            return
        if self.help:
            self.draw_help(rows, cols)
            return
        left = min(42, cols * 2 // 5)
        right = left + 2
        width = cols - right - 1
        search = self.search
        filter_name = self.filter_names.get(search.filter_id, search.filter_id)
        if filter_name is None:
            filter_name = "account" if self.api.key else "site default"
        put(screen, 0, 0, f"Derpibooru  |  {search.feed or search.query}", cols, curses.A_BOLD)
        put(screen, 1, 0, f"{search.sort} {search.order}  ·  Filter {filter_name}  ·  "
            f"{'Signed in (L Sign out)' if self.api.key else 'Guest (l Sign in)'}", cols)
        put(screen, 2, 0, "h Home  t Trending  w Watched  S Save  D Folder", cols)
        pages = max(1, (self.total + search.per_page - 1) // search.per_page)
        put(screen, 3, 0, f"Results  {search.page}/{pages}  ·  {self.total:,}", left, curses.A_BOLD)
        heading = "Preview"
        if self.preview_image and self.preview_image.video and not self.stream_gif:
            audio = "muted" if self.video_muted else "sound on"
            heading += f" · mpv · {audio} · m toggle"
        put(screen, 3, right, heading, width, curses.A_BOLD)
        for y in range(3, rows - 2):
            put(screen, y, left, "│", 1, curses.A_DIM)
        self.draw_results(rows, left)
        placement = self.draw_post(self.images[self.selected], right, width, rows) if self.images else None
        status = "Signing in…" if self.account_request is not None else self.status
        if self.download is not None:
            status = f"Saving #{self.download[0]}…"
        put(screen, rows - 2, 0, status, cols, curses.A_BOLD)
        mute_label = "Unmute" if self.video_muted else "Mute"
        footer = f"/ Search  s Sort  d Order  f Filter  m {mute_label}  v View"
        extra = "  V Fullscreen  Enter Play  ? Help"
        if len(footer + extra) < cols:
            footer += extra
        put(screen, rows - 1, 0, footer, cols)
        screen.refresh()
        if placement:
            self.graphics.show(self.preview_image, *placement)
        else:
            self.graphics.clear()

    def draw_results(self, rows, width):
        visible = rows - 7
        self.offset = max(0, min(self.offset, self.selected), self.selected - visible + 1)
        posts = self.images[self.offset:self.offset + visible]
        scores = [f"{post.get('score', 0):+d}" for post in posts]
        score_width = max((len(score) for score in scores), default=0)
        score_width = max(5, score_width)
        artist_width = max(6, min(width // 3, width - score_width - 10))
        score_x = artist_width + 4
        tags_x = score_x + score_width + 2
        tags_width = width - tags_x
        put(self.screen, 4, 2, "Artist", artist_width, curses.A_DIM)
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
            put(self.screen, y, 2, clip_cells(artists or "—", artist_width), artist_width, style)
            put(self.screen, y, score_x, score.rjust(score_width), score_width, style)
            put(self.screen, y, tags_x, clip_cells(other_tags, tags_width), tags_width, style)

    def draw_help(self, rows, cols):
        self.graphics.clear()
        screen = self.screen
        visible = rows - 4
        self.help_offset = min(self.help_offset, max(0, len(HELP_ROWS) - visible))
        put(screen, 0, 0, "Derpitui help", cols, curses.A_BOLD)
        for y, (key, description) in enumerate(
            HELP_ROWS[self.help_offset:self.help_offset + visible], 2
        ):
            if key:
                put(screen, y, 2, key, 19)
                put(screen, y, 23, description, cols - 24)
            elif description:
                put(screen, y, 0, description, cols, curses.A_BOLD)
        footer = "Esc or ? Back"
        if len(HELP_ROWS) > visible:
            footer += "   ↑/↓ Scroll   PgUp/PgDn Page"
        put(screen, rows - 1, 0, footer, cols)
        screen.refresh()

    def scroll_help(self, key):
        if key == "\x1b":
            self.help = False
            return
        visible = max(1, self.screen.getmaxyx()[0] - 4)
        end = max(0, len(HELP_ROWS) - visible)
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

    def draw_sort_picker(self, rows, cols):
        self.graphics.clear()
        put(self.screen, 0, 0, "Sort by", cols, curses.A_BOLD)
        self.draw_picker_entries(list(SORT_LABELS.items()), self.sort_selection,
                                 self.search.sort, rows, cols)
        put(self.screen, rows - 1, 0, "↑/↓ Select  Enter Apply  Esc Back", cols)
        self.screen.refresh()

    def draw_filter_picker(self, rows, cols):
        self.graphics.clear()
        screen = self.screen
        picker = self.filter_picker
        category = "Site filters" if picker.kind == "system" else "Saved filters"
        if picker.query:
            category = f"Search: {picker.query}"
        put(screen, 0, 0, f"{category}  ·  Page {picker.page}", cols, curses.A_BOLD)
        if picker.query:
            put(screen, 1, 0, "Tab Return to filter list", cols)
        elif self.api.key:
            other = "saved" if picker.kind == "system" else "site"
            put(screen, 1, 0, f"Tab Show {other} filters", cols)
        self.draw_picker_entries(picker.entries, picker.selected, self.search.filter_id, rows, cols)
        message = "Loading filters…" if picker.request is not None else picker.message
        put(screen, rows - 2, 0, message, cols)
        put(screen, rows - 1, 0, "↑/↓ Select  ←/→ Page  / Find  Enter Apply  Esc Back", cols)
        screen.refresh()

    def draw_full_view(self, rows, cols):
        mute_label = "Unmute" if self.video_muted else "Mute"
        back = "v/V Back" if self.desktop_fullscreen is not None else "v Back  V Fullscreen"
        footer = f"{back}  m {mute_label}  S Save  Enter Play"
        status = f"Saving #{self.download[0]}…" if self.download is not None else self.status
        if status:
            footer += f"  ·  {status}"
        put(self.screen, rows - 1, 0, footer, cols)
        image = self.full_image or self.preview_image
        if image is None:
            put(self.screen, 0, 0, self.preview_error or "Loading media…", cols)
        self.screen.refresh()
        if image is not None:
            self.graphics.show(image, 0, 0, cols, rows - 1)
        else:
            self.graphics.clear()

    def draw_post(self, post, x, width, rows):
        tags = post.get("tags") or []
        artists = ", ".join(tag[7:] for tag in tags if tag.startswith("artist:"))
        sources = post.get("source_urls") or [post.get("source_url") or "—"]
        lines = [
            f"{SITE}/images/{post['id']}",
            f"Artist: {artists or '—'}",
            f"Source: {sources[0]}",
            f"{post.get('width', '?')}×{post.get('height', '?')}  "
            f"Score {post.get('score', 0)}  Faves {post.get('faves', 0)}",
        ]
        for y, line in enumerate(lines, 4):
            put(self.screen, y, x, line, width)
        # Keep the post link and attribution visible above the thumbnail.
        image_height = preview_height(rows)
        if not self.graphics.supported:
            for row, line in enumerate(textwrap.wrap(INLINE_UNSUPPORTED, width), 8):
                put(self.screen, row, x, line, width)
        elif not self.preview_image:
            if self.video_stream is not None:
                message = "Connecting to video…"
            else:
                message = self.preview_error or ("Loading thumbnail…" if self.preview_url else "No thumbnail. Press Enter for the external player.")
            put(self.screen, 8, x, message, width)
        tag_y = 9 + image_height
        if tags:
            for y, line in enumerate(textwrap.wrap(clean(", ".join(tags)), width), tag_y):
                if y >= rows - 2:
                    break
                put(self.screen, y, x, line, width, curses.A_DIM)

        return (8, x, width, image_height) if self.preview_image else None

    def toggle_mute(self):
        muted = not self.video_muted
        if self.video_stream is not None and not self.video_stream.reader.done():
            try:
                self.video_stream.set_muted(muted)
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
        preference = "" if fullscreen else os.environ.get("DERPITUI_PLAYER", "")
        try:
            command = shlex.split(preference) if preference else [
                "mpv", "--no-terminal", "--force-window=yes", "--keep-open=yes",
                *(["--fullscreen"] if fullscreen else []), "--",
            ]
        except ValueError:
            self.status = "DERPITUI_PLAYER is not a valid command."
            return
        if not command or not shutil.which(command[0]):
            self.status = ("Fullscreen playback requires mpv." if fullscreen else
                           "Media player not found. Set DERPITUI_PLAYER to your player command.")
            return
        try:
            process = subprocess.Popen(
                [*command, url],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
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
            detail = error.strerror if isinstance(error, OSError) else str(error)
            self.status = f"Could not set save folder. {detail}"
            return
        self.status = f"Save folder set to {self.download_folder}"

    def save_selected_media(self):
        if self.download is not None:
            return
        if not self.images:
            self.status = "Select a post to save."
            return
        post = self.images[self.selected]
        self.download = (post["id"], self.executor.submit(download_media, post, self.download_folder))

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
        self.full_view = False
        self.status = ""

    def enter_full_view(self):
        if isinstance(self.graphics, SixelPreview):
            self.graphics.clear()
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
                    return value.strip()
                if key == "\x1b":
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
        finally:
            try:
                curses.curs_set(0)
            except curses.error:
                pass
            screen.timeout(100)

    def sort_command(self, key):
        if key in ("\x1b", "s"):
            self.sort_selection = None
        elif key in (curses.KEY_UP, "k"):
            self.sort_selection = max(0, self.sort_selection - 1)
        elif key in (curses.KEY_DOWN, "j"):
            self.sort_selection = min(len(SORTS) - 1, self.sort_selection + 1)
        elif key in ("\n", "\r", curses.KEY_ENTER):
            sort = SORTS[self.sort_selection]
            self.sort_selection = None
            self.replace_pending_search(sort=sort, page=1)

    def command(self, key):
        search = self.search
        if self.filter_picker is not None:
            self.filter_command(key)
        elif self.sort_selection is not None:
            self.sort_command(key)
        elif key == "?":
            self.help = not self.help
            if self.help:
                self.help_offset = 0
        elif self.help:
            self.scroll_help(key)
        elif key == "m":
            self.toggle_mute()
        elif key == "S":
            self.save_selected_media()
        elif key == "D":
            self.change_download_folder()
        elif key in ("\n", "\r", curses.KEY_ENTER) and self.images:
            self.open_media()
        elif key == "V" and self.images:
            self.toggle_desktop_fullscreen()
        elif key == "v" and self.images:
            if self.full_view:
                self.leave_full_view()
            elif self.graphics.supported:
                self.enter_full_view()
            else:
                self.status = INLINE_UNSUPPORTED
        elif self.full_view:
            if key == "\x1b":
                self.leave_full_view()
        elif key in ("l", "L"):
            self.account_command(key)
        elif key in (curses.KEY_UP, "k") and self.images:
            self.selected = max(0, self.selected - 1)
        elif key in (curses.KEY_DOWN, "j") and self.images:
            self.selected = min(len(self.images) - 1, self.selected + 1)
        elif key in (curses.KEY_LEFT, "p") and search.page > 1:
            self.submit(replace(search, page=search.page - 1))
        elif key in (curses.KEY_RIGHT, "n") and search.page * search.per_page < self.total:
            self.submit(replace(search, page=search.page + 1))
        elif key == "b" and self.images:
            post = self.images[self.selected]
            if not webbrowser.open(f"{SITE}/images/{post['id']}"):
                self.status = "Could not open a browser. The post URL is in the preview."
        elif key == "r":
            self.preview_error = ""
            if self.video_attempted:
                self.preview_url = None
            self.submit(self.retry, remember_filter=self.retry_remember_filter)
        elif key in FEEDS:
            self.change_feed(key)
        elif key == "f":
            self.load_filter_page()
        elif key == "s":
            current = self.request[0] if self.request is not None else search
            self.sort_selection = SORTS.index(current.sort)
        elif key == "/" or (key == "d" and self.request is None):
            self.change_search(key)

    def change_feed(self, key):
        feed, query, sort = FEEDS[key]
        if feed == "Watched" and not self.api.key:
            self.status = "Sign in with l to see your watched tags."
            return
        self.replace_pending_search(query=query, sort=sort, order="desc", page=1, feed=feed)

    def replace_pending_search(self, **changes):
        search = self.search
        remember_filter = False
        if self.request is not None:
            search, future, remember_filter = self.request
            future.cancel()
            self.request = None
        self.submit(replace(search, **changes), remember_filter=remember_filter)

    def change_search(self, key):
        search = self.search
        if key == "/":
            value = self.prompt("Search: ", self.last_query)
            if value is not None:
                self.last_query = value
                self.replace_pending_search(query=value or "*", page=1, feed="")
                try:
                    write_private_file(KEY_FILE.with_name("last-search"), value + "\n")
                except OSError:
                    self.status = "Searching. Could not save the query for next launch."
        elif key == "d":
            self.submit(replace(search, order="asc" if search.order == "desc" else "desc", page=1))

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
        self.graphics.probe(self.screen)
        if not self.graphics.supported and self.graphics.sixel_available:
            self.graphics = SixelPreview()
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
                if key == "q":
                    if self.download is None:
                        return
                    quit_after_download = True
                    continue
                if key == curses.KEY_RESIZE and isinstance(self.graphics, SixelPreview):
                    self.graphics.clear()
                    self.screen.clearok(True)
                self.command(key)
        finally:
            if self.video_stream is not None:
                self.video_stream.close()
            self.graphics.clear()
            if self.desktop_fullscreen is not None:
                self.leave_full_view()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command")
    browse = commands.add_parser("browse", help="open the terminal browser (default)")
    browse.add_argument("query", nargs="?", default="*", help="Derpibooru search expression")
    browse.add_argument("--sort", choices=SORTS, default="created_at")
    browse.add_argument("--order", choices=("asc", "desc"), default="desc")
    browse.add_argument("--filter-id", type=int)
    browse.add_argument("--per-page", type=int, choices=range(1, 51), metavar="1-50", default=20)
    commands.add_parser("login", help="validate and save an API key")
    commands.add_parser("logout", help="remove the saved API key")
    filters = commands.add_parser("filters", help="list Derpibooru filters with their IDs")
    filters.add_argument("kind", choices=("system", "user"), nargs="?", default="system")
    filters.add_argument("--page", type=int, default=1)
    args = parser.parse_args(argv)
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
            search = Search()
            if args.command == "browse":
                if args.filter_id is not None and args.filter_id < 1:
                    parser.error("--filter-id must be positive")
                search = Search(args.query or "*", args.sort, args.order, args.filter_id,
                                per_page=args.per_page,
                                feed="Home" if args.query == "*" else "")
            api = API(load_key())
            locale.setlocale(locale.LC_ALL, "")
            executor = ThreadPoolExecutor(max_workers=3)
            try:
                curses.wrapper(lambda screen: Browser(screen, api, search, executor).run())
            finally:
                executor.shutdown(wait=False, cancel_futures=True)
    except KeyboardInterrupt:
        return 130
    except (OSError, RequestError, curses.error) as error:
        print(f"derpitui: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
