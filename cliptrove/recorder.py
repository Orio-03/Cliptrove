"""Cliptrove's own recorder: an instant replay, like ShadowPlay or Medal. While it's on, the screen and the three
sound tracks (Game, Chat, Mic: see wasapi.py) are recorded into short pieces in the cache, and only the last few
minutes are kept. The shortcut (Alt+F10) saves the last 30 seconds as a clip, straight away, without re-encoding.

How it fits together:
- ffmpeg records the screen with the graphics card's encoder, and takes the sound from Cliptrove over local
  connections (127.0.0.1), one per track, writing 2-second pieces (MPEG-TS, which can be joined end to end).
- The video's clock starts when ffmpeg's capture starts, a little after the sound's. Cliptrove works out the gap
  from when each piece is finished, and makes up for it when it saves a clip, so sound and picture line up.
"""
import collections
import csv
import ctypes
import datetime as dt
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time

from . import paths, wasapi
from .names import clean_game
from .util import NO_WINDOW, safe_name

PIECE = 2  # seconds per piece
# Ways to record the screen, best first; the first one that works on this PC is used. AMD's own capture keeps
# frames on the graphics card (about 15% of one CPU core at 3440x1440, 60 fps); NVIDIA's encoder takes Windows'
# Desktop Duplication frames as they are; anything else copies frames to the CPU first, which costs a lot more.
VIDEO = [
    ("amd", "vsrc_amf=monitor_index={monitor}:framerate={fps}",
     ["-c:v", "h264_amf", "-usage", "lowlatency", "-rc", "vbr_peak", "-b:v", "{rate}M", "-maxrate", "{peak}M",
      "-forced_idr", "1"]),  # AMF ignores -g with lowlatency: it needs every keyframe asked for
    ("nvidia", "ddagrab=output_idx={monitor}:framerate={fps}",
     ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "ll", "-rc", "vbr", "-b:v", "{rate}M", "-maxrate", "{peak}M"]),
    ("intel", "ddagrab=output_idx={monitor}:framerate={fps},hwdownload,format=bgra,format=nv12",
     ["-c:v", "h264_qsv", "-b:v", "{rate}M", "-maxrate", "{peak}M"]),
    ("windows", "ddagrab=output_idx={monitor}:framerate={fps},hwdownload,format=bgra,format=nv12",
     ["-c:v", "h264_mf", "-rate_control", "cbr", "-b:v", "{rate}M"]),
]
FILTERS = ("vsrc_amf", "ddagrab", "hwdownload")  # checked in the bundled ffmpeg by the Windows smoke test
DEFAULTS = {"enabled": False, "seconds": 30, "keep": 120, "fps": 60, "rate": 40, "monitor": 0, "hotkey": "Alt+F10",
            "split": True, "chatApp": "discord", "mic": True, "micDevice": "", "audioSetupDone": False, "popup": True,
            "gameSkip": [], "folder": "", "method": ""}
EXE = re.compile(r"^[\w .()+&'-]{1,80}\.exe$")


def normalize(cfg):
    """The recording settings, with anything missing or out of range set to its default."""
    cfg = cfg if isinstance(cfg, dict) else {}
    out = dict(DEFAULTS, gameSkip=[])

    def num(key, lo, hi):
        v = cfg.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi:
            out[key] = int(v)

    num("seconds", 5, 600)
    num("keep", 30, 1200)
    num("fps", 30, 144)
    num("rate", 5, 150)
    num("monitor", 0, 8)
    out["keep"] = max(out["keep"], out["seconds"])
    for key in ("enabled", "split", "mic", "audioSetupDone", "popup"):
        if isinstance(cfg.get(key), bool):
            out[key] = cfg[key]
    if cfg.get("chatApp") in list(wasapi.CHAT_APPS) + ["none"]:
        out["chatApp"] = cfg["chatApp"]
    if isinstance(cfg.get("hotkey"), str):
        from . import hotkey
        try:
            out["hotkey"] = hotkey.label(cfg["hotkey"])
        except ValueError:
            pass
    if isinstance(cfg.get("micDevice"), str) and len(cfg["micDevice"]) < 400:
        out["micDevice"] = cfg["micDevice"]  # empty: the mic Windows uses for calls
    if cfg.get("method") in [v[0] for v in VIDEO]:
        out["method"] = cfg["method"]  # the way of recording the screen that worked last time: not tried again
    if isinstance(cfg.get("gameSkip"), list):  # programs left out of the Game track, by file name ("brave.exe")
        names = [n.strip().lower() for n in cfg["gameSkip"] if isinstance(n, str) and EXE.match(n.strip())]
        out["gameSkip"] = sorted(set(names))[:40]
    if isinstance(cfg.get("folder"), str) and cfg["folder"].strip():
        out["folder"] = os.path.normpath(cfg["folder"].strip())
    return out


def default_folder():
    from .settings import videos_dir
    return os.path.join(videos_dir(), "Cliptrove")


def supported():
    return sys.platform == "win32"


# Programs whose window title isn't a game's name (a web page, a chat, a song): a clip saved while one of them is in
# front is named after the last game you were in, else after the program. Keys: program file names, no ".exe".
APPS = {"brave": "Brave", "chrome": "Chrome", "msedge": "Edge", "firefox": "Firefox", "opera": "Opera",
        "opera_gx": "Opera GX", "vivaldi": "Vivaldi", "arc": "Arc", "discord": "Discord", "discordptb": "Discord",
        "discordcanary": "Discord", "teamspeak": "TeamSpeak", "ts3client_win64": "TeamSpeak", "spotify": "Spotify",
        "steam": "Steam", "steamwebhelper": "Steam", "epicgameslauncher": "Epic Games", "battle.net": "Battle.net",
        "obs64": "OBS", "steelseriesgg": "SteelSeries GG", "steelseriessonar": "SteelSeries GG", "vlc": "VLC",
        "microsoft.media.player": "Media Player", "code": "VS Code", "windowsterminal": "Terminal",
        "notepad": "Notepad", "whatsapp": "WhatsApp", "telegram": "Telegram", "slack": "Slack", "claude": "Claude",
        "pythonw": "Cliptrove", "python": "Cliptrove", "amdrsserv": "AMD Software", "radeonsoftware": "AMD Software",
        "msedgewebview2": "Apps shown with Edge WebView", "nvidia app": "NVIDIA App", "medal": "Medal"}
NOT_A_GAME = ("explorer", "searchhost", "startmenuexperiencehost", "shellexperiencehost", "lockapp", "")


def foreground_game():
    """A name for what's in front: its window title (most games put their name there), or its program's name.
    None for the desktop and Explorer."""
    fg = foreground()
    return game_name(*fg) if fg else None


def foreground():  # needs Windows
    """(title, program name without ".exe") of the window in front, or None."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, buf, 256)
    title = buf.value
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    exe = ""
    handle = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if handle:
        size = wintypes.DWORD(260)
        path = ctypes.create_unicode_buffer(260)
        if kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
            exe = os.path.splitext(os.path.basename(path.value))[0]
        kernel32.CloseHandle(handle)
    return title, exe


def program_name(exe):
    """A program's name to show: "brave.exe" -> "Brave"."""
    stem = exe[:-4] if exe.lower().endswith(".exe") else exe
    return APPS.get(stem.lower()) or stem


def is_app(exe):
    return exe.lower() in APPS or exe.lower() in NOT_A_GAME


def game_name(title, exe):
    if exe.lower() in NOT_A_GAME:
        return None
    if exe.lower() in APPS:
        return APPS[exe.lower()]
    for name in (title, exe):
        name = clean_game(" ".join(name.replace("™", "").replace("®", "").split()))
        if name:
            return name[:80]
    return None


def clip_name(game, when):
    """The saved file's name, in NVIDIA's style ("Game 2026.10.27 - 21.04.33.mp4"), which the library reads the
    game and time from."""
    return f"{safe_name(game) if game else 'Desktop'} {when:%Y.%m.%d - %H.%M.%S}.mp4"


def keyframe_before(done, t):
    """The last keyframe at or before `t` (video seconds). A copy that isn't re-encoded has to start on one, and
    there's one at the start of every piece and every whole second after it."""
    for _, start, end in done:
        if start <= t < end:
            return start + int(t - start)
    return done[0][1] if done and t < done[0][1] else t


def find_chat(cfg):
    """The chat app's process, when splitting sound and it's open."""
    names = wasapi.CHAT_APPS.get(cfg["chatApp"])
    return wasapi.app_pid(names) if names and cfg["split"] else None


class Sound:
    """The sound tracks the settings ask for (Game, and Chat and Mic when picked), on one clock, each with a level
    meter, following the chat app as it opens and closes. make_sink(name) gives where a track's sound goes."""

    def __init__(self, cfg, make_sink=None):
        self.cfg = cfg
        self.start_hns = wasapi.now_hns()
        self.chat_pid = find_chat(cfg)
        srcs = self._sources()
        self.names = list(srcs)
        self.levels = {n: wasapi.Level() for n in self.names}
        self.tracks = {}
        for n in self.names:
            sink = make_sink(n) if make_sink else None

            def write(data, level=self.levels[n], sink=sink):
                level.add(data)
                if sink:
                    sink(data)

            kind = wasapi.Mixer if srcs[n][0] == "mix" else wasapi.Track
            self.tracks[n] = kind(n, srcs[n], wasapi.Timeline(self.start_hns, write))

    def _sources(self):
        cfg = self.cfg
        split = cfg["split"] and cfg["chatApp"] != "none"  # no chat app picked: no Chat track
        return wasapi.sources(self.chat_pid, cfg["mic"], cfg["micDevice"], split, cfg.get("gameSkip", ()))

    def start(self):
        for t in self.tracks.values():
            t.start()

    def follow_chat(self):
        """Point Game and Chat at the chat app as it opens and closes, and at the programs left out of Game."""
        self.chat_pid = find_chat(self.cfg)
        srcs = self._sources()
        for n in ("Game", "Chat"):
            if n in self.tracks and self.tracks[n].source != srcs[n]:
                self.tracks[n].retarget(srcs[n])

    def read_levels(self):
        return {n: lv.read() for n, lv in self.levels.items()}

    def errors(self):
        return {n: t.error for n, t in self.tracks.items()}

    def stop(self):
        for t in self.tracks.values():
            t.stop()


class AudioCheck:
    """The audio setup's level meters: the tracks recorded only to see how loud they are (nothing is kept).
    It stops by itself when the page stops asking for levels."""
    IDLE = 15  # seconds

    def __init__(self):
        self.lock = threading.Lock()
        self.sound = None
        self.last_read = 0

    def start(self, cfg):
        with self.lock:
            if self.sound:
                self.sound.stop()
            self.sound = Sound(normalize(cfg))
            self.sound.start()
            self.last_read = time.monotonic()
            sound = self.sound
        threading.Thread(target=self._watch, args=(sound,), name="audio-check", daemon=True).start()

    def _watch(self, sound):
        while self.sound is sound:
            if time.monotonic() - self.last_read > self.IDLE:
                self.stop(sound)
                return
            sound.follow_chat()
            time.sleep(1)

    def levels(self):
        with self.lock:
            if not self.sound:
                return None
            self.last_read = time.monotonic()
            return {"levels": self.sound.read_levels(), "errors": self.sound.errors(),
                    "chatOpen": bool(self.sound.chat_pid)}

    def stop(self, sound=None):
        with self.lock:
            if self.sound and (sound is None or sound is self.sound):
                self.sound.stop()
                self.sound = None


class Feed(threading.Thread):
    """Sends one track's sound to ffmpeg over a local connection. The capture side only queues data, so a slow
    moment in ffmpeg never makes Windows drop sound."""

    def __init__(self, name):
        super().__init__(name=f"feed-{name}", daemon=True)
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.server.settimeout(15)
        self.port = self.server.getsockname()[1]
        self.q = queue.Queue()
        self.error = None

    def write(self, data):
        self.q.put(data)

    def run(self):
        try:
            conn, _ = self.server.accept()
        except OSError as e:
            self.error = f"ffmpeg didn't connect: {e}"
            return
        finally:
            self.server.close()
        with conn:
            while True:
                data = self.q.get()
                if data is None:
                    return
                try:
                    conn.sendall(data)
                except OSError:
                    return

    def close(self):
        self.q.put(None)


class Pieces:
    """The pieces ffmpeg has finished, read from its list file, and when the video's clock started."""

    def __init__(self, folder):
        self.folder = folder
        self.list_file = os.path.join(folder, "pieces.csv")
        self.done = []  # (file, start, end) in the video's seconds
        self.video_start = None  # wasapi clock ticks at the video's 0
        self._read = 0

    def poll(self, now):
        try:
            with open(self.list_file, newline="", encoding="utf-8") as f:
                rows = list(csv.reader(f))
        except OSError:
            return False
        new = rows[self._read:]
        self._read = len(rows)
        for row in new:
            if len(row) < 3:
                continue
            name, start, end = row[0], float(row[1]), float(row[2])
            self.done.append((os.path.join(self.folder, name), start, end))
            # A piece is written when the next one starts, a moment after its end was captured: the earliest such
            # estimate is the closest to the truth.
            guess = now - int(end * wasapi.HNS)
            self.video_start = guess if self.video_start is None else min(self.video_start, guess)
        return bool(new)

    def prune(self, keep):
        """Delete the pieces older than the last `keep` seconds."""
        if not self.done:
            return
        last = self.done[-1][2]
        while len(self.done) > 1 and self.done[0][2] <= last - keep:
            path = self.done.pop(0)[0]
            try:
                os.remove(path)
            except OSError:
                pass

    def covering(self, start, end):
        return [p for p in self.done if p[2] > start and p[1] < end]


class Recorder:
    """Instant replay. start(cfg) / stop(); save() keeps the last cfg["seconds"] as a clip. status() for the page."""

    def __init__(self, ffmpeg, on_saved=None):
        self.ffmpeg = ffmpeg
        self.on_saved = on_saved
        self.cfg = normalize({})
        self.lock = threading.RLock()
        self.state, self.error, self.method = "off", None, None
        self.last_clip = self.last_error = None
        self.games = collections.deque(maxlen=400)  # (time, name) of games seen in front while recording
        self.proc = None
        self.sound, self.feeds = None, {}
        self.pieces = None
        self.audio_start = None
        self._stop = threading.Event()
        self._saving = threading.Lock()

    # ----- the screen -----

    def _video_args(self, cfg):
        """The ffmpeg arguments for the first way of recording the screen that works here."""
        for name, graph, enc in VIDEO:
            if self.method and name != self.method:
                continue
            fill = dict(monitor=cfg["monitor"], fps=cfg["fps"], rate=cfg["rate"], peak=int(cfg["rate"] * 1.5))
            g = graph.format(**fill)
            # A keyframe every second, so pieces can be cut every PIECE seconds and clips can start anywhere
            e = [a.format(**fill) for a in enc] + ["-g", str(cfg["fps"]), "-bf", "0",
                                                   "-force_key_frames", "expr:gte(t,n_forced*1)"]
            if self.method or self._works(g, e):
                self.method = name
                return g, e
        raise RuntimeError("This PC's graphics card and ffmpeg can't record the screen")

    def _works(self, graph, enc):
        try:
            r = subprocess.run([self.ffmpeg, "-v", "error", "-filter_complex", graph, "-t", "0.5"] + enc +
                               ["-f", "null", "-"], capture_output=True, timeout=20, creationflags=NO_WINDOW)
            return r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    # ----- on and off -----

    def start(self, cfg):
        with self.lock:
            if self.state in ("starting", "on"):
                return
            if not supported():
                raise RuntimeError("Recording works on Windows only")
            if not self.ffmpeg:
                raise RuntimeError("Recording needs ffmpeg")
            self.cfg = normalize(cfg)
            self.method = self.cfg["method"] or None
            self.state, self.error = "starting", None
        try:
            self._start()
        except Exception as e:
            self._teardown()
            with self.lock:
                self.state, self.error = "error", str(e)
            raise

    def _start(self):
        cfg = self.cfg
        graph, enc = self._video_args(cfg)
        work = os.path.join(paths.CACHE, "replay")
        shutil.rmtree(work, ignore_errors=True)  # pieces left over from last time
        os.makedirs(work, exist_ok=True)
        self.pieces = Pieces(work)
        self._stop.clear()

        # The sound first: all its tracks share one clock, starting now
        def feed(name):
            f = self.feeds[name] = Feed(name)
            f.start()
            return f.write

        self.sound = Sound(cfg, feed)
        self.audio_start = self.sound.start_hns
        self.sound.start()
        args = [self.ffmpeg, "-hide_banner", "-v", "warning", "-nostats"]
        for name in self.sound.names:
            args += ["-f", "s16le", "-ar", str(wasapi.RATE), "-ac", str(wasapi.CHANNELS), "-thread_queue_size",
                     "4096", "-i", f"tcp://127.0.0.1:{self.feeds[name].port}"]
        args += ["-filter_complex", graph + "[v]", "-map", "[v]"]
        args += [x for i in range(len(self.sound.names)) for x in ("-map", f"{i}:a")]
        args += enc + ["-c:a", "aac", "-b:a", "160k",
                       "-f", "segment", "-segment_time", str(PIECE), "-segment_format", "mpegts",
                       "-segment_list", self.pieces.list_file, "-segment_list_type", "csv",
                       os.path.join(work, "piece%06d.ts")]
        log = open(os.path.join(work, "ffmpeg.log"), "wb")
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log,
                                     creationflags=NO_WINDOW)
        log.close()
        threading.Thread(target=self._watch, name="replay-watch", daemon=True).start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and self.proc.poll() is None and not self.pieces.done:
            time.sleep(0.05)
        if not self.pieces.done:
            raise RuntimeError("Recording didn't start: " + self._ffmpeg_log())

        with self.lock:
            self.state = "on"
        print(f"Recording ({self.method}, {cfg['fps']} fps), {cfg['hotkey']} saves the last {cfg['seconds']}s")

    def _watch(self):
        """Keeps the list of pieces up to date, deletes old ones, and follows the chat app opening and closing."""
        last_chat_check, proc = 0, self.proc
        while not self._stop.is_set():
            if proc.poll() is not None:
                with self.lock:
                    if self.state == "on":
                        self.state, self.error = "error", "Recording stopped: " + self._ffmpeg_log()
                        print(self.error)
                return
            if self.pieces.poll(wasapi.now_hns()):
                self.pieces.prune(self.cfg["keep"])
            if time.monotonic() - last_chat_check > 3:
                last_chat_check = time.monotonic()
                self.sound.follow_chat()  # the chat app opening and closing, and programs left out of Game
                self.note_game(foreground())
            time.sleep(0.02)

    def note_game(self, fg, now=None):
        """Remember the game in front (fg: (title, program) or None), to name clips saved from another program."""
        if fg and not is_app(fg[1]):
            name = game_name(*fg)
            if name and (not self.games or self.games[-1][1] != name):
                self.games.append((now or time.monotonic(), name))
            elif name:
                self.games[-1] = (now or time.monotonic(), name)

    def clip_game(self, fg, seconds, now=None):
        """The name for a clip saved now: the game in front, else the last game in front during the clip (you
        tabbed out to a browser or Discord to save it), else the program in front."""
        name = game_name(*fg) if fg else None
        if fg and name and not is_app(fg[1]):
            return name
        since = (now or time.monotonic()) - seconds - 5
        recent = [n for t, n in self.games if t >= since]
        return recent[-1] if recent else name

    def update(self, cfg):
        """New settings that don't need a fresh start (clip length, popup, shortcut, programs left out of Game)."""
        self.cfg = cfg
        if self.sound:
            self.sound.cfg = cfg

    def _ffmpeg_log(self):
        try:
            with open(os.path.join(paths.CACHE, "replay", "ffmpeg.log"), encoding="utf-8", errors="replace") as f:
                lines = [ln.strip() for ln in f if ln.strip()]
            return lines[-1] if lines else "ffmpeg stopped"
        except OSError:
            return "ffmpeg stopped"

    def stop(self):
        with self.lock:
            if self.state == "off":
                return
            self.state = "off"
        self._teardown()
        print("Recording stopped.")

    def _teardown(self):
        self._stop.set()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.write(b"q")
                self.proc.stdin.flush()
                self.proc.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.kill()
        if self.sound:
            self.sound.stop()
        for f in self.feeds.values():
            f.close()
        self.sound, self.feeds, self.proc = None, {}, None
        shutil.rmtree(os.path.join(paths.CACHE, "replay"), ignore_errors=True)

    # ----- saving a clip -----

    def levels(self):
        """How loud each track has been since the last call, while recording (None when off)."""
        sound = self.sound
        return {"levels": sound.read_levels(), "errors": sound.errors(), "chatOpen": bool(sound.chat_pid)} \
            if sound and self.state == "on" else None

    def offset(self):
        """How far (seconds) the sound's clock started before the video's."""
        return (self.pieces.video_start - self.audio_start) / wasapi.HNS

    def save(self, seconds=None, game=None):
        """Save the last `seconds` (default: the setting) as a clip and return its path."""
        if not self._saving.acquire(blocking=False):
            raise RuntimeError("Already saving a clip")
        try:
            with self.lock:
                if self.state != "on":
                    raise RuntimeError("Recording is off")
                cfg, pieces = self.cfg, self.pieces
            pressed = wasapi.now_hns()
            when = dt.datetime.now()
            seconds = min(seconds or cfg["seconds"], cfg["keep"])
            lead = self.offset()
            end = (pressed - pieces.video_start) / wasapi.HNS  # now, in the video's seconds
            # Wait for the piece being recorded to finish (the sound runs `lead` ahead in each piece)
            deadline = time.monotonic() + PIECE * 2 + 2
            while (not pieces.done or pieces.done[-1][2] < end + lead + 0.1) and time.monotonic() < deadline:
                time.sleep(0.05)
            end = min(end, pieces.done[-1][2] - lead)
            start = keyframe_before(pieces.done, max(pieces.done[0][1], end - seconds))
            using = pieces.covering(start, end)
            folder = cfg["folder"] or default_folder()
            game = game or self.clip_game(foreground(), seconds)
            out_dir = os.path.join(folder, safe_name(game)) if game else folder
            os.makedirs(out_dir, exist_ok=True)
            out = os.path.join(out_dir, clip_name(game, when))
            self._join(using, start - using[0][1], end - start, lead, out)
            self.last_error = None
            self.last_clip = {"path": out, "game": game, "seconds": round(end - start, 1), "at": when.isoformat()}
            print(f"Saved a {end - start:.0f}s clip: {out}")
            if self.on_saved:
                self.on_saved(out)
            return out
        finally:
            self._saving.release()

    def _join(self, using, skip, length, lead, out):
        """Join pieces into an MP4 without re-encoding: the picture from `skip` seconds in, the sound `lead`
        seconds later in its own timeline, so the two line up."""
        listing = out + ".txt"
        with open(listing, "w", encoding="utf-8") as f:
            for p in using:
                f.write("file '" + p[0].replace("'", "'\\''") + "'\n")
        tmp = out + ".part.mp4"
        args = [self.ffmpeg, "-v", "error", "-y",
                "-ss", f"{max(0, skip - 0.01):.3f}", "-f", "concat", "-safe", "0", "-i", listing,  # just before the keyframe
                "-ss", f"{skip + lead:.3f}", "-f", "concat", "-safe", "0", "-i", listing,
                "-map", "0:v:0", "-map", "1:a", "-t", f"{length:.3f}", "-c", "copy"]
        for i, name in enumerate(self.sound.names):
            # ffmpeg 9 keeps an MP4 track's name from its title; older versions only from its handler name
            args += [f"-metadata:s:a:{i}", f"title={name}", f"-metadata:s:a:{i}", f"handler_name={name}"]
        args += ["-movflags", "+faststart", tmp]
        try:
            r = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=120,
                               creationflags=NO_WINDOW)
            if r.returncode != 0:
                raise RuntimeError("Couldn't save the clip: " + (r.stderr.strip().splitlines() or ["ffmpeg failed"])[-1])
            os.replace(tmp, out)
        finally:
            for p in (listing, tmp):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def status(self):
        with self.lock:
            sound = self.sound
            tracks = sound.errors() if sound else {}
            return {"supported": supported(), "state": self.state, "error": self.error, "method": self.method,
                    "chatOpen": bool(sound and sound.chat_pid), "trackErrors": tracks, "lastClip": self.last_clip,
                    "buffered": round(self.pieces.done[-1][2] - self.pieces.done[0][1]) if self.pieces and
                    self.pieces.done else 0}
