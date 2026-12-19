# coding: utf-8
"""伪流式停顿切段、DML 多桶选择、终帧格式化与胶囊预览回归测试"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

from core.client.output.result_processor import ResultProcessor
from core.protocol import RecognitionMessage
from core.server.connection.chunker import find_mic_chunk_cut
from core.server.engines.qwen_asr_gguf.inference.encoder import QwenAudioEncoder
from core.server.schema import Result, Task
from core.server.state import WorkerState
from core.server.worker.pipeline import TaskPipeline
from core.ui.status_indicator import (
    IndicatorState,
    StatusIndicator,
    _pil_rgba_to_premultiplied_bgra,
)


def _make_wave_bytes(segments):
    """segments: [(seconds, amplitude), ...] -> float32 PCM bytes @16kHz"""
    parts = []
    sr = 16000
    for sec, amp in segments:
        n = int(round(sec * sr))
        t = np.arange(n, dtype=np.float32) / sr
        parts.append((amp * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32))
    return np.concatenate(parts).tobytes()


def test_chunker_no_cut_under_min_duration():
    data = _make_wave_bytes([(3.0, 0.2), (1.0, 0.0)])
    assert find_mic_chunk_cut(data, min_dur=5.0, max_dur=14.0) is None


def test_chunker_cuts_at_natural_pause():
    data = _make_wave_bytes([(5.0, 0.2), (0.45, 0.0)])
    res = find_mic_chunk_cut(
        data,
        min_dur=5.0,
        max_dur=14.0,
        silence_dur=0.35,
        pause_overlap=0.5,
    )
    assert res is not None
    seg, remain, overlap, stride = res
    assert len(seg) == len(data)
    assert abs(overlap - 0.5) < 0.01
    assert abs(stride - (5.45 - 0.5)) < 0.02
    assert len(remain) == int(round(0.5 * 16000)) * 4


def test_chunker_force_cuts_continuous_speech_at_max_duration():
    data = _make_wave_bytes([(14.1, 0.2)])
    res = find_mic_chunk_cut(
        data,
        min_dur=5.0,
        max_dur=14.0,
        silence_dur=0.35,
        force_overlap=1.5,
    )
    assert res is not None
    seg, remain, overlap, stride = res
    assert abs(overlap - 1.5) < 0.01
    assert abs(stride - (14.1 - 1.5)) < 0.02
    assert len(remain) == int(round(1.5 * 16000)) * 4


def test_chunker_ignores_ambient_noise_only_until_max():
    # 纯底噪 (amp=0.002 < abs_silence_rms=0.008) 不应触发自然停顿切段
    data = _make_wave_bytes([(6.0, 0.002)])
    assert find_mic_chunk_cut(data, min_dur=5.0, max_dur=14.0, abs_silence_rms=0.008) is None


def test_encoder_dml_bucket_selection():
    enc = QwenAudioEncoder.__new__(QwenAudioEncoder)
    enc.h_bucket_lens = (8 * 13, 15 * 13, 30 * 13)
    assert enc._select_target_len(3 * 13) == 8 * 13
    assert enc._select_target_len(8 * 13) == 8 * 13
    assert enc._select_target_len(10 * 13) == 15 * 13
    assert enc._select_target_len(22 * 13) == 30 * 13
    assert enc._select_target_len(35 * 13) == 0


def test_pipeline_finalizes_short_tail_when_prior_text_exists():
    ws_state = WorkerState()
    session = ws_state.get_session("vad-task", "sock-1", "mic")
    session.result.text = "第一段测试文本"
    session.result.text_accu = "第一段测试文本"
    session.result.duration = 6.2

    fake_formatter = MagicMock()
    fake_formatter.format.side_effect = lambda s: s + "。"
    pipe = TaskPipeline(recognizer=MagicMock(), punc_model=None, aligner=None, state=ws_state)
    pipe.formatter = fake_formatter

    # 极短尾片 (< 1600 采样) 且 is_final=True
    tail_task = Task(
        type="mic",
        data=np.zeros(400, dtype=np.float32).tobytes(),
        offset=6.2,
        overlap=0.5,
        task_id="vad-task",
        socket_id="sock-1",
        is_final=True,
        time_start=1.0,
        time_submit=2.0,
    )
    res = pipe.process(tail_task)
    assert res.is_final is True
    assert res.text == "第一段测试文本。"
    assert len(res.tokens) > 0


def test_result_processor_forwards_partial_preview():
    async def _run():
        fake_ind = MagicMock()
        fake_llm = MagicMock()
        fake_app = SimpleNamespace(
            state=SimpleNamespace(),
            ws=MagicMock(),
            hotword=MagicMock(),
            output=MagicMock(),
            diary=MagicMock(),
            llm=fake_llm,
            indicator=fake_ind,
        )
        rp = ResultProcessor(fake_app)
        msg = RecognitionMessage(
            task_id="vad-1",
            text="三维曲面渲染非常卡顿",
            duration=6.0,
            tokens=[],
            timestamps=[],
            is_final=False,
            time_start=0.0,
            time_submit=0.0,
            time_complete=0.18,
        )
        await rp._handle_message(msg)
        fake_ind.update_preview.assert_called_once_with("三维曲面渲染非常卡顿")
        fake_llm.process_and_output.assert_not_called()

    asyncio.run(_run())


def test_status_indicator_preview_lifecycle_and_clamping():
    ind = StatusIndicator(enabled=True)
    ind.on_recording_start(connected=True, delay=0.0)
    long_text = "这是一段非常长的实时伪流式语音预览文本用于验证宽度截断与滚动保留尾部效果" * 3
    ind.update_preview(long_text)
    assert ind._preview_text == long_text

    now = time.monotonic()
    img = ind._build_pill_image(
        IndicatorState.RECORDING,
        "",
        "",
        0.4,
        1.25,
        now,
        preview_text=long_text,
        max_preview_width_px=380,
    )
    w, h = img.size
    assert 200 < w < 800 and h > 20
    raw = _pil_rgba_to_premultiplied_bgra(img)
    assert len(raw) == w * h * 4

    # 进入润色后清空预览文本
    ind.on_recording_finish(connected=True)
    ind.on_polishing_start("")
    assert ind._preview_text == ""
