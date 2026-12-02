# -*- coding: utf-8 -*-
"""同花顺远航版中心升级弹窗白名单识别与 F12 两层自愈单测（严格 fail-closed）。"""
from __future__ import annotations

from scripts import ths_client as tc


def test_find_upgrade_popup_dismiss_matches_safe_button() -> None:
    items = [
        {"text": "版本升级说明 v9.60", "x": 960, "y": 320},
        {"text": "新增智能看盘优化内容", "x": 960, "y": 460},
        {"text": "立即更新", "x": 1060, "y": 680},
        {"text": "暂不更新", "x": 860, "y": 680},
    ]
    hit = tc.yh_find_upgrade_popup_dismiss(items, width=1920, height=1080)
    assert hit is not None
    assert hit["text"] == "暂不更新"
    assert hit["x"] == 860.0 and hit["y"] == 680.0


def test_find_upgrade_popup_falls_back_to_close_icon() -> None:
    items = [
        {"text": "更新说明", "x": 920, "y": 300},
        {"text": "立即体验", "x": 960, "y": 660},
        {"text": "×", "x": 1240, "y": 280},
    ]
    hit = tc.yh_find_upgrade_popup_dismiss(items, width=1920, height=1080)
    assert hit is not None
    assert hit["matched_kw"] == "close_icon"
    assert hit["x"] == 1240.0


def test_find_upgrade_popup_rejects_trading_or_unknown_dialogs() -> None:
    # 含交易危险词一律拒点（即使同时出现“关闭”与“更新说明”）
    trade_items = [
        {"text": "版本升级说明", "x": 920, "y": 300},
        {"text": "买入委托确认", "x": 960, "y": 480},
        {"text": "我知道了", "x": 960, "y": 640},
    ]
    assert tc.yh_find_upgrade_popup_dismiss(trade_items, width=1920, height=1080) is None

    # 无升级上下文特征的未知弹窗一律拒点
    unknown_items = [
        {"text": "系统提示", "x": 920, "y": 340},
        {"text": "确定", "x": 960, "y": 540},
        {"text": "关闭", "x": 1100, "y": 540},
    ]
    assert tc.yh_find_upgrade_popup_dismiss(unknown_items, width=1920, height=1080) is None


def test_yh_ensure_panel_retries_via_esc_and_ocr(monkeypatch) -> None:
    calls: list[str] = []
    enum_seq = [
        [],               # 初始无面板
        [],               # 首次 F12 后被弹窗吞键
        [],               # ESC 后重试 F12 仍未开
        [{"hwnd": 999}],  # OCR 点击“暂不更新”后重试 F12 成功拉起面板
    ]

    monkeypatch.setattr(tc, "_yh_enum_panels", lambda: enum_seq.pop(0) if enum_seq else [{"hwnd": 999}])
    monkeypatch.setattr(tc, "_wait_for", lambda fn, t, i: fn())
    monkeypatch.setattr(tc, "_yh_send_f12", lambda h: (calls.append("f12"), {"foreground_ok": True})[1])
    monkeypatch.setattr(tc, "_yh_dismiss_upgrade_popup", lambda h: (calls.append("esc"), (True, [{"step": "popup_dismiss_esc"}]))[1])
    monkeypatch.setattr(tc, "_yh_dismiss_upgrade_popup_ocr", lambda h: (calls.append("ocr"), (True, [{"step": "popup_ocr_click_dismiss"}]))[1])

    panel, steps = tc._yh_ensure_panel(main_hwnd=12345, f12_wait=4.0, allow_f12=True)
    assert panel == {"hwnd": 999}
    assert calls == ["f12", "esc", "f12", "ocr", "f12"]
    assert any(s.get("step") == "panel_after_popup_ocr_f12" and s.get("found") for s in steps)


def test_quote_check_waits_through_black_screen_and_dismisses_upgrade_popup(monkeypatch) -> None:
    """冷启动前两帧全黑 → 第3帧弹出升级说明 → 自动点暂不更新 → 第4帧找到行情/交易。"""
    frames = [
        {"reader": None, "items": []},  # 黑屏加载中
        {
            "reader": "ocr_local",
            "items": [
                {"text": "版本升级说明", "x": 960, "y": 300},
                {"text": "暂不更新", "x": 860, "y": 680},
            ],
        },
        {
            "reader": "ocr_local",
            "items": [
                {"text": "交易", "x": 620, "y": 24},
                {"text": "行情", "x": 36, "y": 144},
            ],
        },
    ]
    clicks: list[list[float]] = []

    monkeypatch.setattr(tc, "_yh_set_foreground", lambda h: {"ok": True})
    monkeypatch.setattr(tc.time, "sleep", lambda s: None)
    monkeypatch.setattr(tc, "_yh_capture_window_screen", lambda h, p: {"path": "dummy.png", "width": 1920, "height": 1080})
    monkeypatch.setattr(tc, "_yh_read_image", lambda p: frames.pop(0) if frames else {"reader": "ocr_local", "items": []})
    monkeypatch.setattr(tc, "_yh_click_window", lambda h, xy: (clicks.append(list(xy)), {"clicked_window": list(xy)})[1])

    trade_hit, steps = tc._yh_ensure_quote_page(main_hwnd=12345, wait_seconds=10.0)
    assert trade_hit is not None
    assert clicks == [[860.0, 680.0]]
    assert any(s.get("step") == "quote_check_dismiss_popup" for s in steps)


def test_find_upgrade_popup_dismiss_matches_2116_start_using() -> None:
    """实机截图回归：同花顺AI客户端 2.1.16 重磅升级 / 升级内容说明 / 开始使用。"""
    items = [
        {"text": "同花顺AI客户端 2.1.16 重磅升级", "x": 960, "y": 290},
        {"text": "同花顺AI客户端 2.1.16 升级内容说明", "x": 960, "y": 395},
        {"text": "新增 AI 回测能力", "x": 920, "y": 445},
        {"text": "开始使用", "x": 960, "y": 675},
    ]
    hit = tc.yh_find_upgrade_popup_dismiss(items, width=1920, height=1080)
    assert hit is not None
    assert hit["text"] == "开始使用"
    assert hit["matched_kw"] == "开始使用"


def test_yh_send_f12_posts_to_happ_wpf_child_without_foreground(monkeypatch) -> None:
    """_yh_send_f12 优先向内嵌 HwndWrapper[happExe] WPF 子窗后台 PostMessageW(VK_F12)，不依赖前景焦点或物理键鼠。"""
    posted: list[tuple[int, int, int, int]] = []
    keybd_calls: list[int] = []

    class _FakeUser32:
        def PostMessageW(self, hwnd, msg, wparam, lparam):
            posted.append((int(hwnd), int(msg), int(wparam), int(lparam)))
            return 1

        def keybd_event(self, vk, scan, flags, extra):
            keybd_calls.append(int(vk))

    monkeypatch.setattr(tc, "IS_WINDOWS", True)
    monkeypatch.setattr(tc, "USER32", _FakeUser32())
    monkeypatch.setattr(tc, "_yh_set_foreground", lambda h: {"ok": True, "via": "bg_noactivate"})
    monkeypatch.setattr(tc, "_yh_find_happ_wpf_child", lambda h: 778899)
    monkeypatch.setattr(tc, "_yh_note_self_injection", lambda: None)

    res = tc._yh_send_f12(12345)
    assert res["via"] == "postmessage_happ_wpf"
    assert res["target_hwnd"] == 778899
    assert [m[1] for m in posted] == [0x0100, 0x0101]
    assert all(m[0] == 778899 and m[2] == tc.VK_F12 for m in posted)
    assert keybd_calls == []
