"""
LLM 角色加载器

功能：
1. 自动加载 LLM/ 目录下的所有角色
2. 从模块中提取角色配置
3. 错误处理和验证
"""

import importlib.util
import sys
from pathlib import Path
from typing import Dict
from .llm_role_config import RoleConfig
from core.tools.env_loader import resolve_provider_api_key


class RoleLoader:
    """角色加载器"""

    def __init__(self):
        self.roles_registry: Dict[str, RoleConfig] = {}
        from config_client import BASE_DIR
        self.llm_dir = Path(BASE_DIR) / 'LLM'
        self.load_all_roles()

    def _load_local_override_module(self, stem: str):
        """加载可选的 LLM/<stem>.local.py 本地覆盖文件（已在 .gitignore 中忽略）。"""
        local_path = self.llm_dir / f"{stem}.local.py"
        if not local_path.is_file():
            return None
        spec = importlib.util.spec_from_file_location(f"LLM_local_{stem}", local_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def register_role(self, module_name: str, module, local_module=None) -> str:
        """从模块注册角色（可选叠加 *.local.py 覆盖与 .env API Key 解析）

        Returns:
            角色名称
        """
        from dataclasses import fields
        
        # 1. 自动从 RoleConfig 获取所有的命名字段
        config = {'module_name': module_name}
        for f in fields(RoleConfig):
            if f.name == 'module_name':
                continue
            # 如果模块（角色脚本）里定义了这个变量，就读取它
            if hasattr(module, f.name):
                config[f.name] = getattr(module, f.name)
            # 若存在同名 *.local.py 本地覆盖文件，优先覆盖
            if local_module is not None and hasattr(local_module, f.name):
                config[f.name] = getattr(local_module, f.name)

        # 2. 解析环境变量 / .env 中的 API Key（避免真实 Key 进入 git 仓库）
        config['api_key'] = resolve_provider_api_key(
            provider=config.get('provider', ''),
            raw_key=config.get('api_key', ''),
            base_dir=self.llm_dir.parent,
        )

        # 3. 创建 RoleConfig 对象
        role_config = RoleConfig(**config)

        # 空字符串和「默认」都表示默认角色
        role_name = role_config.display_name or RoleConfig.DEFAULT_ROLE_NAME

        self.roles_registry[role_name] = role_config

        return role_name

    def load_all_roles(self):
        """加载所有角色"""
        self.roles_registry.clear()
        errors = []

        for file_path in sorted(self.llm_dir.glob('*.py')):
            if file_path.name == '__init__.py' or file_path.name.endswith('.local.py'):
                continue

            try:
                module_name = f"LLM.{file_path.stem}"

                if module_name in sys.modules:
                    del sys.modules[module_name]

                module = __import__(module_name, fromlist=[''])
                local_module = self._load_local_override_module(file_path.stem)

                if not hasattr(module, 'provider') or not hasattr(module, 'model'):
                    errors.append({
                        'file': file_path.name,
                        'error': '缺少必需字段',
                        'details': '缺少 provider 或 model'
                    })
                    continue

                self.register_role(module_name, module, local_module=local_module)

            except SyntaxError as e:
                errors.append({
                    'file': file_path.name,
                    'error': '语法错误',
                    'details': f"第 {e.lineno} 行: {e.msg}"
                })
            except Exception as e:
                errors.append({
                    'file': file_path.name,
                    'error': type(e).__name__,
                    'details': str(e)
                })

        return errors

    def reload_role(self, file_path: str):
        """重新加载单个角色"""
        try:
            file_path = Path(file_path)

            if file_path.suffix != '.py' or file_path.name == '__init__.py':
                return False, "不是角色文件"

            if file_path.name.endswith('.local.py'):
                base_stem = file_path.name[:-len('.local.py')]
                file_path = file_path.with_name(f"{base_stem}.py")
                if not file_path.exists():
                    return False, f"未找到对应的基础角色文件: {file_path.name}"

            module_name = f"LLM.{file_path.stem}"

            if module_name in sys.modules:
                del sys.modules[module_name]

            module = __import__(module_name, fromlist=[''])
            local_module = self._load_local_override_module(file_path.stem)

            if not hasattr(module, 'provider') or not hasattr(module, 'model'):
                return False, "缺少必需字段"

            self.register_role(module_name, module, local_module=local_module)

            return True, None

        except SyntaxError as e:
            return False, f"语法错误 (第 {e.lineno} 行): {e.msg}"
        except Exception as e:
            return False, f"{type(e).__name__}: {str(e)}"

    def get_roles(self) -> Dict[str, RoleConfig]:
        """获取所有角色"""
        return self.roles_registry.copy()

    def get_default_role(self) -> RoleConfig:
        """获取默认角色"""
        return self.roles_registry.get(RoleConfig.DEFAULT_ROLE_NAME, RoleConfig(name=RoleConfig.DEFAULT_ROLE_NAME, module_name='', enabled=False))

    def get_role_by_name(self, name: str) -> RoleConfig:
        """根据名字获取角色"""
        return self.roles_registry.get(name, RoleConfig(name=RoleConfig.DEFAULT_ROLE_NAME, module_name='', enabled=False))
