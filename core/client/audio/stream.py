# coding: utf-8
"""
音频流管理模块

提供 AudioStreamManager 类用于管理音频输入流，包括流的创建、
启动、停止和设备检测。
"""

from __future__ import annotations

import sys
import time
import threading
from typing import TYPE_CHECKING, Optional

import numpy as np
import sounddevice as sd

from core.client.state import console
from . import logger

if TYPE_CHECKING:
    from core.client.state import ClientState
    from ..app import CapsWriterClient



class AudioStreamManager:
    """
    音频流管理器

    负责管理音频输入流的生命周期，包括：
    - 检测和选择音频设备
    - 创建和启动音频流
    - 处理音频数据回调
    - 流的重启和关闭

    Attributes:
        state: 客户端状态实例
        sample_rate: 采样率（默认 48000Hz）
        block_duration: 每个数据块的时长（秒，默认 0.05s）
    """

    SAMPLE_RATE = 48000
    BLOCK_DURATION = 0.05  # 50ms

    def __init__(self, app: CapsWriterClient):
        """
        初始化音频流管理器

        Args:
            app: 客户端 App 实例
        """
        self.app = app
        self._channels = 1
        self._running = False  # 标志当前流是否处于运行状态
        self._reopen_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._reconnect_thread: Optional[threading.Thread] = None
        self._missing_logged = False

    @property
    def state(self) -> ClientState:
        """快捷访问状态单例"""
        return self.app.state

    @property
    def is_active(self) -> bool:
        """音频流是否处于可用采集状态"""
        stream = self.state.stream
        if not self._running or stream is None:
            return False
        try:
            return bool(stream.active)
        except Exception:
            return False

    def _audio_callback(
        self,
        indata: np.ndarray,
        frames: int,
        time_info,
        status: sd.CallbackFlags
    ) -> None:
        """
        音频数据回调函数

        当音频流接收到新数据时调用，将数据放入异步队列中。
        """
        # 只在录音状态时处理数据
        if not self.state.recording:
            return

        indicator = getattr(self.app, 'indicator', None)
        if indicator is not None:
            try:
                rms = float(np.sqrt(np.mean(indata * indata)))
                indicator.update_audio_level(rms)
            except Exception:
                pass

        import asyncio

        # 将数据放入队列
        if self.app.loop and self.state.queue_in:
            asyncio.run_coroutine_threadsafe(
                self.state.queue_in.put({
                    'type': 'data',
                    'time': time.time(),
                    'data': indata.copy(),
                }),
                self.app.loop
            )

    def _on_stream_finished(self) -> None:
        """音频流结束回调（禁止在 PortAudio 回调线程内同步 dlclose/reopen）"""
        if not threading.main_thread().is_alive():
            return
        if self._stop_event.is_set() or not self._running:
            return

        self._running = False
        logger.warning("音频流意外结束，已调度后台自动重连...")
        self.schedule_reconnect(immediate=False)

    def _close_stream(self) -> None:
        """仅关闭当前底层音频流，不终止后台重连线程"""
        self._running = False
        stream = self.state.stream
        self.state.stream = None
        if stream is not None:
            try:
                stream.close()
                logger.debug("音频流已停止")
            except Exception as e:
                logger.debug(f"停止音频流时发生错误: {e}")

    def _open_stream(self, silent_on_missing: bool = False) -> Optional[sd.InputStream]:
        """检测默认输入设备并打开音频流；无麦克风时绝不阻塞 input() 或退出进程"""
        # 检测音频设备
        try:
            device = sd.query_devices(kind='input')
            max_ch = int(device.get('max_input_channels', 0))
            if max_ch <= 0:
                raise sd.PortAudioError("输入设备声道数为 0")
            self._channels = min(2, max_ch)
            device_name = device.get('name', '未知设备')
            console.print(
                f'使用默认音频设备：[italic]{device_name}，声道数：{self._channels}',
                end='\n\n'
            )
            logger.info(f"找到音频设备: {device_name}, 声道数: {self._channels}")
            self._missing_logged = False
        except UnicodeDecodeError:
            logger.warning("无法获取音频设备名称（编码问题）")
        except sd.PortAudioError as e:
            if not silent_on_missing or not self._missing_logged:
                logger.error(f"未找到可用麦克风设备，将在后台持续重连: {e}")
                console.print('[bold yellow]未找到麦克风设备，将在后台自动重连...[/bold yellow]')
                self._missing_logged = True
            return None
        except Exception as e:
            if not silent_on_missing or not self._missing_logged:
                logger.warning(f"检测音频设备失败: {e}")
                self._missing_logged = True
            return None

        # 创建音频流
        try:
            stream = sd.InputStream(
                samplerate=self.SAMPLE_RATE,
                blocksize=int(self.BLOCK_DURATION * self.SAMPLE_RATE),
                device=None,
                dtype="float32",
                channels=self._channels,
                callback=self._audio_callback,
                finished_callback=self._on_stream_finished,
            )
            stream.start()

            self.state.stream = stream
            self._running = True
            self._missing_logged = False
            logger.debug(
                f"音频流已启动: 采样率={self.SAMPLE_RATE}, "
                f"块大小={int(self.BLOCK_DURATION * self.SAMPLE_RATE)}"
            )
            return stream

        except sd.PortAudioError as e:
            if not silent_on_missing or not self._missing_logged:
                logger.error(f"创建音频流失败: {e}", exc_info=not silent_on_missing)
                if '-9999' in str(e):
                    console.print("""
[bold red]检测到麦克风被占用或权限异常（错误码 -9999）[/bold red]
请尝试以下解决方案：

  1. 设置 > 隐私和安全性 > 麦克风，将「允许桌面应用访问麦克风」打开
  2. 状态栏右下角音量图标 > 右键菜单 > 声音 > 麦克风的属性，关闭「允许应用程序独占控制该设备」
  3. 状态栏右下角音量图标 > 右键菜单 > 声音 > 麦克风的属性，关闭「增强效果」
""")
                self._missing_logged = True
            return None
        except Exception as e:
            if not silent_on_missing or not self._missing_logged:
                logger.error(f"创建音频流失败: {e}", exc_info=not silent_on_missing)
                self._missing_logged = True
            return None

    def schedule_reconnect(self, immediate: bool = False) -> None:
        """启动或唤醒单例后台音频重连线程"""
        if self._stop_event.is_set():
            return
        if immediate:
            self._wake_event.set()
        if self._reconnect_thread is not None and self._reconnect_thread.is_alive():
            return
        self._reconnect_thread = threading.Thread(
            target=self._reconnect_loop,
            daemon=True,
            name="AudioReconnectThread",
        )
        self._reconnect_thread.start()

    def ensure_running_async(self) -> None:
        """若当前音频流不可用，立即唤醒后台重连"""
        if not self.is_active:
            self.schedule_reconnect(immediate=True)

    def _reconnect_loop(self) -> None:
        """后台退避重连循环：休眠唤醒或音箱重插后自动恢复采集"""
        delays = (0.5, 1.0, 2.0, 3.0, 5.0)
        attempt = 0
        while not self._stop_event.is_set():
            if self.is_active:
                return
            delay = delays[min(attempt, len(delays) - 1)]
            woken = self._wake_event.wait(timeout=delay)
            if self._stop_event.is_set():
                return
            if woken:
                self._wake_event.clear()
                attempt = 0
            stream = self.reopen(silent_on_missing=True)
            if stream is not None and self.is_active:
                logger.info("音频流后台重连成功")
                console.print('[bold green]麦克风已恢复连接[/bold green]\n')
                return
            attempt += 1

    def start(self) -> Optional[sd.InputStream]:
        """
        启动音频流

        Returns:
            创建的音频输入流，如果失败返回 None（同时启动后台自动重连）
        """
        self._stop_event.clear()
        if self.is_active:
            logger.debug("音频流已在运行，跳过启动")
            return self.state.stream

        stream = self._open_stream(silent_on_missing=False)
        if stream is None:
            self.schedule_reconnect(immediate=False)
        return stream

    def stop(self) -> None:
        """停止音频流与后台重连线程"""
        self._stop_event.set()
        self._wake_event.set()
        self._close_stream()

    def reopen(self, silent_on_missing: bool = False) -> Optional[sd.InputStream]:
        """
        重新启动音频流（线程安全，串行化重载 PortAudio）

        Returns:
            新创建的音频输入流
        """
        if self._stop_event.is_set():
            return None
        if not self._reopen_lock.acquire(blocking=False):
            return None
        try:
            if not silent_on_missing:
                logger.info("正在重启音频流...")
            else:
                logger.debug("尝试重载 PortAudio 并重连音频流...")

            # 停止旧流
            self._close_stream()

            # 重载 PortAudio，更新设备列表
            try:
                sd._terminate()
                sd._ffi.dlclose(sd._lib)
                sd._lib = sd._ffi.dlopen(sd._libname)
                sd._initialize()
            except Exception as e:
                logger.warning(f"重载 PortAudio 时发生警告: {e}")

            # 等待设备稳定
            time.sleep(0.1)

            # 启动新流
            stream = self._open_stream(silent_on_missing=silent_on_missing)
            if stream is None and not self._stop_event.is_set():
                # 确保后台重连循环继续工作（例如手动托盘点击“重开音频”时）
                if threading.current_thread() is not self._reconnect_thread:
                    self.schedule_reconnect(immediate=False)
            return stream
        finally:
            self._reopen_lock.release()
