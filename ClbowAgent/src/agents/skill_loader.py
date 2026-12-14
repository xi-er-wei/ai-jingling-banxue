import os
import json
import sys
import importlib.util

import yaml
from pydantic import create_model
from langchain_core.tools import StructuredTool


def load_skills_from_dir(skills_base_dir: str) -> list[StructuredTool]:
    """
    扫描目录并动态加载 Skills，编译为 LangChain Tool 供 Agent 统一调度。

    支持两种格式 (同一目录优先识别标准格式):

    1. 标准 Agent Skills 格式 (推荐):
        skill_name/
        ├── SKILL.md      # YAML frontmatter: name/description/type/parameters
        │                 #   - type: code   -> 执行型, 加载同目录 execute.py
        │                 #   - type: prompt -> 提示词型, 正文即提示词模板
        ├── execute.py    # (执行型) 提供 execute(**kwargs) 函数
        └── resources/    # (可选) 资源目录

    2. 旧版格式 (向后兼容):
        skill_name/
        ├── config.json   # name/description/parameters
        ├── execute.py    # 执行型
        └── skill.md      # 提示词型
    """
    tools = []
    if not os.path.exists(skills_base_dir):
        return tools

    for skill_name in os.listdir(skills_base_dir):
        if skill_name.startswith("_") or skill_name.startswith("."):
            continue
        skill_dir = os.path.join(skills_base_dir, skill_name)
        if not os.path.isdir(skill_dir):
            continue

        tool = None

        # 优先: 标准 SKILL.md 格式
        # (Windows 文件系统不区分大小写, 需用 listdir 精确匹配, 避免旧格式 skill.md 误判)
        if "SKILL.md" in os.listdir(skill_dir):
            skill_md_path = os.path.join(skill_dir, "SKILL.md")
            try:
                meta, body = _parse_skill_md(skill_md_path)
                tool = _build_standard_skill_tool(skill_dir, meta, body)
            except Exception as e:
                print(f"[Skill Loader] 加载标准技能 {skill_dir} 失败: {e}")

        # 兼容: 旧版 config.json 格式
        if tool is None:
            config_path = os.path.join(skill_dir, "config.json")
            if os.path.exists(config_path):
                execute_path = os.path.join(skill_dir, "execute.py")
                prompt_path = os.path.join(skill_dir, "skill.md")
                try:
                    if os.path.exists(execute_path):
                        tool = _build_executable_skill_tool(skill_dir, config_path, execute_path)
                    elif os.path.exists(prompt_path):
                        tool = _build_skill_tool(skill_dir, config_path, prompt_path)
                except Exception as e:
                    print(f"[Skill Loader] 加载技能 {skill_dir} 失败: {e}")

        if tool:
            tools.append(tool)

    return tools


# ---------- 标准 SKILL.md 格式 ----------
def _parse_skill_md(skill_md_path: str) -> tuple[dict, str]:
    """解析 SKILL.md: 分离 YAML frontmatter 与 Markdown 正文

    Returns:
        (frontmatter 字典, 正文文本)
    """
    with open(skill_md_path, 'r', encoding='utf-8') as f:
        content = f.read()

    if not content.startswith('---'):
        raise ValueError("SKILL.md 必须以 '---' 开头声明 YAML frontmatter")

    parts = content.split('---', 2)
    if len(parts) < 3:
        raise ValueError("SKILL.md frontmatter 未正确闭合")

    meta = yaml.safe_load(parts[1])
    if not isinstance(meta, dict) or not meta.get("name"):
        raise ValueError("SKILL.md frontmatter 缺少 name 字段")

    return meta, parts[2].strip()


def _build_standard_skill_tool(skill_dir: str, meta: dict, body: str) -> StructuredTool:
    """将标准 SKILL.md 技能目录编译为大模型可调用的 Tool

    frontmatter 字段:
        name:        技能名 (即工具名)
        description: 工具描述 (何时调用)
        type:        code (执行型) | prompt (提示词型)
        parameters:  JSON Schema 风格参数定义 (properties/required)
    """
    name = meta["name"]
    description = meta.get("description", "")
    skill_type = meta.get("type", "prompt")
    parameters = meta.get("parameters", {}) or {}

    if skill_type == "code":
        execute_path = os.path.join(skill_dir, "execute.py")
        if not os.path.exists(execute_path):
            raise FileNotFoundError(f"执行型技能 {name} 缺少 execute.py")
        skill_func = _load_execute_module(name, execute_path)
    else:
        if not body:
            raise ValueError(f"提示词型技能 {name} 的 SKILL.md 正文为空")
        skill_func = _make_prompt_func(body)

    return StructuredTool.from_function(
        func=skill_func,
        name=name,
        description=description,
        args_schema=_build_args_schema(name, parameters)
    )


# ---------- 旧版 config.json 格式 (向后兼容) ----------
def _build_skill_tool(skill_dir: str, config_path: str, prompt_path: str) -> StructuredTool:
        """将单个旧版提示词型 Skill 目录编译为大模型可调用的 Tool"""
        with open(config_path, 'r', encoding='utf-8') as f:
            config = json.load(f)

        with open(prompt_path, 'r', encoding='utf-8') as f:
            prompt_template = f.read()

        name = config.get("name")
        description = config.get("description")

        return StructuredTool.from_function(
            func=_make_prompt_func(prompt_template),
            name=name,
            description=description,
            args_schema=_build_args_schema(name, config.get("parameters", {}))
        )


def _build_executable_skill_tool(skill_dir: str, config_path: str, execute_path: str) -> StructuredTool:
        """将旧版执行型 Skill 目录编译为大模型可调用的 Tool"""
        with open(config_path, 'r', encoding='utf-8') as f:
            config = json.load(f)

        name = config.get("name")
        description = config.get("description")

        return StructuredTool.from_function(
            func=_load_execute_module(name, execute_path),
            name=name,
            description=description,
            args_schema=_build_args_schema(name, config.get("parameters", {}))
        )


# ---------- 公共构件 ----------
def _make_prompt_func(prompt_template: str):
    """生成提示词型技能的执行函数: 渲染模板后发起二次 LLM 调用"""
    def skill_func(**kwargs) -> str:
        # 此处延迟引入，避免循环依赖
        from ..core.llm import get_llm
        llm = get_llm()

        # 渲染提示词模板（简单替换双大括号变量，如 {{input}}）
        rendered_prompt = prompt_template
        for k, v in kwargs.items():
            rendered_prompt = rendered_prompt.replace(f"{{{{{k}}}}}", str(v))

        # 发起二次大模型调用，专用于执行此技能
        messages = [
            {"role": "system", "content": rendered_prompt},
            {"role": "user", "content": "请严格按照上述技能定义处理数据。"}
        ]
        response = llm.invoke(messages)
        return response.content if hasattr(response, "content") else str(response)
    return skill_func


def _load_execute_module(name: str, execute_path: str):
    """动态加载 execute.py 模块并返回其 execute 函数"""
    module_name = f"skill_{name}_execute"
    spec = importlib.util.spec_from_file_location(module_name, execute_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)

    if not hasattr(module, "execute"):
        raise AttributeError(f"技能 execute.py 缺少 execute 函数: {execute_path}")
    return module.execute


def _build_args_schema(name: str, parameters: dict):
    """从 JSON Schema 风格参数定义构建 Pydantic Schema (供 tool-calling)"""
    properties = (parameters or {}).get("properties", {})
    fields = {}
    for k, v in properties.items():
        # 这里简化处理，统一认为所有参数都是 string 且必填
        fields[k] = (str, ...)
    return create_model(f"{name}Args", **fields) if fields else None
