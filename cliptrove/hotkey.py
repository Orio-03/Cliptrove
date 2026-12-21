"""A keyboard shortcut that works anywhere in Windows, even while a game has the focus (RegisterHotKey), for
saving a clip of what just happened."""
import ctypes
import sys
import threading

MODS = {"alt": 0x1, "ctrl": 0x2, "shift": 0x4, "win": 0x8}
_NOREPEAT = 0x4000  # holding the keys down saves one clip, not one per key repeat
_WM_HOTKEY, _WM_QUIT = 0x0312, 0x0012
DEFAULT = "Alt+F10"


def supported():
    return sys.platform == "win32"


def parse(text):
    """("Alt+F10" -> (modifier flags, virtual key code)), or ValueError. A shortcut needs a modifier, so it can't
    swallow a key games use on its own."""
    parts = [p.strip().lower() for p in str(text).split("+") if p.strip()]
    if len(parts) < 2:
        raise ValueError("A shortcut needs Ctrl, Alt, Shift or Win plus a key, like Alt+F10")
    mods = 0
    for p in parts[:-1]:
        if p not in MODS:
            raise ValueError(f"Unknown key {p!r} in the shortcut")
        mods |= MODS[p]
    key = parts[-1]
    if len(key) == 1 and key.isalnum():
        vk = ord(key.upper())
    elif key[:1] == "f" and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        vk = 0x70 + int(key[1:]) - 1
    else:
        named = {"home": 0x24, "end": 0x23, "insert": 0x2D, "delete": 0x2E, "pageup": 0x21, "pagedown": 0x22,
                 "pause": 0x13, "printscreen": 0x2C}
        if key not in named:
            raise ValueError(f"Unknown key {key!r} in the shortcut")
        vk = named[key]
    return mods, vk


def label(text):
    """The shortcut written the usual way: "alt+f10" -> "Alt+F10"."""
    parse(text)
    return "+".join(p.strip().capitalize() if len(p.strip()) > 1 else p.strip().upper() for p in text.split("+"))


class Hotkey(threading.Thread):
    """Calls `action` (on this thread) each time the shortcut is pressed, until stop(). After start(), `error`
    says why the shortcut couldn't be set up, e.g. another app already uses it."""

    def __init__(self, text, action):
        super().__init__(name="hotkey", daemon=True)
        self.mods, self.vk = parse(text)
        self.text, self.action = label(text), action
        self.error = None
        self.ready = threading.Event()
        self._thread_id = None

    def run(self):  # needs Windows
        from ctypes import wintypes
        user32, kernel32 = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("kernel32")
        self._thread_id = kernel32.GetCurrentThreadId()
        if not user32.RegisterHotKey(None, 1, self.mods | _NOREPEAT, self.vk):
            self.error = f"{self.text} is already used by another app. Pick another shortcut."
            self.ready.set()
            return
        self.ready.set()
        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == _WM_HOTKEY:
                    try:
                        self.action()
                    except Exception as e:  # a failed save mustn't take the shortcut down with it
                        print("The shortcut's action failed:", e)
        finally:
            user32.UnregisterHotKey(None, 1)

    def stop(self):
        if self._thread_id:
            ctypes.windll.user32.PostThreadMessageW(self._thread_id, _WM_QUIT, 0, 0)
