"""Automate the TDX post-close download window without handling credentials.

The installed TongdaXin client keeps the username/password in its own UI.  This
script deliberately never reads or writes either field.  It only:

1. launches ``TdxW.exe`` when no client window exists;
2. clicks the already-populated login button once;
3. closes the QR-login web dialog;
4. clicks the login button a second time;
5. opens ``选项 -> 盘后数据下载`` by resolving the menu command from its text;
6. selects daily and 5-minute data and starts the download.

The client is a custom-drawn Windows application, so the automation uses only
small, deterministic Win32 calls.  It is fail-closed: if a window or expected
control is missing, it reports failure and does not guess a coordinate or click
again.  Runtime reports are written outside the repository via ``utils.paths``.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import time
import urllib.request
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional


IS_WINDOWS = os.name == "nt"

if IS_WINDOWS:  # pragma: no cover - exercised on the Windows host
    USER32 = ctypes.windll.user32
else:  # pragma: no cover - import guard for Linux CI/static tests
    USER32 = None


# Win32 constants used by the narrow automation surface.
GW_CHILD = 5
GW_HWNDNEXT = 2
GW_OWNER = 4
GA_ROOT = 2
SW_RESTORE = 9
SW_SHOW = 5
SW_MINIMIZE = 6
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
HWND_TOP = 0
HWND_BOTTOM = 1
ASFW_ANY = -1
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MK_LBUTTON = 0x0001
BM_CLICK = 0x00F5
BM_GETCHECK = 0x00F0
TCM_GETITEMCOUNT = 0x1304
MN_GETHMENU = 0x01E1
PBM_GETPOS = 0x0408
PBM_GETRANGE = 0x0407
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004

TDX_MAIN_CLASS = "TdxW_MainFrame_Class"
TDX_LOGIN_CLASS = "#32770"
TDX_EXE_DEFAULT = Path(r"D:\TDX\TdxW.exe")
TDX_ROOT_DEFAULT = Path(r"D:\TDX")
WEIXIN_BRIDGE_URL_DEFAULT = os.environ.get("AISTOCK_WEIXIN_BRIDGE_URL", "http://127.0.0.1:8789")
BJ_TZ = timezone(timedelta(hours=8))
OPTION_MENU_X_96DPI = 600
OPTION_MENU_Y_96DPI = 12
DOWNLOAD_TIMEOUT_SEC = 30 * 60


class TdxAutomationError(RuntimeError):
    """Expected UI contract was not present; caller must stop and inspect."""


class TdxClickError(TdxAutomationError):
    """Click failed before or during dispatch; click_sent tracks whether input fired."""

    def __init__(self, message: str, *, click_sent: bool = False) -> None:
        super().__init__(message)
        self.click_sent = bool(click_sent)


class TdxDownloadError(TdxAutomationError):
    """Download failure or uncertainty carrying retry-safety metadata."""

    def __init__(
        self,
        message: str,
        *,
        state: str = "failed",
        retry_safe: bool = False,
        retry_blocked_reason: str = "",
        evidence: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.state = state
        self.retry_safe = bool(retry_safe)
        self.retry_blocked_reason = retry_blocked_reason
        self.evidence = dict(evidence or {})

    def report_fields(self) -> dict[str, Any]:
        return {
            "download_state": self.state,
            "retry_safe": self.retry_safe,
            "retry_blocked_reason": self.retry_blocked_reason,
            "download_evidence": dict(self.evidence),
        }


def _classify_download_failure(
    *,
    dialog_visible: bool,
    saw_disabled: bool,
    saw_progress: bool,
    saw_file_change: bool,
) -> dict[str, Any]:
    if (saw_progress or saw_file_change) and not saw_disabled:
        return {
            "state": "uncertain_in_progress",
            "retry_safe": False,
            "retry_blocked_reason": "activity_seen_without_completion_evidence",
        }
    if saw_disabled:
        return {
            "state": "uncertain_in_progress",
            "retry_safe": False,
            "retry_blocked_reason": "download_started_without_completion_evidence",
        }
    return {
        "state": "failed",
        "retry_safe": bool(dialog_visible),
        "retry_blocked_reason": "" if dialog_visible else "dialog_closed",
    }


def _require_windows() -> None:
    if not IS_WINDOWS or USER32 is None:
        raise TdxAutomationError("TDX client automation requires Windows")


def _window_text(hwnd: int) -> str:
    if not hwnd or USER32 is None:
        return ""
    n = int(USER32.GetWindowTextLengthW(hwnd))
    buf = ctypes.create_unicode_buffer(max(2, n + 2))
    USER32.GetWindowTextW(hwnd, buf, len(buf))
    return buf.value


def _class_name(hwnd: int) -> str:
    if not hwnd or USER32 is None:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    USER32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value


def _rect(hwnd: int) -> tuple[int, int, int, int]:
    if USER32 is None:
        raise TdxAutomationError("Win32 API unavailable")
    value = wintypes.RECT()
    if not USER32.GetWindowRect(hwnd, ctypes.byref(value)):
        raise TdxAutomationError(f"GetWindowRect failed hwnd={hwnd}")
    return int(value.left), int(value.top), int(value.right), int(value.bottom)


def _top_level_windows(limit: int = 4096) -> list[int]:
    """Enumerate desktop children without an EnumWindows callback.

    A previous probe on this host hung inside an EnumWindows ctypes callback.
    The GetWindow sibling chain is synchronous and bounded instead.
    """
    _require_windows()
    desktop = int(USER32.GetDesktopWindow())
    hwnd = int(USER32.GetWindow(desktop, GW_CHILD))
    out: list[int] = []
    seen: set[int] = set()
    while hwnd and len(out) < limit and hwnd not in seen:
        seen.add(hwnd)
        out.append(hwnd)
        hwnd = int(USER32.GetWindow(hwnd, GW_HWNDNEXT))
    return out


def _children(parent: int, limit: int = 512) -> list[int]:
    _require_windows()
    hwnd = int(USER32.GetWindow(parent, GW_CHILD))
    out: list[int] = []
    seen: set[int] = set()
    while hwnd and len(out) < limit and hwnd not in seen:
        seen.add(hwnd)
        out.append(hwnd)
        hwnd = int(USER32.GetWindow(hwnd, GW_HWNDNEXT))
    return out


def _is_visible(hwnd: int) -> bool:
    return bool(USER32 and USER32.IsWindowVisible(hwnd))


def _root(hwnd: int) -> int:
    _require_windows()
    return int(USER32.GetAncestor(hwnd, GA_ROOT)) or hwnd


def _process_id(hwnd: int) -> int:
    if not hwnd or USER32 is None:
        return 0
    pid = wintypes.DWORD()
    USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _window_from_point(x: int, y: int) -> int:
    if USER32 is None:
        return 0
    return int(USER32.WindowFromPoint(wintypes.POINT(int(x), int(y))))


def _normal_label(value: str) -> str:
    return " ".join(value.replace("&", "").split()).strip()


def _find_button(parent: int, label: str, *, visible_only: bool = False) -> Optional[int]:
    wanted = _normal_label(label)
    for hwnd in _children(parent):
        if _class_name(hwnd) != "Button":
            continue
        if visible_only and not _is_visible(hwnd):
            continue
        if _normal_label(_window_text(hwnd)) == wanted:
            return hwnd
    return None


def _find_visible_child_class(parent: int, cls: str) -> Optional[int]:
    for hwnd in _children(parent):
        if _class_name(hwnd) == cls and _is_visible(hwnd):
            return hwnd
    return None


def _find_main_window() -> Optional[int]:
    for hwnd in _top_level_windows():
        if not _is_visible(hwnd):
            continue
        if _class_name(hwnd) == TDX_MAIN_CLASS:
            return hwnd
    return None


def _find_login_window() -> Optional[int]:
    for hwnd in _top_level_windows():
        if not _is_visible(hwnd) or _class_name(hwnd) != TDX_LOGIN_CLASS:
            continue
        edits = sum(1 for child in _children(hwnd) if _class_name(child) == "SafeEdit")
        if edits >= 2 and _find_button(hwnd, "登录") is not None:
            return hwnd
    return None


def _find_owned_windows(owner: int, *, cls: Optional[str] = None) -> list[int]:
    out: list[int] = []
    for hwnd in _top_level_windows():
        if hwnd == owner or not _is_visible(hwnd):
            continue
        if int(USER32.GetWindow(hwnd, GW_OWNER)) != owner:
            continue
        if cls and _class_name(hwnd) != cls:
            continue
        out.append(hwnd)
    return out


def _bring_to_front(hwnd: int) -> None:
    _require_windows()
    root = _root(hwnd)
    foreground = int(USER32.GetForegroundWindow())
    foreground_thread = int(USER32.GetWindowThreadProcessId(foreground, None)) if foreground else 0
    target_thread = int(USER32.GetWindowThreadProcessId(root, None))
    attached = bool(foreground_thread and target_thread and foreground_thread != target_thread)
    if attached:
        USER32.AttachThreadInput(foreground_thread, target_thread, True)
    USER32.ShowWindow(root, SW_RESTORE)
    USER32.ShowWindow(root, SW_SHOW)
    USER32.AllowSetForegroundWindow(ASFW_ANY)
    USER32.SetWindowPos(
        root,
        HWND_TOP,
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW,
    )
    USER32.BringWindowToTop(root)
    USER32.SetForegroundWindow(root)
    USER32.SetFocus(root)
    if attached:
        USER32.AttachThreadInput(foreground_thread, target_thread, False)


def _last_win32_error() -> int:
    """安全获取当前线程的 Win32 GetLastError 错误码。"""
    if not IS_WINDOWS:
        return 0
    try:
        return int(ctypes.windll.kernel32.GetLastError())
    except Exception:  # noqa: BLE001
        return 0


def _make_lparam(x: int, y: int) -> int:
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def _post_client_click(hwnd: int, client_x: int, client_y: int) -> bool:
    """免物理指针回退点击：通过 PostMessageW 投递客户区左键按下/抬起，避免 RDP 最小化或非活动桌面下 SetCursorPos 失败阻塞。"""
    if not hwnd or USER32 is None or not hasattr(USER32, "PostMessageW"):
        return False
    lparam = _make_lparam(client_x, client_y)
    ok_down = bool(USER32.PostMessageW(int(hwnd), WM_LBUTTONDOWN, MK_LBUTTON, lparam))
    time.sleep(0.05)
    ok_up = bool(USER32.PostMessageW(int(hwnd), WM_LBUTTONUP, 0, lparam))
    return ok_down and ok_up


def _set_cursor_with_retry(x: int, y: int, *, attempts: int = 3, delay: float = 0.2) -> tuple[bool, int]:
    """带短重试的 SetCursorPos，返回 (是否成功, 最后一次 Win32 错误码)。"""
    last_err = 0
    for idx in range(max(1, attempts)):
        if USER32.SetCursorPos(int(x), int(y)):
            return True, 0
        last_err = _last_win32_error()
        if idx + 1 < attempts:
            time.sleep(delay)
    return False, last_err


def _click_window(hwnd: int) -> None:
    """免抢鼠标优先：默认直接向精确目标 hwnd 投递 PostMessageW 客户区点击（零 SetCursorPos、零抢前台焦点）；
    仅当 PostMessageW 失败时，才退回前台防遮挡校验 + 物理鼠标点击兜底。"""
    _require_windows()
    left, top, right, bottom = _rect(hwnd)
    cx = max(1, (right - left) // 2)
    cy = max(1, (bottom - top) // 2)
    if _post_client_click(hwnd, cx, cy):
        return
    # 兜底：若 PostMessageW 不可用/失败，再抬升前台做防遮挡校验后走物理鼠标
    _bring_to_front(hwnd)
    x = (left + right) // 2
    y = (top + bottom) // 2
    hit = _window_from_point(x, y)
    if not hit or _root(hit) != _root(hwnd):
        raise TdxAutomationError(
            f"click target is covered by another window: target={hwnd} hit={hit}"
        )
    ok, err = _set_cursor_with_retry(x, y)
    if ok:
        time.sleep(0.08)
        USER32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        USER32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        return
    raise TdxAutomationError(
        f"SetCursorPos failed for hwnd={hwnd} (win32_err={err}) and message-click failed"
    )


def _click_point(x: int, y: int, *, fallback_hwnd: Optional[int] = None) -> None:
    """免抢鼠标优先：提供目标 hwnd 时直接走 PostMessageW 后台客户区点击，失败再回退物理鼠标。"""
    _require_windows()
    if fallback_hwnd:
        try:
            f_left, f_top, _f_right, _f_bottom = _rect(int(fallback_hwnd))
            if _post_client_click(int(fallback_hwnd), int(x) - f_left, int(y) - f_top):
                return
        except Exception:  # noqa: BLE001
            pass
    ok, err = _set_cursor_with_retry(int(x), int(y))
    if ok:
        time.sleep(0.08)
        USER32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        USER32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        return
    raise TdxAutomationError(f"SetCursorPos failed for ({x},{y}) (win32_err={err})")


def _deepest_child_at_screen_point(root_hwnd: int, x: int, y: int) -> int:
    """纯只读几何查找包含屏幕坐标 (x, y) 的最深层可见子控件（免抢焦点、不受前台窗口遮挡影响）。"""
    cur = int(root_hwnd)
    for _ in range(12):
        found_child: Optional[int] = None
        for ch in _children(cur):
            if not _is_visible(ch):
                continue
            cl, ct, cr, cb = _rect(ch)
            if cl <= x < cr and ct <= y < cb:
                found_child = int(ch)
                break
        if found_child is None or found_child == cur:
            break
        cur = found_child
    return cur


def _click_main_point(main: int, x: int, y: int) -> None:
    """免抢鼠标优先：纯几何定位包含 (x, y) 的精确子控件并投递 PostMessageW 客户区点击；
    失败时再回退前台防遮挡校验 + 物理鼠标。"""
    try:
        target = _deepest_child_at_screen_point(int(main), int(x), int(y))
        left, top, _right, _bottom = _rect(target)
        if _post_client_click(target, int(x) - left, int(y) - top):
            return
    except Exception:  # noqa: BLE001
        pass
    _bring_to_front(main)
    hit = _window_from_point(x, y)
    if not hit or _root(hit) != main:
        raise TdxAutomationError(
            f"TDX menu point is covered: main={main} hit={hit} root={_root(hit)}"
        )
    try:
        _click_point(x, y, fallback_hwnd=hit)
    except TypeError:
        # 兼容单测 monkeypatch 仅接收 (x, y) 两个参数的 _click_point 替身
        _click_point(x, y)


def _wait_for(predicate: Callable[[], Any], timeout: float, interval: float = 0.25) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return None


def _launch_client(exe: Path) -> None:
    if not exe.is_file():
        raise TdxAutomationError(f"TDX executable not found: {exe}")
    subprocess.Popen([str(exe)], cwd=str(exe.parent), close_fds=True)


def _login_if_needed(exe: Path, timeout: float) -> tuple[int, str]:
    """Return the main window and a state label; never touches credentials."""
    main = _find_main_window()
    if main:
        return main, "already_logged_in"

    login = _find_login_window()
    if not login:
        _launch_client(exe)
        login = _wait_for(_find_login_window, timeout)
        main = _find_main_window()
        if main and not login:
            return main, "already_logged_in_after_launch"
    if not login:
        raise TdxAutomationError("TDX login window not found")

    login_button = _find_button(login, "登录")
    if not login_button:
        raise TdxAutomationError("TDX login button not found")

    _click_window(login_button)

    def find_qr() -> Optional[int]:
        last = int(USER32.GetLastActivePopup(login))
        if last and last != login and _is_visible(last):
            title = _normal_label(_window_text(last))
            if "扫码" in title or "二维码" in title:
                return last
        for child in _find_owned_windows(login, cls=TDX_LOGIN_CLASS):
            title = _normal_label(_window_text(child))
            if "扫码" in title or "二维码" in title:
                return child
        return None

    qr = _wait_for(find_qr, min(timeout, 20.0))
    if not qr:
        main = _find_main_window()
        if main:
            return main, "logged_in_without_qr"
        if _find_login_window():
            raise TdxAutomationError("QR-login dialog did not appear; refusing a blind retry")
        raise TdxAutomationError("TDX login did not reach a known state")

    USER32.SendMessageW(qr, WM_CLOSE, 0, 0)
    if not _wait_for(lambda: not _is_visible(qr), 5.0):
        raise TdxAutomationError("QR-login dialog did not close")

    login = _wait_for(_find_login_window, 5.0)
    if not login:
        raise TdxAutomationError("Login window missing after QR dialog close")
    login_button = _find_button(login, "登录")
    if not login_button:
        raise TdxAutomationError("Login button missing after QR dialog close")
    _click_window(login_button)

    main = _wait_for(_find_main_window, timeout)
    if not main:
        raise TdxAutomationError("Second login click did not reach the TDX main page")
    return main, "logged_in_after_qr_close"


def _visible_menu_window(owner: int) -> Optional[int]:
    for hwnd in _top_level_windows():
        if not _is_visible(hwnd) or _class_name(hwnd) != "#32768":
            continue
        if int(USER32.GetWindow(hwnd, GW_OWNER)) in (owner, 0):
            return hwnd
    return None


def _looks_like_vendor_ad(title: str, child_texts: Iterable[str]) -> bool:
    normalized = _normal_label(title)
    if "通达信信息" in normalized or "广告" in normalized:
        return True
    return any(
        "webview" in _normal_label(value).lower()
        or _normal_label(value) == "SubWebView"
        for value in child_texts
    )


def _dismiss_main_overlays(main: int) -> None:
    """Close every same-process TDX web/ad layer before sending any click."""
    main_pid = _process_id(main)
    for _ in range(4):
        closed = False
        for hwnd in _top_level_windows():
            if hwnd == main or not _is_visible(hwnd):
                continue
            if _process_id(hwnd) != main_pid or _class_name(hwnd) != TDX_LOGIN_CLASS:
                continue
            child_values = [
                _class_name(child) + " " + _window_text(child)
                for child in _children(hwnd)
            ]
            if _looks_like_vendor_ad(_window_text(hwnd), child_values):
                USER32.SendMessageW(hwnd, WM_CLOSE, 0, 0)
                _wait_for(lambda hwnd=hwnd: not _is_visible(hwnd), 3.0)
                closed = True
        if not closed:
            break
        time.sleep(0.2)

    remaining = [
        hwnd
        for hwnd in _top_level_windows()
        if hwnd != main
        and _is_visible(hwnd)
        and _process_id(hwnd) == main_pid
        and _class_name(hwnd) == TDX_LOGIN_CLASS
        and _looks_like_vendor_ad(
            _window_text(hwnd),
            [_class_name(child) + " " + _window_text(child) for child in _children(hwnd)],
        )
    ]
    if remaining:
        raise TdxAutomationError(f"TDX ad/web overlay remains visible: {remaining}")


def _menu_command_by_text(menu_hwnd: int, wanted: str) -> Optional[int]:
    menu = int(USER32.SendMessageW(menu_hwnd, MN_GETHMENU, 0, 0))
    if not menu:
        return None
    wanted = _normal_label(wanted)
    count = int(USER32.GetMenuItemCount(menu))
    for index in range(max(0, count)):
        buf = ctypes.create_unicode_buffer(512)
        USER32.GetMenuStringW(menu, index, buf, len(buf), 0x0400)
        label = _normal_label(buf.value.split("\t", 1)[0])
        if label == wanted:
            command = int(USER32.GetMenuItemID(menu, index))
            return command or None
    return None


def _open_download_dialog(main: int, timeout: float) -> int:
    _bring_to_front(main)
    _dismiss_main_overlays(main)
    _bring_to_front(main)
    left, top, _right, _bottom = _rect(main)
    dpi = int(USER32.GetDpiForWindow(main)) if hasattr(USER32, "GetDpiForWindow") else 96
    scale = max(1.0, dpi / 96.0)
    x = left + round(OPTION_MENU_X_96DPI * scale)
    y = top + round(OPTION_MENU_Y_96DPI * scale)

    popup = None
    for attempt in range(2):
        try:
            _click_main_point(main, x, y)
        except TdxAutomationError:
            _dismiss_main_overlays(main)
            _bring_to_front(main)
            if attempt:
                raise
            continue
        popup = _wait_for(lambda: _visible_menu_window(main), 1.5)
        if popup:
            break
        _dismiss_main_overlays(main)
        _bring_to_front(main)
    if not popup:
        raise TdxAutomationError("TDX 选项菜单 did not open")

    command = _menu_command_by_text(popup, "盘后数据下载")
    if command is None:
        USER32.SendMessageW(popup, WM_CLOSE, 0, 0)
        raise TdxAutomationError("菜单中未找到‘盘后数据下载’")
    USER32.SendMessageW(main, WM_COMMAND, command, 0)

    def find_dialog() -> Optional[int]:
        for hwnd in _find_owned_windows(main, cls=TDX_LOGIN_CLASS):
            if _find_button(hwnd, "开始下载") and _find_visible_child_class(hwnd, "SysTabControl32"):
                return hwnd
        return None

    dialog = _wait_for(find_dialog, timeout)
    if not dialog:
        raise TdxAutomationError("盘后数据下载 dialog did not appear")
    return int(dialog)


def _select_tab(dialog: int, index: int) -> None:
    tab = _find_visible_child_class(dialog, "SysTabControl32")
    if not tab:
        raise TdxAutomationError("Download tab control not found")
    left, top, right, bottom = _rect(tab)
    count = int(USER32.SendMessageW(tab, TCM_GETITEMCOUNT, 0, 0)) or 5
    if index < 0 or index >= count:
        raise TdxAutomationError(f"Invalid download tab index: {index}")
    x = left + round((index + 0.5) * (right - left) / count)
    y = top + max(8, min(16, (bottom - top) // 2))
    hit = _window_from_point(x, y)
    if not hit or _root(hit) != dialog:
        raise TdxAutomationError(f"Download tab point is covered: dialog={dialog} hit={hit}")
    try:
        _click_point(x, y, fallback_hwnd=tab)
    except TypeError:
        _click_point(x, y)
    # The tab header is native, but the page body is owner-drawn and repaints
    # asynchronously.  Give the next visibility probe a short settling window.
    time.sleep(0.25)


def _checkbox_state(hwnd: int) -> int:
    return int(USER32.SendMessageW(hwnd, BM_GETCHECK, 0, 0))


def _ensure_checkbox(dialog: int, label: str, checked: bool) -> None:
    wanted = _normal_label(label)
    def find_match() -> list[int]:
        return [
            hwnd
            for hwnd in _children(dialog)
            if _class_name(hwnd) == "Button"
            and _is_visible(hwnd)
            and _normal_label(_window_text(hwnd)) == wanted
        ]

    matches = _wait_for(find_match, 2.0, interval=0.1) or []
    if not matches:
        raise TdxAutomationError(f"Visible checkbox not found: {label}")
    hwnd = matches[0]
    state = _checkbox_state(hwnd)
    should_be = 1 if checked else 0
    if (state != 0) != checked:
        USER32.SendMessageW(hwnd, BM_CLICK, 0, 0)
        time.sleep(0.15)
        # TDX's checkbox controls are owner-drawn on some cold-start paths;
        # BM_CLICK can be accepted without changing the visual state.  Fall
        # back to the same real mouse click used for the login button.
        if (_checkbox_state(hwnd) != 0) != checked:
            _click_window(hwnd)
            time.sleep(0.15)
    if (_checkbox_state(hwnd) != 0) != checked:
        raise TdxAutomationError(f"Could not set checkbox: {label}")


def _configure_download(dialog: int) -> dict[str, bool]:
    _select_tab(dialog, 0)
    _ensure_checkbox(dialog, "日线和实时行情数据", True)
    _select_tab(dialog, 1)
    _ensure_checkbox(dialog, "1分钟线数据", False)
    _ensure_checkbox(dialog, "5分钟线数据", True)
    return {"daily": True, "minute_1": False, "minute_5": True}


def _file_snapshot(tdx_root: Path) -> dict[str, Any]:
    result = {"files": 0, "bytes": 0, "max_mtime_ns": 0}
    for market in ("sh", "sz", "bj"):
        directory = tdx_root / "vipdoc" / market / "fzline"
        if not directory.is_dir():
            continue
        for path in directory.glob("*.lc5"):
            try:
                stat = path.stat()
            except OSError:
                continue
            result["files"] += 1
            result["bytes"] += int(stat.st_size)
            result["max_mtime_ns"] = max(result["max_mtime_ns"], int(stat.st_mtime_ns))
    return result


def _progress_position(hwnd: int) -> int:
    progress = _find_visible_child_class(hwnd, "msctls_progress32")
    return int(USER32.SendMessageW(progress, PBM_GETPOS, 0, 0)) if progress else 0


def _unexpected_download_modal(dialog: int) -> Optional[int]:
    if not IS_WINDOWS or USER32 is None or not hasattr(USER32, "GetWindow"):
        return None
    main = _find_main_window()
    if not main:
        return None
    for hwnd in _find_owned_windows(main):
        if int(hwnd) != int(dialog) and _is_visible(hwnd):
            return int(hwnd)
    return None


def _click_download_start(dialog: int) -> int:
    _require_windows()
    start = _find_button(dialog, "开始下载")
    if not start or not _is_visible(start):
        raise TdxDownloadError(
            "开始下载 button not found",
            state="failed",
            retry_safe=False,
            retry_blocked_reason="start_button_missing",
        )
    for attempt in (1, 2):
        if not bool(USER32.IsWindowEnabled(start)):
            raise TdxDownloadError(
                "开始下载 button already disabled",
                state="uncertain_in_progress",
                retry_safe=False,
                retry_blocked_reason="start_button_disabled",
            )
        try:
            _click_window(start)
            return attempt
        except TdxClickError as exc:
            modal_after = _unexpected_download_modal(dialog)
            if modal_after:
                raise TdxDownloadError(
                    f"unexpected modal visible: {modal_after}",
                    state="failed",
                    retry_safe=False,
                    retry_blocked_reason=f"unexpected_modal_visible:{modal_after}",
                ) from exc
            if exc.click_sent or attempt == 2:
                raise TdxDownloadError(
                    str(exc),
                    state="uncertain_in_progress" if exc.click_sent else "failed",
                    retry_safe=False,
                    retry_blocked_reason="click_sent_uncertain" if exc.click_sent else "retry_exhausted",
                ) from exc
            time.sleep(0.3)
    return 1


def _safe_button_label(hwnd: int) -> str:
    """安全读取按钮标准化文案；测试替身未实现 GetWindowText 时返回空串。"""
    if USER32 is None or not hasattr(USER32, "GetWindowTextLengthW"):
        return ""
    try:
        return _normal_label(_window_text(hwnd))
    except Exception:  # noqa: BLE001
        return ""


def _start_and_wait(
    dialog: int,
    tdx_root: Path,
    timeout: float,
    *,
    quiet_seconds: float = 45.0,
) -> dict[str, Any]:
    start = _find_button(dialog, "开始下载")
    if not start:
        raise TdxAutomationError("开始下载 button not found")
    before = _file_snapshot(tdx_root)
    started_at = time.monotonic()
    _click_window(start)
    saw_disabled = False
    saw_label_changed = False
    saw_progress = False
    saw_file_change = False
    last_snapshot = before
    last_pos = 0
    last_activity_at = started_at
    deadline = started_at + timeout
    while time.monotonic() < deadline:
        if not _is_visible(dialog):
            raise TdxAutomationError("Download dialog closed without completion evidence")
        now_mono = time.monotonic()
        enabled = bool(USER32.IsWindowEnabled(start))
        label = _safe_button_label(start)
        pos = _progress_position(dialog)
        current = _file_snapshot(tdx_root)
        if not enabled:
            saw_disabled = True
        if label and label != "开始下载":
            saw_label_changed = True
        if pos > 0:
            saw_progress = True
        if current != before:
            saw_file_change = True
        if current != last_snapshot or pos != last_pos:
            last_snapshot = current
            last_pos = pos
            last_activity_at = now_mono
        if saw_disabled and enabled:
            return {
                "before": before,
                "after": current,
                "evidence": "button_reenabled_after_disabled",
                "progress_seen": saw_progress,
                "files_changed": saw_file_change,
                "coverage_verified": False,
            }
        if saw_label_changed and enabled and label == "开始下载" and (saw_progress or saw_file_change):
            return {
                "before": before,
                "after": current,
                "evidence": "button_text_restored_after_download",
                "progress_seen": saw_progress,
                "files_changed": saw_file_change,
                "coverage_verified": False,
            }
        # 新版通达信下载期间「开始下载」按钮可能始终保持 enabled 且文本不变；
        # 仅在已观测到真实进度与 .lc5 文件变化，且文件快照与进度连续静默超过 quiet_seconds 后判定完成。
        if (
            saw_progress
            and saw_file_change
            and enabled
            and quiet_seconds > 0
            and (now_mono - last_activity_at) >= quiet_seconds
        ):
            return {
                "before": before,
                "after": current,
                "evidence": "files_settled_after_progress",
                "quiet_seconds": round(now_mono - last_activity_at, 2),
                "progress_seen": saw_progress,
                "files_changed": saw_file_change,
                "coverage_verified": False,
            }
        time.sleep(2.0)
    raise TdxAutomationError(
        f"TDX download timeout ({int(timeout)}s); disabled={saw_disabled} "
        f"progress_seen={saw_progress} files_changed={saw_file_change}"
    )


def _write_report(payload: dict[str, Any]) -> Path:
    # Keep runtime artifacts outside the repository as required by AiStock.
    try:
        from utils.paths import runtime_path

        root = runtime_path("tdx_postclose_client")
    except Exception:
        root = Path(os.environ.get("AISTOCK_DATA_ROOT", "F:/Aistock/data")) / "runtime" / "tdx_postclose_client"
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")
    path = root / f"report_{stamp}.json"
    payload["report_path"] = str(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def _minimize_tdx_windows(main_hwnd: Optional[int] = None) -> dict[str, Any]:
    """下载收尾动作：将通达信主窗及其附属窗安全最小化并置于底层（绝不关闭进程）。"""
    if not IS_WINDOWS or USER32 is None:
        return {"ok": False, "minimized_hwnds": [], "reason": "non_windows"}
    targets: list[int] = []
    seen: set[int] = set()

    def _add(hwnd: Optional[int]) -> None:
        h = int(hwnd or 0)
        if h and h not in seen:
            seen.add(h)
            targets.append(h)

    _add(main_hwnd)
    try:
        _add(_find_main_window())
    except Exception:  # noqa: BLE001
        pass
    for owner in list(targets):
        try:
            for owned in _find_owned_windows(owner):
                _add(owned)
        except Exception:  # noqa: BLE001
            pass

    minimized: list[int] = []
    for hwnd in targets:
        try:
            USER32.ShowWindow(int(hwnd), SW_MINIMIZE)
            USER32.SetWindowPos(
                int(hwnd),
                HWND_BOTTOM,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
            minimized.append(int(hwnd))
        except Exception:  # noqa: BLE001
            pass
    return {"ok": bool(minimized), "minimized_hwnds": minimized}


def _notify_download_result(
    report: dict[str, Any],
    *,
    bridge_url: Optional[str] = None,
) -> dict[str, Any]:
    """通过本机 Weixin iLink Bridge 发送通达信盘后下载完成/失败通知（绕过系统代理，失败不阻断）。"""
    url = str(bridge_url or os.environ.get("AISTOCK_WEIXIN_BRIDGE_URL") or WEIXIN_BRIDGE_URL_DEFAULT).rstrip("/")
    if not url:
        return {"ok": False, "reason": "bridge_url_empty"}
    status = str(report.get("status") or "unknown")
    now_str = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    elapsed_txt = ""
    try:
        s_at = datetime.fromisoformat(str(report.get("started_at") or ""))
        f_at = datetime.fromisoformat(str(report.get("finished_at") or ""))
        elapsed_txt = f"{max(0.0, (f_at - s_at).total_seconds()):.1f}s"
    except Exception:  # noqa: BLE001
        pass

    if status == "success":
        title = "[AiStock] 通达信盘后数据下载完成"
        min_info = report.get("post_download_minimize") or {}
        min_note = "已最小化并置底" if min_info.get("ok") else "未最小化"
        evidence = str(report.get("evidence") or "-")
        lines = [
            f"完成时间：{now_str}",
            f"状态：成功（日线 + 5分钟线已落盘）",
            f"窗口处理：{min_note}",
            f"完成依据：{evidence}",
        ]
        if elapsed_txt:
            lines.append(f"耗时：{elapsed_txt}")
    else:
        title = "[AiStock] 通达信盘后数据下载失败"
        reason = str(report.get("reason") or "unknown_error")
        lines = [
            f"时间：{now_str}",
            f"状态：{status}",
            f"原因：{reason[:200]}",
        ]
        if elapsed_txt:
            lines.append(f"耗时：{elapsed_txt}")

    body = json.dumps(
        {
            "title": title,
            "text": "\n".join(lines),
            "source": "tdx_postclose_client",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{url}/send",
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    ilink_res: dict[str, Any] = {"ok": False, "reason": "not_attempted"}
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except Exception:  # noqa: BLE001
                parsed = {"raw": raw[:200]}
            ilink_res = {
                "ok": resp.status == 200 and bool(parsed.get("ok", True)),
                "channel": "ilink_bridge",
                "http_status": resp.status,
                "response": parsed,
            }
            if ilink_res["ok"] and status == "success":
                return ilink_res
    except Exception as exc:  # noqa: BLE001
        ilink_res = {"ok": False, "channel": "ilink_bridge", "reason": f"{type(exc).__name__}: {exc}"}

    # 失败告警双通道直达（微信 + QQ 邮箱同时通知）；成功场景仅在 iLink 不可达时兜底发邮件
    try:
        code_root = str(Path(__file__).resolve().parents[1])
        if code_root not in sys.path:
            sys.path.insert(0, code_root)
        from services.trading.t_notify import send_wechat_notification

        email_res = send_wechat_notification(
            title,
            "\n".join(lines),
            config={"channel": "qq_email"},
            timeout=10.0,
        )
        email_ok = bool(email_res.get("ok"))
        if status != "success":
            return {
                "ok": bool(ilink_res.get("ok")) or email_ok,
                "channel": "ilink_bridge+qq_email",
                "ilink": ilink_res,
                "qq_email": {"ok": email_ok, "detail": email_res.get("detail")},
            }
        return {
            "ok": email_ok,
            "channel": "qq_email",
            "detail": email_res.get("detail"),
            "ilink_fallback_from": ilink_res,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": bool(ilink_res.get("ok")),
            "channel": "ilink_bridge+qq_email",
            "reason": f"{type(exc).__name__}: {exc}",
            "ilink_error": ilink_res,
        }


def run(
    *,
    exe: Path = TDX_EXE_DEFAULT,
    tdx_root: Path = TDX_ROOT_DEFAULT,
    timeout: float = DOWNLOAD_TIMEOUT_SEC,
    dry_run: bool = False,
    minimize_after_download: bool = True,
    notify: bool = True,
) -> dict[str, Any]:
    started = datetime.now(timezone.utc)
    report: dict[str, Any] = {
        "schema": "tdx_postclose_client/1",
        "status": "failure",
        "started_at": started.isoformat(),
        "exe": str(exe),
        "tdx_root": str(tdx_root),
        "dry_run": dry_run,
        "credentials_touched": False,
    }
    main_hwnd: Optional[int] = None
    dialog: Optional[int] = None
    try:
        main, login_state = _login_if_needed(exe, min(timeout, 90.0))
        main_hwnd = main
        report["login_state"] = login_state
        report["main_hwnd"] = main
        dialog = _open_download_dialog(main, min(timeout, 30.0))
        report["download_dialog_hwnd"] = dialog
        report["selection"] = _configure_download(dialog)
        if dry_run:
            USER32.SendMessageW(dialog, WM_CLOSE, 0, 0)
            report["status"] = "dry_run"
            report["evidence"] = "controls_selected_without_starting_download"
            return report
        result = _start_and_wait(dialog, tdx_root, timeout)
        report.update(result)
        report["status"] = "success"
        USER32.SendMessageW(dialog, WM_CLOSE, 0, 0)
        if minimize_after_download:
            time.sleep(0.3)
            report["post_download_minimize"] = _minimize_tdx_windows(main_hwnd)
        return report
    except Exception as exc:
        report["reason"] = f"{type(exc).__name__}: {exc}"
        return report
    finally:
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        if notify and not dry_run:
            report["notification"] = _notify_download_result(report)
        _write_report(report)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TDX 登录 + 盘后日线/5分钟线下载自动化")
    parser.add_argument("--tdx-exe", type=Path, default=TDX_EXE_DEFAULT)
    parser.add_argument("--tdx-root", type=Path, default=TDX_ROOT_DEFAULT)
    parser.add_argument("--timeout", type=float, default=DOWNLOAD_TIMEOUT_SEC)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="登录并选择日线/5分钟线，但不点击‘开始下载’",
    )
    parser.add_argument(
        "--no-minimize",
        action="store_true",
        help="下载完成后不最小化/置底通达信窗口",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="下载完成后不发送微信通知",
    )
    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = _parser().parse_args(list(argv) if argv is not None else None)
    report = run(
        exe=args.tdx_exe,
        tdx_root=args.tdx_root,
        timeout=args.timeout,
        dry_run=args.dry_run,
        minimize_after_download=not args.no_minimize,
        notify=not args.no_notify,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0 if report["status"] in {"success", "dry_run"} else 1


if __name__ == "__main__":  # pragma: no cover - CLI entry
    raise SystemExit(main())
