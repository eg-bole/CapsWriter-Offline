# coding: utf-8
"""
悬浮状态提示胶囊模块（Windows 分层窗口实现）

基于 Win32 UpdateLayeredWindow + PIL 2x 超采样抗锯齿渲染，
在独立消息线程中运行，与 Tkinter 完全隔离：
- WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
- 永不抢焦点、鼠标全穿透、不进任务栏 / Alt+Tab
- 隐藏时阻塞在 GetMessageW，零 CPU 占用
- 支持多显示器工作区定位与 Per-Monitor DPI 自适应
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import math
import os
import sys
import threading
import time
from enum import Enum, auto
from typing import Dict, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from . import logger


class IndicatorState(Enum):
    """胶囊状态机"""
    HIDDEN = auto()
    RECORDING_PENDING = auto()
    RECORDING = auto()
    RECOGNIZING = auto()
    POLISHING = auto()
    ERROR = auto()


# ============================================================
# Win32 常量与 64 位安全 ctypes 绑定
# ============================================================

_IS_WIN32 = sys.platform == "win32"

if _IS_WIN32:
    LRESULT = ctypes.c_ssize_t
    WPARAM = ctypes.c_size_t
    LPARAM = ctypes.c_ssize_t
    UINT_PTR = ctypes.c_size_t

    HCURSOR = wintypes.HANDLE
    HICON = wintypes.HANDLE
    HBRUSH = wintypes.HANDLE
    HMENU = wintypes.HANDLE
    HMONITOR = wintypes.HANDLE
    HBITMAP = wintypes.HANDLE
    HGDIOBJ = wintypes.HANDLE
    HDC = wintypes.HANDLE
    HWND = wintypes.HWND

    WS_POPUP = 0x80000000
    WS_EX_LAYERED = 0x00080000
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOPMOST = 0x00000008
    WS_EX_NOACTIVATE = 0x08000000
    WS_EX_TOOLWINDOW = 0x00000080

    SW_HIDE = 0
    SW_SHOWNOACTIVATE = 4

    HWND_TOPMOST = wintypes.HWND(-1)
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOACTIVATE = 0x0010
    SWP_SHOWWINDOW = 0x0040

    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_MOUSEACTIVATE = 0x0021
    WM_NCHITTEST = 0x0084
    WM_TIMER = 0x0113
    WM_APP_UPDATE = 0x8001

    MA_NOACTIVATE = 3
    HTTRANSPARENT = -1

    ULW_ALPHA = 0x00000002
    AC_SRC_OVER = 0x00
    AC_SRC_ALPHA = 0x01
    BI_RGB = 0
    DIB_RGB_COLORS = 0
    MONITOR_DEFAULTTONEAREST = 0x00000002
    MDT_EFFECTIVE_DPI = 0

    TIMER_ID_FRAME = 1
    TIMER_INTERVAL_MS = 50  # 20 FPS

    WNDPROC = ctypes.WINFUNCTYPE(
        LRESULT, HWND, wintypes.UINT, WPARAM, LPARAM
    )

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", HICON),
            ("hCursor", HCURSOR),
            ("hbrBackground", HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", HICON),
        ]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    class BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_ubyte),
            ("BlendFlags", ctypes.c_ubyte),
            ("SourceConstantAlpha", ctypes.c_ubyte),
            ("AlphaFormat", ctypes.c_ubyte),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", BITMAPINFOHEADER),
            ("bmiColors", wintypes.DWORD * 3),
        ]

    _user32 = ctypes.windll.user32
    _gdi32 = ctypes.windll.gdi32
    _kernel32 = ctypes.windll.kernel32
    try:
        _shcore = ctypes.windll.shcore
    except Exception:
        _shcore = None

    # 显式声明全部 Win32 API 签名（防止 64 位句柄/返回值截断）
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = wintypes.ATOM

    _user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    _user32.UnregisterClassW.restype = wintypes.BOOL

    _user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        HWND, HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    ]
    _user32.CreateWindowExW.restype = HWND

    _user32.DefWindowProcW.argtypes = [HWND, wintypes.UINT, WPARAM, LPARAM]
    _user32.DefWindowProcW.restype = LRESULT

    _user32.DestroyWindow.argtypes = [HWND]
    _user32.DestroyWindow.restype = wintypes.BOOL

    _user32.PostQuitMessage.argtypes = [ctypes.c_int]
    _user32.PostQuitMessage.restype = None

    _user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG), HWND, wintypes.UINT, wintypes.UINT
    ]
    _user32.GetMessageW.restype = wintypes.BOOL

    _user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.TranslateMessage.restype = wintypes.BOOL

    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.DispatchMessageW.restype = LRESULT

    _user32.PostMessageW.argtypes = [HWND, wintypes.UINT, WPARAM, LPARAM]
    _user32.PostMessageW.restype = wintypes.BOOL

    _user32.SetTimer.argtypes = [HWND, UINT_PTR, wintypes.UINT, ctypes.c_void_p]
    _user32.SetTimer.restype = UINT_PTR

    _user32.KillTimer.argtypes = [HWND, UINT_PTR]
    _user32.KillTimer.restype = wintypes.BOOL

    _user32.ShowWindow.argtypes = [HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL

    _user32.SetWindowPos.argtypes = [
        HWND, HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL

    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = HWND

    _user32.MonitorFromWindow.argtypes = [HWND, wintypes.DWORD]
    _user32.MonitorFromWindow.restype = HMONITOR

    _user32.GetMonitorInfoW.argtypes = [HMONITOR, ctypes.POINTER(MONITORINFO)]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL

    _user32.GetDC.argtypes = [HWND]
    _user32.GetDC.restype = HDC

    _user32.ReleaseDC.argtypes = [HWND, HDC]
    _user32.ReleaseDC.restype = ctypes.c_int

    _user32.UpdateLayeredWindow.argtypes = [
        HWND,
        HDC,
        ctypes.POINTER(wintypes.POINT),
        ctypes.POINTER(wintypes.SIZE),
        HDC,
        ctypes.POINTER(wintypes.POINT),
        wintypes.COLORREF,
        ctypes.POINTER(BLENDFUNCTION),
        wintypes.DWORD,
    ]
    _user32.UpdateLayeredWindow.restype = wintypes.BOOL

    _gdi32.CreateCompatibleDC.argtypes = [HDC]
    _gdi32.CreateCompatibleDC.restype = HDC

    _gdi32.DeleteDC.argtypes = [HDC]
    _gdi32.DeleteDC.restype = wintypes.BOOL

    _gdi32.CreateDIBSection.argtypes = [
        HDC,
        ctypes.POINTER(BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    _gdi32.CreateDIBSection.restype = HBITMAP

    _gdi32.SelectObject.argtypes = [HDC, HGDIOBJ]
    _gdi32.SelectObject.restype = HGDIOBJ

    _gdi32.DeleteObject.argtypes = [HGDIOBJ]
    _gdi32.DeleteObject.restype = wintypes.BOOL

    if _shcore is not None:
        try:
            _shcore.GetDpiForMonitor.argtypes = [
                HMONITOR,
                ctypes.c_int,
                ctypes.POINTER(wintypes.UINT),
                ctypes.POINTER(wintypes.UINT),
            ]
            _shcore.GetDpiForMonitor.restype = ctypes.c_long
        except Exception:
            _shcore = None


def _pil_rgba_to_premultiplied_bgra(img: Image.Image) -> bytes:
    """将 PIL RGBA 图像转换为预乘 Alpha 的 BGRA 字节流（供 UpdateLayeredWindow 使用）。"""
    arr = np.asarray(img, dtype=np.uint16)
    alpha = arr[:, :, 3:4]
    rgb_pm = (arr[:, :, :3] * alpha + 127) // 255
    bgra = np.empty_like(arr, dtype=np.uint8)
    bgra[:, :, 0] = rgb_pm[:, :, 2]
    bgra[:, :, 1] = rgb_pm[:, :, 1]
    bgra[:, :, 2] = rgb_pm[:, :, 0]
    bgra[:, :, 3] = arr[:, :, 3]
    return bgra.tobytes()


class StatusIndicator:
    """
    悬浮状态提示胶囊

    用于实时显示录音、识别、LLM 润色与连接异常等轻量状态，
    绝不抢占当前输入焦点且支持鼠标完全穿透。
    """

    RECOGNIZING_TIMEOUT_S = 15.0
    POLISHING_TIMEOUT_S = 30.0

    def __init__(
        self,
        enabled: bool = True,
        position: str = "bottom",
        margin: int = 28,
    ) -> None:
        self.enabled = bool(enabled and _IS_WIN32)
        self.position = position if position in ("bottom", "top", "bottom_right") else "bottom"
        self.margin = max(8, int(margin))

        # 状态机字段（受 _lock 保护）
        self._lock = threading.Lock()
        self._state: IndicatorState = IndicatorState.HIDDEN
        self._generation: int = 0
        self._pending_show_at: float = 0.0
        self._pending_connected: bool = True
        self._pending_mic_ready: bool = True
        self._watchdog_at: float = 0.0
        self._auto_hide_at: float = 0.0
        self._error_text: str = ""
        self._error_from_recording: bool = False
        self._role_name: str = ""
        self._preview_text: str = ""

        # 音频音量（单浮点无锁写入，渲染线程做平滑插值）
        self._audio_level: float = 0.0
        self._smoothed_level: float = 0.0

        # UI 线程与 Win32 窗口句柄
        self._thread: Optional[threading.Thread] = None
        self._ready_event = threading.Event()
        self._hwnd: Optional[int] = None
        self._class_name: str = f"CapsWriterStatusPill_{id(self)}"
        self._wndproc = None  # 必须保持引用，防止 GC 回收回调

        # 窗口显示/动画内部状态（仅 UI 线程读写）
        self._timer_active: bool = False
        self._visible: bool = False
        self._anchor_monitor: Optional[int] = None
        self._font_cache: Dict[int, ImageFont.FreeTypeFont] = {}
        self._start_mono: float = time.monotonic()

    # ------------------------------------------------------------
    # 生命周期控制
    # ------------------------------------------------------------

    def start(self) -> None:
        """启动胶囊 UI 线程"""
        if not self.enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return

        self._ready_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name="StatusPillThread",
        )
        self._thread.start()
        self._ready_event.wait(timeout=2.0)
        if self._hwnd:
            logger.info(f"悬浮状态胶囊已启动 (position={self.position}, margin={self.margin})")
        else:
            logger.warning("悬浮状态胶囊窗口初始化失败，已降级为禁用")
            self.enabled = False

    def stop(self) -> None:
        """停止胶囊 UI 线程并销毁窗口"""
        if not self.enabled:
            return
        hwnd = self._hwnd
        if hwnd and _IS_WIN32:
            try:
                _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception as e:
                logger.debug(f"关闭悬浮状态胶囊失败: {e}")
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._hwnd = None
        self._thread = None

    # ------------------------------------------------------------
    # 外部业务状态钩子（线程安全、非阻塞）
    # ------------------------------------------------------------

    def on_recording_start(
        self,
        connected: bool = True,
        delay: float = 0.25,
        mic_ready: bool = True,
    ) -> None:
        """快捷键按下，开始录音（可配置延迟显示以避免短按闪烁）"""
        if not self.enabled:
            return
        now = time.monotonic()
        with self._lock:
            self._generation += 1
            self._audio_level = 0.0
            self._smoothed_level = 0.0
            self._anchor_monitor = None
            self._watchdog_at = 0.0
            self._auto_hide_at = 0.0
            self._role_name = ""
            self._preview_text = ""
            self._error_from_recording = False

            if delay <= 0:
                if not connected:
                    self._state = IndicatorState.ERROR
                    self._error_text = "未连接服务"
                    self._error_from_recording = True
                elif not mic_ready:
                    self._state = IndicatorState.ERROR
                    self._error_text = "麦克风未就绪，重连中"
                    self._error_from_recording = True
                else:
                    self._state = IndicatorState.RECORDING
                    self._error_text = ""
            else:
                self._state = IndicatorState.RECORDING_PENDING
                self._pending_show_at = now + float(delay)
                self._pending_connected = bool(connected)
                self._pending_mic_ready = bool(mic_ready)
                self._error_text = ""
        self._notify_ui()

    def on_recording_cancel(self) -> None:
        """短按取消录音"""
        if not self.enabled:
            return
        changed = False
        with self._lock:
            if self._state in (IndicatorState.RECORDING_PENDING, IndicatorState.RECORDING) or (
                self._state == IndicatorState.ERROR and self._error_from_recording
            ):
                self._state = IndicatorState.HIDDEN
                self._error_from_recording = False
                self._watchdog_at = 0.0
                self._auto_hide_at = 0.0
                self._anchor_monitor = None
                self._audio_level = 0.0
                self._preview_text = ""
                changed = True
        if changed:
            self._notify_ui()

    def on_recording_finish(self, connected: bool = True, mic_ready: bool = True) -> None:
        """松开按键，录音结束，进入等待识别阶段"""
        if not self.enabled:
            return
        now = time.monotonic()
        changed = False
        with self._lock:
            if self._state in (IndicatorState.RECORDING_PENDING, IndicatorState.RECORDING) or (
                self._state == IndicatorState.ERROR and self._error_from_recording
            ):
                self._audio_level = 0.0
                self._error_from_recording = False
                if not connected:
                    self._state = IndicatorState.ERROR
                    self._error_text = "未连接服务"
                    self._auto_hide_at = now + 2.2
                    self._watchdog_at = 0.0
                elif not mic_ready:
                    self._state = IndicatorState.ERROR
                    self._error_text = "麦克风未就绪，重连中"
                    self._auto_hide_at = now + 2.5
                    self._watchdog_at = 0.0
                else:
                    self._state = IndicatorState.RECOGNIZING
                    self._watchdog_at = now + self.RECOGNIZING_TIMEOUT_S
                    self._auto_hide_at = 0.0
                    self._error_text = ""
                changed = True
        if changed:
            self._notify_ui()

    def on_polishing_start(self, role_name: str = "") -> None:
        """进入 LLM 润色阶段（不覆盖已开启的新一轮录音）"""
        if not self.enabled:
            return
        now = time.monotonic()
        changed = False
        with self._lock:
            if self._state in (IndicatorState.RECOGNIZING, IndicatorState.HIDDEN):
                self._state = IndicatorState.POLISHING
                clean_role = (role_name or "").strip()
                self._role_name = "" if clean_role in ("", "默认") else clean_role
                self._preview_text = ""
                self._watchdog_at = now + self.POLISHING_TIMEOUT_S
                self._auto_hide_at = 0.0
                changed = True
        if changed:
            self._notify_ui()

    def on_done(self) -> None:
        """输出完成/开始上屏，立即隐藏（绝不误清 ERROR 或新一轮录音）"""
        if not self.enabled:
            return
        changed = False
        with self._lock:
            if self._state in (IndicatorState.RECOGNIZING, IndicatorState.POLISHING):
                self._state = IndicatorState.HIDDEN
                self._watchdog_at = 0.0
                self._role_name = ""
                self._preview_text = ""
                self._anchor_monitor = None
                changed = True
        if changed:
            self._notify_ui()

    def on_error(self, message: str, duration: float = 2.2) -> None:
        """显示短暂错误胶囊（不覆盖正在进行的录音）"""
        if not self.enabled:
            return
        now = time.monotonic()
        changed = False
        with self._lock:
            if self._state not in (IndicatorState.RECORDING_PENDING, IndicatorState.RECORDING):
                self._state = IndicatorState.ERROR
                self._error_text = (message or "出错了").strip()
                self._auto_hide_at = now + max(0.5, float(duration))
                self._watchdog_at = 0.0
                self._preview_text = ""
                self._error_from_recording = False
                changed = True
        if changed:
            self._notify_ui()

    def on_disconnected(self) -> None:
        """服务端断开连接：仅在交互过程中提示，空闲后台重连不打扰"""
        if not self.enabled:
            return
        now = time.monotonic()
        changed = False
        with self._lock:
            if self._state in (IndicatorState.RECORDING, IndicatorState.RECOGNIZING):
                self._state = IndicatorState.ERROR
                self._error_text = "服务已断连"
                self._auto_hide_at = now + 2.5
                self._watchdog_at = 0.0
                self._preview_text = ""
                self._error_from_recording = False
                self._audio_level = 0.0
                changed = True
            elif self._state == IndicatorState.RECORDING_PENDING:
                self._pending_connected = False
        if changed:
            self._notify_ui()

    def update_preview(self, text: str) -> None:
        """更新录音/识别过程中的伪流式预览字幕（单行尾部滚动）。"""
        if not self.enabled:
            return
        cleaned = " ".join((text or "").replace("\r", " ").replace("\n", " ").split()).strip()
        if not cleaned:
            return
        changed = False
        with self._lock:
            if self._state in (
                IndicatorState.RECORDING_PENDING,
                IndicatorState.RECORDING,
                IndicatorState.RECOGNIZING,
            ):
                if cleaned != self._preview_text:
                    self._preview_text = cleaned
                    changed = True
        if changed:
            self._notify_ui()

    def update_audio_level(self, rms: float) -> None:
        """更新录音音量 RMS（由音频采集回调调用，极轻量）"""
        if not self.enabled:
            return
        try:
            level = min(1.0, max(0.0, float(rms) * 18.0))
            self._audio_level = level
        except Exception:
            pass

    def _notify_ui(self) -> None:
        """跨线程投递状态刷新消息"""
        hwnd = self._hwnd
        if hwnd and _IS_WIN32:
            try:
                _user32.PostMessageW(hwnd, WM_APP_UPDATE, 0, 0)
            except Exception:
                pass

    # ------------------------------------------------------------
    # Win32 消息循环与窗口过程
    # ------------------------------------------------------------

    def _run_loop(self) -> None:
        """UI 线程主函数"""
        try:
            hinst = _kernel32.GetModuleHandleW(None)
            self._wndproc = WNDPROC(self._wnd_proc)

            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.style = 0
            wc.lpfnWndProc = self._wndproc
            wc.cbClsExtra = 0
            wc.cbWndExtra = 0
            wc.hInstance = hinst
            wc.hIcon = None
            wc.hCursor = None
            wc.hbrBackground = None
            wc.lpszMenuName = None
            wc.lpszClassName = self._class_name
            wc.hIconSm = None

            atom = _user32.RegisterClassExW(ctypes.byref(wc))
            if not atom:
                logger.warning("RegisterClassExW 注册胶囊窗口类失败")
                self._ready_event.set()
                return

            ex_style = (
                WS_EX_LAYERED
                | WS_EX_TRANSPARENT
                | WS_EX_TOPMOST
                | WS_EX_NOACTIVATE
                | WS_EX_TOOLWINDOW
            )
            hwnd = _user32.CreateWindowExW(
                ex_style,
                self._class_name,
                "CapsWriterStatusPill",
                WS_POPUP,
                0, 0, 10, 10,
                None,
                None,
                hinst,
                None,
            )
            if not hwnd:
                logger.warning("CreateWindowExW 创建胶囊窗口失败")
                _user32.UnregisterClassW(self._class_name, hinst)
                self._ready_event.set()
                return

            self._hwnd = hwnd
            self._ready_event.set()

            msg = wintypes.MSG()
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))

            try:
                _user32.UnregisterClassW(self._class_name, hinst)
            except Exception:
                pass
        except Exception as e:
            logger.warning(f"悬浮状态胶囊线程异常退出: {e}", exc_info=True)
            self._ready_event.set()

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        """Win32 窗口消息处理"""
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_NCHITTEST:
            return HTTRANSPARENT
        if msg == WM_APP_UPDATE:
            self._on_tick_or_update()
            return 0
        if msg == WM_TIMER:
            if wparam == TIMER_ID_FRAME:
                self._on_tick_or_update()
            return 0
        if msg == WM_CLOSE:
            self._stop_timer()
            _user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            self._stop_timer()
            _user32.PostQuitMessage(0)
            return 0
        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _start_timer(self) -> None:
        if not self._timer_active and self._hwnd:
            _user32.SetTimer(self._hwnd, TIMER_ID_FRAME, TIMER_INTERVAL_MS, None)
            self._timer_active = True

    def _stop_timer(self) -> None:
        if self._timer_active and self._hwnd:
            _user32.KillTimer(self._hwnd, TIMER_ID_FRAME)
            self._timer_active = False

    def _hide_window(self) -> None:
        if self._visible and self._hwnd:
            _user32.ShowWindow(self._hwnd, SW_HIDE)
            self._visible = False

    def _on_tick_or_update(self) -> None:
        """在 UI 线程推进状态机（超时、延迟显示）并渲染当前帧"""
        now = time.monotonic()
        snapshot = None

        with self._lock:
            # 1. 延迟显示期检查
            if self._state == IndicatorState.RECORDING_PENDING and now >= self._pending_show_at:
                if not self._pending_connected:
                    self._state = IndicatorState.ERROR
                    self._error_text = "未连接服务"
                    self._error_from_recording = True
                elif not self._pending_mic_ready:
                    self._state = IndicatorState.ERROR
                    self._error_text = "麦克风未就绪，重连中"
                    self._error_from_recording = True
                else:
                    self._state = IndicatorState.RECORDING
                    self._error_text = ""

            # 2. 错误自动隐藏检查
            elif self._state == IndicatorState.ERROR and not self._error_from_recording:
                if self._auto_hide_at > 0 and now >= self._auto_hide_at:
                    self._state = IndicatorState.HIDDEN
                    self._auto_hide_at = 0.0
                    self._anchor_monitor = None

            # 3. 识别/润色看门狗超时检查
            elif self._state in (IndicatorState.RECOGNIZING, IndicatorState.POLISHING):
                if self._watchdog_at > 0 and now >= self._watchdog_at:
                    timeout_msg = "识别超时" if self._state == IndicatorState.RECOGNIZING else "润色超时"
                    self._state = IndicatorState.ERROR
                    self._error_text = timeout_msg
                    self._auto_hide_at = now + 2.2
                    self._watchdog_at = 0.0
                    self._error_from_recording = False

            cur_state = self._state
            if cur_state == IndicatorState.RECORDING_PENDING:
                # 尚未到达延迟显示时间：先隐藏旧窗口并保持定时器以等待触发
                snapshot = (cur_state, "", "", "", self._audio_level)
            elif cur_state == IndicatorState.HIDDEN:
                snapshot = (cur_state, "", "", "", 0.0)
            else:
                snapshot = (cur_state, self._role_name, self._error_text, self._preview_text, self._audio_level)

        state_val, role_name, error_text, preview_text, raw_level = snapshot

        if state_val == IndicatorState.HIDDEN:
            self._stop_timer()
            self._hide_window()
            return

        if state_val == IndicatorState.RECORDING_PENDING:
            self._hide_window()
            self._start_timer()
            return

        # 平滑音频电平
        if raw_level > self._smoothed_level:
            self._smoothed_level = self._smoothed_level * 0.35 + raw_level * 0.65
        else:
            self._smoothed_level = self._smoothed_level * 0.72 + raw_level * 0.28

        self._start_timer()
        self._render_and_present(state_val, role_name, error_text, self._smoothed_level, now, preview_text=preview_text)

    # ------------------------------------------------------------
    # 显示器定位、DPI 获取与 2x 超采样绘制
    # ------------------------------------------------------------

    def _get_monitor_rect_and_scale(self) -> Tuple[Tuple[int, int, int, int], float]:
        """获取当前会话锁定显示器（或前台窗口所在显示器）的工作区与 DPI 缩放比。"""
        hmon = self._anchor_monitor
        if not hmon:
            fg = _user32.GetForegroundWindow()
            hmon = _user32.MonitorFromWindow(fg, MONITOR_DEFAULTTONEAREST)
            if hmon:
                self._anchor_monitor = hmon

        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if hmon and _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            work = (mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom)
        else:
            sw = _user32.GetSystemMetrics(0) or 1920
            sh = _user32.GetSystemMetrics(1) or 1080
            work = (0, 0, sw, sh)

        scale = 1.0
        if hmon and _shcore is not None:
            try:
                dpi_x = wintypes.UINT(96)
                dpi_y = wintypes.UINT(96)
                if _shcore.GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0:
                    if dpi_x.value > 0:
                        scale = dpi_x.value / 96.0
            except Exception:
                pass
        return work, max(1.0, min(scale, 3.0))

    def _get_font(self, pixel_size: int) -> ImageFont.FreeTypeFont:
        """按字体像素大小缓存加载微软雅黑"""
        cached = self._font_cache.get(pixel_size)
        if cached is not None:
            return cached

        font_paths = (
            r"C:\Windows\Fonts\msyhbd.ttc",
            r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\segoeui.ttf",
        )
        font_obj = None
        for path in font_paths:
            if os.path.exists(path):
                try:
                    font_obj = ImageFont.truetype(path, pixel_size)
                    break
                except Exception:
                    continue
        if font_obj is None:
            font_obj = ImageFont.load_default()
        self._font_cache[pixel_size] = font_obj
        return font_obj

    @staticmethod
    def _truncate_preview_tail(
        d_draw: ImageDraw.ImageDraw,
        text: str,
        font: ImageFont.FreeTypeFont,
        max_width: int,
    ) -> str:
        """从左截断预览文本，优先保留最新说出的尾部文字并加省略号。"""
        if not text or max_width <= 0:
            return ""
        if d_draw.textbbox((0, 0), text, font=font)[2] <= max_width:
            return text
        ellipsis = "…"
        lo, hi = 1, len(text)
        best = ellipsis
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = ellipsis + text[-mid:]
            w = d_draw.textbbox((0, 0), cand, font=font)[2]
            if w <= max_width:
                best = cand
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    def _build_pill_image(
        self,
        state: IndicatorState,
        role_name: str,
        error_text: str,
        level: float,
        scale: float,
        now: float,
        preview_text: str = "",
        max_preview_width_px: int = 460,
    ) -> Image.Image:
        """使用 2x 超采样绘制抗锯齿半透明胶囊图像"""
        ss = 2
        s = scale * ss

        # 确定显示文本与主题色
        if state == IndicatorState.RECORDING:
            label = "录音中"
            border_color = (255, 255, 255, 42)
        elif state == IndicatorState.RECOGNIZING:
            label = "识别中"
            border_color = (56, 189, 248, 85)
        elif state == IndicatorState.POLISHING:
            label = f"润色中 · {role_name}" if role_name else "润色中"
            border_color = (251, 191, 36, 90)
        else:
            label = error_text or "未连接服务"
            border_color = (239, 68, 68, 130)

        font_px = max(12, int(round(13.5 * s)))
        font = self._get_font(font_px)

        # 测量主标签文字宽高
        dummy = Image.new("RGBA", (1, 1))
        d_draw = ImageDraw.Draw(dummy)
        bbox = d_draw.textbbox((0, 0), label, font=font)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]

        # 伪流式预览字幕（仅录音中/识别中展示）
        preview_display = ""
        preview_bbox = (0, 0, 0, 0)
        preview_w = 0
        preview_h = 0
        show_preview = (
            bool(preview_text)
            and state in (IndicatorState.RECORDING, IndicatorState.RECOGNIZING)
        )
        preview_font = None
        if show_preview:
            preview_font = self._get_font(max(11, int(round(12.5 * s))))
            max_pw = max(int(round(120 * s)), int(round(max_preview_width_px * s)))
            preview_display = self._truncate_preview_tail(d_draw, preview_text, preview_font, max_pw)
            if preview_display:
                preview_bbox = d_draw.textbbox((0, 0), preview_display, font=preview_font)
                preview_w = preview_bbox[2] - preview_bbox[0]
                preview_h = preview_bbox[3] - preview_bbox[1]
            else:
                show_preview = False

        pad_x = int(round(16 * s))
        icon_size = int(round(14 * s))
        icon_gap = int(round(9 * s))
        bars_w = int(round(24 * s)) if state == IndicatorState.RECORDING else 0
        bars_gap = int(round(10 * s)) if state == IndicatorState.RECORDING else 0
        div_gap = int(round(11 * s)) if show_preview else 0
        div_w = max(1, int(round(1.0 * s))) if show_preview else 0
        preview_total_w = (div_gap + div_w + div_gap + preview_w) if show_preview else 0

        pill_w = pad_x * 2 + icon_size + icon_gap + text_w + bars_gap + bars_w + preview_total_w
        content_h = max(text_h, preview_h)
        pill_h = max(int(round(36 * s)), content_h + int(round(16 * s)))
        shadow_pad = int(round(8 * s))

        canvas_w = pill_w + shadow_pad * 2
        canvas_h = pill_h + shadow_pad * 2
        img = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        x0 = shadow_pad
        y0 = shadow_pad
        x1 = x0 + pill_w
        y1 = y0 + pill_h
        radius = pill_h // 2

        # 1. 柔和双层阴影
        draw.rounded_rectangle(
            [x0 - int(2 * s), y0 + int(1 * s), x1 + int(2 * s), y1 + int(4 * s)],
            radius=radius + int(2 * s),
            fill=(0, 0, 0, 32),
        )
        draw.rounded_rectangle(
            [x0, y0 + int(1 * s), x1, y1 + int(2 * s)],
            radius=radius,
            fill=(0, 0, 0, 56),
        )

        # 2. 胶囊本体与高光描边
        bg_color = (34, 18, 22, 232) if state == IndicatorState.ERROR else (22, 22, 27, 232)
        draw.rounded_rectangle(
            [x0, y0, x1, y1],
            radius=radius,
            fill=bg_color,
            outline=border_color,
            width=max(1, int(round(1.0 * s))),
        )

        # 3. 左侧矢量状态图标
        cx = x0 + pad_x + icon_size / 2.0
        cy = (y0 + y1) / 2.0
        t = now - self._start_mono

        if state == IndicatorState.RECORDING:
            pulse = 0.5 + 0.5 * math.sin(t * 5.0)
            halo_r = (4.8 + 2.4 * pulse) * s
            halo_alpha = int(55 + 65 * (1.0 - pulse))
            draw.ellipse(
                [cx - halo_r, cy - halo_r, cx + halo_r, cy + halo_r],
                fill=(255, 69, 58, halo_alpha),
            )
            dot_r = 4.2 * s
            draw.ellipse(
                [cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r],
                fill=(255, 69, 58, 255),
            )

        elif state in (IndicatorState.RECOGNIZING, IndicatorState.POLISHING):
            ring_color = (56, 189, 248, 255) if state == IndicatorState.RECOGNIZING else (251, 191, 36, 255)
            track_color = (56, 189, 248, 55) if state == IndicatorState.RECOGNIZING else (251, 191, 36, 55)
            r = 5.4 * s
            stroke = max(2, int(round(2.1 * s)))
            box = [cx - r, cy - r, cx + r, cy + r]
            draw.ellipse(box, outline=track_color, width=stroke)
            start_deg = (t * 320.0) % 360.0
            draw.arc(box, start=start_deg, end=start_deg + 115.0, fill=ring_color, width=stroke)

        else:  # ERROR
            badge_r = 6.2 * s
            draw.ellipse(
                [cx - badge_r, cy - badge_r, cx + badge_r, cy + badge_r],
                fill=(239, 68, 68, 255),
            )
            d = 2.6 * s
            w_line = max(2, int(round(1.6 * s)))
            draw.line([cx - d, cy - d, cx + d, cy + d], fill=(255, 255, 255, 255), width=w_line)
            draw.line([cx - d, cy + d, cx + d, cy - d], fill=(255, 255, 255, 255), width=w_line)

        # 4. 文本
        text_x = x0 + pad_x + icon_size + icon_gap - bbox[0]
        text_y = cy - text_h / 2.0 - bbox[1]
        text_color = (254, 226, 226, 255) if state == IndicatorState.ERROR else (244, 244, 247, 255)
        draw.text((text_x, text_y), label, font=font, fill=text_color)

        # 5. 录音中右侧迷你声波条（4 根）
        if state == IndicatorState.RECORDING:
            bars_x0 = x0 + pad_x + icon_size + icon_gap + text_w + bars_gap
            bar_w = max(2, int(round(2.6 * s)))
            bar_gap = int(round(3.6 * s))
            min_h = 4.0 * s
            max_h = 14.0 * s
            weights = (0.55, 1.0, 0.85, 0.45)
            for idx, w_mul in enumerate(weights):
                wave = 0.25 + 0.75 * abs(math.sin(t * 7.5 + idx * 0.9))
                energy = min(1.0, level * w_mul * 1.15 + 0.12 * wave)
                bh = min_h + (max_h - min_h) * energy
                bx = bars_x0 + idx * (bar_w + bar_gap)
                by0 = cy - bh / 2.0
                by1 = cy + bh / 2.0
                draw.rounded_rectangle(
                    [bx, by0, bx + bar_w, by1],
                    radius=bar_w / 2.0,
                    fill=(255, 105, 97, 235),
                )

        # 6. 右侧伪流式实时预览字幕
        if show_preview and preview_font is not None:
            div_x = x0 + pad_x + icon_size + icon_gap + text_w + bars_gap + bars_w + div_gap
            div_h = int(round(15 * s))
            draw.line(
                [div_x, cy - div_h / 2.0, div_x, cy + div_h / 2.0],
                fill=(255, 255, 255, 52),
                width=div_w,
            )
            px = div_x + div_w + div_gap - preview_bbox[0]
            py = cy - preview_h / 2.0 - preview_bbox[1]
            draw.text((px, py), preview_display, font=preview_font, fill=(214, 219, 228, 240))

        target_w = max(1, canvas_w // ss)
        target_h = max(1, canvas_h // ss)
        return img.resize((target_w, target_h), Image.Resampling.LANCZOS)

    def _render_and_present(
        self,
        state: IndicatorState,
        role_name: str,
        error_text: str,
        level: float,
        now: float,
        preview_text: str = "",
    ) -> None:
        """渲染图像并通过 UpdateLayeredWindow 呈现到屏幕"""
        hwnd = self._hwnd
        if not hwnd:
            return

        work_rect, scale = self._get_monitor_rect_and_scale()
        left, top, right, bottom = work_rect
        work_logical_w = max(320.0, (right - left) / scale)
        max_preview_logical = int(min(540.0, max(180.0, work_logical_w * 0.48)))
        img = self._build_pill_image(
            state,
            role_name,
            error_text,
            level,
            scale,
            now,
            preview_text=preview_text,
            max_preview_width_px=max_preview_logical,
        )
        w, h = img.size

        margin_px = int(round(self.margin * scale))
        shadow_pad_px = int(round(8 * scale))

        if self.position == "top":
            x = left + (right - left - w) // 2
            y = top + margin_px - shadow_pad_px
        elif self.position == "bottom_right":
            x = right - w - margin_px + shadow_pad_px
            y = bottom - h - margin_px + shadow_pad_px
        else:  # 'bottom'
            x = left + (right - left - w) // 2
            y = bottom - h - margin_px + shadow_pad_px

        # 夹紧确保不出工作区
        x = max(left, min(x, right - w))
        y = max(top, min(y, bottom - h))

        bgra_bytes = _pil_rgba_to_premultiplied_bgra(img)

        hdc_screen = _user32.GetDC(None)
        if not hdc_screen:
            return

        hdc_mem = None
        hbitmap = None
        old_obj = None
        try:
            hdc_mem = _gdi32.CreateCompatibleDC(hdc_screen)
            if not hdc_mem:
                return

            bmi = BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = w
            bmi.bmiHeader.biHeight = -h  # top-down DIB
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = BI_RGB

            bits_ptr = ctypes.c_void_p()
            hbitmap = _gdi32.CreateDIBSection(
                hdc_mem, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0
            )
            if not hbitmap or not bits_ptr.value:
                return

            ctypes.memmove(bits_ptr.value, bgra_bytes, len(bgra_bytes))
            old_obj = _gdi32.SelectObject(hdc_mem, hbitmap)

            pt_dst = wintypes.POINT(int(x), int(y))
            sz_wnd = wintypes.SIZE(int(w), int(h))
            pt_src = wintypes.POINT(0, 0)
            blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)

            _user32.UpdateLayeredWindow(
                hwnd,
                hdc_screen,
                ctypes.byref(pt_dst),
                ctypes.byref(sz_wnd),
                hdc_mem,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                ULW_ALPHA,
            )

            if not self._visible:
                _user32.SetWindowPos(
                    hwnd,
                    HWND_TOPMOST,
                    0, 0, 0, 0,
                    SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_NOMOVE | SWP_NOSIZE,
                )
                self._visible = True
        except Exception as e:
            logger.debug(f"悬浮状态胶囊渲染失败: {e}")
        finally:
            if hdc_mem and old_obj:
                _gdi32.SelectObject(hdc_mem, old_obj)
            if hbitmap:
                _gdi32.DeleteObject(hbitmap)
            if hdc_mem:
                _gdi32.DeleteDC(hdc_mem)
            _user32.ReleaseDC(None, hdc_screen)


# ============================================================
# 本地可视化演示入口
# ============================================================

if __name__ == "__main__":
    indicator = StatusIndicator(enabled=True, position="bottom", margin=28)
    indicator.start()

    try:
        print("1) 模拟短按取消（0.12s < 0.25s 延迟，不应闪烁）")
        indicator.on_recording_start(connected=True, delay=0.25)
        time.sleep(0.12)
        indicator.on_recording_cancel()
        time.sleep(0.4)

        print("2) 模拟长按录音 + 音量起伏 (2.0s)")
        indicator.on_recording_start(connected=True, delay=0.25)
        for i in range(40):
            indicator.update_audio_level(0.015 + 0.03 * abs(math.sin(i * 0.35)))
            time.sleep(0.05)

        print("3) 模拟识别中 (1.0s)")
        indicator.on_recording_finish(connected=True)
        time.sleep(1.0)

        print("4) 模拟润色中 · 默认 (1.2s)")
        indicator.on_polishing_start("")
        time.sleep(1.2)

        print("5) 模拟出字消失")
        indicator.on_done()
        time.sleep(0.6)

        print("6) 模拟断连报错 (2.0s)")
        indicator.on_recording_start(connected=False, delay=0.0)
        time.sleep(0.8)
        indicator.on_recording_finish(connected=False)
        time.sleep(2.4)
    finally:
        indicator.stop()
        print("演示结束")
