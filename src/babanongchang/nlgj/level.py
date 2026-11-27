"""Read the level number shown in the game header."""

from __future__ import annotations

import re
import subprocess

import cv2
import numpy as np

from babanongchang.nlgj.ocr import ScreenReader
from babanongchang.winproc import hidden_subprocess_kwargs

# The play loop accepts 关卡100, 关卡:100, and 关卡：100 in the top band.
_LEVEL = re.compile(r"关卡[:：]?(\d+)")
HEADER_FRACTION = 0.14


class LevelReadError(Exception):
    pass


def level_from_header(lines: list[tuple[str, float, int, int]]) -> int | None:
    found = None
    for text, _, _, _ in lines:
        match = _LEVEL.search(text)
        if match:
            found = int(match[1])
    return found


def read_current_level(serial: str, adb: str = "adb") -> int:
    try:
        raw = subprocess.check_output(
            [adb, "-s", serial, "exec-out", "screencap", "-p"],
            stderr=subprocess.PIPE,
            timeout=20,
            **hidden_subprocess_kwargs(),
        )
    except FileNotFoundError as exc:
        raise LevelReadError("找不到 adb，请先将 Android platform-tools 加入 PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise LevelReadError("截图超时，请确认设备已解锁并停留在关卡页面") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", errors="replace").strip()
        raise LevelReadError(detail or "截图失败，请确认设备已连接并停留在关卡页面") from exc
    image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    if image is None or image.size == 0:
        raise LevelReadError("无法解码设备截图，请确认屏幕未锁定")
    crop = image[: round(image.shape[0] * HEADER_FRACTION)]
    level = level_from_header(ScreenReader().read(crop))
    if level is None:
        raise LevelReadError("没有识别到当前关卡，请先打开挪了个箭并进入关卡页面")
    return level
