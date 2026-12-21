"""A small "Clip saved" card in the top-left corner of the screen, shown over your game for a few seconds.

It never takes focus (your game keeps the keyboard and mouse), clicks go straight through it, and it fades out by
itself. Games in exclusive fullscreen don't let other windows draw over them; borderless and windowed games do.
Windows only; elsewhere show() does nothing.
"""
import ctypes
import sys
import threading
import time

W, H, MARGIN = 340, 74, 24
SHOW_FOR, FADE = 3.0, 0.4
BG, ACCENT, TEXT, MUTED, BAD = 0x141414, 0xCCF207, 0xFFFFFF, 0xA6A6A6, 0x6E5DFF  # COLORREF is 0x00BBGGRR
ALPHA = 240

_lock = threading.Lock()
_current = None  # the card on screen, replaced if another clip is saved meanwhile


def supported():
    return sys.platform == "win32"


def show(title, detail="", ok=True):
    """Show the card (in its own thread) and return straight away."""
    global _current
    if not supported():
        return
    card = _Card(title, detail, ok)
    with _lock:
        if _current:
            _current.close()
        _current = card
    card.start()


def _api():
    from ctypes import wintypes
    user32, gdi32, kernel32 = (ctypes.WinDLL(n, use_last_error=True) for n in ("user32", "gdi32", "kernel32"))
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

    class PAINTSTRUCT(ctypes.Structure):
        _fields_ = [("hdc", wintypes.HDC), ("fErase", wintypes.BOOL), ("rcPaint", wintypes.RECT),
                    ("fRestore", wintypes.BOOL), ("fIncUpdate", wintypes.BOOL), ("rgbReserved", ctypes.c_byte * 32)]

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                       wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.COLORREF, wintypes.BYTE, wintypes.DWORD]
    user32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, wintypes.UINT]
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.BeginPaint.restype = wintypes.HDC
    user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
    user32.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT),
                                 wintypes.UINT]
    user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
                                    wintypes.UINT]
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.GetDpiForSystem.restype = wintypes.UINT
    gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
    gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
    gdi32.CreateRoundRectRgn.argtypes = [ctypes.c_int] * 6
    gdi32.CreateRoundRectRgn.restype = wintypes.HRGN
    gdi32.CreateFontW.argtypes = [ctypes.c_int] * 5 + [wintypes.DWORD] * 8 + [wintypes.LPCWSTR]
    gdi32.CreateFontW.restype = wintypes.HFONT
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
    gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    return user32, gdi32, kernel32, WNDPROC, WNDCLASSW, PAINTSTRUCT


class _Card(threading.Thread):
    def __init__(self, title, detail, ok):
        super().__init__(name="clip-popup", daemon=True)
        self.title, self.detail, self.ok = title, detail, ok
        self._closed = threading.Event()

    def close(self):
        self._closed.set()

    def run(self):
        try:
            self._run()
        except Exception as e:  # a popup must never get in the way of saving clips
            print("Couldn't show the clip popup:", e)

    def _run(self):
        from ctypes import wintypes
        user32, gdi32, kernel32, WNDPROC, WNDCLASSW, PAINTSTRUCT = _api()
        try:  # draw at the screen's real size when Windows isn't already scaling this app up for us
            scale = user32.GetDpiForSystem() / 96 if user32.IsProcessDPIAware() else 1.0
        except (AttributeError, OSError):
            scale = 1.0
        w, h, m = int(W * scale), int(H * scale), int(MARGIN * scale)

        def paint(hwnd):
            ps = PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            brushes = [gdi32.CreateSolidBrush(BG), gdi32.CreateSolidBrush(ACCENT if self.ok else BAD)]
            fonts = [gdi32.CreateFontW(-int(16 * scale), 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI"),
                     gdi32.CreateFontW(-int(13 * scale), 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")]
            try:
                user32.FillRect(hdc, ctypes.byref(wintypes.RECT(0, 0, w, h)), brushes[0])
                user32.FillRect(hdc, ctypes.byref(wintypes.RECT(0, 0, int(5 * scale), h)), brushes[1])
                gdi32.SetBkMode(hdc, 1)  # TRANSPARENT
                left, right = int(22 * scale), w - int(16 * scale)
                old = gdi32.SelectObject(hdc, fonts[0])
                gdi32.SetTextColor(hdc, TEXT)
                flags = 0x20 | 0x8000 | 0x800  # DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX
                user32.DrawTextW(hdc, self.title, -1,
                                 ctypes.byref(wintypes.RECT(left, int(14 * scale), right, int(38 * scale))), flags)
                gdi32.SelectObject(hdc, fonts[1])
                gdi32.SetTextColor(hdc, MUTED)
                user32.DrawTextW(hdc, self.detail, -1,
                                 ctypes.byref(wintypes.RECT(left, int(40 * scale), right, int(62 * scale))), flags)
                gdi32.SelectObject(hdc, old)
            finally:
                for obj in brushes + fonts:
                    gdi32.DeleteObject(obj)
                user32.EndPaint(hwnd, ctypes.byref(ps))

        @WNDPROC
        def proc(hwnd, msg, wp, lp):
            if msg == 0x000F:  # WM_PAINT
                paint(hwnd)
                return 0
            if msg == 0x0021:  # WM_MOUSEACTIVATE: never take focus
                return 3  # MA_NOACTIVATE
            return user32.DefWindowProcW(hwnd, msg, wp, lp)

        hinst = kernel32.GetModuleHandleW(None)
        name = f"CliptrovePopup{id(self)}"
        wc = WNDCLASSW(lpfnWndProc=proc, hInstance=hinst, lpszClassName=name)
        if not user32.RegisterClassW(ctypes.byref(wc)):
            raise OSError(f"RegisterClass failed ({ctypes.get_last_error()})")
        # WS_EX_TOPMOST | WS_EX_LAYERED | WS_EX_TRANSPARENT (click-through) | WS_EX_TOOLWINDOW (not on the
        # taskbar) | WS_EX_NOACTIVATE; WS_POPUP
        hwnd = user32.CreateWindowExW(0x8 | 0x80000 | 0x20 | 0x80 | 0x08000000, name, "Cliptrove", 0x80000000,
                                      m, m, w, h, None, None, hinst, None)
        if not hwnd:
            raise OSError(f"CreateWindow failed ({ctypes.get_last_error()})")
        try:
            user32.SetWindowRgn(hwnd, gdi32.CreateRoundRectRgn(0, 0, w + 1, h + 1, int(14 * scale),
                                                               int(14 * scale)), True)
            user32.SetLayeredWindowAttributes(hwnd, 0, ALPHA, 2)  # LWA_ALPHA
            user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
            # HWND_TOPMOST, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW
            topmost = (1 << (8 * ctypes.sizeof(ctypes.c_void_p))) - 1  # HWND_TOPMOST, (HWND)-1
            user32.SetWindowPos(hwnd, topmost, 0, 0, 0, 0, 0x2 | 0x1 | 0x10 | 0x40)
            msg = wintypes.MSG()
            start = time.monotonic()
            while not self._closed.is_set():
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                t = time.monotonic() - start
                if t >= SHOW_FOR + FADE:
                    break
                if t > SHOW_FOR:
                    user32.SetLayeredWindowAttributes(hwnd, 0, int(ALPHA * (1 - (t - SHOW_FOR) / FADE)), 2)
                time.sleep(0.016)
        finally:
            user32.DestroyWindow(hwnd)
            user32.UnregisterClassW(name, hinst)
