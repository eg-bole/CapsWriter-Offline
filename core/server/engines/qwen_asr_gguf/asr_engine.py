# coding=utf-8
import os
import re
import numpy as np
from typing import Optional, List
from .inference.asr import QwenASREngine as QwenInternalEngine
from .inference.schema import ASREngineConfig, MsgType, StreamingMessage
from ..base import BaseASREngine, RecognitionStream, EngineCapabilities, RecognitionResult
from ..language import get_language, ENGINE_QWEN_ASR
from .. import logger


def copies_context(text: str, context: Optional[str], min_run: int = 4) -> bool:
    """检测 Qwen3-ASR 是否将 context 词表连续原样照抄进识别结果。"""
    if not text or not context:
        return False
    terms = [t.strip() for t in re.split(r'[,，、;；\n]', context) if t.strip()]
    if len(terms) < min_run:
        return False
    alt = '|'.join(sorted((re.escape(t) for t in terms), key=len, reverse=True))
    sep = r'[\s,，、;；。./|·:：]+'
    pattern = re.compile(rf'(?:{alt})(?:{sep}(?:{alt})){{{min_run - 1},}}', re.IGNORECASE)
    return bool(pattern.search(text))


class QwenASRStream(RecognitionStream):
    """Qwen-ASR 识别流结构"""
    def __init__(self, sample_rate=16000):
        super().__init__(sample_rate)
        self.audio_data = None

    def accept_waveform(self, sample_rate, audio):
        self.sample_rate = sample_rate
        self.audio_data = audio.astype(np.float32)


class QwenASREngine(BaseASREngine):
    """Qwen-ASR 推理引擎适配器，实现与 FunASREngine 类似的接口"""

    def __init__(self, config: ASREngineConfig):
        super().__init__(config)
        self.engine = QwenInternalEngine(config)

    @property
    def capabilities(self) -> List[EngineCapabilities]:
        """声明具备的能力"""
        return [
            EngineCapabilities.ASR, 
            EngineCapabilities.PUNC
        ]

    def create_stream(self, hotwords: Optional[str] = None) -> QwenASRStream:
        """创建识别流"""
        return QwenASRStream()

    def decode_stream(
        self, 
        stream: QwenASRStream, 
        context: Optional[str] = None,
        language: Optional[str] = None,
        temperature: float = 0.0,
        **kwargs
    ):
        """
        解码识别流（默认贪心解码 temperature=0.0 保证结果稳定，复读熔断由 _safe_decode 自动升温）
        """
        if stream.audio_data is None:
            return

        sr = 16000
        audio_data = stream.audio_data
        
        # 如果长度超过了最大限制，则截断
        max_samples = int(self.config.chunk_size * sr)
        if len(audio_data) > max_samples:
            audio_data = audio_data[:max_samples]

        # 1. 提交编码任务（同步调用）
        audio_embd, enc_time = self.engine.encoder.encode(audio_data)
        
        # 2. 构造 Prompt 并解码（语言映射：统一代码 → Qwen3 英文名称）
        mapped_lang = get_language(ENGINE_QWEN_ASR, language) if language else None
        full_embd = self.engine._build_prompt_embd(
            audio_embd=audio_embd,
            prefix_text="", # 这里的 prefix_text 是 Assistant 已说的内容，流式分段时通常为空或使用 context
            context=context,
            language=mapped_lang
        )

        # 3. 执行解码
        res = self.engine._safe_decode(
            full_embd, 
            prefix_text="", 
            rollback_num=5, 
            is_last_chunk=True, 
            temperature=temperature, 
            streaming=False, 
        )

        # 4. 检测词表原文泄漏：若连续照抄 context 词表条目，则去掉 context 重试一次
        if context and copies_context(res.text, context):
            logger.warning("检测到 Qwen3-ASR 疑似泄漏 context 词表原文，正在去除 context 重试解码...")
            full_embd_retry = self.engine._build_prompt_embd(
                audio_embd=audio_embd,
                prefix_text="",
                context=None,
                language=mapped_lang
            )
            res = self.engine._safe_decode(
                full_embd_retry,
                prefix_text="",
                rollback_num=5,
                is_last_chunk=True,
                temperature=temperature,
                streaming=False,
            )

        # 5. 更新结果
        stream.result.text = res.text
        # Qwen 纯 ASR 模式下暂不支持 token 级时间戳，由 server_recognize 自动补齐

    def update_hotwords(self, hotwords: List[str]):
        """Qwen 暂不支持热词动态更新"""
        pass

    def cleanup(self):
        """释放资源"""
        self.engine.shutdown()

