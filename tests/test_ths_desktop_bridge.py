# -*- coding: utf-8 -*-
"""AiStock 宿主机常驻桌面桥单测（心跳刷新、指令消费、安全拒绝非只读指令、L2 闭环自动联动）。"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ths_desktop_bridge as bridge  # noqa: E402
from services import broker_accounts as ba  # noqa: E402
from services.t_trade_signal import is_fill_backed_open_t, load_state  # noqa: E402

BJ_TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 11, 19, 14, 30, 0, tzinfo=BJ_TZ)


class TestThsDesktopBridge:
    def test_bridge_processes_queued_request_and_syncs_l2_fill_closure(self, tmp_path):
        root = tmp_path / "ths"
        t_root = tmp_path / "t_tracker"
        bridge.write_heartbeat(root, state="idle", now=NOW)
        enq = ba.enqueue_sync_request(accounts=["acct1"], with_fills=True, root=root, now=NOW)
        assert enq["status"] == "queued"

        def fake_runner(**kw):
            return {
                "status": "ok",
                "rc": 0,
                "accounts": {
                    "acct1": {
                        "account": "acct1",
                        "read_account": {
                            "account": "acct1",
                            "fills": {
                                "rows": [
                                    {
                                        "code": "300054.SZ",
                                        "side": "BUY",
                                        "qty": 200,
                                        "px": 59.5,
                                        "fill_no": "F-BRIDGE-1",
                                        "date": "20261119",
                                        "time": "10:15:00",
                                    }
                                ]
                            },
                        },
                    }
                },
            }

        res = bridge.process_one_command(
            root,
            runner=fake_runner,
            t_tracker_root=t_root,
            wait_idle_after_bootstrap=0.0,
            now=NOW,
        )
        assert res is not None and res["rc"] == 0
        assert res["l2_closure_sync"]["acct1"]["applied_buys"] == 1
        assert is_fill_backed_open_t(load_state(t_root, date(2026, 11, 19)).open_t("300054.SZ"))
        # 指令已归档到 done/，队列清空
        assert list((root / "commands").glob("req_*.json")) == []
        assert len(list((root / "commands" / "done").glob("req_*.json"))) == 1

    def test_bridge_rejects_unsafe_order_command_fail_closed(self, tmp_path):
        root = tmp_path / "ths"
        cmd_dir = root / "commands"
        cmd_dir.mkdir(parents=True, exist_ok=True)
        (cmd_dir / "req_bad.json").write_text(
            json.dumps({"request_id": "req_bad", "action": "place_order", "allow_order": True}),
            encoding="utf-8",
        )
        res = bridge.process_one_command(root, now=NOW)
        assert res is not None
        assert res["status"] == "rejected_unsafe_action"
        assert res["rc"] == 4
        assert res["credentials_touched"] is False

    def test_bridge_syncs_today_fills_with_quantity_price_schema_and_idempotency(self, tmp_path):
        """验证 ths_client 原始字段（quantity/price/side=buy/date=YYYYMMDD）可直通 L2 做T 闭环且幂等。"""
        root = tmp_path / "ths"
        t_root = tmp_path / "t_tracker"
        bridge.write_heartbeat(root, state="idle", now=NOW)
        ba.enqueue_sync_request(accounts=["acct1"], with_fills=True, root=root, now=NOW)

        today_fill_row = {
            "code": "002015",
            "name": "协鑫能科",
            "date": "20261119",
            "time": "10:05:12",
            "side": "buy",
            "quantity": 2000.0,
            "price": 12.05,
            "contract_no": "C-TODAY-1",
            "source": "today_fills",
        }

        def fake_runner(**kw):
            return {
                "status": "ok",
                "rc": 0,
                "accounts": {
                    "acct1": {
                        "account": "acct1",
                        "read_account": {
                            "account": "acct1",
                            "fills": {"rows": [today_fill_row]},
                            "today_fills": {"status": "ok", "rows": [today_fill_row]},
                        },
                    }
                },
            }

        res1 = bridge.process_one_command(
            root, runner=fake_runner, t_tracker_root=t_root, wait_idle_after_bootstrap=0.0, now=NOW
        )
        assert res1 is not None and res1["rc"] == 0
        assert res1["l2_closure_sync"]["acct1"]["applied_buys"] == 1
        open_t = load_state(t_root, date(2026, 11, 19)).open_t("002015")
        assert is_fill_backed_open_t(open_t)
        assert int(open_t["qty"]) == 2000

        # 再次同步同一笔当日成交必须严格幂等（不重复累加仓位）
        ba.enqueue_sync_request(accounts=["acct1"], with_fills=True, root=root, now=NOW)
        res2 = bridge.process_one_command(
            root, runner=fake_runner, t_tracker_root=t_root, wait_idle_after_bootstrap=0.0, now=NOW
        )
        assert res2 is not None and res2["l2_closure_sync"]["acct1"]["applied_buys"] == 0
        assert res2["l2_closure_sync"]["acct1"]["idempotent_skipped"] == 1
        assert int(load_state(t_root, date(2026, 11, 19)).open_t("002015")["qty"]) == 2000

    def test_bridge_refreshes_heartbeat_in_background_during_long_cold_start(self, tmp_path):
        """冷启动或长时间采集期间即使 runner 未触发 on_heartbeat，后台线程也必须持续保活 bridge_heartbeat.json。"""
        import time

        root = tmp_path / "ths"
        t_root = tmp_path / "t_tracker"
        stale_now = datetime(2026, 12, 2, 9, 5, 0, tzinfo=BJ_TZ)
        bridge.write_heartbeat(root, state="idle", now=stale_now)
        enq = ba.enqueue_sync_request(accounts=["acct1"], with_fills=False, root=root, now=stale_now)
        req_id = enq["request_id"]
        seen_running_ts: list[str] = []

        def slow_runner(**_kw):
            time.sleep(0.18)
            hb_doc = json.loads((root / "bridge_heartbeat.json").read_text(encoding="utf-8"))
            seen_running_ts.append(str(hb_doc.get("heartbeat_at") or ""))
            assert hb_doc.get("state") == "running"
            assert hb_doc.get("active_request_id") == req_id
            return {"status": "ok", "rc": 0, "accounts": {}}

        res = bridge.process_one_command(
            root,
            runner=slow_runner,
            t_tracker_root=t_root,
            wait_idle_after_bootstrap=0.0,
            now=stale_now,
            heartbeat_interval_sec=0.05,
        )
        assert res is not None and res["rc"] == 0
        assert len(seen_running_ts) == 1
        assert seen_running_ts[0] != stale_now.isoformat()
