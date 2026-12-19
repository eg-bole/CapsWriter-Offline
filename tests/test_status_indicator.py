# coding: utf-8
"""悬浮状态胶囊状态机与渲染回归测试"""

import time

from core.ui.status_indicator import (
    IndicatorState,
    StatusIndicator,
    _pil_rgba_to_premultiplied_bgra,
)


def test_short_press_cancel_stays_hidden():
    ind = StatusIndicator(enabled=True, position="bottom", margin=28)
    ind.on_recording_start(connected=True, delay=0.25)
    assert ind._state == IndicatorState.RECORDING_PENDING
    ind.on_recording_cancel()
    assert ind._state == IndicatorState.HIDDEN


def test_recording_to_polishing_to_done():
    ind = StatusIndicator(enabled=True, position="bottom", margin=28)
    ind.on_recording_start(connected=True, delay=0.0)
    assert ind._state == IndicatorState.RECORDING
    ind.update_audio_level(0.05)
    assert 0.0 < ind._audio_level <= 1.0
    ind.on_recording_finish(connected=True)
    assert ind._state == IndicatorState.RECOGNIZING
    ind.on_polishing_start("小助理")
    assert ind._state == IndicatorState.POLISHING
    assert ind._role_name == "小助理"
    ind.on_done()
    assert ind._state == IndicatorState.HIDDEN


def test_default_role_hides_suffix():
    ind = StatusIndicator(enabled=True)
    ind.on_recording_start(connected=True, delay=0.0)
    ind.on_recording_finish(connected=True)
    ind.on_polishing_start("默认")
    assert ind._role_name == ""
    ind.on_done()
    assert ind._state == IndicatorState.HIDDEN


def test_stale_callbacks_do_not_clobber_new_recording_or_error():
    ind = StatusIndicator(enabled=True)
    ind.on_recording_start(connected=True, delay=0.25)
    assert ind._state == IndicatorState.RECORDING_PENDING
    ind.on_polishing_start("翻译")
    assert ind._state == IndicatorState.RECORDING_PENDING
    ind.on_done()
    assert ind._state == IndicatorState.RECORDING_PENDING
    ind.on_recording_cancel()

    ind.on_error("润色超时，已输出原文", duration=2.2)
    assert ind._state == IndicatorState.ERROR
    ind.on_done()
    assert ind._state == IndicatorState.ERROR


def test_disconnected_and_mic_not_ready_states():
    ind = StatusIndicator(enabled=True)
    # 空闲断连不打扰
    ind.on_disconnected()
    assert ind._state == IndicatorState.HIDDEN

    ind.on_recording_start(connected=True, delay=0.0)
    ind.on_disconnected()
    assert ind._state == IndicatorState.ERROR
    assert ind._error_text == "服务已断连"

    ind2 = StatusIndicator(enabled=True)
    ind2.on_recording_start(connected=True, delay=0.0, mic_ready=False)
    assert ind2._state == IndicatorState.ERROR
    assert ind2._error_text == "麦克风未就绪，重连中"
    assert ind2._error_from_recording is True
    ind2.on_recording_finish(connected=True, mic_ready=False)
    assert ind2._state == IndicatorState.ERROR
    assert ind2._error_from_recording is False
    assert ind2._auto_hide_at > time.monotonic()

    ind3 = StatusIndicator(enabled=True)
    ind3.on_recording_start(connected=False, delay=0.0)
    assert ind3._error_text == "未连接服务"
    ind3.on_recording_finish(connected=False)
    assert ind3._auto_hide_at > time.monotonic()


def test_build_pill_image_and_premultiplied_bgra():
    ind = StatusIndicator(enabled=True)
    now = time.monotonic()
    for state, role, err in [
        (IndicatorState.RECORDING, "", ""),
        (IndicatorState.RECOGNIZING, "", ""),
        (IndicatorState.POLISHING, "小助理", ""),
        (IndicatorState.ERROR, "", "未连接服务"),
    ]:
        img = ind._build_pill_image(state, role, err, 0.45, 1.25, now)
        w, h = img.size
        assert w > 40 and h > 20
        raw = _pil_rgba_to_premultiplied_bgra(img)
        assert len(raw) == w * h * 4
