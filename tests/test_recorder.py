"""The recorder's parts that don't need a screen or sound card. Run with:  python -m unittest discover tests"""
import array
import datetime as dt
import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests import support  # noqa: F401  (temporary data folder for the whole run)
from cliptrove import hotkey, media, recorder, settings, wasapi
from cliptrove.names import parse_name


class Settings(unittest.TestCase):
    def test_defaults_and_ranges(self):
        cfg = recorder.normalize(None)
        self.assertEqual((cfg["enabled"], cfg["seconds"], cfg["hotkey"], cfg["split"]), (False, 30, "Alt+F10", True))
        cfg = recorder.normalize({"seconds": 9999, "fps": "60", "enabled": "yes", "hotkey": "ctrl+shift+s",
                                  "chatApp": "nope", "method": "made-up", "keep": 30})
        self.assertEqual(cfg["seconds"], 30)  # out of range: the default
        self.assertEqual(cfg["fps"], 60)
        self.assertIs(cfg["enabled"], False)
        self.assertEqual(cfg["hotkey"], "Ctrl+Shift+S")
        self.assertEqual((cfg["chatApp"], cfg["method"]), ("discord", ""))
        self.assertEqual(recorder.normalize({"seconds": 90, "keep": 60})["keep"], 90)  # keeps at least one clip

    def test_programs_left_out_of_game(self):
        self.assertEqual(recorder.normalize({})["gameSkip"], [])
        cfg = recorder.normalize({"gameSkip": ["Brave.exe", "spotify.exe", "brave.exe", "../evil", 5, "x" * 200 + ".exe"]})
        self.assertEqual(cfg["gameSkip"], ["brave.exe", "spotify.exe"])  # file names only, once each
        self.assertIsNot(recorder.normalize({})["gameSkip"], recorder.DEFAULTS["gameSkip"])  # never shared

    def test_popup_setting(self):
        self.assertTrue(recorder.normalize({})["popup"])  # on unless turned off
        self.assertFalse(recorder.normalize({"popup": False})["popup"])
        self.assertTrue(recorder.normalize({"popup": "no"})["popup"])  # not a yes/no: the default

    def test_popup_does_nothing_off_windows(self):
        from cliptrove import overlay
        with mock.patch.object(overlay, "supported", return_value=False), \
                mock.patch.object(overlay, "_Card") as card:
            overlay.show("Clip saved", "15 seconds")
        card.assert_not_called()

    def test_audio_choices(self):
        cfg = recorder.normalize({"split": False, "chatApp": "browser", "mic": False, "micDevice": "{0.0.1}.{x}",
                                  "audioSetupDone": True})
        self.assertEqual((cfg["split"], cfg["chatApp"], cfg["mic"], cfg["micDevice"], cfg["audioSetupDone"]),
                         (False, "browser", False, "{0.0.1}.{x}", True))
        self.assertIs(recorder.normalize({})["audioSetupDone"], False)  # the audio setup is shown once

    def test_saved_with_the_other_settings(self):
        cfg = settings.normalize({"recording": {"enabled": True, "seconds": 60, "method": "amd"}})
        self.assertEqual((cfg["recording"]["enabled"], cfg["recording"]["seconds"], cfg["recording"]["method"]),
                         (True, 60, "amd"))
        self.assertIs(settings.normalize({})["recording"]["enabled"], False)


class Pieces(unittest.TestCase):
    def make(self, rows):
        folder = tempfile.mkdtemp()
        p = recorder.Pieces(folder)
        with open(p.list_file, "w", encoding="utf-8") as f:
            f.writelines(f"{n},{s},{e}\n" for n, s, e in rows)
        for n, _, _ in rows:
            open(os.path.join(folder, n), "wb").close()
        return p

    def test_video_start_is_the_earliest_guess(self):
        p = self.make([("piece000000.ts", "0.0", "2.0")])
        self.assertTrue(p.poll(10 * wasapi.HNS))
        self.assertEqual(p.video_start, 8 * wasapi.HNS)
        with open(p.list_file, "a", encoding="utf-8") as f:
            f.write("piece000001.ts,2.0,4.0\n")
        p.poll(12 * wasapi.HNS + wasapi.HNS // 2)  # written late: doesn't move the start
        self.assertEqual(p.video_start, 8 * wasapi.HNS)
        self.assertFalse(p.poll(13 * wasapi.HNS))  # nothing new
        self.assertEqual(len(p.done), 2)

    def test_old_pieces_are_deleted(self):
        rows = [(f"piece{i:06d}.ts", str(i * 2.0), str(i * 2.0 + 2)) for i in range(10)]
        p = self.make(rows)
        p.poll(0)
        p.prune(6)
        self.assertEqual([os.path.basename(x[0]) for x in p.done][0], "piece000007.ts")
        self.assertFalse(os.path.exists(os.path.join(p.folder, "piece000000.ts")))
        self.assertTrue(os.path.exists(os.path.join(p.folder, "piece000009.ts")))
        self.assertEqual([x[1] for x in p.covering(15.5, 18.5)], [14.0, 16.0, 18.0])

    def test_clips_start_on_a_keyframe(self):
        done = [("a", 10.0, 12.0), ("b", 12.0, 14.0)]
        self.assertEqual(recorder.keyframe_before(done, 12.7), 12.0)
        self.assertEqual(recorder.keyframe_before(done, 13.2), 13.0)
        self.assertEqual(recorder.keyframe_before(done, 5.0), 10.0)  # before the oldest piece: its start


class Timeline(unittest.TestCase):
    def setUp(self):
        self.out = bytearray()
        self.t = wasapi.Timeline(0, self.out.extend)

    def frames(self):
        return len(self.out) // wasapi.FRAME

    def test_gaps_become_silence(self):
        self.t.add(b"\x01" * wasapi.FRAME * 480, 0)
        self.t.add(b"\x02" * wasapi.FRAME * 480, wasapi.HNS // 2)  # half a second later
        self.assertEqual(self.frames(), wasapi.RATE // 2 + 480)
        self.assertEqual(self.out[-1], 2)
        self.assertEqual(self.out[480 * wasapi.FRAME], 0)  # the gap

    def test_small_jitter_is_left_alone(self):
        self.t.add(b"\x01" * wasapi.FRAME * 480, 0)
        self.t.add(b"\x01" * wasapi.FRAME * 480, 15 * wasapi.HNS // 1000)  # 5 ms late
        self.assertEqual(self.frames(), 960)

    def test_overlap_is_dropped(self):
        self.t.add(b"\x01" * wasapi.FRAME * wasapi.RATE, 0)  # one second
        self.t.add(b"\x02" * wasapi.FRAME * wasapi.RATE, wasapi.HNS // 2)  # starts half a second too early
        self.assertEqual(self.frames(), wasapi.RATE * 3 // 2)

    def test_quiet_tracks_keep_up(self):
        self.t.idle(2 * wasapi.HNS)
        self.assertEqual(self.frames(), 2 * wasapi.RATE - wasapi.Timeline.IDLE_LAG)
        self.t.idle(2 * wasapi.HNS)
        self.assertEqual(self.frames(), 2 * wasapi.RATE - wasapi.Timeline.IDLE_LAG)


class ChatApp(unittest.TestCase):
    def test_the_first_process_is_followed(self):
        procs = {10: ("explorer.exe", 1), 20: ("discord.exe", 10), 21: ("discord.exe", 20), 22: ("discord.exe", 20),
                 30: ("game.exe", 10)}
        self.assertEqual(wasapi.root_process(procs, {"discord.exe"}), 20)
        self.assertIsNone(wasapi.root_process(procs, {"teamspeak.exe"}))

    def test_tracks(self):
        s = wasapi.sources(20, mic_device="{0.0.1}.{mic}")
        self.assertEqual(s, {"Game": ("mix", 20, ()), "Chat": ("app", 20, wasapi.INCLUDE),
                             "Mic": ("mic", "{0.0.1}.{mic}")})
        s = wasapi.sources(None, mic=False)  # chat app closed: its track stays, silent, so clips keep their layout
        self.assertEqual((list(s), s["Game"], s["Chat"]), (["Game", "Chat"], ("mix", None, ()), ("silence",)))
        s = wasapi.sources(20, split=False)  # not split: chat stays in Game, and there's no Chat track
        self.assertEqual((list(s), s["Game"], s["Mic"]), (["Game", "Mic"], ("mix", None, ()), ("mic", None)))
        s = wasapi.sources(20, skip={"spotify.exe", "brave.exe"})
        self.assertEqual(s["Game"], ("mix", 20, ("brave.exe", "spotify.exe")))

    def test_game_apps(self):
        procs = {1: ("explorer.exe", 0), 2: ("steam.exe", 1), 3: ("game.exe", 2), 4: ("system", 0),
                 10: ("discord.exe", 1), 11: ("discord.exe", 10), 20: ("steelseriessonar.exe", 1),
                 30: ("spotify.exe", 1), 40: ("broadcast.exe", 1), 50: ("python.exe", 1)}
        playing = [(3, "Sonar - Gaming"), (2, "Speakers"), (11, "Sonar - Chat"),
                   (20, "SteelSeries Sonar - Microphone"), (30, "Sonar - Media"), (40, "CABLE Input"), (50, "Speakers"), (99, "Speakers")]  # 99: closed
        # Steam and its game are one family (recording Steam records the game); Discord, Sonar's mic,
        # anything playing into a mic device, and Cliptrove itself are left out
        self.assertEqual(wasapi.game_apps(procs, playing, {10, 50}), {2, 30})
        self.assertEqual(wasapi.game_apps(procs, playing, {50}), {2, 11, 30})  # not split: chat (its child playing) is Game too
        # programs you left out, and anything they started
        self.assertEqual(wasapi.game_apps(procs, playing, {10, 50}, {"spotify.exe"}), {2})
        self.assertEqual(wasapi.game_apps(procs, playing, {10, 50}, {"steam.exe"}), {30})

    def test_game_track_follows_the_left_out_list(self):
        cfg = recorder.normalize({"gameSkip": []})
        with mock.patch.object(recorder, "find_chat", return_value=None):
            sound = recorder.Sound(cfg)
            game = mock.Mock(source=sound._sources()["Game"])
            sound.tracks = {"Game": game}
            sound.follow_chat()
            game.retarget.assert_not_called()  # nothing changed
            sound.cfg = recorder.normalize({"gameSkip": ["brave.exe"]})
            sound.follow_chat()
        game.retarget.assert_called_once_with(("mix", None, ("brave.exe",)))

    def test_device_clocks(self):
        fix, ms = wasapi.ClockFix(), wasapi.HNS // 1000
        now = 1_000_000 * wasapi.HNS
        self.assertEqual(fix(now - 20 * ms, now), now - 20 * ms)  # on Windows' clock: left alone
        self.assertEqual(fix(0, now), now)  # no timestamp: when it arrived
        late = now - 51 * 3600 * wasapi.HNS  # SteelSeries Sonar's mic: two days off
        self.assertEqual(fix(late, now), now)
        self.assertEqual(fix(late + 10 * ms, now + 12 * ms), now + 10 * ms)  # then follows the device's timing
        self.assertEqual(fix(now + 30 * ms, now + 50 * ms), now + 30 * ms)  # back on Windows' clock

    def test_mixing(self):
        a = array.array("h", [1000, -1000, 30000, -30000]).tobytes()
        b = array.array("h", [500, 500, 10000, -10000]).tobytes()
        self.assertEqual(array.array("h", wasapi.mix([a, b], 2)).tolist(), [1500, -500, 32767, -32768])
        self.assertEqual(wasapi.mix([a], 2), a)
        self.assertEqual(wasapi.mix([], 2), bytes(2 * wasapi.FRAME))

    def test_a_late_program_lines_up(self):
        part = wasapi._Part(base=100)  # started recording at frame 100 of the clock
        part.write(b"\x01" * wasapi.FRAME * 10)
        self.assertEqual(part.take(100, 4), b"\x01" * wasapi.FRAME * 4)
        self.assertEqual(part.take(104, 10), b"\x01" * wasapi.FRAME * 6 + bytes(wasapi.FRAME * 4))  # not in yet: silence
        part.write(b"\x02" * wasapi.FRAME * 6)  # frames 110..115: 110..113 were already mixed as silence
        self.assertEqual(part.take(114, 2), b"\x02" * wasapi.FRAME * 2)

    def test_a_quiet_program_jumps_ahead(self):
        part = wasapi._Part(base=0)
        tl = wasapi._PartTimeline(0, part, 0)
        tl.idle(10 * wasapi.HNS)  # ten quiet seconds: nothing stored
        self.assertEqual(len(part.buf), 0)
        tl.add(b"\x03" * wasapi.FRAME * 4, wasapi.HNS)  # then sound one second in
        self.assertEqual((part.base, len(part.buf)), (wasapi.RATE, 4 * wasapi.FRAME))
        self.assertEqual(part.take(wasapi.RATE - 2, 4), bytes(2 * wasapi.FRAME) + b"\x03" * wasapi.FRAME * 2)

    def test_level_meter(self):
        lv = wasapi.Level()
        self.assertEqual(lv.read(), -100.0)
        lv.add(b"\x00\x40" * 4)  # 16384: half of full scale
        lv.add(b"\x00\x10" * 4)
        self.assertEqual(lv.read(), -6.0)
        self.assertEqual(lv.read(), -100.0)  # read resets it


class Shortcut(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(hotkey.parse("Alt+F10"), (hotkey.MODS["alt"], 0x79))
        self.assertEqual(hotkey.parse("ctrl + shift + s"), (hotkey.MODS["ctrl"] | hotkey.MODS["shift"], ord("S")))
        self.assertEqual(hotkey.label("alt+f10"), "Alt+F10")
        for bad in ("F10", "Alt+", "Hyper+F1", "Alt+Banana"):
            with self.assertRaises(ValueError, msg=bad):
                hotkey.parse(bad)


class Names(unittest.TestCase):
    def test_the_library_reads_saved_clips(self):
        when = dt.datetime(2026, 10, 27, 21, 4, 33)
        name = recorder.clip_name("Counter-Strike 2", when)
        self.assertEqual(name, "Counter-Strike 2 2026.10.27 - 21.04.33.mp4")
        p = parse_name(os.path.splitext(name)[0])
        self.assertEqual((p.game, p.when), ("Counter-Strike 2", when))
        self.assertEqual(recorder.clip_name(None, when), "Desktop 2026.10.27 - 21.04.33.mp4")

    def test_game_from_the_window(self):
        self.assertEqual(recorder.game_name("VALORANT  ", "VALORANT-Win64-Shipping"), "VALORANT")
        self.assertEqual(recorder.game_name("", "cs2"), "cs2")
        self.assertEqual(recorder.game_name("Rocket League®", "RocketLeague"), "Rocket League")
        self.assertIsNone(recorder.game_name("Program Manager", "explorer"))
        # a browser or chat app: its name, never the page or chat in its title
        self.assertEqual(recorder.game_name("(15) Some video - YouTube - Brave", "brave"), "Brave")
        self.assertEqual(recorder.game_name("#general | My server - Discord", "Discord"), "Discord")
        self.assertEqual(recorder.program_name("msedge.exe"), "Edge")
        self.assertEqual(recorder.program_name("eldenring.exe"), "eldenring")

    def test_clip_named_after_the_last_game(self):
        rec = recorder.Recorder("ffmpeg")
        rec.note_game(("VALORANT", "VALORANT-Win64-Shipping"), now=100)
        rec.note_game(("A page - Brave", "brave"), now=110)  # not a game: not noted
        self.assertEqual(rec.clip_game(("VALORANT", "VALORANT-Win64-Shipping"), 30, now=112), "VALORANT")
        # saved from the browser or the desktop: the game played during the clip
        self.assertEqual(rec.clip_game(("A page - Brave", "brave"), 30, now=120), "VALORANT")
        self.assertEqual(rec.clip_game(("Program Manager", "explorer"), 30, now=120), "VALORANT")
        # no game during the clip: the program in front, or nothing for the desktop
        self.assertEqual(rec.clip_game(("A page - Brave", "brave"), 30, now=500), "Brave")
        self.assertIsNone(rec.clip_game(("Program Manager", "explorer"), 30, now=500))
        rec.note_game(("Rocket League", "RocketLeague"), now=490)
        self.assertEqual(rec.clip_game(None, 30, now=500), "Rocket League")


if __name__ == "__main__":
    unittest.main()


class _FakeTrack(threading.Thread):
    """Stands in for a Windows sound capture: plays a steady tone onto its track's timeline, 20 ms at a time."""
    TONES = {"Game": 440, "Chat": 660, "Mic": 880}

    def __init__(self, name, source, timeline):
        super().__init__(daemon=True)
        self.name, self.source, self.timeline = name, source, timeline
        self.error = None
        self._stop = threading.Event()

    def retarget(self, source):
        self.source = source

    def stop(self):
        self._stop.set()

    def run(self):
        n, freq, t = wasapi.RATE // 50, self.TONES.get(self.name, 300), 0
        while not self._stop.is_set():
            at = wasapi.now_hns()
            samples = array.array("h")
            for i in range(n):
                v = int(8000 * math.sin(2 * math.pi * freq * (t + i) / wasapi.RATE))
                samples.extend((v, v))
            t += n
            self.timeline.add(samples.tobytes(), at)
            self._stop.wait(0.02)


def _h264():
    """An H.264 encoder this ffmpeg has (the recorder's clips are H.264), or None."""
    if not support.FFMPEG:
        return None
    out = subprocess.run([support.FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return next((e for e in ("libx264", "libopenh264", "h264_mf") if f" {e} " in out), None)


H264 = _h264()


def _name(stream):
    """A track's name, read the way Cliptrove reads it (the tag it's under depends on the ffmpeg version)."""
    return media.track_title(stream.get("tags", {}))


@unittest.skipUnless(H264, "needs ffmpeg with an H.264 encoder")
class Recording(unittest.TestCase):
    """The whole instant-replay pipeline on any OS: a generated test picture instead of the screen, and tones
    instead of Windows' sound capture. Records a few seconds, saves a clip and checks what's in it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cliptrove-rec-")
        self.saved = []
        video = [("test", "color=c=red:s=320x180:r={fps},format=yuv420p", ["-c:v", H264, "-b:v", "{rate}M"])]
        for p in (mock.patch.object(recorder, "VIDEO", video),
                  mock.patch.object(recorder, "supported", return_value=True),
                  mock.patch.object(recorder, "find_chat", return_value=4242),
                  mock.patch.object(wasapi, "Track", _FakeTrack),
                  mock.patch.object(wasapi, "Mixer", _FakeTrack)):
            p.start()
            self.addCleanup(p.stop)
        self.rec = recorder.Recorder(support.FFMPEG, on_saved=self.saved.append)
        self.addCleanup(self.rec.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def probe(self, path):
        out = subprocess.run([support.FFPROBE, "-v", "error", "-show_entries",
                              "format=duration:stream=codec_type:stream_tags", "-of", "json", path],
                             capture_output=True, text=True, check=True).stdout
        return json.loads(out)

    def test_record_and_save_a_clip(self):
        with self.assertRaises(RuntimeError):
            self.rec.save()  # not recording yet
        self.rec.start({"enabled": True, "seconds": 3, "keep": 10, "fps": 30, "rate": 5, "folder": self.tmp,
                        "split": True, "chatApp": "discord", "mic": True})
        self.assertEqual((self.rec.status()["state"], self.rec.method), ("on", "test"))  # found by trying it
        deadline = time.monotonic() + 30
        while self.rec.status()["buffered"] < 5 and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertGreaterEqual(self.rec.status()["buffered"], 5)
        self.assertEqual(set(self.rec.levels()["levels"]), {"Game", "Chat", "Mic"})

        path = self.rec.save(3, game="Neon Drift")
        self.assertEqual(self.saved, [path])
        self.assertEqual(os.path.dirname(path), os.path.join(self.tmp, "Neon Drift"))
        self.assertTrue(os.path.basename(path).startswith("Neon Drift "))
        info = self.probe(path)
        self.assertAlmostEqual(float(info["format"]["duration"]), 3, delta=1.1)  # starts on the keyframe before
        streams = info["streams"]
        self.assertEqual([s["codec_type"] for s in streams], ["video", "audio", "audio", "audio"])
        self.assertEqual([_name(s) for s in streams[1:]], ["Game", "Chat", "Mic"])
        self.assertEqual(self.rec.status()["lastClip"]["game"], "Neon Drift")

        self.rec.stop()
        self.assertEqual(self.rec.status()["state"], "off")
        with self.assertRaises(RuntimeError):
            self.rec.save()

    def test_without_a_chat_track_or_mic(self):
        self.rec.start({"enabled": True, "seconds": 2, "keep": 10, "fps": 30, "rate": 5, "folder": self.tmp,
                        "split": False, "mic": False, "method": "test"})
        deadline = time.monotonic() + 30
        while self.rec.status()["buffered"] < 3 and time.monotonic() < deadline:
            time.sleep(0.2)
        streams = self.probe(self.rec.save(2, game="Orbit"))["streams"]
        self.assertEqual([_name(s) for s in streams if s["codec_type"] == "audio"], ["Game"])

    def test_a_graphics_card_that_cant_record(self):
        with mock.patch.object(recorder, "VIDEO", [("none", "nullsrc=s=16x16,nosuchfilter", ["-c:v", H264])]):
            with self.assertRaises(RuntimeError):
                self.rec.start({"enabled": True, "folder": self.tmp})
        self.assertEqual(self.rec.status()["state"], "error")
