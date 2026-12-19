# coding: utf-8
"""
麦克风伪流式语间停顿切段器（纯 NumPy，零外部依赖）

在用户说话满 min_dur 秒后，检测尾部是否出现连续静音（自然换气/停顿）：
- 命中自然停顿：立即切段送往 ASR 推理，并保留极短静音边界（pause_overlap）；
- 持续不停顿达到 max_dur 秒：强制按 force_overlap 重叠切段兜底，绝不突破 30s DML 桶。
"""

from __future__ import annotations

from typing import Optional, Tuple

import numpy as np


def find_mic_chunk_cut(
    chunks: bytes,
    sample_rate: int = 16000,
    min_dur: float = 5.0,
    max_dur: float = 14.0,
    silence_dur: float = 0.35,
    silence_ratio: float = 0.22,
    abs_silence_rms: float = 0.008,
    pause_overlap: float = 0.5,
    force_overlap: float = 1.5,
    frame_ms: int = 50,
) -> Optional[Tuple[bytes, bytes, float, float]]:
    """
    分析当前 float32 单声道音频缓冲区，判断是否应切出一段提交识别。

    Returns:
        None 表示继续累积；
        (segment_bytes, remain_bytes, overlap_sec, stride_sec) 表示切出一段。
    """
    bytes_per_sample = 4  # float32
    total_samples = len(chunks) // bytes_per_sample
    if total_samples <= 0:
        return None

    duration = total_samples / float(sample_rate)
    if duration < min_dur:
        return None

    frame_samples = max(1, int(sample_rate * frame_ms / 1000))
    need_frames = max(1, int(round((silence_dur * 1000.0) / frame_ms)))

    samples = np.frombuffer(chunks, dtype=np.float32, count=total_samples)
    num_frames = total_samples // frame_samples

    # 1. 尝试自然语间停顿切段
    if num_frames >= need_frames + 2:
        framed = samples[: num_frames * frame_samples].reshape(num_frames, frame_samples)
        rms = np.sqrt(np.mean(framed * framed, axis=1))
        peak_rms = float(np.percentile(rms, 95))

        # 只有确认确实有语音输入（峰值明显高于底噪上限）才允许停顿切段
        if peak_rms > abs_silence_rms * 1.2:
            thresh = max(abs_silence_rms, peak_rms * silence_ratio)
            tail_rms = rms[-need_frames:]
            if bool(np.all(tail_rms <= thresh)):
                keep_samples = min(total_samples, max(0, int(round(pause_overlap * sample_rate))))
                stride_samples = total_samples - keep_samples
                if stride_samples > frame_samples:
                    seg_end_b = total_samples * bytes_per_sample
                    stride_b = stride_samples * bytes_per_sample
                    return (
                        chunks[:seg_end_b],
                        chunks[stride_b:],
                        keep_samples / float(sample_rate),
                        stride_samples / float(sample_rate),
                    )

    # 2. 持续不停顿达到上限，强制按重叠切段兜底
    if duration >= max_dur:
        keep_samples = min(total_samples, max(0, int(round(force_overlap * sample_rate))))
        stride_samples = total_samples - keep_samples
        if stride_samples > frame_samples:
            seg_end_b = total_samples * bytes_per_sample
            stride_b = stride_samples * bytes_per_sample
            return (
                chunks[:seg_end_b],
                chunks[stride_b:],
                keep_samples / float(sample_rate),
                stride_samples / float(sample_rate),
            )

    return None
