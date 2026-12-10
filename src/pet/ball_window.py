"""原生 Win32 透明光球窗（2026-12-08）。

pywebview/WebView2 在 Windows 上做不出真透明窗（子窗口不吃父窗体
TransparencyKey，实测黑块）——这里用系统原生方案：
CreateWindowEx(WS_EX_LAYERED) + UpdateLayeredWindow 逐像素 alpha，
PIL 渲染发光光球帧，光球+一行字直接悬浮在桌面，窗口外区域完全透明。

- 左键拖动 / 单击（位移<6px 判定）回调 / 右键弹菜单
- 24fps 动画线程渲染（飘带慢转、说话光环随音量扩散、唤醒闪亮）
- 线程模型：窗口线程跑消息泵；渲染线程跨线程调 UpdateLayeredWindow
"""
from __future__ import annotations

import ctypes
import threading
import time

from ctypes import wintypes as wt

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

# ---- argtypes 防溢出（LPARAM 带 64 位负值时默认 C int 转换必炸，实测踩坑） ----
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.SetWindowPos.restype = wt.BOOL
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_uint]
user32.PostMessageW.restype = wt.BOOL
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.SendMessageW.restype = ctypes.c_ssize_t
user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.CreateWindowExW.restype = wt.HWND
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
user32.UpdateLayeredWindow.restype = wt.BOOL
user32.UpdateLayeredWindow.argtypes = [wt.HWND, wt.HDC, ctypes.c_void_p, ctypes.c_void_p,
                                        wt.HDC, ctypes.c_void_p, wt.COLORREF, ctypes.c_void_p, wt.DWORD]
user32.GetMessageW.restype = ctypes.c_int
user32.GetMessageW.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, wt.UINT]
user32.ShowWindow.restype = wt.BOOL
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.GetCursorPos.restype = wt.BOOL
user32.GetCursorPos.argtypes = [ctypes.c_void_p]
user32.TrackPopupMenu.restype = ctypes.c_int
user32.TrackPopupMenu.argtypes = [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, wt.HWND, ctypes.c_void_p]
user32.AppendMenuW.restype = wt.BOOL
user32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
user32.GetWindowLongW.restype = ctypes.c_ssize_t
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
user32.SetWindowLongW.restype = ctypes.c_ssize_t
user32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.SetLayeredWindowAttributes.restype = wt.BOOL
user32.SetLayeredWindowAttributes.argtypes = [wt.HWND, wt.COLORREF, wt.BYTE, wt.DWORD]
user32.SetCapture.restype = wt.HWND
user32.SetCapture.argtypes = [wt.HWND]
user32.ReleaseCapture.restype = wt.BOOL
user32.ReleaseCapture.argtypes = []
user32.SetCursor.restype = wt.HANDLE
user32.SetCursor.argtypes = [wt.HANDLE]
user32.LoadCursorW.restype = wt.HANDLE
user32.LoadCursorW.argtypes = [wt.HANDLE, wt.LPVOID]   # 第二参是 MAKEINTRESOURCE 整数ID，非字符串
user32.RegisterClassW.restype = wt.ATOM
user32.RegisterClassW.argtypes = [ctypes.c_void_p]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.SetForegroundWindow.restype = wt.BOOL
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.GetKeyState.restype = ctypes.c_short
user32.GetKeyState.argtypes = [ctypes.c_int]
user32.GetDC.restype = wt.HDC
user32.GetDC.argtypes = [wt.HWND]
user32.ReleaseDC.restype = ctypes.c_int
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]

# gdi32：句柄不设类型会被当 C int 转，64 位句柄溢出（实测踩坑）
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.DeleteDC.restype = wt.BOOL
gdi32.DeleteDC.argtypes = [wt.HDC]
gdi32.SelectObject.restype = wt.HANDLE
gdi32.SelectObject.argtypes = [wt.HDC, wt.HANDLE]
gdi32.DeleteObject.restype = wt.BOOL
gdi32.DeleteObject.argtypes = [wt.HANDLE]
gdi32.CreateDIBSection.restype = wt.HANDLE
gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.c_void_p, wt.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.UINT]
ctypes.WinDLL("kernel32", use_last_error=True).GetModuleHandleW.restype = wt.HINSTANCE
ctypes.WinDLL("kernel32", use_last_error=True).GetModuleHandleW.argtypes = [wt.LPCWSTR]
user32.CreatePopupMenu.restype = wt.HMENU
user32.CreatePopupMenu.argtypes = []
user32.DestroyMenu.restype = wt.BOOL
user32.DestroyMenu.argtypes = [wt.HMENU]
user32.IsWindowVisible.restype = wt.BOOL
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.FindWindowW.restype = wt.HWND
user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
user32.GetWindowRect.restype = wt.BOOL
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.c_void_p]

# ---- 常量 ----
WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MOUSEMOVE = 0x0201, 0x0202, 0x0200
WM_RBUTTONUP = 0x0205
WM_USER_PAINT = 0x0401        # 动画线程 → 窗口线程：执行一帧 ULW
VK_LBUTTON = 0x01
WM_SETCURSOR = 0x0020
WM_NULL = 0x0000
WM_DESTROY = 0x0002
SW_HIDE, SW_SHOW = 0, 5
HTCLIENT = 1
ULW_ALPHA = 2
AC_SRC_OVER, AC_SRC_ALPHA = 0, 1
CS_HREDRAW, CS_VREDRAW = 0x0002, 0x0004
IDC_HAND = 32649
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100
MF_STRING = 0x0000
MF_SEPARATOR = 0x0800
GWL_EXSTYLE = -20
SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE = 0x0001, 0x0004, 0x0010


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", ctypes.c_uint32), ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int32), ("cbWndExtra", ctypes.c_int32),
        ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32), ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16), ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32), ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_byte), ("BlendFlags", ctypes.c_byte),
        ("SourceConstantAlpha", ctypes.c_byte), ("AlphaFormat", ctypes.c_byte),
    ]


class _Point(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


class _Size(ctypes.Structure):
    _fields_ = [("cx", wt.LONG), ("cy", wt.LONG)]


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class BallWindow:
    """一个真透明的悬浮光球窗口。用法：
    w = BallWindow(size, pos, on_click, on_menu)
    w.start()        # 消息泵线程
    w.paint(img_rgba)  # 渲染线程：ULW 更新整帧（PIL RGBA，含 alpha）
    w.show() / w.hide() / w.move_to(x, y)
    w.position -> (x, y)
    """

    def __init__(self, size: int, pos: tuple[int, int], on_click, on_menu: dict[str, callable],
                 on_drag_end=None):
        self.size = size
        self.x, self.y = pos
        self.on_click = on_click
        self.on_menu = on_menu          # {显示文本: 回调}
        self.on_drag_end = on_drag_end  # 拖拽松手回调(x, y)——吸附逻辑在主进程
        self.hwnd: int = 0
        self._visible = False          # CreateWindowEx 未带 WS_VISIBLE → 初始为隐藏（写 True 会骗过 config_loop 的 show 判断——实测踩坑）
        self._dragging = False
        self._down_pt = (0, 0)
        self._moved = False
        self._hover_ts = 0.0            # 最近一次鼠标进入窗口时刻（悬停反馈）
        self._reg = None                # 类注册保持引用
        self._proc = None                # WNDPROC 保持引用（防 GC 崩溃）
        self._hcursor_hand = user32.LoadCursorW(None, IDC_HAND)
        self._pending = None            # 待绘帧（动画线程写，窗口线程消费）
        self._lock = threading.Lock()
        self._ulw_err_logged = False
        self._stats = {"post": 0, "proc": 0, "ok": 0, "fail": 0, "dib_fail": 0, "last_err": 0}
        self.ready = threading.Event()

    # ---------- 消息泵线程 ----------

    def start(self):
        threading.Thread(target=self._thread, daemon=True).start()
        self.ready.wait(timeout=10)

    def _thread(self):
        hinst = ctypes.WinDLL("kernel32", use_last_error=True).GetModuleHandleW(None)
        self._proc = WNDPROC(self._wndproc)
        wc = WNDCLASSW()
        wc.style = CS_HREDRAW | CS_VREDRAW
        wc.lpfnWndProc = ctypes.cast(self._proc, ctypes.c_void_p)
        wc.hInstance = hinst
        wc.hCursor = None
        wc.lpszClassName = "XiaoZhuoBallWnd"
        atom = user32.RegisterClassW(ctypes.byref(wc))
        if not atom:
            err = ctypes.get_last_error()
            print(f"[光球] RegisterClassW 失败: GetLastError={err} hinst={hinst}（重试一次）", flush=True)
            time.sleep(1)
            atom = user32.RegisterClassW(ctypes.byref(wc))
        if not atom:
            err = ctypes.get_last_error()
            print(f"[光球] RegisterClassW 二次失败: GetLastError={err} hinst={hinst}，光球不可用（托盘/守护不受影响）", flush=True)
            return
        self._reg = (hinst, atom)

        self.hwnd = user32.CreateWindowExW(
            WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_TOPMOST,
            "XiaoZhuoBallWnd", "小桌球",
            WS_POPUP,
            self.x, self.y, self.size, self.size,
            None, None, hinst, None,
        )
        if not self.hwnd:
            raise OSError("CreateWindowExW failed")
        self.ready.set()

        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_USER_PAINT:
            # 窗口线程内执行 ULW（跨线程调 UpdateLayeredWindow 会被拒——实测踩坑）
            with self._lock:
                img = self._pending
                self._pending = None
            if img is not None:
                self._stats["proc"] += 1
                self._ulw(img)
            return 0
        if msg == 2:  # WM_DESTROY
            user32.PostQuitMessage(0)
            return 0
        if msg == WM_LBUTTONDOWN:
            self._down_pt = (ctypes.c_short(lparam & 0xFFFF).value,
                             ctypes.c_short((lparam >> 16) & 0xFFFF).value)
            self._moved = False
            self._dragging = True
            user32.SetCapture(hwnd)
            return 0
        if msg == WM_MOUSEMOVE:
            self._hover_ts = time.time()          # 悬停反馈：刷新活跃时刻
            # 拖拽保险丝：消息自带 MK_LBUTTON 标志（比 GetKeyState 查物理键可靠，
            # 合成点击/鼠标划过均不误杀；BUTTONUP 真丢失时照样触发）
            if self._dragging and not (wparam & 0x0001):
                self._dragging = False
                user32.ReleaseCapture()
            if self._dragging:
                mx = ctypes.c_short(lparam & 0xFFFF).value
                my = ctypes.c_short((lparam >> 16) & 0xFFFF).value
                dx = mx - self._down_pt[0]
                dy = my - self._down_pt[1]
                if abs(dx) + abs(dy) > 3:
                    self._moved = True
                    self.x += dx
                    self.y += dy
                    user32.SetWindowPos(hwnd, 0, self.x, self.y, 0, 0,
                                        SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
                self._down_pt = (mx, my)
            return 0
        if msg == WM_LBUTTONUP:
            if self._dragging:
                self._dragging = False
                user32.ReleaseCapture()
                if not self._moved:
                    try:
                        self.on_click()
                    except Exception:
                        pass
                else:
                    # 拖拽结束 → 回调主进程做吸附
                    try:
                        self.on_drag_end(self.x, self.y)
                    except Exception:
                        pass
            return 0
        if msg == WM_RBUTTONUP:
            self._popup_menu(hwnd)
            return 0
        if msg == WM_SETCURSOR:
            if ctypes.c_short(lparam & 0xFFFF).value == HTCLIENT:
                user32.SetCursor(self._hcursor_hand)
                return 1
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _popup_menu(self, hwnd):
        hmenu = user32.CreatePopupMenu()
        items = list(self.on_menu.items())
        for i, (label, _cb) in enumerate(items, start=1):
            user32.AppendMenuW(hmenu, MF_STRING, i, label)
        user32.SetForegroundWindow(hwnd)
        cursor = _Point()
        user32.GetCursorPos(ctypes.byref(cursor))
        cmd = user32.TrackPopupMenu(hmenu, TPM_RIGHTBUTTON | TPM_RETURNCMD,
                                    cursor.x, cursor.y, 0, hwnd, None)
        user32.PostMessageW(hwnd, WM_NULL, 0, 0)
        user32.DestroyMenu(hmenu)
        if 1 <= cmd <= len(items):
            try:
                items[cmd - 1][1]()
            except Exception:
                pass

    # ---------- 外部调用（任意线程） ----------

    def paint(self, img_rgba):
        """动画线程调用：暂存帧 + 投递 WM_USER_PAINT，由窗口线程执行 ULW
        （UpdateLayeredWindow 有窗口线程亲和性，跨线程调被拒——实测踩坑）"""
        if not self.hwnd:
            return
        self._stats["post"] += 1
        with self._lock:
            self._pending = img_rgba
        user32.PostMessageW(self.hwnd, WM_USER_PAINT, 0, 0)

    def _ulw(self, img_rgba):
        """窗口线程内：PIL RGBA → 预乘 BGRA → UpdateLayeredWindow"""
        try:
            import numpy as np

            w, h = img_rgba.size
            arr = np.asarray(img_rgba, dtype=np.uint16)
            a = arr[..., 3:4]
            rgb = (arr[..., :3] * a + 127) // 255
            bgra = np.dstack([rgb[..., 2], rgb[..., 1], rgb[..., 0], a[..., 0]]).astype(np.uint8)

            bmi = BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.biWidth, bmi.biHeight = w, -h          # 负高 = top-down
            bmi.biPlanes, bmi.biBitCount = 1, 32
            bmi.biCompression = 0
            ptr = ctypes.c_void_p()
            hdc = user32.GetDC(None)
            memdc = gdi32.CreateCompatibleDC(hdc)
            bmp = gdi32.CreateDIBSection(memdc, ctypes.byref(bmi), 0, ctypes.byref(ptr), None, 0)
            if not bmp or not ptr.value:
                self._stats["dib_fail"] += 1
                gdi32.DeleteDC(memdc)
                user32.ReleaseDC(None, hdc)
                return
            data = bgra.tobytes()
            ctypes.memmove(ptr.value, data, len(data))
            gdi32.SelectObject(memdc, bmp)
            bf = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
            size = _Size(w, h)
            pt = _Point(0, 0)
            ok = user32.UpdateLayeredWindow(self.hwnd, hdc, None, ctypes.byref(size),
                                             memdc, ctypes.byref(pt), 0, ctypes.byref(bf), ULW_ALPHA)
            if not ok:
                self._stats["fail"] += 1
                self._stats["last_err"] = ctypes.get_last_error()
            else:
                self._stats["ok"] += 1
            if not ok and not self._ulw_err_logged:
                self._ulw_err_logged = True
                print(f"[光球] UpdateLayeredWindow 失败 GetLastError={self._stats['last_err']}", flush=True)
            gdi32.DeleteObject(bmp)
            gdi32.DeleteDC(memdc)
            user32.ReleaseDC(None, hdc)
        except Exception as e:
            if not self._ulw_err_logged:
                self._ulw_err_logged = True
                print(f"[光球] ULW 异常: {e}", flush=True)

    def show(self):
        if self.hwnd:
            user32.ShowWindow(self.hwnd, SW_SHOW)
            self._visible = True

    def hide(self):
        if self.hwnd:
            user32.ShowWindow(self.hwnd, SW_HIDE)
            self._visible = False

    def re_topmost(self):
        if self.hwnd:
            user32.SetWindowPos(self.hwnd, -1, 0, 0, 0, 0, SWP_NOSIZE | 0x0002)  # SWP_NOMOVE

    def move_to(self, x: int, y: int):
        """跨线程移动（吸附动画用）；SetWindowPos 可跨线程调用（同 re_topmost）"""
        self.x, self.y = int(x), int(y)
        if self.hwnd:
            user32.SetWindowPos(self.hwnd, 0, self.x, self.y, 0, 0,
                                SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)

    @property
    def visible(self):
        return self._visible

    @property
    def dragging(self):
        """拖拽中（动画线程降级为静态帧用）"""
        return self._dragging

    @property
    def hover(self):
        """悬停中：0.35s 内有鼠标活动（免 TrackMouseEvent 的轻量方案）"""
        return (time.time() - self._hover_ts) < 0.35

    @property
    def position(self):
        return self.x, self.y
