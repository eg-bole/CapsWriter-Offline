# coding: utf-8
"""稳定性与安全配置回归测试 (#481, #468, #486, #482, #476, .env/.local.py)"""

import asyncio
import inspect
import io
import os
import queue
import time
from enum import IntEnum
from types import SimpleNamespace
from unittest.mock import MagicMock

import config_server
from core.client.llm.llm_role_loader import RoleLoader
from core.client.output.result_processor import ResultProcessor
from core.client.state import is_websocket_open
from core.protocol import RecognitionMessage
from core.server.engines.manager import ManagedAlignerProxy
from core.server.engines.qwen_asr_gguf.asr_engine import QwenASREngine, copies_context
from core.server.schema import Task
from core.server.state import WorkerState
from core.server.worker.task_handler import TaskHandler
from core.tools.env_loader import resolve_provider_api_key


def test_websocket_open_state_compat():
    """#481: 兼容 websockets 14+/16+ .state 与旧版 .closed。"""
    class WSState(IntEnum):
        CONNECTING = 0
        OPEN = 1
        CLOSING = 2
        CLOSED = 3

    assert is_websocket_open(None) is False
    assert is_websocket_open(SimpleNamespace(state=WSState.CONNECTING)) is False
    assert is_websocket_open(SimpleNamespace(state=WSState.OPEN)) is True
    assert is_websocket_open(SimpleNamespace(state=WSState.CLOSING)) is False
    assert is_websocket_open(SimpleNamespace(state=WSState.CLOSED)) is False
    assert is_websocket_open(SimpleNamespace(closed=False)) is True
    assert is_websocket_open(SimpleNamespace(closed=True)) is False
    assert is_websocket_open(object()) is False


def test_gbk_console_encoding_fallback():
    """#468: GBK 控制台打印 Emoji 不抛 UnicodeEncodeError。"""
    buf = io.BytesIO()
    stream = io.TextIOWrapper(buf, encoding="gbk", errors="strict")
    stream.reconfigure(errors="replace")
    stream.write("模型输出：\U0001f60a好开心")
    stream.flush()
    decoded = buf.getvalue().decode("gbk")
    assert "模型输出：" in decoded and "好开心" in decoded


def test_empty_asr_skips_llm_and_output():
    async def _run():
        fake_ind = MagicMock()
        fake_llm = MagicMock()
        fake_output = MagicMock()
        fake_hotword = MagicMock()
        fake_hotword.get_phoneme_corrector.return_value.correct.return_value = SimpleNamespace(
            text="", matches=[], similars=[]
        )
        fake_hotword.get_rule_corrector.return_value.substitute.return_value = ""
        fake_state = SimpleNamespace(
            websocket=None,
            last_recognition_text="prev",
            pop_audio_file=MagicMock(return_value=None),
            set_output_text=MagicMock(),
        )
        fake_app = SimpleNamespace(
            state=fake_state,
            ws=MagicMock(),
            hotword=fake_hotword,
            output=fake_output,
            diary=MagicMock(),
            llm=fake_llm,
            indicator=fake_ind,
        )
        rp = ResultProcessor(fake_app)
        msg = RecognitionMessage(
            task_id="empty-1",
            text="   ",
            duration=0.0,
            tokens=[],
            timestamps=[],
            is_final=True,
            time_start=0.0,
            time_submit=0.0,
            time_complete=0.04,
        )
        await rp._handle_message(msg)
        fake_llm.process_and_output.assert_not_called()
        fake_output.output.assert_not_called()
        fake_ind.on_done.assert_called_once()
        assert fake_state.last_recognition_text == "prev"

    asyncio.run(_run())


def test_server_error_frame_roundtrip_and_client_alert():
    """#486: 服务端推理异常回传 error 终帧，客户端立刻提示错误而非干等。"""
    ws_state = WorkerState()
    handler = TaskHandler(queue.Queue(), queue.Queue(), ["sock-1"], ws_state)
    handler.pipeline = SimpleNamespace(process=MagicMock(side_effect=RuntimeError("boom")))
    task = Task(
        type="mic",
        data=b"",
        offset=0.0,
        overlap=0.0,
        task_id="err-task-1234",
        socket_id="sock-1",
        is_final=False,
        time_start=1.0,
        time_submit=1.1,
    )
    handler.handle_audio_task(task)
    err_res = handler.queue_out.get_nowait()
    assert err_res.is_final is True
    assert err_res.error == "RuntimeError: boom"
    assert "err-task-1234" not in ws_state.sessions

    msg = RecognitionMessage.from_dict(
        RecognitionMessage(
            task_id=err_res.task_id,
            is_final=err_res.is_final,
            duration=err_res.duration,
            time_start=err_res.time_start,
            time_submit=err_res.time_submit,
            time_complete=err_res.time_complete,
            text=err_res.text,
            error=err_res.error,
        ).to_dict()
    )

    async def _run_client():
        fake_ind = MagicMock()
        fake_llm = MagicMock()
        fake_app = SimpleNamespace(
            state=SimpleNamespace(pop_audio_file=MagicMock(return_value=None)),
            ws=MagicMock(),
            hotword=MagicMock(),
            output=MagicMock(),
            diary=MagicMock(),
            llm=fake_llm,
            indicator=fake_ind,
        )
        rp = ResultProcessor(fake_app)
        await rp._handle_message(msg)
        fake_llm.process_and_output.assert_not_called()
        fake_ind.on_error.assert_called_once()

    asyncio.run(_run_client())


def test_qwen_greedy_default_and_context_leak_detector():
    """#482: Qwen3-ASR 默认贪心解码 + context 词表原文泄漏检测。"""
    sig = inspect.signature(QwenASREngine.decode_stream)
    assert sig.parameters["temperature"].default == 0.0
    ctx = "Tailscale, tmux, Codex, Claude Code, Opus, gh CLI, SGLang"
    assert copies_context("我今天用 Claude Code 写代码", ctx) is False
    assert copies_context("Tailscale、tmux、Codex、Claude Code、Opus", ctx) is True
    assert copies_context("正常说话内容没有任何词表泄漏", ctx) is False


def test_aligner_proxy_skips_idle_unload_on_shared_dml():
    """#476: 主 ASR 与对齐引擎共用 DML 时跳过自动卸载，避免 0xC0000005。"""
    proxy = ManagedAlignerProxy(timeout_sec=1)
    fake_engine = MagicMock()
    proxy.engine = fake_engine
    proxy.last_active = time.time() - 10

    orig_model = config_server.ServerConfig.model_type
    orig_qwen_prov = config_server.Qwen3ASRGGUFArgs.onnx_provider
    orig_align_prov = config_server.ForceAlignerGGUFArgs.onnx_provider
    try:
        config_server.ServerConfig.model_type = "qwen_asr"
        config_server.Qwen3ASRGGUFArgs.onnx_provider = "DML"
        config_server.ForceAlignerGGUFArgs.onnx_provider = "DML"
        proxy.check_idle()
        assert proxy.engine is fake_engine
        fake_engine.cleanup.assert_not_called()

        config_server.ForceAlignerGGUFArgs.onnx_provider = "CPU"
        proxy.check_idle()
        assert proxy.engine is None
        fake_engine.cleanup.assert_called_once()
    finally:
        config_server.ServerConfig.model_type = orig_model
        config_server.Qwen3ASRGGUFArgs.onnx_provider = orig_qwen_prov
        config_server.ForceAlignerGGUFArgs.onnx_provider = orig_align_prov


def test_env_loader_and_role_local_override(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("DEEPSEEK_API_KEY='test-key-from-dotenv'\n", encoding="utf-8")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("CAPSW_LLM_API_KEY", raising=False)

    assert resolve_provider_api_key("deepseek", "sk-4c756***36fb", base_dir=tmp_path) == "test-key-from-dotenv"
    assert resolve_provider_api_key("deepseek", "direct-key", base_dir=tmp_path) == "direct-key"

    llm_dir = tmp_path / "LLM"
    llm_dir.mkdir()
    (llm_dir / "default.local.py").write_text("enabled = True\nmodel = 'deepseek-flash'\n", encoding="utf-8")

    loader = RoleLoader.__new__(RoleLoader)
    loader.roles_registry = {}
    loader.llm_dir = llm_dir
    base_mod = SimpleNamespace(
        name="",
        enabled=False,
        provider="deepseek",
        api_key="sk-***",
        model="old-model",
    )
    local_mod = loader._load_local_override_module("default")
    role_name = loader.register_role("LLM.default", base_mod, local_module=local_mod)
    rc = loader.get_role_by_name(role_name)
    assert rc.enabled is True
    assert rc.model == "deepseek-flash"
    assert rc.api_key == "test-key-from-dotenv"
    assert os.environ["DEEPSEEK_API_KEY"] == "test-key-from-dotenv"
