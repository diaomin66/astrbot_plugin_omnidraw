"""节点默认参数串解析。

节点默认参数（图像节点的「默认参数」输入窗）与指令里的附加参数语法一致，
支持 ``--size 3840x2160, --quality max`` 这类写法，逗号、分号、换行都能分隔多组。
"""

import re
from typing import Any, Dict

from .parser import CommandParser

# 只在分隔符后面紧跟 --key 时切分，避免把参数值内部的普通逗号一起切断。
_DEFAULT_PARAM_SPLIT_RE = re.compile(r"\s*[,，;；\n]+\s*(?=--[a-zA-Z0-9_-]+)")
_DEFAULT_COMMAND_PARSER = CommandParser()


def parse_default_params(text: str) -> Dict[str, Any]:
    """解析节点默认参数串，语法与指令里的附加参数一致。

    示例：``--size 3840x2160, --quality high --background transparent``
    逗号、分号、换行都能分隔多组；漏写 ``--`` 前缀的段会自动补齐。
    """
    raw = str(text or "").strip()
    if not raw:
        return {}
    parsed: Dict[str, Any] = {}
    for chunk in _DEFAULT_PARAM_SPLIT_RE.split(raw):
        chunk = chunk.strip()
        if not chunk:
            continue
        if not chunk.startswith("--"):
            chunk = "--" + chunk
        _, kwargs = _DEFAULT_COMMAND_PARSER.parse(chunk)
        for key, value in kwargs.items():
            parsed[str(key)] = value
    return parsed
