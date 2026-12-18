# coding: utf-8
"""
屏幕上下文采集模块（Windows）

采用三层采集策略，在用户按住快捷键说话期间异步执行，避免阻塞上屏：
1. Win32 活动窗口元数据（进程名 + 窗口标题）
2. Windows UI Automation（UIA）读取当前焦点输入框文本（同时检测密码框）
3. RapidOCR（PP-OCRv4，活动窗口裁剪 + 长边 <= 1280 + 关闭方向分类）补齐屏幕可见文字
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import re
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from typing import Iterable, Optional, Set, Tuple

from . import logger

# 将独立的 extra_libs 目录加入 sys.path（避免污染 internal/）
_BASE_DIR = Path(__file__).resolve().parents[3]
_EXTRA_LIBS = _BASE_DIR / "extra_libs"
if _EXTRA_LIBS.is_dir():
    _extra_str = str(_EXTRA_LIBS)
    if _extra_str not in sys.path:
        sys.path.insert(0, _extra_str)


def _ensure_numpy_core_compat() -> None:
    """PyInstaller 裁剪后的 NumPy 2.x 可能缺少 numpy.core.multiarray 兼容层，按需映射到 numpy._core。"""
    try:
        import numpy.core.multiarray  # noqa: F401
        return
    except ModuleNotFoundError:
        pass
    try:
        import numpy  # type: ignore
        import numpy._core as _core  # type: ignore
        import numpy._core.multiarray as _multiarray  # type: ignore
        sys.modules.setdefault("numpy.core", _core)
        sys.modules.setdefault("numpy.core.multiarray", _multiarray)
        for sub in ("umath", "numeric", "fromnumeric", "_multiarray_umath", "overrides", "numerictypes"):
            try:
                mod = __import__(f"numpy._core.{sub}", fromlist=[sub])
                sys.modules.setdefault(f"numpy.core.{sub}", mod)
            except Exception:
                pass
        if not hasattr(numpy, "core"):
            numpy.core = _core
    except Exception as e:
        logger.debug(f"[屏幕上下文] numpy.core 兼容映射跳过: {e}")

DEFAULT_BLACKLIST_APPS: Set[str] = {
    "keepass.exe",
    "keepassxc.exe",
    "1password.exe",
    "bitwarden.exe",
    "enpass.exe",
    "lastpass.exe",
    "credentialuibroker.exe",
    "consent.exe",
    "mstsc.exe",  # 可按需从角色配置中移除
}

_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WHITESPACE_RE = re.compile(r"[ \t\r\f\v]+")


def _get_foreground_window_info() -> Tuple[int, str, str]:
    """快速获取当前前台窗口的 (hwnd, process_name, title)。耗时 < 1ms。"""
    if sys.platform != "win32":
        return 0, "", ""
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow())
        if not hwnd:
            return 0, "", ""

        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name = ""
        if pid.value:
            kernel32 = ctypes.windll.kernel32
            hproc = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
            if hproc:
                try:
                    size = wintypes.DWORD(1024)
                    pbuf = ctypes.create_unicode_buffer(size.value)
                    if kernel32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(size)):
                        proc_name = os.path.basename(pbuf.value)
                finally:
                    kernel32.CloseHandle(hproc)
        return hwnd, proc_name, title
    except Exception as e:
        logger.debug(f"[屏幕上下文] 获取前台窗口信息失败: {e}")
        return 0, "", ""


def _get_window_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """获取窗口可见边界 (left, top, right, bottom)，优先 DWM 去除透明阴影。"""
    try:
        rect = wintypes.RECT()
        dwmapi = ctypes.windll.dwmapi
        hr = dwmapi.DwmGetWindowAttribute(
            hwnd,
            _DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr != 0:
            ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        if w < 50 or h < 50:
            return None
        return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    except Exception as e:
        logger.debug(f"[屏幕上下文] 获取窗口矩形失败: {e}")
        return None


def _clean_text(text: str, max_chars: int) -> str:
    if not text:
        return ""
    lines = []
    for raw in text.splitlines():
        s = _WHITESPACE_RE.sub(" ", raw).strip()
        if s:
            lines.append(s)
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        joined = joined[:max_chars]
    return joined


def _read_uia_focus(max_chars: int = 800) -> Tuple[str, bool]:
    """
    通过 UI Automation 读取当前焦点控件文本。
    返回 (text, is_password)。
    """
    try:
        import uiautomation as auto  # type: ignore
    except Exception as e:
        logger.debug(f"[屏幕上下文] uiautomation 不可用: {e}")
        return "", False

    try:
        auto.SetGlobalSearchTimeout(0.3)
        with auto.UIAutomationInitializerInThread():
            ctrl = auto.GetFocusedControl()
            if ctrl is None:
                return "", False
            try:
                if bool(ctrl.IsPassword):
                    return "", True
            except Exception:
                pass

            # 1. 优先 TextPattern（多行编辑器、部分浏览器/IDE）
            try:
                tp = ctrl.GetTextPattern()
                if tp is not None:
                    doc_range = tp.DocumentRange
                    if doc_range is not None:
                        txt = doc_range.GetText(max_chars * 2) or ""
                        txt = txt.strip()
                        if txt:
                            return _clean_text(txt[-max_chars:], max_chars), False
            except Exception:
                pass

            # 2. ValuePattern（普通输入框、搜索框）
            try:
                vp = ctrl.GetValuePattern()
                if vp is not None:
                    val = (vp.Value or "").strip()
                    if val:
                        return _clean_text(val[-max_chars:], max_chars), False
            except Exception:
                pass

            return "", False
    except Exception as e:
        logger.debug(f"[屏幕上下文] UIA 读取失败: {e}")
        return "", False


class _BITMAPINFOHEADER(ctypes.Structure):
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


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


def _grab_rect_bgr_gdi(left: int, top: int, width: int, height: int):
    """使用纯 Win32 GDI (BitBlt + GetDIBits) 截取屏幕区域，不依赖 PIL.ImageGrab。"""
    import numpy as np  # type: ignore

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.BitBlt.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
    ]
    gdi32.BitBlt.restype = wintypes.BOOL
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
        ctypes.c_void_p, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL

    SRCCOPY = 0x00CC0020
    CAPTUREBLT = 0x40000000
    BI_RGB = 0
    DIB_RGB_COLORS = 0

    hdc_screen = user32.GetDC(None)
    if not hdc_screen:
        return None
    hdc_mem = None
    hbm = None
    old_obj = None
    try:
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            return None
        hbm = gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
        if not hbm:
            return None
        old_obj = gdi32.SelectObject(hdc_mem, hbm)
        ok = gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_screen, left, top, SRCCOPY | CAPTUREBLT)
        if not ok:
            ok = gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_screen, left, top, SRCCOPY)
        if not ok:
            return None

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        buf = np.empty((height, width, 4), dtype=np.uint8)
        lines = gdi32.GetDIBits(
            hdc_mem, hbm, 0, height,
            buf.ctypes.data_as(ctypes.c_void_p),
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
        )
        if lines <= 0:
            return None
        return np.ascontiguousarray(buf[:, :, :3])
    finally:
        if hdc_mem and old_obj:
            gdi32.SelectObject(hdc_mem, old_obj)
        if hbm:
            gdi32.DeleteObject(hbm)
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(None, hdc_screen)


def _capture_window_bgr(hwnd: int, max_side: int = 1280):
    """截取活动窗口并缩放到长边 <= max_side，返回 BGR numpy 数组。"""
    _ensure_numpy_core_compat()
    import cv2  # type: ignore

    bbox = _get_window_rect(hwnd)
    if bbox is None:
        return None
    left, top, right, bottom = bbox
    width = right - left
    height = bottom - top
    bgr = _grab_rect_bgr_gdi(left, top, width, height)
    if bgr is None or bgr.ndim != 3 or bgr.shape[0] < 32 or bgr.shape[1] < 32:
        return None
    h, w = bgr.shape[:2]
    longest = max(h, w)
    if longest > max_side > 0:
        scale = max_side / float(longest)
        new_w = max(1, int(round(w * scale)))
        new_h = max(1, int(round(h * scale)))
        bgr = cv2.resize(bgr, (new_w, new_h), interpolation=cv2.INTER_AREA)
    return bgr


class ScreenContextManager:
    """管理屏幕上下文的异步采集、OCR 引擎懒加载与会话防串台。"""

    def __init__(self, max_side: int = 1280, min_uia_chars_skip_ocr: int = 200):
        self.max_side = max_side
        self.min_uia_chars_skip_ocr = min_uia_chars_skip_ocr
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="screen-ctx")
        self._lock = threading.Lock()
        self._ocr_engine = None
        self._ocr_init_failed = False

        self._session_id: Optional[float] = None
        self._timer: Optional[threading.Timer] = None
        self._future: Optional[Future] = None
        self._meta: Tuple[int, str, str] = (0, "", "")
        self._blocked: bool = False
        self._capture_params: Tuple[int, str, str] = (0, "", "")

    def _get_ocr_engine(self):
        if self._ocr_init_failed:
            return None
        if self._ocr_engine is not None:
            return self._ocr_engine
        try:
            _ensure_numpy_core_compat()
            import onnxruntime as ort  # type: ignore
            import rapidocr_onnxruntime.utils as ru  # type: ignore
            from rapidocr_onnxruntime import RapidOCR  # type: ignore

            t0 = time.perf_counter()
            avail = set(ort.get_available_providers())
            use_dml = "DmlExecutionProvider" in avail

            if use_dml:
                def _dml_ort_init(sess_self, config):
                    sess_opt = ru.SessionOptions()
                    sess_opt.log_severity_level = 4
                    sess_opt.enable_cpu_mem_arena = False
                    sess_opt.graph_optimization_level = ru.GraphOptimizationLevel.ORT_ENABLE_ALL
                    sess_self._verify_model(config["model_path"])
                    eps = [
                        ("DmlExecutionProvider", {"device_id": 0}),
                        ("CPUExecutionProvider", {"arena_extend_strategy": "kSameAsRequested"}),
                    ]
                    try:
                        sess_self.session = ru.InferenceSession(
                            config["model_path"], sess_options=sess_opt, providers=eps
                        )
                    except Exception:
                        sess_self.session = ru.InferenceSession(
                            config["model_path"],
                            sess_options=sess_opt,
                            providers=[("CPUExecutionProvider", {"arena_extend_strategy": "kSameAsRequested"})],
                        )

                ru.OrtInferSession.__init__ = _dml_ort_init

            try:
                self._ocr_engine = RapidOCR(use_det=True, use_cls=False, use_rec=True)
            except TypeError:
                self._ocr_engine = RapidOCR(use_angle_cls=False)
            cost = (time.perf_counter() - t0) * 1000
            backend = "DirectML(GPU)" if use_dml else "CPU"
            logger.info(f"[屏幕上下文] RapidOCR 引擎初始化完成 ({cost:.0f}ms, backend={backend})")
            return self._ocr_engine
        except Exception as e:
            self._ocr_init_failed = True
            logger.warning(f"[屏幕上下文] RapidOCR 初始化失败，将仅使用窗口标题与 UIA: {e}")
            return None

    def _run_ocr(self, hwnd: int, max_chars: int) -> str:
        engine = self._get_ocr_engine()
        if engine is None:
            return ""
        try:
            bgr = _capture_window_bgr(hwnd, max_side=self.max_side)
            if bgr is None:
                return ""
            # rapidocr_onnxruntime 支持调用时传 use_cls=False
            try:
                res, _ = engine(bgr, use_cls=False)
            except TypeError:
                res, _ = engine(bgr)
            if not res:
                return ""
            lines = []
            for item in res:
                # item: [box, text, score]
                text = item[1] if len(item) > 1 else ""
                score = float(item[2]) if len(item) > 2 else 1.0
                if score >= 0.5 and text:
                    lines.append(str(text).strip())
            return _clean_text("\n".join(lines), max_chars)
        except Exception as e:
            logger.warning(f"[屏幕上下文] RapidOCR 识别失败: {e}")
            return ""

    def _do_capture(self, session_id: float, hwnd: int, proc_name: str, title: str, max_chars: int) -> str:
        t0 = time.perf_counter()
        uia_text, is_password = _read_uia_focus(max_chars=min(800, max_chars))
        if is_password:
            logger.debug("[屏幕上下文] 检测到密码框，已跳过采集")
            return ""

        ocr_text = ""
        if len(uia_text) < self.min_uia_chars_skip_ocr and hwnd:
            ocr_text = self._run_ocr(hwnd, max_chars=max_chars)

        parts = []
        if proc_name or title:
            parts.append(f"窗口：{proc_name} - {title}".strip(" -"))
        if uia_text:
            parts.append(f"当前输入框：\n{uia_text}")
        if ocr_text:
            parts.append(f"窗口可见文字：\n{ocr_text}")

        result = "\n".join(parts)
        if len(result) > max_chars:
            result = result[:max_chars]
        cost = (time.perf_counter() - t0) * 1000
        logger.info(
            f"[屏幕上下文] 采集完成 session={session_id:.2f} 耗时={cost:.0f}ms "
            f"uia={len(uia_text)}字 ocr={len(ocr_text)}字 总={len(result)}字"
        )
        return result

    def _submit_capture(self, session_id: float, hwnd: int, proc_name: str, title: str, max_chars: int) -> None:
        with self._lock:
            if self._session_id != session_id:
                return
            self._timer = None
            if self._future is None:
                self._future = self._executor.submit(
                    self._do_capture, session_id, hwnd, proc_name, title, max_chars
                )

    def schedule_capture(
        self,
        session_id: float,
        delay: float = 0.25,
        max_chars: int = 1500,
        blacklist_apps: Optional[Iterable[str]] = None,
    ) -> None:
        """在录音开始时调用：立即记录前台窗口，延迟 delay 秒后后台采集（避免短按触发）。"""
        if sys.platform != "win32":
            return
        hwnd, proc_name, title = _get_foreground_window_info()
        bl = {a.lower() for a in (blacklist_apps if blacklist_apps is not None else DEFAULT_BLACKLIST_APPS)}
        blocked = bool(proc_name and proc_name.lower() in bl)

        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._session_id = session_id
            self._future = None
            self._meta = (hwnd, proc_name, title)
            self._blocked = blocked
            self._capture_params = (hwnd, proc_name, title)

            if blocked:
                logger.debug(f"[屏幕上下文] 进程 {proc_name} 在黑名单中，跳过采集")
                return

            if delay <= 0:
                self._future = self._executor.submit(
                    self._do_capture, session_id, hwnd, proc_name, title, max_chars
                )
            else:
                t = threading.Timer(
                    delay,
                    self._submit_capture,
                    args=(session_id, hwnd, proc_name, title, max_chars),
                )
                t.daemon = True
                self._timer = t
                t.start()

    def cancel_capture(self, session_id: Optional[float] = None) -> None:
        """在短按取消录音时调用，取消尚未开始的采集定时器。"""
        with self._lock:
            if session_id is not None and self._session_id != session_id:
                return
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._session_id = None
            self._future = None

    def get_context(
        self,
        timeout: float = 0.6,
        max_chars: int = 1500,
        blacklist_apps: Optional[Iterable[str]] = None,
        consume: bool = True,
    ) -> str:
        """获取最近一次录音对应的屏幕上下文。超时则回退到窗口标题，绝不阻塞。"""
        with self._lock:
            blocked = self._blocked
            hwnd, proc_name, title = self._meta
            timer = self._timer
            future = self._future
            session_id = self._session_id
            if consume:
                self._timer = None
                self._future = None
                self._session_id = None

        if blocked:
            return ""
        if blacklist_apps is not None and proc_name:
            if proc_name.lower() in {a.lower() for a in blacklist_apps}:
                return ""

        # 如果定时器还没来得及触发，取消它并直接提交（例如录音很短）
        if timer is not None:
            timer.cancel()
            if future is None and session_id is not None:
                future = self._executor.submit(
                    self._do_capture, session_id, hwnd, proc_name, title, max_chars
                )

        if future is not None:
            try:
                text = future.result(timeout=timeout)
                if text:
                    return text[:max_chars]
                return ""
            except FutureTimeout:
                logger.debug(f"[屏幕上下文] 等待采集超时 ({timeout:.2f}s)，回退仅使用窗口标题")
            except Exception as e:
                logger.debug(f"[屏幕上下文] 获取采集结果失败: {e}")

        if proc_name or title:
            return f"窗口：{proc_name} - {title}".strip(" -")[:max_chars]
        return ""

    def stop(self) -> None:
        self.cancel_capture()
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
