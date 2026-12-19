# coding: utf-8
"""
轻量 .env 与 API Key 环境变量解析工具（零外部依赖）
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

PROVIDER_ENV_KEYS: Dict[str, str] = {
    "deepseek": "DEEPSEEK_API_KEY",
    "openai": "OPENAI_API_KEY",
    "moonshot": "MOONSHOT_API_KEY",
    "zhipu": "ZHIPU_API_KEY",
    "claude": "ANTHROPIC_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
}


def load_dotenv(base_dir: Path | str, override: bool = False) -> None:
    """解析项目根目录 .env 文件并注入 os.environ（默认不覆盖已有环境变量）。"""
    env_path = Path(base_dir) / ".env"
    if not env_path.is_file():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if not key:
                continue
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if override or key not in os.environ:
                os.environ[key] = val
    except Exception:
        pass


def resolve_provider_api_key(
    provider: str,
    raw_key: Optional[str],
    base_dir: Optional[Path | str] = None,
) -> str:
    """
    解析角色 api_key：
    1. 若 raw_key 形如 'env:VAR_NAME'，读取对应环境变量；
    2. 若 raw_key 为空或含 '*'（脱敏占位符），按 provider 读取对应环境变量，再兜底 CAPSW_LLM_API_KEY；
    3. 否则原样返回 raw_key。
    """
    if base_dir is not None:
        load_dotenv(base_dir)

    key = (raw_key or "").strip()
    if key.startswith("env:"):
        var_name = key[4:].strip()
        return os.environ.get(var_name, "").strip()

    if key and "*" not in key:
        return key

    env_name = PROVIDER_ENV_KEYS.get((provider or "").strip().lower(), "")
    if env_name:
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
    return os.environ.get("CAPSW_LLM_API_KEY", "").strip()
