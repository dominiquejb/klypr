"""klypr: cut short soundboard clips from YouTube links or audio files.

Run:  python klypr.py     (Ctrl+C to quit)
Needs ffmpeg and yt-dlp on PATH. Python standard library only.
"""
import array
import json
import math
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "klypr_config.json"
DEFAULT_FOLDER = Path.home() / "Music" / "Soundboard"

PORT = 8765                 # falls back to a free port if taken
RATE = 48000                # working sample rate (stereo, 16-bit)
PEAKS_PER_SEC = 200         # waveform resolution sent to the page
MAX_SOURCE = 3 * 3600       # seconds
MAX_CLIP = 300              # seconds
MAX_UPLOAD = 1 << 30        # bytes
PEAK_LIMIT = 0.84           # about -1.5 dBFS, leaves room for mp3 overshoot

TOKEN = secrets.token_urlsafe(32)
LOCK = threading.Lock()     # guards SOURCE and LAST, and serialises renders
SOURCE = None               # {"id", "dir", "duration", "peaks"}
LAST = None                 # (key, mp3 bytes, info) of the latest render
WANTED = None               # key of the newest preview; older ones give up early
WORK = None                 # temp folder, set in main()
TOOLS = {}                  # absolute paths of the external programs


class UserError(Exception):
    """A problem worth showing on the page as is."""


# ---------- external programs ----------

def run(tool, *args, cwd=None, timeout=120):
    """Run a program with a plain argument list. Never uses a shell."""
    try:
        return subprocess.run(
            [TOOLS[tool], *map(str, args)], cwd=cwd, timeout=timeout,
            stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise UserError(f"{tool} took too long and was stopped.")


def last_line(text, fallback):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR")]
    return (errors or lines or [fallback])[-1][:400]


# ---------- loading a source ----------

def parse_youtube(link):
    """Return (video id, start seconds). Only the id is ever used afterwards."""
    link = link.strip()
    if "://" not in link:
        link = "https://" + link
    try:
        url = urlsplit(link)
        host = (url.hostname or "").removeprefix("www.").removeprefix("m.")
    except ValueError:
        raise UserError("That is not a valid link.")
    query = parse_qs(url.query)
    parts = [p for p in url.path.split("/") if p]
    video = ""
    if url.scheme in ("http", "https"):
        if host == "youtu.be" and parts:
            video = parts[0]
        elif host in ("youtube.com", "music.youtube.com", "youtube-nocookie.com"):
            if parts == ["watch"]:
                video = query.get("v", [""])[0]
            elif len(parts) >= 2 and parts[0] in ("shorts", "embed", "live"):
                video = parts[1]
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
        raise UserError("That does not look like a YouTube video link.")
    stamp = (query.get("t") or query.get("start") or [""])[0]
    m = re.fullmatch(r"(?:(\d{1,3})h)?(?:(\d{1,4})m)?(?:(\d{1,6})s?)?", stamp, re.ASCII)
    h, mins, secs = (int(g or 0) for g in m.groups()) if m else (0, 0, 0)
    return video, h * 3600 + mins * 60 + secs


def new_dir():
    return Path(tempfile.mkdtemp(prefix="src-", dir=WORK))


def load_youtube(link):
    video, start = parse_youtube(link)
    folder = new_dir()
    try:
        runtime = ["--js-runtimes", "node"] if shutil.which("node") else []
        result = run(
            "yt-dlp", "--ignore-config", "--no-playlist", "--no-warnings",
            "--encoding", "utf-8", *runtime,
            "--match-filters", f"!is_live & duration<=?{MAX_SOURCE}",
            "--max-filesize", MAX_UPLOAD, "-f", "bestaudio/best",
            "--no-simulate", "--print", "title", "-o", "input.%(ext)s",
            "--", f"https://www.youtube.com/watch?v={video}",
            cwd=folder, timeout=900)
        if result.returncode:
            raise UserError(last_line(result.stderr, "yt-dlp failed."))
        files = list(folder.glob("input.*"))
        if not files:
            raise UserError("Nothing was downloaded. Live streams and videos "
                            "over 3 hours are not supported.")
        title = (result.stdout.strip().splitlines() or [video])[0]
        return install(folder, files[0], title, start)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def load_upload(stream, length, filename):
    if not 0 < length <= MAX_UPLOAD:
        raise UserError("The file is empty or larger than 1 GB.")
    folder = new_dir()
    try:
        path = folder / "input.bin"     # the original name never reaches ffmpeg
        with path.open("wb") as out:
            while length:
                chunk = stream.read(min(length, 1 << 20))
                if not chunk:
                    raise UserError("The upload was cut off.")
                out.write(chunk)
                length -= len(chunk)
        return install(folder, path, Path(filename).stem or "clip", 0)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def install(folder, path, name, start):
    """Decode to a plain WAV, build the waveform, and make it the current source."""
    global SOURCE, LAST
    limit = ("-map", "0:a:0", "-t", MAX_SOURCE + 1)
    result = run(
        "ffmpeg", "-hide_banner", "-v", "error", "-y",
        "-protocol_whitelist", "file", "-i", path,      # no network access
        *limit, "-ac", 2, "-ar", RATE, "-c:a", "pcm_s16le", folder / "source.wav",
        *limit, "-ac", 1, "-ar", 8000, "-f", "s16le", folder / "peaks.raw",
        timeout=900)
    path.unlink(missing_ok=True)
    try:
        with wave.open(str(folder / "source.wav")) as w:
            duration = w.getnframes() / w.getframerate()
    except (OSError, EOFError, wave.Error):
        duration = 0
    if duration < 0.02:
        print(result.stderr, file=sys.stderr)
        raise UserError("No usable audio found in that file.")
    if duration > MAX_SOURCE:
        raise UserError("That is over 3 hours long. Please use something shorter.")

    raw = folder / "peaks.raw"
    samples = array.array("h", raw.read_bytes())
    raw.unlink()
    step = 8000 // PEAKS_PER_SEC
    peaks = array.array("b")
    for i in range(0, len(samples), step):
        part = samples[i:i + step]
        peaks.append(min(part) >> 8)
        peaks.append(max(part) >> 8)

    with LOCK:
        old = SOURCE
        SOURCE = {"id": secrets.token_hex(8), "dir": folder,
                  "duration": duration, "peaks": peaks.tobytes()}
        LAST = None
        if old:
            shutil.rmtree(old["dir"], ignore_errors=True)
        return {"id": SOURCE["id"], "name": clean_name(name), "duration": duration,
                "start": start if start < duration else 0,
                "peaksPerSec": PEAKS_PER_SEC}


# ---------- rendering a clip ----------

def number(data, key, low, high):
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value):
        raise UserError(f"'{key}' must be a number.")
    return min(max(float(value), low), high)


def find_sound(wav_path, start, end, threshold_db):
    """Return (start, end) in seconds of the part louder than the threshold."""
    with wave.open(str(wav_path)) as w:
        w.setpos(min(int(start * RATE), w.getnframes()))
        samples = array.array("h", w.readframes(int((end - start) * RATE)))
    level = 32768 * 10 ** (threshold_db / 20)
    step = RATE // 200 * 2      # 5 ms of stereo samples

    def loud(i):
        part = samples[i:i + step]
        return max(max(part), -min(part)) > level

    blocks = range(0, len(samples), step)
    first = next((i for i in blocks if loud(i)), None)
    if first is None:
        raise UserError("The selection is all silence. Pick another part, or lower "
                        "the silence threshold.")
    last = next(i for i in reversed(blocks) if loud(i)) + step
    return start + first / 2 / RATE, min(end, start + last / 2 / RATE)


def gain_chain(gain):
    return [f"volume={gain:.2f}dB",
            f"alimiter=limit={PEAK_LIMIT}:attack=1:release=50:level=0:latency=1"]


def measure(cut, length, gain=None):
    """Return (loudness in LUFS or None, peak in dBFS), optionally after gain + limiter."""
    chain = ["aformat=sample_fmts=fltp"]
    if gain is not None:
        chain += gain_chain(gain)
    if length < 1:      # the meter needs at least 0.4 s, so repeat short clips
        chain.append(f"aloop=loop={math.ceil(1 / length)}:size={round(length * RATE)}")
    chain.append("ebur128=peak=sample:framelog=quiet")
    result = run("ffmpeg", "-hide_banner", "-nostats", *cut,
                 "-af", ",".join(chain), "-f", "null", "-")
    loud = re.findall(r"\bI:\s+(-?[\d.]+) LUFS", result.stderr)
    peak = re.findall(r"\bPeak:\s+(-?[\d.]+) dBFS", result.stderr)
    if not loud or not peak or float(loud[-1]) < -69:
        return None, 0.0
    return float(loud[-1]), float(peak[-1])


def find_gain(cut, length, target):
    """One fixed gain for the whole clip, corrected for what the limiter removes."""
    loudness, peak = measure(cut, length)
    if loudness is None:
        return 0.0
    gain = min(target - loudness, 40)
    if peak + gain <= 20 * math.log10(PEAK_LIMIT):
        return gain         # the limiter won't act, so there is nothing to correct
    cap = min(gain + 6, 40)     # don't crush very spiky sounds
    for _ in range(2):
        loudness, _peak = measure(cut, length, gain)
        if loudness is None or abs(target - loudness) < 0.2:
            break
        gain = min(gain + target - loudness, cap)
    return gain


def render(data, can_skip=False):
    """Render the selection to mp3. Preview and Save share this exact result."""
    global LAST, WANTED
    start = number(data, "start", 0, MAX_SOURCE)
    end = number(data, "end", 0, MAX_SOURCE)
    fade_in = number(data, "fadeIn", 0, 5000) / 1000
    fade_out = number(data, "fadeOut", 0, 5000) / 1000
    trim = data.get("trim") is True
    threshold = number(data, "threshold", -90, -10)
    level = data.get("level") is True
    target = number(data, "target", -40, -8)
    key = (str(data.get("id")), start, end, fade_in, fade_out, trim, threshold, level, target)
    if can_skip:
        WANTED = key

    def check_wanted():
        if can_skip and WANTED != key:
            raise UserError("Replaced by a newer preview.")

    with LOCK:
        check_wanted()
        if not SOURCE or data.get("id") != SOURCE["id"]:
            raise UserError("That audio is no longer loaded. Please load it again.")
        end = min(end, SOURCE["duration"])
        if end - start < 0.02:
            raise UserError("The selection is too short.")
        if end - start > MAX_CLIP:
            raise UserError("Clips can be at most 5 minutes long.")
        if LAST and LAST[0] == key:
            return LAST[1], LAST[2]

        source = SOURCE["dir"] / "source.wav"
        a, b = start, end
        if trim:
            a, b = find_sound(source, start, end, threshold)
            # Keep room for the fades so they don't soften the sound itself.
            a, b = max(start, a - fade_in), min(end, b + fade_out)
        length = b - a
        squeeze = min(1, length / ((fade_in + fade_out) or 1))
        fade_in, fade_out = fade_in * squeeze, fade_out * squeeze

        cut = ("-ss", f"{a:.6f}", "-t", f"{length:.6f}", "-i", source)
        chain, gain = ["aformat=sample_fmts=fltp"], 0.0
        if level:
            gain = find_gain(cut, length, target)
            chain += gain_chain(gain)
            check_wanted()
        if fade_in:
            chain.append(f"afade=t=in:d={fade_in:.6f}")
        if fade_out:
            chain.append(f"afade=t=out:st={length - fade_out:.6f}:d={fade_out:.6f}")
        out = SOURCE["dir"] / "clip.mp3"
        result = run("ffmpeg", "-hide_banner", "-v", "error", "-y", *cut,
                     "-af", ",".join(chain), "-map_metadata", -1,
                     "-c:a", "libmp3lame", "-b:a", "192k", out)
        if result.returncode:
            raise UserError(last_line(result.stderr, "ffmpeg failed."))
        LAST = (key, out.read_bytes(), {"start": a, "end": b, "gain": round(gain, 1)})
        return LAST[1], LAST[2]


# ---------- saving ----------

def clean_name(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]+', " ", str(name))
    name = re.sub(r"\s+", " ", name)[:100].strip(" .")
    if re.fullmatch(r"(con|prn|aux|nul|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³])(\..*)?",
                    name, re.I):
        name = "_" + name
    return name or "clip"


def get_folder():
    try:
        return Path(json.loads(CONFIG.read_text("utf-8"))["folder"])
    except (OSError, ValueError, KeyError, TypeError):
        return DEFAULT_FOLDER


def set_folder(text):
    text = str(text).strip().strip('"').strip()
    folder = Path(text)
    if not text or "\0" in text or not folder.is_absolute():
        raise UserError(r"Please enter a full folder path, like D:\Sounds.")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(json.dumps({"folder": str(folder)}, indent=2), "utf-8")
    except OSError as e:
        raise UserError(f"Can't use that folder: {e.strerror}")
    return folder


def save(data):
    audio, _ = render(data)
    folder, name = get_folder(), clean_name(data.get("name", ""))
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for n in range(1, 1000):
            path = folder / (f"{name}.mp3" if n == 1 else f"{name} ({n}).mp3")
            try:
                with path.open("xb") as f:      # "x": never overwrite a file
                    f.write(audio)
                return {"file": path.name, "folder": str(folder)}
            except FileExistsError:
                continue
    except OSError as e:
        raise UserError(f"Could not save to {folder}: {e.strerror}")
    raise UserError("Too many clips with that name already.")


# ---------- web server ----------

class Handler(BaseHTTPRequestHandler):
    server_version, sys_version = "klypr", ""
    timeout = 60

    def log_message(self, *args):
        pass

    def reply(self, status, body, kind="application/json", headers=()):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        for k, v in (("Content-Type", kind), ("Content-Length", str(len(body))),
                     ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                     ("Cross-Origin-Resource-Policy", "same-origin"),
                     ("Referrer-Policy", "no-referrer"), *headers):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def allowed(self, api):
        """Only our own page may talk to us."""
        site = f"127.0.0.1:{self.server.server_port}"
        # An exact Host check stops DNS rebinding.
        if self.headers.get_all("Host") != [site]:
            return False
        if not api:
            return True
        origin = self.headers.get("Origin")
        if origin != f"http://{site}" and (origin is not None or self.command == "POST"):
            return False
        sent = self.headers.get("X-Klypr-Token", "").encode("latin-1", "replace")
        return secrets.compare_digest(sent, TOKEN.encode())

    def handle_request(self, routes):
        path = self.path.partition("?")[0]
        try:
            if not self.allowed(api=path != "/"):
                return self.reply(403, {"error": "Not allowed. Try reloading the page."})
            action = routes.get(path)
            if not action:
                return self.reply(404, {"error": "Not found."})
            action(self)
        except UserError as e:
            self.reply(400, {"error": str(e)})
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as e:
            print(f"{path}: {type(e).__name__}: {e}", file=sys.stderr)
            self.reply(500, {"error": "Something went wrong. See the console window."})

    def do_GET(self):
        self.handle_request(GET)

    def do_POST(self):
        self.handle_request(POST)

    def length(self):
        value = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,12}", value):
            raise UserError("Bad request.")
        return int(value)

    def json(self):
        size = self.length()
        if size > 65536:
            raise UserError("Bad request.")
        try:
            data = json.loads(self.rfile.read(size))
        except (ValueError, RecursionError):
            raise UserError("Bad request.")
        if not isinstance(data, dict):
            raise UserError("Bad request.")
        return data

    # The complete list of things the page can ask for:

    def page(self):
        nonce = secrets.token_urlsafe(16)
        html = (HERE / "index.html").read_text("utf-8")
        html = html.replace("__TOKEN__", TOKEN).replace("__NONCE__", nonce)
        self.reply(200, html.encode(), "text/html; charset=utf-8", [
            ("X-Frame-Options", "DENY"),
            ("Content-Security-Policy",
             f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
             "connect-src 'self'; media-src blob:; img-src data:; base-uri 'none'; "
             "form-action 'none'; frame-ancestors 'none'")])

    def peaks(self):
        with LOCK:
            data = SOURCE["peaks"] if SOURCE else b""
        self.reply(200, data, "application/octet-stream")

    def folder(self):
        self.reply(200, {"folder": str(get_folder())})

    def change_folder(self):
        self.reply(200, {"folder": str(set_folder(self.json().get("folder", "")))})

    def youtube(self):
        self.reply(200, load_youtube(str(self.json().get("link", ""))))

    def upload(self):
        name = unquote(self.headers.get("X-Filename", "clip"))
        self.reply(200, load_upload(self.rfile, self.length(), name))

    def preview(self):
        audio, info = render(self.json(), can_skip=True)
        self.reply(200, audio, "audio/mpeg", [("X-Clip-Info", json.dumps(info))])

    def save_clip(self):
        self.reply(200, save(self.json()))


GET = {"/": Handler.page, "/api/peaks": Handler.peaks, "/api/folder": Handler.folder}
POST = {"/api/youtube": Handler.youtube, "/api/upload": Handler.upload,
        "/api/preview": Handler.preview, "/api/save": Handler.save_clip,
        "/api/folder": Handler.change_folder}


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, address reuse would let two programs share one port.
    allow_reuse_address = sys.platform != "win32"


def main():
    global WORK
    for tool in ("ffmpeg", "yt-dlp"):
        TOOLS[tool] = shutil.which(tool)
        if not TOOLS[tool]:
            sys.exit(f"{tool} was not found on PATH.")

    # Remove leftovers from runs that were closed without Ctrl+C.
    for old in Path(tempfile.gettempdir()).glob("klypr-*"):
        try:
            if time.time() - old.stat().st_mtime > 86400:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass

    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        server = Server(("127.0.0.1", 0), Handler)
    with tempfile.TemporaryDirectory(prefix="klypr-", ignore_cleanup_errors=True) as tmp:
        WORK = tmp
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"klypr is running at {url}\nPress Ctrl+C to quit.", flush=True)
        if "--no-browser" not in sys.argv:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        server.server_close()


if __name__ == "__main__":
    main()
