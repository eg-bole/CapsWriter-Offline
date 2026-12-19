import time
from .factory import EngineFactory
from .base import BaseAlignEngine
from . import logger

class ManagedAlignerProxy(BaseAlignEngine):
    """
    对齐引擎托管代理
    
    实现“懒加载”与“闲置卸载”逻辑。
    由于 TaskHandler 是单线程同步的，此处无需线程锁。
    """

    def __init__(self, timeout_sec=600):
        self.engine = None
        self.timeout = timeout_sec
        self.last_active = time.time()
        self.is_processing = False
        self._dml_unload_skipped_logged = False

    @staticmethod
    def _is_shared_dml_risk() -> bool:
        """检测对齐引擎与主 ASR 引擎是否同时使用 DML（卸载可能破坏共享 IDMLDevice）。"""
        try:
            from config_server import ServerConfig, Qwen3ASRGGUFArgs, FunASRNanoGGUFArgs, ForceAlignerGGUFArgs
            align_prov = str(getattr(ForceAlignerGGUFArgs, 'onnx_provider', '')).upper()
            if align_prov != 'DML':
                return False
            model_type = str(getattr(ServerConfig, 'model_type', '')).lower()
            if model_type == 'qwen_asr':
                return str(getattr(Qwen3ASRGGUFArgs, 'onnx_provider', '')).upper() == 'DML'
            if model_type == 'fun_asr_nano':
                return str(getattr(FunASRNanoGGUFArgs, 'onnx_provider', '')).upper() == 'DML'
            return False
        except Exception:
            return False

    def align(self, audio, text, **kwargs):
        # 1. 懒加载
        if self.engine is None:
            logger.info("🚩 [AlignerProxy] 检测到文件任务需求，正在即时加载对齐引擎...")
            self.engine = EngineFactory.create_align_engine()
        
        # 2. 标记运行并执行
        self.is_processing = True
        try:
            res = self.engine.align(audio, text, **kwargs)
            self.last_active = time.time()
            return res
        finally:
            self.is_processing = False

    def check_idle(self):
        """ 闲置检查：由外部循环在空闲时调用 """
        if self.timeout <= 0 or self.is_processing or self.engine is None:
            return

        if self._is_shared_dml_risk():
            if not self._dml_unload_skipped_logged:
                logger.info("🚩 [AlignerProxy] 检测到 ASR 与对齐引擎共用 DML，已跳过闲置自动卸载以避免 0xC0000005 崩溃")
                self._dml_unload_skipped_logged = True
            return

        idle_time = time.time() - self.last_active
        if idle_time > self.timeout:
            logger.info(f"🚩 [AlignerProxy] 对齐引擎已闲置 {idle_time:.0f}s，正在自动卸载以释放显存...")
            self.engine.cleanup()
            self.engine = None

    def cleanup(self):
        if self.engine:
            self.engine.cleanup()
            self.engine = None
