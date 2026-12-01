# -*- coding: utf-8 -*-
"""同花顺远航冷启动/双账号采集 + win-cu-bridge 平滑集成测试。

覆盖重点：
1. ths_cu_adapter 纯黑空帧识别、最小化主窗识别、LocalOcrEngine 单例格式化；
2. bootstrap_cold_start 恢复最小化 lumi.exe（修复 09:11 main_window_not_found）；
3. _yh_ensure_quote_page 跳过冷启动纯黑空帧等待渲染就绪（修复 09:05 黑帧误跳转 F12）；
4. _click_panel_login_fallback 在 login_button_hwnd==0 时依次通过 UIA Invoke / UIA Rect / OCR 定位「登录」，
   且严格凭三锚指纹 fail-closed 拦截任何非登录/下单界面；
5. run_multi_account_task 双账号局部降级：一账号未就绪时不连带丢弃已登录的 acct2，且严禁覆写健康快照。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from host_bridges import ths_cu_adapter as cu  # noqa: E402
from host_bridges import ths_read_account_task as task  # noqa: E402
from scripts import ths_client as tc  # noqa: E402


class TestThsCuAdapterPrimitives:
    def test_is_image_uniform_blank_distinguishes_black_from_rendered_ui(self, tmp_path):
        black = Image.new("RGB", (120, 80), color=(0, 0, 0))
        black_path = tmp_path / "black.png"
        black.save(black_path)
        assert cu.is_image_uniform_blank(black) is True
        assert cu.is_image_uniform_blank(black_path) is True

        ui = Image.new("RGB", (120, 80), color=(18, 22, 28))
        draw = ImageDraw.Draw(ui)
        draw.rectangle([10, 10, 80, 30], fill=(220, 60, 40))
        ui_path = tmp_path / "ui.png"
        ui.save(ui_path)
        assert cu.is_image_uniform_blank(ui) is False
        assert cu.is_image_uniform_blank(ui_path) is False

    def test_find_lumi_main_windows_detects_minimized_and_filters_ime_overlay(self, monkeypatch):
        monkeypatch.setattr(cu, "IS_WINDOWS", True)
        fake_wins = [
            SimpleNamespace(
                hwnd=101,
                pid=9001,
                title="UAC_InputIndicatorOverlayWnd",
                class_name="InputIndicator",
                rect=[0, 0, 50, 50],
                minimized=True,
            ),
            SimpleNamespace(
                hwnd=102,
                pid=9001,
                title="同花顺AI",
                class_name="Chrome_WidgetWin_1",
                rect=[-32000, -32000, -31840, -31972],
                minimized=True,
            ),
        ]
        fake_w32 = SimpleNamespace(
            enumerate_top_windows=lambda include_invisible=False, limit=4096: fake_wins,
            is_minimized=lambda hwnd: hwnd in (101, 102),
        )
        monkeypatch.setattr(cu, "get_win32_backend", lambda: fake_w32)
        monkeypatch.setattr(cu, "is_window_minimized", lambda hwnd: hwnd in (101, 102))

        assert cu.find_lumi_main_windows([9001], include_minimized=False) == []
        res = cu.find_lumi_main_windows([9001], include_minimized=True)
        assert len(res) == 1
        assert res[0]["hwnd"] == 102
        assert res[0]["minimized"] is True

    def test_ocr_image_cached_normalizes_center_coordinates(self, monkeypatch):
        fake_engine = SimpleNamespace(
            recognize=lambda img, region=None, scale=2.0: {
                "items": [
                    {"text": "行情", "score": 0.99, "center": [48.5, 160.0]},
                    {"text": "", "score": 0.8, "center": [10.0, 10.0]},
                ]
            }
        )
        monkeypatch.setattr(cu, "get_ocr_engine", lambda: fake_engine)
        res = cu.ocr_image_cached("dummy.png")
        assert res["reader"] == "ocr_local_bridge"
        assert res["items"] == [{"text": "行情", "score": 0.99, "x": 48.5, "y": 160.0, "aid": ""}]


class TestColdStartAndLoginRecovery:
    def test_bootstrap_restores_minimized_lumi_instead_of_main_window_not_found(self, monkeypatch):
        state = {"restored": False}
        monkeypatch.setattr(task.tc, "_yh_ensure_main", lambda **kw: {"running": True, "launched": False})
        monkeypatch.setattr(
            task.tc,
            "_yh_main_window",
            lambda: {"hwnd": 2001, "title": "同花顺AI", "rect": [0, 0, 1440, 900]} if state["restored"] else None,
        )
        monkeypatch.setattr(
            task.tc,
            "_yh_main_window_minimized",
            lambda: {"hwnd": 2001, "title": "同花顺AI", "minimized": True},
        )
        monkeypatch.setattr(
            task,
            "_activate_and_raise_window",
            lambda hwnd: state.__setitem__("restored", True) or {"ok": True, "hwnd": hwnd},
        )
        monkeypatch.setattr(
            task.tc,
            "_yh_ro_chain_snapshot",
            lambda _exe: {"happ": {"pid": 1}, "xiadan": {"pid": 2}, "plus": {"pid": 3}},
        )
        monkeypatch.setattr(task.tc, "_yh_enum_panels", lambda: [{"hwnd": 3001}])
        monkeypatch.setattr(task.tc, "_yh_uia_login_page", lambda _h: False)
        monkeypatch.setattr(task.tc, "_yh_ro_page_state", lambda _h: {"selected_page": "资金股票"})
        monkeypatch.setattr(task.time, "sleep", lambda _s: None)

        res = task.bootstrap_cold_start(main_wait=2.0)
        assert res["ready"] is True
        assert res["status"] == "bootstrap_ready"
        assert res["interacted"] is True
        assert any(s.get("step") == "restore_minimized_main_window" for s in res["steps"])

    def test_ensure_quote_page_waits_past_uniform_blank_cold_start_frames(self, monkeypatch):
        captures = [
            {"path": "b1.png", "width": 1440, "height": 900, "is_uniform_blank": True, "is_iconic": False},
            {"path": "b2.png", "width": 1440, "height": 900, "is_uniform_blank": True, "is_iconic": False},
            {"path": "r1.png", "width": 1440, "height": 900, "is_uniform_blank": False, "is_iconic": False},
        ]
        ocr_calls = []

        monkeypatch.setattr(tc, "IS_WINDOWS", False)
        monkeypatch.setattr(tc, "_yh_capture_window_screen", lambda hwnd, prefix: captures.pop(0))

        def fake_read(path):
            ocr_calls.append(path)
            return {
                "reader": "ocr_local_bridge",
                "items": [{"text": "广发证券-曾*", "x": 580.0, "y": 42.0}],
            }

        monkeypatch.setattr(tc, "_yh_read_image", fake_read)
        monkeypatch.setattr(tc.time, "sleep", lambda _s: None)

        trade_hit, steps = tc._yh_ensure_quote_page(888, wait_seconds=4.0)
        assert trade_hit is not None
        assert "广发证券" in trade_hit["text"]
        assert ocr_calls == ["r1.png"]  # 纯黑空帧跳过无谓 OCR
        blank_steps = [s for s in steps if s.get("step") == "ocr_quote_check_blank"]
        assert len(blank_steps) == 2

    def test_click_panel_login_fallback_uia_invoke_ocr_and_fail_closed_guard(self, monkeypatch):
        # 1) 非登录页 / 未记住密码 / 有空验证码 一律 fail-closed 拒点
        rejected1 = task._click_panel_login_fallback(
            4001,
            {"is_login_page": False, "password_remembered": True, "captcha_empty": False, "saw_account": True},
        )
        assert rejected1["ok"] is False
        assert rejected1["reason"] == "login_guard_rejected_fallback"

        rejected2 = task._click_panel_login_fallback(
            4001,
            {"is_login_page": True, "password_remembered": True, "captcha_empty": False, "saw_account": False, "saw_password": False},
        )
        assert rejected2["ok"] is False
        assert rejected2["reason"] == "login_anchor_missing"

        # 2) 登录按钮无 HWND 时，优先 UIA Invoke 成功
        fake_cu = SimpleNamespace(
            invoke_uia_login_button=lambda ph, autoid="1006", name_contains="登录": {"ok": True, "via": "uia_invoke", "hwnd": ph},
        )
        monkeypatch.setattr(task, "_get_cu_adapter", lambda: fake_cu)
        ok_uia = task._click_panel_login_fallback(
            4001,
            {"is_login_page": True, "password_remembered": True, "captcha_empty": False, "saw_account": True, "saw_password": True},
        )
        assert ok_uia == {"ok": True, "via": "uia_invoke", "hwnd": 4001}

        # 3) UIA Invoke 失败时，回退 PrintWindow + OCR 定位登录页下半区「登录」
        posted = []
        fake_cu_ocr = SimpleNamespace(
            invoke_uia_login_button=lambda *_a, **_kw: {"ok": False, "reason": "uia_login_button_not_found"},
            capture_window_printwindow=lambda ph: (Image.new("RGB", (500, 400), color=(255, 255, 255)), {"width": 500, "height": 400, "is_uniform_blank": False}),
            ocr_image_cached=lambda _img: {
                "items": [
                    {"text": "登录", "x": 100.0, "y": 40.0},   # 顶栏标题忽略
                    {"text": "登录", "x": 250.0, "y": 310.0},  # 下半区按钮命中
                ]
            },
            post_bg_click=lambda ph, x, y: posted.append((ph, x, y)) or {"ok": True, "via": "win_cu_bridge_postmessage"},
        )
        monkeypatch.setattr(task, "_get_cu_adapter", lambda: fake_cu_ocr)
        ok_ocr = task._click_panel_login_fallback(
            4001,
            {"is_login_page": True, "password_remembered": True, "captcha_empty": False, "saw_account": True, "saw_password": True},
        )
        assert ok_ocr["ok"] is True
        assert ok_ocr["via"] == "ocr_login_postmessage"
        assert posted == [(4001, 250, 310)]


class TestDualAccountPartialDegradation:
    def test_multi_account_preserves_ready_acct2_when_bootstrap_incomplete_for_acct1(self, monkeypatch, tmp_path):
        # 预置健康的 acct1 历史快照，验证局部降级不得误覆写
        prior_acct1 = {"account": "acct1", "status": "ok", "rc": 0, "marker": "preserve_me"}
        (tmp_path / "latest_acct1.json").write_text(json.dumps(prior_acct1), encoding="utf-8")

        monkeypatch.setattr(
            task,
            "bootstrap_cold_start",
            lambda **kw: {"ready": False, "status": "panel_login_click_failed", "reason": "login_click_failed", "interacted": True},
        )
        monkeypatch.setattr(task, "_detect_active_account", lambda _exe: "acct2")
        monkeypatch.setattr(task, "_switch_via_panel_combobox", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            task.tc,
            "run_switch_account",
            lambda **kw: {"status": "login_required", "rc": 4, "reason": "acct1_not_logged_in"},
        )
        monkeypatch.setattr(
            task.tc,
            "run_read_account",
            lambda **kw: {
                "status": "ok",
                "rc": 0,
                "account": kw["account"],
                "funds_read_ok": True,
                "funds": {"总资产": 100000.0},
            },
        )

        rep = task.run_multi_account_task(
            accounts=["acct1", "acct2"],
            cold_start=True,
            wait_idle_after_bootstrap=0.0,
            with_fills=False,
            minimize_after_sync=False,
            out_dir=tmp_path,
        )
        assert rep["rc"] == 4
        assert rep["status"] == "partial_or_failed"
        assert rep["bootstrap"]["degraded_continue"] is True
        assert rep["accounts"]["acct2"]["rc"] == 0
        assert rep["accounts"]["acct1"]["rc"] == 4
        assert json.loads((tmp_path / "latest_acct2.json").read_text(encoding="utf-8"))["rc"] == 0
        assert json.loads((tmp_path / "latest_acct1.json").read_text(encoding="utf-8"))["marker"] == "preserve_me"
        assert (tmp_path / "last_sync_error_acct1.json").is_file()

    def test_multi_account_still_aborts_when_no_active_account_available(self, monkeypatch, tmp_path):
        monkeypatch.setattr(
            task,
            "bootstrap_cold_start",
            lambda **kw: {"ready": False, "status": "need_manual_main_login", "reason": "manual_required"},
        )
        monkeypatch.setattr(task, "_detect_active_account", lambda _exe: None)

        rep = task.run_multi_account_task(
            accounts=["acct1", "acct2"],
            cold_start=True,
            wait_idle_after_bootstrap=0.0,
            out_dir=tmp_path,
        )
        assert rep["rc"] == 4
        assert rep["status"] == "need_manual_main_login"
        assert rep["accounts"] == {}


class TestWpfAndUiaFixes20261201:
    def test_scan_uia_tree_unpacks_tuple_without_value_error(self, monkeypatch):
        fake_uia = SimpleNamespace(
            scan_tree=lambda hwnd, **kw: (
                [{"hwnd": 901, "automation_id": "1001", "control_type": "Edit", "name": "", "rect": [0, 0, 50, 20]}],
                {"truncated": False, "reason": "complete"},
            )
        )
        monkeypatch.setattr(cu, "get_uia_backend", lambda: fake_uia)
        nodes = cu.scan_uia_tree(1000)
        assert len(nodes) == 1
        assert nodes[0]["hwnd"] == 901

    def test_deepest_child_at_skips_disabled_intermediate_d3d_window(self, monkeypatch):
        children = {100: [200], 200: []}
        rects = {100: (0, 0, 1800, 1000), 200: (0, 0, 1800, 1000)}
        enabled = {100: True, 200: False}

        fake_user32 = SimpleNamespace(
            GetWindow=lambda h, cmd: children.get(h, [None])[0] if cmd == 5 else 0,
            IsWindowEnabled=lambda h: enabled.get(h, True),
        )
        monkeypatch.setattr(tc, "USER32", fake_user32)
        monkeypatch.setattr(tc, "_is_visible", lambda h: True)
        monkeypatch.setattr(tc, "_rect", lambda h: rects[h])

        assert tc._yh_deepest_child_at(100, 820, 65) == 100

    def test_wpf_dropdown_fallback_respects_owner_idle_and_restores_cursor(self, monkeypatch):
        # 1) Owner 活跃 (< 3s) 时 fail-closed 拒动鼠标
        moved = []
        fake_user32 = SimpleNamespace(
            GetCursorPos=lambda pt: True,
            SetCursorPos=lambda x, y: moved.append((x, y)) or True,
            mouse_event=lambda *a: None,
            IsIconic=lambda h: False,
            SetWindowPos=lambda *a: True,
        )
        monkeypatch.setattr(tc, "IS_WINDOWS", True)
        monkeypatch.setattr(tc, "USER32", fake_user32)
        monkeypatch.setattr(tc, "_yh_owner_idle_seconds", lambda: 1.0)
        steps = []
        hit, clicked = tc._yh_wpf_dropdown_controlled_fallback(
            1000, "acct1", {"x": 818.0, "y": 65.0}, [864.0, 65.0], steps,
        )
        assert hit is None and clicked is False
        assert moved == []
        assert any(s.get("step") == "wpf_dropdown_skip_owner_active_acct1" for s in steps)

        # 2) Owner 空闲时点击并立即还原原指针位置
        cur_pos = {"x": 50, "y": 60}

        def fake_get_cursor(pt):
            pt._obj.x = cur_pos["x"]
            pt._obj.y = cur_pos["y"]
            return True

        monkeypatch.setattr(tc, "_yh_owner_idle_seconds", lambda: 10.0)
        monkeypatch.setattr(tc, "_rect", lambda h: (0, 0, 1800, 1000))
        monkeypatch.setattr(tc, "_window_from_point", lambda x, y: 1000)
        monkeypatch.setattr(tc, "_root", lambda h: 1000)
        monkeypatch.setattr(tc, "_yh_note_self_injection", lambda: None)
        monkeypatch.setattr(tc, "_yh_capture_window_screen", lambda hwnd, prefix, capture_overlay=True: {"path": "x.png"})
        monkeypatch.setattr(
            tc,
            "_yh_read_image",
            lambda p: {"items": [{"text": "广发证券－曾*", "x": 830.0, "y": 110.0}]},
        )
        monkeypatch.setattr(tc.time, "sleep", lambda _s: None)
        fake_user32.GetCursorPos = lambda byref_arg: setattr(byref_arg._obj, "x", 50) or setattr(byref_arg._obj, "y", 60) or True

        steps2 = []
        hit2, clicked2 = tc._yh_wpf_dropdown_controlled_fallback(
            1000, "acct1", {"x": 818.0, "y": 65.0}, [864.0, 65.0], steps2,
        )
        assert clicked2 is True
        assert hit2 is not None and "曾" in hit2["text"]
        assert moved[-1] == (50, 60)  # 结束后立即还原原鼠标指针位置

    def test_enum_panels_filters_new_feature_splash_popup(self, monkeypatch):
        rects = {101: (100, 100, 788, 584), 102: (200, 150, 1120, 790)}
        titles = {101: "交易新功能", 102: "网上股票交易系统5.0"}
        monkeypatch.setattr(tc, "IS_WINDOWS", True)
        monkeypatch.setattr(tc, "_pids_of", lambda _p: [500])
        monkeypatch.setattr(tc, "_top_level_windows", lambda: [101, 102])
        monkeypatch.setattr(tc, "_process_id", lambda _h: 500)
        monkeypatch.setattr(tc, "_is_visible", lambda _h: True)
        monkeypatch.setattr(tc, "_rect", lambda h: rects[h])
        monkeypatch.setattr(tc, "_window_text", lambda h: titles[h])

        panels = tc._yh_enum_panels()
        assert [p["hwnd"] for p in panels] == [102]

    def test_enum_panels_filters_blank_title_ie_promo_dialog(self, monkeypatch):
        rects = {201: (100, 100, 788, 584), 202: (200, 150, 1120, 790)}
        titles = {201: "", 202: "网上股票交易系统5.0"}
        classes = {201: "#32770", 202: "Afx:00C80000:1", 2011: "Shell Embedding"}
        children = {201: 2011}

        fake_user32 = SimpleNamespace(
            GetWindow=lambda h, cmd: children.get(h, 0) if cmd == 5 else 0,
        )
        monkeypatch.setattr(tc, "IS_WINDOWS", True)
        monkeypatch.setattr(tc, "USER32", fake_user32)
        monkeypatch.setattr(tc, "_pids_of", lambda _p: [500])
        monkeypatch.setattr(tc, "_top_level_windows", lambda: [201, 202])
        monkeypatch.setattr(tc, "_process_id", lambda _h: 500)
        monkeypatch.setattr(tc, "_is_visible", lambda _h: True)
        monkeypatch.setattr(tc, "_rect", lambda h: rects[h])
        monkeypatch.setattr(tc, "_window_text", lambda h: titles[h])
        monkeypatch.setattr(tc, "_yh_class_name", lambda h: classes.get(h, ""))

        panels = tc._yh_enum_panels()
        assert [p["hwnd"] for p in panels] == [202]
