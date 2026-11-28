"""TDX 盘后客户端点击回退与双通道失败告警单测。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from host_bridges import tdx_postclose_client as tdx  # noqa: E402


def test_click_window_prefers_zero_mouse_postmessage(monkeypatch):
    posted: list[tuple[int, int, int, int]] = []
    set_cursor_calls: list[tuple[int, int]] = []
    bring_calls: list[int] = []

    class FakeUser32:
        def SetCursorPos(self, x, y):
            set_cursor_calls.append((x, y))
            return 1

        def PostMessageW(self, hwnd, msg, wparam, lparam):
            posted.append((hwnd, msg, wparam, lparam))
            return 1

    monkeypatch.setattr(tdx, "IS_WINDOWS", True)
    monkeypatch.setattr(tdx, "USER32", FakeUser32())
    monkeypatch.setattr(tdx, "_bring_to_front", lambda h: bring_calls.append(h))
    monkeypatch.setattr(tdx, "_rect", lambda _: (100, 200, 180, 240))
    monkeypatch.setattr(tdx.time, "sleep", lambda _: None)

    tdx._click_window(42)

    assert len(set_cursor_calls) == 0
    assert len(bring_calls) == 0
    assert len(posted) == 2
    assert posted[0][0] == 42 and posted[0][1] == tdx.WM_LBUTTONDOWN
    assert posted[1][0] == 42 and posted[1][1] == tdx.WM_LBUTTONUP


def test_click_window_still_rejects_covered_target_on_physical_fallback(monkeypatch):
    class FakeUser32:
        def PostMessageW(self, hwnd, msg, wparam, lparam):
            return 0

    monkeypatch.setattr(tdx, "IS_WINDOWS", True)
    monkeypatch.setattr(tdx, "USER32", FakeUser32())
    monkeypatch.setattr(tdx, "_bring_to_front", lambda _: None)
    monkeypatch.setattr(tdx, "_rect", lambda _: (100, 200, 180, 240))
    monkeypatch.setattr(tdx, "_window_from_point", lambda x, y: 99)
    monkeypatch.setattr(tdx, "_root", lambda hwnd: hwnd)

    with pytest.raises(tdx.TdxAutomationError, match="covered"):
        tdx._click_window(42)


def test_click_point_prefers_client_message_zero_mouse(monkeypatch):
    posted: list[tuple[int, int, int, int]] = []
    set_cursor_calls: list[tuple[int, int]] = []

    class FakeUser32:
        def SetCursorPos(self, x, y):
            set_cursor_calls.append((x, y))
            return 1

        def PostMessageW(self, hwnd, msg, wparam, lparam):
            posted.append((hwnd, msg, wparam, lparam))
            return 1

    monkeypatch.setattr(tdx, "IS_WINDOWS", True)
    monkeypatch.setattr(tdx, "USER32", FakeUser32())
    monkeypatch.setattr(tdx, "_rect", lambda _: (100, 50, 500, 300))
    monkeypatch.setattr(tdx.time, "sleep", lambda _: None)

    tdx._click_point(160, 80, fallback_hwnd=77)

    expected_lparam = tdx._make_lparam(60, 30)
    assert len(set_cursor_calls) == 0
    assert posted == [
        (77, tdx.WM_LBUTTONDOWN, tdx.MK_LBUTTON, expected_lparam),
        (77, tdx.WM_LBUTTONUP, 0, expected_lparam),
    ]


def test_click_window_raises_with_win32_err_when_both_fail(monkeypatch):
    class FakeUser32:
        def SetCursorPos(self, x, y):
            return 0

        def PostMessageW(self, hwnd, msg, wparam, lparam):
            return 0

    monkeypatch.setattr(tdx, "IS_WINDOWS", True)
    monkeypatch.setattr(tdx, "USER32", FakeUser32())
    monkeypatch.setattr(tdx, "_bring_to_front", lambda _: None)
    monkeypatch.setattr(tdx, "_rect", lambda _: (100, 200, 180, 240))
    monkeypatch.setattr(tdx, "_window_from_point", lambda x, y: 42)
    monkeypatch.setattr(tdx, "_root", lambda hwnd: 10)
    monkeypatch.setattr(tdx, "_last_win32_error", lambda: 5)
    monkeypatch.setattr(tdx.time, "sleep", lambda _: None)

    with pytest.raises(tdx.TdxAutomationError, match="win32_err=5"):
        tdx._click_window(42)


def test_source_never_handles_credentials_or_wm_settext():
    source = Path(tdx.__file__).read_text(encoding="utf-8")
    assert "WM_SETTEXT" not in source
    assert '"credentials_touched": False' in source
