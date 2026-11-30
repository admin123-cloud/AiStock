# -*- coding: utf-8 -*-
"""同花顺远航冷启动引导 + 只读采集任务单测（#22：凭证零接触、fail-closed 护栏）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ths_read_account_task as task  # noqa: E402


class TestThsReadAccountTaskColdStart:
    def test_main_login_window_fails_closed_without_touching_credentials(self, monkeypatch, tmp_path):
        monkeypatch.setattr(task.tc, "_yh_ensure_main", lambda **kw: {"pids": [100], "launched": True})
        monkeypatch.setattr(task.tc, "_wait_for", lambda fn, *a, **kw: {"hwnd": 11, "title": "登录"})
        monkeypatch.setattr(task.tc, "_yh_main_window", lambda: {"hwnd": 11, "title": "登录"})
        ticks = iter([0.0, 0.5, 40.0])
        monkeypatch.setattr(task.time, "monotonic", lambda: next(ticks))
        monkeypatch.setattr(task.time, "sleep", lambda _s: None)

        rep = task.run_task(account="acct1", cold_start=True, wait_idle_after_bootstrap=0.0, out_dir=tmp_path)
        # 快速退出不等待真实时间：覆盖 main_login_wait 为极小值
        assert rep["credentials_touched"] is False
        assert rep["rc"] == 4
        assert rep["status"] == "need_manual_main_login"
        assert (tmp_path / "latest.json").is_file()

    def test_panel_empty_password_fails_closed(self, monkeypatch):
        monkeypatch.setattr(task.tc, "_yh_ensure_main", lambda **kw: {"pids": [100], "launched": False})
        monkeypatch.setattr(task.tc, "_wait_for", lambda fn, *a, **kw: {"hwnd": 11, "title": "同花顺远航版"})
        monkeypatch.setattr(task.tc, "_yh_ro_chain_snapshot", lambda *_a, **_kw: None)
        monkeypatch.setattr(task.tc, "_yh_enum_panels", lambda: [{"hwnd": 22}])
        monkeypatch.setattr(
            task,
            "_inspect_panel_login_controls",
            lambda _h: {"is_login_page": True, "password_remembered": False, "captcha_empty": False, "login_button_hwnd": 33},
        )
        res = task.bootstrap_cold_start(main_login_wait=0.1)
        assert res["ready"] is False
        assert res["status"] == "need_manual_panel_login"
        assert res["credentials_touched"] is False

    def test_panel_remembered_password_clicks_login_and_proceeds_to_readonly(self, monkeypatch, tmp_path):
        monkeypatch.setattr(task.tc, "_yh_ensure_main", lambda **kw: {"pids": [100], "launched": True})
        monkeypatch.setattr(task.tc, "_wait_for", lambda fn, *a, **kw: {"hwnd": 11, "title": "同花顺远航版"})
        monkeypatch.setattr(task.tc, "_yh_ro_chain_snapshot", lambda *_a, **_kw: None)
        monkeypatch.setattr(task.tc, "_yh_enum_panels", lambda: [{"hwnd": 22}])
        monkeypatch.setattr(
            task,
            "_inspect_panel_login_controls",
            lambda _h: {"is_login_page": True, "password_remembered": True, "captcha_empty": False, "login_button_hwnd": 33},
        )
        clicked = []
        monkeypatch.setattr(task, "_click_panel_login_button", lambda h: clicked.append(h) or {"ok": True})
        monkeypatch.setattr(task.tc, "_yh_uia_login_page", lambda _h: False)
        monkeypatch.setattr(task.time, "sleep", lambda _s: None)
        monkeypatch.setattr(
            task.tc,
            "run_read_account",
            lambda **kw: {"status": "ok", "rc": 0, "account": "acct1", "credentials_touched": False, "allow_switch": kw.get("allow_switch")},
        )

        rep = task.run_task(account="acct1", cold_start=True, wait_idle_after_bootstrap=0.0, out_dir=tmp_path)
        assert clicked == [33]
        assert rep["rc"] == 0
        assert rep["status"] == "ok"
        assert rep["read_account"]["allow_switch"] is False
        assert rep["credentials_touched"] is False
        saved = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
        assert saved["bootstrap"]["ready"] is True

    def test_multi_account_reads_active_first_switches_to_second_and_isolates_reports(self, monkeypatch, tmp_path):
        state = {"active": "acct1"}
        switches = []

        monkeypatch.setattr(task, "bootstrap_cold_start", lambda **kw: {"ready": True, "status": "bootstrap_ready", "interacted": False})
        monkeypatch.setattr(task, "_detect_active_account", lambda _exe: state["active"])
        monkeypatch.setattr(task, "_switch_via_panel_combobox", lambda *_a, **_kw: None)

        def fake_switch(*, to, happ_exe, dry_run=False):
            switches.append((to, dry_run))
            state["active"] = to
            return {"status": "switched", "rc": 0, "to": to, "clicks": [{"target": to}]}

        monkeypatch.setattr(task.tc, "run_switch_account", fake_switch)
        monkeypatch.setattr(
            task.tc,
            "run_read_account",
            lambda **kw: {"status": "ok", "rc": 0, "funds_read_ok": True, "account": kw["account"], "allow_switch": kw["allow_switch"]},
        )

        rep = task.run_multi_account_task(
            accounts=["acct2", "acct1"],
            wait_idle_after_bootstrap=0.0,
            out_dir=tmp_path,
        )
        # 当前已在 acct1，自动优先读 acct1 再切到 acct2（仅切 1 次）
        assert rep["rc"] == 0
        assert rep["accounts_requested"] == ["acct1", "acct2"]
        assert switches == [("acct2", False)]
        assert (tmp_path / "latest_acct1.json").is_file()
        assert (tmp_path / "latest_acct2.json").is_file()
        assert (tmp_path / "latest_multi.json").is_file()

    def test_multi_account_switch_failure_fails_closed_without_cross_account_pollution(self, monkeypatch, tmp_path):
        monkeypatch.setattr(task, "bootstrap_cold_start", lambda **kw: {"ready": True, "status": "bootstrap_ready", "interacted": False})
        monkeypatch.setattr(task, "_detect_active_account", lambda _exe: "acct1")
        monkeypatch.setattr(task, "_switch_via_panel_combobox", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            task.tc,
            "run_switch_account",
            lambda **kw: {"status": "menu_not_located", "rc": 4, "reason": "menu_not_located"},
        )
        read_calls = []
        monkeypatch.setattr(
            task.tc,
            "run_read_account",
            lambda **kw: read_calls.append(kw["account"]) or {"status": "ok", "rc": 0, "account": kw["account"]},
        )

        rep = task.run_multi_account_task(
            accounts=["acct1", "acct2"],
            wait_idle_after_bootstrap=0.0,
            out_dir=tmp_path,
        )
        assert rep["rc"] == 4
        assert read_calls == ["acct1"]  # acct2 切号失败后严禁调用 read_account 防止串账
        assert rep["accounts"]["acct2"]["read_account"] is None
        assert rep["accounts"]["acct2"]["status"] == "menu_not_located"

    def test_ro_chain_alive_but_panel_missing_falls_through_to_f12(self, monkeypatch):
        """回归测试：xiadan 进程存活但交易面板关闭/不可见时，不得短路放行，必须继续走 F12 拉起面板。"""
        monkeypatch.setattr(task.tc, "_yh_ensure_main", lambda **kw: {"pids": [100], "launched": False})
        monkeypatch.setattr(task.tc, "_wait_for", lambda fn, *a, **kw: {"hwnd": 11, "title": "同花顺远航版"})
        monkeypatch.setattr(
            task.tc,
            "_yh_ro_chain_snapshot",
            lambda *_a, **_kw: {"happ": {"pid": 100}, "xiadan": {"pid": 200}, "plus": {"pid": 300}},
        )
        monkeypatch.setattr(task.tc, "_yh_enum_panels", lambda: [])
        monkeypatch.setattr(task, "_activate_and_raise_window", lambda h: {"ok": True, "hwnd": h})
        monkeypatch.setattr(task.tc, "_yh_set_foreground", lambda h: {"ok": True})
        monkeypatch.setattr(task.time, "sleep", lambda _s: None)
        f12_called = []

        def fake_ensure_panel(hwnd, *, f12_wait=12.0, allow_f12=True):
            f12_called.append((hwnd, allow_f12))
            return {"hwnd": 99}, [{"step": "f12_send", "ok": True}]

        monkeypatch.setattr(task.tc, "_yh_ensure_panel", fake_ensure_panel)
        monkeypatch.setattr(
            task,
            "_inspect_panel_login_controls",
            lambda _h: {"is_login_page": False, "password_remembered": False, "captcha_empty": False, "login_button_hwnd": 0},
        )

        res = task.bootstrap_cold_start()
        assert f12_called == [(11, True)]
        assert res["ready"] is True
        assert res["interacted"] is True
        assert any(s.get("step") == "ro_chain_panel_not_ready" for s in res["steps"])

    def test_wait_for_owner_guard_clear_polls_with_heartbeat_until_cleared(self, monkeypatch):
        monkeypatch.setattr(task.tc, "IS_WINDOWS", True)
        guard_states = iter([True, True, False])
        monkeypatch.setattr(task, "_owner_guard_active", lambda **kw: next(guard_states))
        now_t = {"v": 0.0}
        monkeypatch.setattr(task.time, "monotonic", lambda: now_t["v"])

        def fake_sleep(sec):
            now_t["v"] += sec

        monkeypatch.setattr(task.time, "sleep", fake_sleep)
        heartbeats = []

        res = task._wait_for_owner_guard_clear(
            30.0,
            poll_interval=2.0,
            on_heartbeat=lambda: heartbeats.append(1),
        )
        assert res["cleared"] is True
        assert res["reason"] == "guard_cleared"
        assert len(heartbeats) == 2

    def test_multi_account_waits_for_owner_guard_before_switch(self, monkeypatch, tmp_path):
        monkeypatch.setattr(task, "bootstrap_cold_start", lambda **kw: {"ready": True, "status": "bootstrap_ready", "interacted": False})
        monkeypatch.setattr(task, "_detect_active_account", lambda _exe: None)
        monkeypatch.setattr(task, "_owner_guard_active", lambda **kw: True)
        wait_calls = []
        monkeypatch.setattr(
            task,
            "_wait_for_owner_guard_clear",
            lambda budget, **kw: wait_calls.append(budget) or {"cleared": True, "waited_seconds": 4.0},
        )
        monkeypatch.setattr(
            task,
            "_switch_via_panel_combobox",
            lambda acct, _exe: {"status": "switched", "rc": 0, "to": acct, "clicks": [{"target": f"combobox:{acct}"}]},
        )
        monkeypatch.setattr(
            task.tc,
            "run_read_account",
            lambda **kw: {"status": "ok", "rc": 0, "account": kw["account"]},
        )

        rep = task.run_multi_account_task(
            accounts=["acct1"],
            wait_idle_after_bootstrap=60.0,
            out_dir=tmp_path,
        )
        assert rep["rc"] == 0
        # 切号前等待 + 切号点击后等待 + 采集阶段前守卫等待
        assert wait_calls == [60.0, 60.0, 60.0]

    def test_manual_ui_short_idle_retries_after_owner_interruption(self, monkeypatch, tmp_path):
        """选项 B 回归测试：网页手动触发 5s 短守卫，遇用户操作鼠键中断后等待 5s 自动重试成功。"""
        monkeypatch.setattr(task, "bootstrap_cold_start", lambda **kw: {"ready": True, "status": "bootstrap_ready", "interacted": False})
        monkeypatch.setattr(task, "_detect_active_account", lambda _exe: "acct1")
        monkeypatch.setattr(task, "_owner_guard_active", lambda **kw: False)
        waits = []
        monkeypatch.setattr(
            task,
            "_wait_for_owner_guard_clear",
            lambda budget, **kw: waits.append(kw.get("min_idle_seconds")) or {"cleared": True, "waited_seconds": 5.0},
        )
        sw_attempts = {"n": 0}

        def fake_combo(acct, _exe, *, min_idle_seconds=None):
            sw_attempts["n"] += 1
            if sw_attempts["n"] == 1:
                return {"status": "skipped_foreground", "rc": 3, "to": acct, "reason": "Owner 活跃"}
            return {"status": "switched", "rc": 0, "to": acct, "clicks": [{"target": f"combobox:{acct}"}]}

        monkeypatch.setattr(task, "_switch_via_panel_combobox", fake_combo)
        read_attempts = {"acct1": 0, "acct2": 0}

        def fake_read(**kw):
            a = kw["account"]
            read_attempts[a] += 1
            if a == "acct1" and read_attempts[a] == 1:
                return {"status": "guard_fail_closed", "rc": 4, "reason": "owner_input_activity"}
            return {"status": "ok", "rc": 0, "account": a, "active_idle_ms": task.tc._YH_RO_OWNER_IDLE_MS}

        monkeypatch.setattr(task.tc, "run_read_account", fake_read)

        rep = task.run_multi_account_task(
            accounts=["acct1", "acct2"],
            wait_idle_after_bootstrap=60.0,
            min_idle_seconds=5.0,
            max_owner_retries=3,
            out_dir=tmp_path,
        )
        assert rep["rc"] == 0
        assert rep["status"] == "ok"
        assert rep["accounts"]["acct1"]["owner_retries"] == 1
        assert rep["accounts"]["acct2"]["owner_retries"] == 1
        assert rep["accounts"]["acct1"]["read_account"]["active_idle_ms"] == 5000
        assert rep["accounts"]["acct2"]["read_account"]["active_idle_ms"] == 5000
        assert task.tc._YH_RO_OWNER_IDLE_MS == 90_000  # 退出后无条件恢复 90s 默认值
        assert all(w == 5.0 for w in waits) and len(waits) >= 2

    def test_stage_scoped_retry_does_not_repeat_switch_and_retries_select_not_committed(self, monkeypatch, tmp_path):
        """切号阶段与采集阶段严格独立：select_not_committed 原地重试切号；采集遇鼠键中断原地重采绝不重复切号。"""
        monkeypatch.setattr(task, "bootstrap_cold_start", lambda **kw: {"ready": True, "status": "bootstrap_ready", "interacted": False})
        monkeypatch.setattr(task, "_detect_active_account", lambda _exe: "acct1")
        monkeypatch.setattr(task, "_owner_guard_active", lambda **kw: False)
        monkeypatch.setattr(
            task,
            "_wait_for_owner_guard_clear",
            lambda budget, **kw: {"cleared": True, "waited_seconds": 5.0},
        )
        sw_calls = []

        def fake_combo(acct, _exe, *, min_idle_seconds=None):
            sw_calls.append(acct)
            if len(sw_calls) == 1:
                return {"status": "select_not_committed", "rc": 4, "to": acct, "reason": "select_not_committed"}
            return {"status": "switched", "rc": 0, "to": acct, "clicks": [{"target": f"combobox:{acct}"}]}

        monkeypatch.setattr(task, "_switch_via_panel_combobox", fake_combo)
        read_calls = []

        def fake_read(**kw):
            a = kw["account"]
            read_calls.append(a)
            if a == "acct2" and read_calls.count("acct2") == 1:
                return {"status": "guard_fail_closed", "rc": 4, "reason": "owner_input_activity"}
            return {"status": "ok", "rc": 0, "account": a}

        monkeypatch.setattr(task.tc, "run_read_account", fake_read)

        rep = task.run_multi_account_task(
            accounts=["acct1", "acct2"],
            wait_idle_after_bootstrap=60.0,
            min_idle_seconds=5.0,
            max_owner_retries=3,
            out_dir=tmp_path,
        )
        assert rep["rc"] == 0
        # acct1 仅采集 1 次；acct2 切号重试 1 次后成功（共调用 2 次），采集遇鼠键中断原地重试 1 次且不再重复切号
        assert read_calls == ["acct1", "acct2", "acct2"]
        assert sw_calls == ["acct2", "acct2"]
        assert rep["accounts"]["acct2"]["switch_retries"] == 1
        assert rep["accounts"]["acct2"]["read_retries"] == 1
        assert rep["accounts"]["acct2"]["owner_retries"] == 2

    def test_minimize_after_sync_invokes_minimize_hook(self, monkeypatch, tmp_path):
        monkeypatch.setattr(task, "bootstrap_cold_start", lambda **kw: {"ready": True, "status": "bootstrap_ready", "interacted": False})
        monkeypatch.setattr(task, "_detect_active_account", lambda _exe: "acct1")
        monkeypatch.setattr(task, "_owner_guard_active", lambda **kw: False)
        monkeypatch.setattr(
            task.tc,
            "run_read_account",
            lambda **kw: {"status": "ok", "rc": 0, "account": kw["account"]},
        )
        minimized = []
        monkeypatch.setattr(
            task,
            "_minimize_ths_windows",
            lambda: minimized.append(True) or {"ok": True, "minimized_hwnds": [101, 202]},
        )
        rep = task.run_multi_account_task(
            accounts=["acct1"],
            with_fills=False,
            wait_idle_after_bootstrap=0.0,
            minimize_after_sync=True,
            out_dir=tmp_path,
        )
        assert rep["rc"] == 0
        assert minimized == [True]
        assert rep["post_sync_minimize"] == {"ok": True, "minimized_hwnds": [101, 202]}


class TestSingleAccountDualAnchorIdentity:
    """回归 2026-11-23：单账号登录面板不渲染 aid=2322 时，1003+1004 双锚严格匹配注册表。"""

    def test_three_anchors_pass_through(self):
        vals = {"2322": "广发证券-曾*", "1003": "上海A股", "1004": "A5****1851"}
        assert task.tc._yh_ro_complete_single_account_anchors(vals) == vals

    def test_single_account_dual_anchors_resolve_acct1_and_acct2(self):
        out1 = task.tc._yh_ro_complete_single_account_anchors(
            {"1003": "上海A股", "1004": "A5****1851"}
        )
        assert out1 == {
            "2322": "广发证券-曾*",
            "1003": "上海A股",
            "1004": "A5****1851",
        }
        acct1, _masked1, anchors1 = task.tc._yh_ro_resolve_account(out1["2322"])
        assert acct1 == "acct1"
        assert anchors1["consistent"] is True

        out2 = task.tc._yh_ro_complete_single_account_anchors(
            {"1003": "上海A股", "1004": "A6****5646"}
        )
        assert out2 == {
            "2322": "广发证券-王*美",
            "1003": "上海A股",
            "1004": "A6****5646",
        }
        acct2, _masked2, anchors2 = task.tc._yh_ro_resolve_account(out2["2322"])
        assert acct2 == "acct2"
        assert anchors2["consistent"] is True

    def test_unknown_or_incomplete_anchors_fail_closed(self):
        assert task.tc._yh_ro_complete_single_account_anchors(
            {"1003": "上海A股", "1004": "A9****9999"}
        ) is None
        assert task.tc._yh_ro_complete_single_account_anchors(
            {"1003": "", "1004": "A5****1851"}
        ) is None
        assert task.tc._yh_ro_complete_single_account_anchors(
            {"1004": "A5****1851"}
        ) is None
        assert task.tc._yh_ro_complete_single_account_anchors(
            {"2322": "广发证券-曾*", "1004": "A5****1851"}
        ) is None


class TestLumiColdStartNavigation:
    def test_locate_sidebar_quote_topbar_trade_and_dropdown_accounts(self):
        items = [
            {"text": "@行情", "x": 202.5, "y": 20.5},
            {"text": "首页", "x": 37.0, "y": 82.0},
            {"text": "行情", "x": 36.5, "y": 144.0},
            {"text": "工作台", "x": 36.0, "y": 206.0},
            {"text": "自选", "x": 105.0, "y": 57.5},
            {"text": "交易", "x": 782.0, "y": 57.0},
            {"text": "广发证券 - 曾* (已登录)", "x": 760.0, "y": 102.0},
            {"text": "广发证券 - 王*美", "x": 760.0, "y": 136.0},
        ]
        q = task.tc.yh_find_sidebar_quote_item(items)
        assert q == {"text": "行情", "x": 36.5, "y": 144.0}
        t = task.tc.yh_find_topbar_trade_item(items)
        assert t == {"text": "交易", "x": 782.0, "y": 57.0}
        a1 = task.tc.yh_find_dropdown_account_item(items, "acct1", anchor_xy=(782.0, 57.0))
        assert a1 is not None and a1["already_logged_in"] is True and a1["y"] == 102.0
        a2 = task.tc.yh_find_dropdown_account_item(items, "acct2", anchor_xy=(782.0, 57.0))
        assert a2 is not None and a2["already_logged_in"] is False and a2["y"] == 136.0

    def test_bootstrap_falls_back_to_quote_and_trade_when_f12_misses(self, monkeypatch):
        monkeypatch.setattr(task.tc, "_yh_ensure_main", lambda **kw: {"pids": [14608], "launched": True})
        monkeypatch.setattr(task.tc, "_wait_for", lambda fn, *_a, **_kw: fn())
        monkeypatch.setattr(task.tc, "_yh_main_window", lambda: {"hwnd": 13111100, "title": "同花顺AI"})
        monkeypatch.setattr(task.tc, "_yh_ro_chain_snapshot", lambda _exe: None)
        monkeypatch.setattr(task.tc, "_yh_enum_panels", lambda: [])
        monkeypatch.setattr(task, "_activate_and_raise_window", lambda hwnd: {"ok": True, "hwnd": hwnd})
        monkeypatch.setattr(task.tc, "_yh_set_foreground", lambda hwnd: {"ok": True})
        called = []

        def fake_nav(hwnd, accounts, login_settle_wait=15.0):
            called.append((hwnd, list(accounts)))
            return {"hwnd": 99999}, [{"step": "click_sidebar_quote"}, {"step": "click_dropdown_account_acct1"}]

        monkeypatch.setattr(task.tc, "_yh_login_accounts_via_quote_dropdown", fake_nav)
        monkeypatch.setattr(task, "_inspect_panel_login_controls", lambda hwnd: {"is_login_page": False})
        monkeypatch.setattr(task.tc, "_yh_ro_page_state", lambda hwnd: {"selected_page": "资金股票"})

        res = task.bootstrap_cold_start(accounts=["acct1", "acct2"])
        assert res["ready"] is True
        assert res["status"] == "bootstrap_ready"
        assert called == [(13111100, ["acct1", "acct2"])]

