"""AR4.8 持续稳定运行运维加固单元测试（零真实网络 / 零数据库 / 零生产文件读写）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts import pipeline_scheduler as ps
from services.ops.data_center_service import _is_t_plus_1_share_pending

BJ_TZ = timezone(timedelta(hours=8))


def test_t_plus_1_share_pending_schedule_windows() -> None:
    fri = "2026-11-27"
    # 1. 周五盘后 22:00：当天尚未公布 -> pending=True
    assert _is_t_plus_1_share_pending(fri, fri, datetime(2026, 11, 27, 22, 0, tzinfo=BJ_TZ)) is True
    # 2. 周六 22:00 / 周日 15:00：周末休市 -> pending=True
    assert _is_t_plus_1_share_pending(fri, fri, datetime(2026, 11, 28, 22, 0, tzinfo=BJ_TZ)) is True
    assert _is_t_plus_1_share_pending(fri, fri, datetime(2026, 11, 29, 15, 0, tzinfo=BJ_TZ)) is True
    # 3. 周一 08:40（早于 09:00 截止线）：仍在 T+1 公布窗口 -> pending=True
    assert _is_t_plus_1_share_pending(fri, fri, datetime(2026, 11, 30, 8, 40, tzinfo=BJ_TZ)) is True
    # 4. 周一 09:05（已过 09:00 截止线）：若仍缺失则必须暴露 blocked 告警 -> pending=False
    assert _is_t_plus_1_share_pending(fri, fri, datetime(2026, 11, 30, 9, 5, tzinfo=BJ_TZ)) is False
    # 5. 非最新交易日的历史更早日期缺失 -> pending=False
    assert _is_t_plus_1_share_pending("2026-11-26", fri, datetime(2026, 11, 28, 22, 0, tzinfo=BJ_TZ)) is False


def test_ar48_strategy_health_daily_alerts_and_dedup(tmp_path: Path) -> None:
    state_file = tmp_path / "strategy_health_alert_state.json"
    wx_calls: list[tuple[str, str, dict]] = []
    dual_calls: list[tuple[str, str, dict]] = []

    def _wx_stub(title: str, body: str, **kw) -> dict:
        wx_calls.append((title, body, kw))
        return {"ok": True}

    def _dual_stub(title: str, body: str, **kw) -> dict:
        dual_calls.append((title, body, kw))
        return {"ok": True}

    # 1. HEALTHY：零推送
    r_ok = ps.run_ar48_strategy_health_daily_once(
        http_post=lambda _u, _t: {"verdict": {"status": "HEALTHY", "label": "绿灯健康"}},
        notify_fn=_wx_stub,
        dual_alert_fn=_dual_stub,
        alert_state_path=state_file,
        now_fn=lambda: datetime(2026, 11, 30, 18, 5, tzinfo=BJ_TZ),
    )
    assert r_ok["ok"] is True
    assert r_ok["alerted"] is False
    assert len(wx_calls) == 0 and len(dual_calls) == 0

    # 2. CAUTION：仅走微信单通道；7 日内第二次运行严格去重不重复刷屏
    r_c1 = ps.run_ar48_strategy_health_daily_once(
        http_post=lambda _u, _t: {"verdict": {"status": "CAUTION", "label": "黄灯预警", "action": "降半仓"}},
        notify_fn=_wx_stub,
        dual_alert_fn=_dual_stub,
        alert_state_path=state_file,
        now_fn=lambda: datetime(2026, 12, 1, 18, 5, tzinfo=BJ_TZ),
    )
    assert r_c1["alerted"] is True and r_c1["channel_mode"] == "wechat_only"
    assert len(wx_calls) == 1 and len(dual_calls) == 0

    r_c2 = ps.run_ar48_strategy_health_daily_once(
        http_post=lambda _u, _t: {"verdict": {"status": "CAUTION", "label": "黄灯预警"}},
        notify_fn=_wx_stub,
        dual_alert_fn=_dual_stub,
        alert_state_path=state_file,
        now_fn=lambda: datetime(2026, 12, 3, 18, 5, tzinfo=BJ_TZ),
    )
    assert r_c2["alerted"] is False
    assert len(wx_calls) == 1

    # 满 7 天后允许再次温和提醒
    r_c3 = ps.run_ar48_strategy_health_daily_once(
        http_post=lambda _u, _t: {"verdict": {"status": "CAUTION", "label": "黄灯预警"}},
        notify_fn=_wx_stub,
        dual_alert_fn=_dual_stub,
        alert_state_path=state_file,
        now_fn=lambda: datetime(2026, 12, 9, 18, 5, tzinfo=BJ_TZ),
    )
    assert r_c3["alerted"] is True and len(wx_calls) == 2

    # 3. FUSE_TO_B0：立即触发微信+QQ邮箱双通道硬告警
    r_f = ps.run_ar48_strategy_health_daily_once(
        http_post=lambda _u, _t: {"verdict": {"status": "FUSE_TO_B0", "label": "红灯熔断", "action": "切换B0"}},
        notify_fn=_wx_stub,
        dual_alert_fn=_dual_stub,
        alert_state_path=state_file,
        now_fn=lambda: datetime(2026, 12, 10, 18, 5, tzinfo=BJ_TZ),
    )
    assert r_f["alerted"] is True and r_f["channel_mode"] == "dual_channel"
    assert len(dual_calls) == 1
    assert "ar48_strategy_health_fuse_2026-12-10" == dual_calls[0][2]["cooldown_key"]
