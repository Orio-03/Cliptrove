"""Recording sound on Windows (WASAPI), for the recorder's three tracks:
- Game: everything the PC plays except the chat app (Windows' "process loopback", which OBS's Application Audio
  Capture also uses), so it works with any game and needs no setup.
- Chat: only the chat app's sound (Discord, or another one you pick).
- Mic: a microphone.
Nothing on the PC is changed: no virtual devices, and Discord and Windows keep their sound settings.

Every track is 48 kHz, 16-bit stereo, on one shared clock: a track that's quiet (nothing playing) is filled with
silence, so the three stay in step with each other and with the video."""
import array
import ctypes
import math
import os
import sys
import threading
import time
import uuid

RATE = 48000
CHANNELS = 2
FRAME = CHANNELS * 2  # bytes per sample frame (16-bit stereo)
HNS = 10_000_000  # WASAPI's clock ticks (100 ns) per second

INCLUDE, EXCLUDE = 0, 1  # process loopback: only that app (and its child processes), or everything but it
# Chat apps whose sound can go on the Chat track: their programs, and where they're installed
CHAT_APPS = {
    "discord": ("Discord.exe", "DiscordPTB.exe", "DiscordCanary.exe"),
    "teamspeak": ("TeamSpeak.exe", "ts3client_win64.exe"),
    # Discord in a browser: the browser's sound, every tab of it, as the browser can't be split by tab
    "browser": ("chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe"),
}
CHAT_LABELS = {"discord": "Discord", "teamspeak": "TeamSpeak", "browser": "Discord in your browser"}
_CHAT_FOLDERS = {
    "discord": [("LOCALAPPDATA", "Discord"), ("LOCALAPPDATA", "DiscordPTB"), ("LOCALAPPDATA", "DiscordCanary")],
    "teamspeak": [("LOCALAPPDATA", "Programs", "TeamSpeak"), ("ProgramFiles", "TeamSpeak"),
                  ("ProgramFiles", "TeamSpeak 3 Client")],
}

_PROCESS_LOOPBACK = "VAD\\Process_Loopback"
_E_NOINTERFACE = -2147467262
_SHARED = 0
_LOOPBACK, _EVENTCALLBACK, _AUTOCONVERT, _SRC_QUALITY = 0x00020000, 0x00040000, 0x80000000, 0x08000000
_SILENT = 0x2  # AUDCLNT_BUFFERFLAGS_SILENT
_RENDER, _CAPTURE, _CONSOLE, _COMMUNICATIONS = 0, 1, 0, 2  # EDataFlow and ERole


def supported():
    """Process loopback came with Windows 10 version 2004 (build 19041); the per-app tracks need it."""
    return sys.platform == "win32" and sys.getwindowsversion().build >= 19041


def _guid(text):
    return _GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


class _GUID(ctypes.Structure):
    _fields_ = [("data", ctypes.c_ubyte * 16)]


class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("wFormatTag", ctypes.c_ushort), ("nChannels", ctypes.c_ushort), ("nSamplesPerSec", ctypes.c_uint),
                ("nAvgBytesPerSec", ctypes.c_uint), ("nBlockAlign", ctypes.c_ushort),
                ("wBitsPerSample", ctypes.c_ushort), ("cbSize", ctypes.c_ushort)]


class _LOOPBACK_PARAMS(ctypes.Structure):  # AUDIOCLIENT_ACTIVATION_PARAMS for process loopback
    _fields_ = [("ActivationType", ctypes.c_int), ("TargetProcessId", ctypes.c_uint), ("Mode", ctypes.c_int)]


class _PROPVARIANT_BLOB(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
                ("cbSize", ctypes.c_ulong), ("pBlobData", ctypes.c_void_p)]


IID_IUnknown = _guid("00000000-0000-0000-C000-000000000046")
IID_IAgileObject = _guid("94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90")
IID_IActivateCompletion = _guid("41D949AB-9862-444A-80F6-C261334DA5EB")
IID_IAudioClient = _guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")
IID_IAudioCaptureClient = _guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317")
CLSID_MMDeviceEnumerator = _guid("BCDE0395-E52F-467C-8E3D-C4579291692E")
IID_IMMDeviceEnumerator = _guid("A95664D2-9614-4F35-A746-DE8DB63617E6")


def _method(obj, index, *argtypes):
    """Method `index` of a COM object's vtable, callable as f(obj, *args). Failing HRESULTs raise OSError."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    return ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *argtypes)(vtbl[index])


def _release(obj):
    if obj:
        vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])(obj)


_FUNC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)  # Windows' calling convention (importable elsewhere too)
_QI = _FUNC(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
_REF = _FUNC(ctypes.c_ulong, ctypes.c_void_p)
_DONE = _FUNC(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)


class _HandlerVtbl(ctypes.Structure):
    _fields_ = [("QueryInterface", _QI), ("AddRef", _REF), ("Release", _REF), ("ActivateCompleted", _DONE)]


class _Handler(ctypes.Structure):
    _fields_ = [("vtbl", ctypes.POINTER(_HandlerVtbl))]


class _Completion:
    """The IActivateAudioInterfaceCompletionHandler that ActivateAudioInterfaceAsync calls back when it's done.
    It's agile (callable from any thread), which Windows requires."""

    def __init__(self):
        self.done = threading.Event()
        known = [bytes(g.data) for g in (IID_IUnknown, IID_IAgileObject, IID_IActivateCompletion)]

        def qi(this, riid, ppv):
            if bytes(riid.contents.data) in known:
                ppv[0] = this
                return 0
            ppv[0] = None
            return _E_NOINTERFACE

        def completed(this, op):
            self.done.set()
            return 0

        self._fns = (_QI(qi), _REF(lambda this: 1), _REF(lambda this: 1), _DONE(completed))  # kept alive
        self._vtbl = _HandlerVtbl(*self._fns)
        self.obj = _Handler(ctypes.pointer(self._vtbl))


def _api():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateEventW.restype = ctypes.c_void_p
    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    ole32 = ctypes.OleDLL("ole32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    ole32.CoCreateInstance.argtypes = [ctypes.POINTER(_GUID), ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(_GUID),
                                       ctypes.POINTER(ctypes.c_void_p)]
    mmdevapi = ctypes.OleDLL("mmdevapi")
    mmdevapi.ActivateAudioInterfaceAsync.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(_GUID), ctypes.c_void_p,
                                                     ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    return kernel32, ole32, mmdevapi


def now_hns():
    """The shared clock: Windows' performance counter, in WASAPI's 100 ns ticks (what GetBuffer stamps packets with)."""
    return time.perf_counter_ns() // 100


def _format():
    f = _WAVEFORMATEX()
    f.wFormatTag, f.nChannels, f.nSamplesPerSec, f.wBitsPerSample = 1, CHANNELS, RATE, 16  # PCM
    f.nBlockAlign, f.nAvgBytesPerSec, f.cbSize = FRAME, RATE * FRAME, 0
    return f


def _loopback_client(mmdevapi, pid, mode):
    """An IAudioClient for one app's sound (INCLUDE) or everything but that app's (EXCLUDE)."""
    params = _LOOPBACK_PARAMS(1, pid, mode)  # AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
    prop = _PROPVARIANT_BLOB(65, 0, 0, 0, ctypes.sizeof(params), ctypes.cast(ctypes.pointer(params), ctypes.c_void_p))
    handler, op = _Completion(), ctypes.c_void_p()
    mmdevapi.ActivateAudioInterfaceAsync(_PROCESS_LOOPBACK, ctypes.byref(IID_IAudioClient), ctypes.byref(prop),
                                         ctypes.byref(handler.obj), ctypes.byref(op))
    try:
        if not handler.done.wait(5):
            raise OSError("Windows didn't start the app's sound capture")
        result, client = ctypes.c_long(), ctypes.c_void_p()
        _method(op, 3, ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_void_p))(
            op, ctypes.byref(result), ctypes.byref(client))
        if result.value < 0:
            raise ctypes.WinError(result.value)
        return client, _LOOPBACK | _EVENTCALLBACK | _AUTOCONVERT
    finally:
        _release(op)


def _device_client(ole32, flow, role, loopback=False, device_id=None):
    """An IAudioClient for a sound device: the one with that ID, else Windows' default of that kind (the mic for
    calls: _CAPTURE, _COMMUNICATIONS), or, with loopback, everything the speakers play (_RENDER, _CONSOLE)."""
    enum, dev, client = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    ole32.CoCreateInstance(ctypes.byref(CLSID_MMDeviceEnumerator), None, 0x17, ctypes.byref(IID_IMMDeviceEnumerator),
                           ctypes.byref(enum))
    try:
        if device_id:
            _method(enum, 5, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p))(enum, device_id, ctypes.byref(dev))
        else:
            _method(enum, 4, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                enum, flow, role, ctypes.byref(dev))
        _method(dev, 3, ctypes.POINTER(_GUID), ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
            dev, ctypes.byref(IID_IAudioClient), 0x17, None, ctypes.byref(client))
        return client, _EVENTCALLBACK | _AUTOCONVERT | _SRC_QUALITY | (_LOOPBACK if loopback else 0)
    finally:
        _release(dev)
        _release(enum)


class _PROPVARIANT_STR(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
                ("value", ctypes.c_wchar_p), ("pad", ctypes.c_void_p)]


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", ctypes.c_ulong)]


_FRIENDLY_NAME = _PROPERTYKEY(_guid("a45c254e-df1c-4efd-8020-67d146a850e0"), 14)


def devices(flow=1):
    """Windows' working sound devices of one kind (1: mics, 0: speakers) as [(id, name, is_default)], the default
    being the one Windows uses for calls (mics) or for everything else (speakers)."""
    kernel32, ole32, mmdevapi = _api()
    try:
        ole32.CoInitializeEx(None, 0)
    except OSError:
        pass
    enum, coll, default = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    ole32.CoCreateInstance(ctypes.byref(CLSID_MMDeviceEnumerator), None, 0x17, ctypes.byref(IID_IMMDeviceEnumerator),
                           ctypes.byref(enum))
    found, default_id = [], None
    try:
        try:
            _method(enum, 4, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                enum, flow, _COMMUNICATIONS if flow == _CAPTURE else _CONSOLE, ctypes.byref(default))
            default_id = _device_id(default)
        except OSError:
            pass  # no device of this kind
        _method(enum, 3, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))(
            enum, flow, 0x1, ctypes.byref(coll))  # DEVICE_STATE_ACTIVE
        count = ctypes.c_uint()
        _method(coll, 3, ctypes.POINTER(ctypes.c_uint))(coll, ctypes.byref(count))
        for i in range(count.value):
            dev, store, value = ctypes.c_void_p(), ctypes.c_void_p(), _PROPVARIANT_STR()
            _method(coll, 4, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))(coll, i, ctypes.byref(dev))
            try:
                dev_id = _device_id(dev)
                _method(dev, 4, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))(dev, 0, ctypes.byref(store))
                _method(store, 5, ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT_STR))(
                    store, ctypes.byref(_FRIENDLY_NAME), ctypes.byref(value))
                found.append((dev_id, value.value or "", dev_id == default_id))
                ole32.PropVariantClear(ctypes.byref(value))
            finally:
                _release(store)
                _release(dev)
    finally:
        _release(coll)
        _release(default)
        _release(enum)
    return found


def _device_id(dev):
    ptr = ctypes.c_void_p()
    _method(dev, 5, ctypes.POINTER(ctypes.c_void_p))(dev, ctypes.byref(ptr))
    text = ctypes.wstring_at(ptr)
    ctypes.windll.ole32.CoTaskMemFree(ptr)
    return text


def app_pid(names):
    """The process ID of the app's first process (the parent of its others), or None when it isn't running.
    Process loopback follows a process and its children, so that's the one to point it at."""
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.Process32FirstW.argtypes = kernel32.Process32NextW.argtypes = [ctypes.c_void_p,
                                                                           ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    snap = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    procs = {}
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(e)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            procs[e.th32ProcessID] = (e.szExeFile.lower(), e.th32ParentProcessID)
            ok = kernel32.Process32NextW(snap, ctypes.byref(e))
    finally:
        kernel32.CloseHandle(snap)
    return root_process(procs, {n.lower() for n in names})


def root_process(procs, names):
    """Of the processes {pid: (exe name, parent pid)} named one of `names`, the one whose parent isn't one too."""
    roots = [pid for pid, (exe, parent) in procs.items()
             if exe in names and procs.get(parent, ("", 0))[0] not in names]
    return min(roots) if roots else None


class Timeline:
    """Keeps a track on the shared clock: sound goes where its timestamp says (gaps become silence, overlaps are
    dropped), so it stays in step even when nothing plays for a while."""
    TOLERANCE = RATE // 100  # 10 ms of jitter is left alone
    IDLE_LAG = RATE // 10  # with nothing playing, silence is added up to 100 ms behind now

    def __init__(self, start, write):
        self.start, self.write, self.frames = start, write, 0

    def _index(self, hns):
        return (hns - self.start) * RATE // HNS

    def _silence(self, frames):
        while frames > 0:
            n = min(frames, RATE)
            self.write(bytes(n * FRAME))
            self.frames += n
            frames -= n

    def add(self, data, at):
        """Sound that started at `at` (clock ticks)."""
        gap = self._index(at) - self.frames
        if gap > self.TOLERANCE:
            self._silence(gap)
        elif gap < -RATE // 10:  # more than 100 ms early: drop the part we already filled
            data = data[-gap * FRAME:]
        if data:
            self.write(data)
            self.frames += len(data) // FRAME

    def idle(self, now):
        behind = self._index(now) - self.IDLE_LAG - self.frames
        if behind > 0:
            self._silence(behind)


class Track(threading.Thread):
    """Captures one source into a Timeline, until stop(). source: ("app", pid, INCLUDE/EXCLUDE), ("mic", device),
    ("speakers",) for everything the speakers play, or ("silence",) for a track with nothing to record (no chat
    app open, or the mic turned off)."""

    def __init__(self, name, source, timeline):
        super().__init__(name=f"audio-{name}", daemon=True)
        self.source, self.timeline = source, timeline
        self.error = None
        self._stop = threading.Event()
        self._switch = threading.Event()

    def stop(self):
        self._stop.set()

    def retarget(self, source):
        """Follow another source (the chat app started or closed) without breaking the track."""
        if source != self.source:
            self.source = source
            self._switch.set()

    def run(self):
        kernel32, ole32, mmdevapi = _api()
        try:
            ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        except OSError:
            pass
        while not self._stop.is_set():
            self._switch.clear()
            try:
                self._capture(kernel32, ole32, mmdevapi)
            except OSError as e:
                self.error = str(e)
                self._wait_silent(2)  # e.g. the mic was unplugged: keep the track going, try again soon

    def _wait_silent(self, seconds):
        end = time.monotonic() + seconds
        while not self._stop.is_set() and not self._switch.is_set() and time.monotonic() < end:
            self.timeline.idle(now_hns())
            time.sleep(0.02)

    def _capture(self, kernel32, ole32, mmdevapi):
        kind = self.source[0]
        if kind == "silence":
            while not self._stop.is_set() and not self._switch.is_set():
                self._wait_silent(1)
            return
        if kind == "app":
            client, flags = _loopback_client(mmdevapi, self.source[1], self.source[2])
        elif kind == "speakers":
            client, flags = _device_client(ole32, _RENDER, _CONSOLE, loopback=True)
        else:
            client, flags = _device_client(ole32, _CAPTURE, _COMMUNICATIONS, device_id=self.source[1])
        capture, event = ctypes.c_void_p(), kernel32.CreateEventW(None, 0, 0, None)
        try:
            fmt = _format()
            _method(client, 3, ctypes.c_int, ctypes.c_uint, ctypes.c_longlong, ctypes.c_longlong,
                    ctypes.POINTER(_WAVEFORMATEX), ctypes.c_void_p)(client, _SHARED, flags, HNS // 5, 0,
                                                                     ctypes.byref(fmt), None)
            _method(client, 13, ctypes.c_void_p)(client, event)
            _method(client, 14, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))(
                client, ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(capture))
            get = _method(capture, 3, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint),
                          ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_ulonglong),
                          ctypes.POINTER(ctypes.c_ulonglong))
            give_back = _method(capture, 4, ctypes.c_uint)
            next_size = _method(capture, 5, ctypes.POINTER(ctypes.c_uint))
            _method(client, 10)(client)  # Start
            self.error = None
            data, frames, bflags = ctypes.c_void_p(), ctypes.c_uint(), ctypes.c_uint()
            pos, qpc, size = ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_uint()
            while not self._stop.is_set() and not self._switch.is_set():
                kernel32.WaitForSingleObject(event, 20)
                next_size(capture, ctypes.byref(size))
                while size.value:
                    get(capture, ctypes.byref(data), ctypes.byref(frames), ctypes.byref(bflags), ctypes.byref(pos),
                        ctypes.byref(qpc))
                    n = frames.value
                    chunk = bytes(n * FRAME) if bflags.value & _SILENT or not data else \
                        ctypes.string_at(data, n * FRAME)
                    give_back(capture, n)
                    self.timeline.add(chunk, qpc.value or now_hns())
                    next_size(capture, ctypes.byref(size))
                self.timeline.idle(now_hns())
            _method(client, 11)(client)  # Stop
        finally:
            _release(capture)
            _release(client)
            kernel32.CloseHandle(event)


def sources(chat_pid, mic=True, mic_device=None, split=True):
    """What each track records, given the chat app's process (None when it isn't open). Without split, Game has
    everything (chat included) and there's no Chat track; without mic, no Mic track. mic_device: a device ID from
    devices(), or None for the mic Windows uses for calls."""
    out = {"Game": ("app", chat_pid if split and chat_pid else os.getpid(), EXCLUDE)}  # everything but chat/Cliptrove
    if split:
        out["Chat"] = ("app", chat_pid, INCLUDE) if chat_pid else ("silence",)
    if mic:
        out["Mic"] = ("mic", mic_device or None)
    return out


def chat_apps():
    """The chat apps to choose from: [{id, name, running, installed}]."""
    out = []
    for app_id, names in CHAT_APPS.items():
        running = bool(app_pid(names)) if supported() else False
        found = app_id == "browser" or any(os.path.isdir(os.path.join(os.environ.get(parts[0], ""), *parts[1:]))
                                           for parts in _CHAT_FOLDERS.get(app_id, []) if os.environ.get(parts[0]))
        out.append({"id": app_id, "name": CHAT_LABELS[app_id], "running": running, "installed": found or running})
    return out


class Level:
    """How loud a track has been since it was last read: a level meter for the audio setup."""

    def __init__(self):
        self.peak = 0

    def add(self, data):
        if data:
            a = array.array("h", data[:len(data) // 2 * 2])
            top = max(max(a), -min(a))
            if top > self.peak:
                self.peak = top

    def read(self):
        """The loudest moment since the last read, in dB below full scale (-100 for silence)."""
        peak, self.peak = self.peak, 0
        return round(20 * math.log10(peak / 32767), 1) if peak else -100.0
