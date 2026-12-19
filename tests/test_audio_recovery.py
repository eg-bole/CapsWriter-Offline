# coding: utf-8
"""音频流断连自动重连、阈值首帧保护与空音频拦截回归测试"""

import asyncio
import base64
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import sounddevice as sd

from config_client import ClientConfig as Cfg
from core.client.audio.recorder import AudioRecorder
from core.client.audio.stream import AudioStreamManager


def test_stream_auto_reconnect_without_blocking_input():
    state = SimpleNamespace(stream=None, recording=False, queue_in=None)
    app = SimpleNamespace(state=state, loop=None, indicator=MagicMock())
    mgr = AudioStreamManager(app)

    calls = {"query": 0, "opened": 0}

    class FakeStream:
        def __init__(self, **kwargs):
            self.active = False

        def start(self):
            self.active = True
            calls["opened"] += 1

        def close(self):
            self.active = False

    def fake_query(kind=None):
        calls["query"] += 1
        if calls["query"] <= 2:
            raise sd.PortAudioError("No input device")
        return {"name": "Fake Mic", "max_input_channels": 1}

    with patch.object(sd, "query_devices", side_effect=fake_query), \
         patch.object(sd, "InputStream", side_effect=FakeStream), \
         patch.object(sd, "_terminate", lambda: None), \
         patch.object(sd, "_initialize", lambda: None), \
         patch("builtins.input", side_effect=AssertionError("input() must never be called!")):
        res = mgr.start()
        assert res is None
        assert not mgr.is_active
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not mgr.is_active:
            time.sleep(0.05)
        assert mgr.is_active, f"Expected stream to recover, calls={calls}"
        assert calls["opened"] == 1
        mgr.stop()
        assert not mgr.is_active


def test_recorder_preserves_threshold_crossing_block():
    """#483: 越过 threshold 的那一刻不能丢弃当前 50ms 音频块。"""
    async def _run():
        sent_samples = []
        fake_ws = MagicMock()
        fake_ws.is_connected = True

        async def fake_send(msg):
            if msg.data:
                arr = np.frombuffer(base64.b64decode(msg.data), dtype=np.float32)
                sent_samples.append(arr)
            return True

        fake_ws.send = fake_send
        q = asyncio.Queue()
        fake_state = SimpleNamespace(
            queue_in=q,
            register_audio_file=lambda tid, path: None,
            pop_audio_file=lambda tid: None,
        )
        fake_app = SimpleNamespace(
            state=fake_state,
            ws=fake_ws,
            stream=SimpleNamespace(is_active=True),
            indicator=None,
        )
        rec = AudioRecorder(fake_app)

        orig_save = Cfg.save_audio
        orig_thresh = Cfg.threshold
        try:
            Cfg.save_audio = False
            Cfg.threshold = 0.3
            await q.put({"type": "begin", "time": 100.0, "data": None})
            for i in range(1, 21):
                chunk = np.full((2400, 1), float(i), dtype=np.float32)
                await q.put({"type": "data", "time": 100.0 + i * 0.05, "data": chunk})
            await q.put({"type": "finish", "time": 101.05, "data": None})
            await rec.record_and_send()
            await asyncio.sleep(0.05)
        finally:
            Cfg.save_audio = orig_save
            Cfg.threshold = orig_thresh

        total = np.concatenate(sent_samples)
        assert len(total) == 20 * 800
        assert sorted(set(int(round(v)) for v in total)) == list(range(1, 21))
        assert abs(rec._duration - 1.0) < 1e-6

    asyncio.run(_run())


def test_recorder_skips_zero_duration_send():
    async def _run():
        fake_ws = MagicMock()
        fake_ws.is_connected = True
        fake_ws.send = MagicMock()
        fake_stream = SimpleNamespace(is_active=False, ensure_running_async=MagicMock())
        fake_ind = MagicMock()

        q = asyncio.Queue()
        fake_state = SimpleNamespace(
            queue_in=q,
            register_audio_file=lambda tid, path: None,
            pop_audio_file=lambda tid: None,
        )
        fake_app = SimpleNamespace(state=fake_state, ws=fake_ws, stream=fake_stream, indicator=fake_ind)
        rec = AudioRecorder(fake_app)

        orig_save = Cfg.save_audio
        try:
            Cfg.save_audio = False
            await q.put({"type": "begin", "time": 100.0, "data": None})
            await q.put({"type": "finish", "time": 101.0, "data": None})
            await rec.record_and_send()
            await asyncio.sleep(0.05)
        finally:
            Cfg.save_audio = orig_save

        fake_ws.send.assert_not_called()
        fake_stream.ensure_running_async.assert_called_once()
        fake_ind.on_error.assert_called_once()

    asyncio.run(_run())
