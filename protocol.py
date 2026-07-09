"""不依赖第三方包的协议解析工具，供主程序和离线测试复用。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Union
from urllib.parse import unquote


class ProtocolError(RuntimeError):
    pass


def nested_get(value: dict[str, Any], path: str) -> Any:
    current: Any = value
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            raise ProtocolError(f"响应中找不到字段：{path}")
        current = current[part]
    return current


def decode_frame(raw: Union[str, bytes]) -> list[Any]:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    frame = json.loads(raw)
    if not isinstance(frame, list) or not frame:
        raise ProtocolError(f"无法识别的 WebSocket 帧：{str(frame)[:200]}")
    if len(frame) > 1 and isinstance(frame[1], str):
        try:
            frame[1] = json.loads(frame[1])
        except json.JSONDecodeError:
            pass
    return frame


def filename_from_disposition(value: str) -> str:
    utf8 = re.search(r"filename\*=UTF-8''([^;]+)", value, re.I)
    if utf8:
        return Path(unquote(utf8.group(1))).name
    plain = re.search(r'filename="?([^";]+)', value, re.I)
    if plain:
        return Path(plain.group(1)).name
    return "thinkingdata_export.csv"
