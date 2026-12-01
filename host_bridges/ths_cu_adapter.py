# -*- coding: utf-8 -*-
"""同花顺桌面自动化与 win-cu-bridge 统一适配层（Phase 1 + Phase 2）。

设计原则：
1. 默认零抢鼠标、零抢前台焦点：底层原语统一代理至 ``win_cu_bridge``
   的 ``Win32Backend``、``UIABackend`` 与单例 ``LocalOcrEngine``；
2. 零硬耦合可回退：当 ``win_cu_bridge`` 尚未挂载或部分子系统在离线/单测环境
   不可用时，所有封装均提供清晰探测接口与安全回退，绝不破坏既有容器/单测路径；
3. 安全边界不越界：仅封装底层只读探测（窗口枚举/最小化检测/PrintWindow/OCR/UIA）
   及经上层三锚登录页指纹门禁放行的后台点击；绝不削弱或绕过 ``win_cu_bridge.policy``
   对外部 MCP/CLI 的 ``xiadan.exe`` 交易硬拦截。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import logging
import os
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger("aistock.ths_cu_adapter")

IS_WINDOWS = os.name == "nt"
SMTO_ABORTIFHUNG = 0x0002
WM_GETTEXTLENGTH = 0x000E

# 同花顺输入法/气泡等微小覆盖窗口过滤，避免将系统级 IME 浮层误当成最小化主窗
_OVERLAY_TITLE_TOKENS = ("UAC_InputIndicatorOverlayWnd", "MSCTFIME", "Default IME")

_BACKENDS: dict[str, Any] = {}


def is_available() -> bool:
    """探测 win_cu_bridge 核心包是否可导入。"""
    try:
        import win_cu_bridge.ocr_engine  # noqa: F401
        import win_cu_bridge.uia_tree  # noqa: F401
        import win_cu_bridge.win32_api  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


def get_win32_backend() -> Optional[Any]:
    """获取进程级复用的 Win32Backend 单例；不可用返回 None。"""
    if "win32" in _BACKENDS:
        return _BACKENDS["win32"]
    try:
        from win_cu_bridge.win32_api import Win32Backend

        _BACKENDS["win32"] = Win32Backend()
    except Exception:  # noqa: BLE001
        _BACKENDS["win32"] = None
    return _BACKENDS["win32"]


def get_uia_backend() -> Optional[Any]:
    """获取进程级复用的 UIABackend 单例；不可用返回 None。"""
    if "uia" in _BACKENDS:
        return _BACKENDS["uia"]
    try:
        from win_cu_bridge.uia_tree import UIABackend

        _BACKENDS["uia"] = UIABackend()
    except Exception:  # noqa: BLE001
        _BACKENDS["uia"] = None
    return _BACKENDS["uia"]


def get_ocr_engine() -> Optional[Any]:
    """获取进程级复用的 LocalOcrEngine 单例（ch_PP-OCRv4 模型仅加载一次）。"""
    if "ocr" in _BACKENDS:
        return _BACKENDS["ocr"]
    try:
        from win_cu_bridge.ocr_engine import LocalOcrEngine

        _BACKENDS["ocr"] = LocalOcrEngine()
    except Exception:  # noqa: BLE001
        _BACKENDS["ocr"] = None
    return _BACKENDS["ocr"]


def is_image_uniform_blank(image_input: Any) -> bool:
    """检测截屏是否为纯黑/纯色未渲染空帧（例如冷启动未完成首帧绘制或最小化截图）。"""
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        return False

    img = None
    should_close = False
    try:
        if isinstance(image_input, (str, Path)):
            p = Path(image_input)
            if not p.is_file():
                return False
            img = Image.open(p)
            should_close = True
        else:
            img = image_input
        if img is None:
            return False
        rgb = img.convert("RGB")
        # 下采样检测整幅画面各通道最大跨度：<= 3 视为纯色空帧
        small = rgb.resize((64, 64))
        extrema = small.getextrema()
        return all((hi - lo) <= 3 for lo, hi in extrema)
    except Exception:  # noqa: BLE001
        return False
    finally:
        if should_close and img is not None:
            try:
                img.close()
            except Exception:  # noqa: BLE001
                pass


def is_window_minimized(hwnd: int) -> bool:
    """无阻塞探测窗口是否处于最小化态（IsIconic）。"""
    if not hwnd or not IS_WINDOWS:
        return False
    w32 = get_win32_backend()
    if w32 is not None and hasattr(w32, "is_minimized"):
        try:
            return bool(w32.is_minimized(int(hwnd)))
        except Exception:  # noqa: BLE001
            pass
    try:
        return bool(ctypes.windll.user32.IsIconic(wintypes.HWND(int(hwnd))))
    except Exception:  # noqa: BLE001
        return False


def safe_window_text_length(hwnd: int, *, timeout_ms: int = 800) -> int:
    """使用 SendMessageTimeoutW(SMTO_ABORTIFHUNG) 安全探测控件文本长度位，绝不读取密文且防跨进程卡死。"""
    if not hwnd or not IS_WINDOWS:
        return 0
    try:
        u32 = ctypes.windll.user32
        result = ctypes.c_ulong(0)
        ok = u32.SendMessageTimeoutW(
            wintypes.HWND(int(hwnd)),
            wintypes.UINT(WM_GETTEXTLENGTH),
            0,
            0,
            wintypes.UINT(SMTO_ABORTIFHUNG),
            wintypes.UINT(max(100, int(timeout_ms))),
            ctypes.byref(result),
        )
        if ok:
            return int(result.value)
    except Exception:  # noqa: BLE001
        pass
    try:
        return int(ctypes.windll.user32.SendMessageW(int(hwnd), WM_GETTEXTLENGTH, 0, 0))
    except Exception:  # noqa: BLE001
        return 0


def find_lumi_main_windows(
    pids: Iterable[int],
    *,
    include_minimized: bool = False,
) -> list[dict[str, Any]]:
    """枚举 同花顺远航 / lumi.exe 主程序顶层窗，支持识别被最小化的任务栏主窗。"""
    pid_set = {int(p) for p in (pids or []) if int(p) > 0}
    if not pid_set or not IS_WINDOWS:
        return []
    w32 = get_win32_backend()
    if w32 is None:
        return []
    try:
        wins = w32.enumerate_top_windows(include_invisible=False, limit=4096)
    except Exception:  # noqa: BLE001
        return []

    out: list[dict[str, Any]] = []
    for w in wins:
        if int(getattr(w, "pid", 0) or 0) not in pid_set:
            continue
        title = str(getattr(w, "title", "") or "")
        cls = str(getattr(w, "class_name", "") or "")
        if any(tok in title or tok in cls for tok in _OVERLAY_TITLE_TOKENS):
            continue
        rect = list(getattr(w, "rect", [0, 0, 0, 0]) or [0, 0, 0, 0])
        width = int(rect[2] - rect[0]) if len(rect) == 4 else 0
        height = int(rect[3] - rect[1]) if len(rect) == 4 else 0
        minimized = bool(getattr(w, "minimized", False)) or is_window_minimized(int(w.hwnd))
        if width >= 300 and height >= 200 and not minimized:
            out.append({
                "hwnd": int(w.hwnd),
                "pid": int(w.pid),
                "rect": rect,
                "width": width,
                "height": height,
                "area": width * height,
                "title": title,
                "class_name": cls,
                "minimized": False,
            })
        elif include_minimized and minimized:
            out.append({
                "hwnd": int(w.hwnd),
                "pid": int(w.pid),
                "rect": rect,
                "width": width,
                "height": height,
                "area": max(0, width * height),
                "title": title,
                "class_name": cls,
                "minimized": True,
            })

    out.sort(key=lambda item: (0 if not item["minimized"] else 1, -int(item["area"])))
    return out


def capture_window_printwindow(hwnd: int) -> tuple[Any, dict[str, Any]]:
    """经由 win_cu_bridge.Win32Backend 后台离屏 PrintWindow 截图并附带纯黑空帧检测。"""
    w32 = get_win32_backend()
    if w32 is None:
        raise RuntimeError("win_cu_bridge Win32Backend unavailable")
    img, meta = w32.print_window_image(int(hwnd))
    info = dict(meta or {})
    if "is_uniform_blank" not in info:
        info["is_uniform_blank"] = is_image_uniform_blank(img)
    info["is_iconic"] = is_window_minimized(int(hwnd))
    return img, info


def ocr_image_cached(
    image_input: Any,
    *,
    region: Optional[list[int]] = None,
    scale: Optional[float] = None,
) -> dict[str, Any]:
    """使用 win_cu_bridge 单例 LocalOcrEngine 识别文本项，复用 ONNX 会话消除冷重载耗时。
    大图(>=900px)默认 scale=1.0 以避免无谓 4x 放大导致单帧 19s 延迟；小裁剪区保留 scale=2.0。"""
    engine = get_ocr_engine()
    if engine is None:
        return {"items": [], "rows": [], "reader": None, "errors": ["win_cu_bridge_ocr_unavailable"]}
    eff_scale = float(scale) if scale is not None else 1.0
    if scale is None:
        try:
            from PIL import Image

            if region is not None and len(region) == 4:
                rw = max(0, int(region[2]) - int(region[0]))
                rh = max(0, int(region[3]) - int(region[1]))
                eff_scale = 2.0 if max(rw, rh) < 900 else 1.0
            elif isinstance(image_input, (str, Path)) and Path(image_input).is_file():
                with Image.open(image_input) as im:
                    eff_scale = 2.0 if max(im.size) < 900 else 1.0
            elif hasattr(image_input, "size"):
                eff_scale = 2.0 if max(image_input.size) < 900 else 1.0
        except Exception:  # noqa: BLE001
            eff_scale = 1.0
    res = engine.recognize(image_input, region=region, scale=eff_scale)
    items: list[dict[str, Any]] = []
    for raw in res.get("items") or []:
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("text") or "").strip()
        if not text:
            continue
        center = raw.get("center")
        if isinstance(center, (list, tuple)) and len(center) >= 2:
            cx, cy = float(center[0]), float(center[1])
        else:
            cx, cy = float(raw.get("x") or 0.0), float(raw.get("y") or 0.0)
        items.append({
            "text": text,
            "score": float(raw.get("score") or 0.0),
            "x": cx,
            "y": cy,
            "aid": "",
        })
    return {
        "items": items,
        "rows": [],
        "reader": "ocr_local_bridge" if items else None,
        "errors": [],
    }


def scan_uia_tree(
    hwnd: int,
    *,
    max_depth: int = 8,
    max_nodes: int = 400,
    visible_only: bool = False,
    timeout_sec: float = 4.0,
) -> list[dict[str, Any]]:
    """有界 BFS 探测 UIA 控件树（自动密码脱敏与超时保护，绝不阻塞）。"""
    uia = get_uia_backend()
    if uia is None:
        return []
    raw = uia.scan_tree(
        int(hwnd),
        max_depth=max_depth,
        max_nodes=max_nodes,
        visible_only=visible_only,
        timeout_sec=timeout_sec,
    )
    nodes = raw[0] if isinstance(raw, tuple) and len(raw) >= 1 else raw
    return [n.to_dict() if hasattr(n, "to_dict") else dict(n) for n in (nodes or [])]


def post_bg_click(hwnd: int, client_x: int, client_y: int) -> dict[str, Any]:
    """静默后台左键点击（WM_LBUTTONDOWN/UP），不调用 SetCursorPos / SetForegroundWindow。"""
    w32 = get_win32_backend()
    if w32 is None:
        return {"ok": False, "reason": "win32_backend_unavailable"}
    res = w32.post_click(int(hwnd), int(client_x), int(client_y), method="post_message")
    return {"ok": True, "via": "win_cu_bridge_postmessage", **dict(res or {})}


def invoke_uia_login_button(
    panel_hwnd: int,
    *,
    autoid: str = "1006",
    name_contains: str = "登录",
    max_depth: int = 8,
) -> dict[str, Any]:
    """仅限已通过登录页三锚指纹验真的窗口，尝试 via UIA InvokePattern 触发「登录」按钮。"""
    uia = get_uia_backend()
    if uia is None:
        return {"ok": False, "reason": "uia_backend_unavailable"}
    nodes = scan_uia_tree(
        int(panel_hwnd),
        max_depth=max_depth,
        max_nodes=400,
        visible_only=True,
        timeout_sec=3.5,
    )
    target: Optional[dict[str, Any]] = None
    for n in nodes:
        if n.get("control_type") != "Button":
            continue
        if not n.get("is_enabled", True):
            continue
        aid = str(n.get("automation_id") or "").strip()
        nm = str(n.get("name") or "").strip()
        if (autoid and aid == autoid) or (name_contains and name_contains in nm):
            target = n
            break
    if target is None:
        return {"ok": False, "reason": "uia_login_button_not_found"}

    res = uia.perform_pattern_action(
        int(panel_hwnd),
        automation_id=str(target.get("automation_id") or "") or None,
        name=str(target.get("name") or "") or None,
        control_type="Button",
        action="invoke",
        max_depth=max_depth,
    )
    if res.get("ok"):
        return {
            "ok": True,
            "via": "uia_invoke",
            "hwnd": int(target.get("native_hwnd") or panel_hwnd),
            "rect": list(target.get("rect") or [0, 0, 0, 0]),
            "name": str(target.get("name") or ""),
        }
    return {"ok": False, "reason": str(res.get("error") or "uia_invoke_failed"), "target": target}
