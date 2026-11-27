# -*- coding: utf-8 -*-
"""G3 Phase 2A（AI 候选股排雷与催化）与 Phase 2B（盘前 09:15 市场主线简报）单元测试。"""
from __future__ import annotations

from pathlib import Path

from services.g3.ai_screening import (
    evaluate_rule_baseline_item,
    lookup_stock_ai_sentinel,
    merge_screening_into_mainwave,
    save_agent_screening,
)
from services.g3.premarket_brief import (
    generate_premarket_brief,
    load_latest_premarket_brief,
    push_premarket_brief_wechat,
)


def test_rule_baseline_st_red_and_strong_green():
    st_item = evaluate_rule_baseline_item(
        {"code": "301030.SZ", "name": "*ST仕净", "industry": "环保", "score": 92.0, "resonance": 3, "stage": "waiting_30m"}
    )
    assert st_item["risk_light"] == "red"
    assert st_item["catalyst_score"] == 1

    good_item = evaluate_rule_baseline_item(
        {"code": "000530.SZ", "name": "冰山冷热", "industry": "通用设备", "score": 96.2, "resonance": 5, "stage": "waiting_30m"}
    )
    assert good_item["risk_light"] == "green"
    assert good_item["catalyst_score"] == 4


def test_agent_screening_merge_cannot_whitewash_st_red(tmp_path: Path):
    base_dir = tmp_path / "ai_screening"
    # Agent 试图把 ST 股标绿，并把另一只普通股标为高催化绿灯
    save_agent_screening(
        decision_date="2026-11-20",
        items=[
            {
                "code": "301030.SZ",
                "name": "*ST仕净",
                "risk_light": "green",
                "catalyst_score": 5,
                "catalyst_type": "业绩超预期",
                "one_line_thesis": "测试不可洗白红灯",
            },
            {
                "code": "000530.SZ",
                "name": "冰山冷热",
                "risk_light": "green",
                "catalyst_score": 5,
                "catalyst_type": "行业涨价/景气",
                "one_line_thesis": "冷链设备订单饱满，无近期减持解禁。",
                "risk_flags": [],
            },
        ],
        summary_note="已完成 2 只深度穿透",
        base_dir=base_dir,
    )

    mw = {
        "decision_date": "2026-11-20",
        "candidates": [
            {"code": "301030.SZ", "name": "*ST仕净", "industry": "环保", "score": 92.0, "resonance": 3, "stage": "waiting_30m"},
            {"code": "000530.SZ", "name": "冰山冷热", "industry": "通用设备", "score": 95.0, "resonance": 4, "stage": "waiting_30m"},
        ],
    }
    merged = merge_screening_into_mainwave(
        mw,
        market_gate={"regime": "defensive", "regime_label": "防守模式", "allow_new_mainwave": False},
        base_dir=base_dir,
    )

    by_code = {c["code"]: c["ai_screening"] for c in merged["candidates"]}
    assert by_code["301030.SZ"]["risk_light"] == "red"
    assert by_code["000530.SZ"]["risk_light"] == "green"
    assert by_code["000530.SZ"]["catalyst_score"] == 5

    summary = merged["ai_screening_summary"]
    assert summary["mode"] == "agent_enriched"
    assert summary["counts"] == {"green": 1, "yellow": 0, "red": 1}
    assert summary["allow_new_mainwave"] is False
    assert "严禁开新主升仓" in summary["gate_notice"]
    assert len(summary["top_picks"]) == 1
    assert summary["top_picks"][0]["code"] == "000530.SZ"


def test_premarket_brief_generation_and_persistence(tmp_path: Path):
    brief_dir = tmp_path / "brief"
    gate = {
        "ref_date": "2026-11-21",
        "regime": "defensive",
        "regime_label": "防守模式",
        "tone": "red",
        "allow_new_mainwave": False,
        "target_position_cap_pct": 25.0,
        "r51_waterline": {
            "actual_pct": 83.0,
            "status": "overweight",
            "advice": "当前水位 83.0% 超配，逢反弹分步减仓 ≤15.0%",
        },
        "sources": {
            "market_mood": {"mood_label": "退潮冰点", "limit_up_count": 36, "limit_down_count": 106},
            "index_r51": {"confirmed_regime": "down", "streak_days": 5},
            "turnover_forecast": {"forecast_trillion": 1.44},
        },
    }
    mw = {
        "candidates": [
            {"code": "000530.SZ", "name": "冰山冷热", "industry": "通用设备", "score": 95.0, "ai_screening": {"risk_light": "green"}},
            {"code": "000823.SZ", "name": "超声电子", "industry": "半导体", "score": 91.0, "ai_screening": {"risk_light": "green"}},
            {"code": "600360.SH", "name": "华微电子", "industry": "半导体", "score": 90.0, "ai_screening": {"risk_light": "green"}},
        ],
        "ai_screening_summary": {
            "top_picks": [{"code": "000530.SZ", "name": "冰山冷热", "catalyst_score": 5}],
        },
    }

    brief = generate_premarket_brief(
        market_gate=gate,
        mainwave_payload=mw,
        overnight_notes=["美股科技股小幅收跌"],
        agent_thesis="市场处于退潮冰点，今日严控仓位，仅跟踪半导体与通用设备前排抗跌表现。",
        source="agent_enriched",
        base_dir=brief_dir,
    )

    assert brief["date"] == "2026-11-21"
    assert brief["core_themes"][0]["industry"] == "半导体"
    assert brief["core_themes"][0]["candidate_count"] == 2
    assert "严禁开新主升仓" in brief["markdown_text"]
    assert "AI 主线研判" in brief["markdown_text"]

    loaded = load_latest_premarket_brief("2026-11-21", base_dir=brief_dir)
    assert loaded is not None
    assert loaded["source"] == "agent_enriched"


def test_ai_sentinel_incremental_merge_and_forbid_forward_t(tmp_path: Path):
    base_dir = tmp_path / "ai_screening"
    save_agent_screening(
        decision_date="2026-11-20",
        items=[{"code": "600000.SH", "name": "浦发银行", "risk_light": "green", "catalyst_score": 5}],
        base_dir=base_dir,
    )
    # 增量写入持仓股，不覆盖 600000
    save_agent_screening(
        decision_date="2026-11-20",
        items=[
            {"code": "002015", "name": "协鑫能科", "risk_light": "green", "catalyst_score": 3, "one_line_thesis": "扣非+11.7%"},
            {"code": "603881", "name": "数据港", "risk_light": "red", "catalyst_score": 1, "risk_flags": ["模拟红灯测试"]},
        ],
        base_dir=base_dir,
    )
    s_pf = lookup_stock_ai_sentinel("600000", base_dir=base_dir)
    s_xx = lookup_stock_ai_sentinel("002015.SZ", base_dir=base_dir)
    s_sj = lookup_stock_ai_sentinel("603881", base_dir=base_dir)
    assert s_pf is not None and s_pf["risk_light"] == "green"
    assert s_xx is not None and s_xx["forbid_forward_t"] is False
    assert s_sj is not None and s_sj["forbid_forward_t"] is True


def test_push_premarket_brief_wechat_matches_t_notify_signature(monkeypatch):
    """回归验证：push_premarket_brief_wechat 必须按 markdown_body 传参并解析 dict 返回值。"""
    import inspect
    from services.trading import t_notify

    sig = inspect.signature(t_notify.send_wechat_notification)
    captured: dict = {}

    def _fake_send(*args, **kwargs):
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        captured.update(bound.arguments)
        return {"ok": True, "channel": "ilink_bridge", "detail": "已送达微信"}

    monkeypatch.setattr(t_notify, "send_wechat_notification", _fake_send)

    res = push_premarket_brief_wechat({
        "date": "2026-11-23",
        "markdown_text": "⚡ 【AR4.5-L3b 盘前终极战报】测试内容",
    })
    assert res == {"ok": True, "channel": "ilink_bridge", "detail": "已送达微信"}
    assert captured["title"] == "AiStock 盘前主线简报 (2026-11-23)"
    assert "AR4.5-L3b" in captured["markdown_body"]


def test_save_agent_screening_carries_forward_recent_items(tmp_path: Path):
    base_dir = tmp_path / "ai_screening"
    save_agent_screening(
        decision_date="2026-11-23",
        items=[{"code": "301606.SZ", "name": "绿联科技", "risk_light": "green", "catalyst_score": 4}],
        base_dir=base_dir,
    )
    doc = save_agent_screening(
        decision_date="2026-11-27",
        items=[{"code": "600521.SH", "name": "华海药业", "risk_light": "green", "catalyst_score": 4}],
        base_dir=base_dir,
    )
    assert "301606" in doc["items_by_code"]
    assert doc["items_by_code"]["301606"]["carried_from_date"] == "2026-11-23"
    assert "600521" in doc["items_by_code"]


def test_trigger_ar47_ai_screening_dedup_and_offline(tmp_path: Path, monkeypatch):
    from services.mining.ar47_cleandual_service import trigger_ar47_ai_screening

    monkeypatch.setenv("AISTOCK_AI_BUS_DIR", str(tmp_path / "ai_bus"))
    fake_radar = {
        "stock_radar": {
            "available": True,
            "latest_date": "2026-11-27",
            "exec_queue": [
                {"code": "301606", "ts_code": "301606.SZ", "name": "绿联科技", "industry": "元器件", "ai_risk_light": "green"},
                {"code": "600521", "ts_code": "600521.SH", "name": "华海药业", "industry": "医药", "ai_risk_light": "unknown"},
            ],
            "f2a_candidates": [
                {"code": "300613", "ts_code": "300613.SZ", "name": "富瀚微", "industry": "半导体", "ai_risk_light": "unknown"},
            ],
            "f3a_candidates": [],
        }
    }

    # 1. 离线且自动触发 -> 不应入队也不抛错
    r_off = trigger_ar47_ai_screening(radar=fake_radar, auto_triggered=True)
    assert r_off["ok"] is False
    assert r_off["status"] == "session_offline"
    assert r_off["queued"] == 0

    # 2. 在线首次触发 -> 入队 2 只待排雷
    from services.g3.ai_bus import touch_session_heartbeat
    touch_session_heartbeat()

    r_on = trigger_ar47_ai_screening(radar=fake_radar, auto_triggered=True)
    assert r_on["ok"] is True
    assert r_on["status"] == "pending"
    assert r_on["deduplicated"] is False
    assert r_on["target_codes"] == ["600521", "300613"]
    assert r_on["queued"] == 2

    # 3. 重复触发 -> 自动去重并复用同一个 job_id
    r_dup = trigger_ar47_ai_screening(radar=fake_radar, auto_triggered=False)
    assert r_dup["ok"] is True
    assert r_dup["status"] == "pending"
    assert r_dup["deduplicated"] is True
    assert r_dup["job_id"] == r_on["job_id"]

    # 4. 全部已排雷 -> 返回 already_screened
    clean_radar = {
        "stock_radar": {
            "available": True,
            "latest_date": "2026-11-27",
            "exec_queue": [{"code": "301606", "ts_code": "301606.SZ", "name": "绿联科技", "ai_risk_light": "green"}],
            "f2a_candidates": [],
            "f3a_candidates": [],
        }
    }
    r_done = trigger_ar47_ai_screening(radar=clean_radar, auto_triggered=False)
    assert r_done["ok"] is True
    assert r_done["status"] == "already_screened"
    assert r_done["queued"] == 0


def test_ai_screening_trigger_and_ingest_via_preview_app(tmp_path: Path, monkeypatch):
    from api.g3.mainwave import (
        AiScreeningIngestRequest,
        AiScreeningItemIn,
        AiScreeningTriggerRequest,
        post_g3_ai_screening_ingest,
        post_g3_ai_screening_trigger,
    )
    from api.operations_preview import app

    route_methods = {
        getattr(r, "path", ""): set(getattr(r, "methods", None) or set())
        for r in app.routes
    }
    assert route_methods.get("/api/g3/ai-screening/trigger") == {"POST"}

    monkeypatch.setenv("AISTOCK_AI_BUS_DIR", str(tmp_path / "ai_bus"))
    from services.g3.ai_bus import touch_session_heartbeat
    touch_session_heartbeat()

    fake_radar = {
        "stock_radar": {
            "available": True,
            "latest_date": "2026-11-27",
            "exec_queue": [
                {"code": "600521", "ts_code": "600521.SH", "name": "华海药业", "industry": "医药", "ai_risk_light": "unknown"},
            ],
            "f2a_candidates": [],
            "f3a_candidates": [],
        }
    }
    monkeypatch.setattr("api.g3.mining._resolve_live_gate_and_panic", lambda: ({}, {}))
    monkeypatch.setattr("services.mining.ar3_dual_core_live.build_ar3_dual_core_radar", lambda **kwargs: fake_radar)

    body = post_g3_ai_screening_trigger(AiScreeningTriggerRequest(auto_triggered=False))
    assert body["ok"] is True
    assert body["status"] == "pending"
    assert body["target_codes"] == ["600521"]

    # 验证 ingest 后触发缓存失效钩子
    inv_calls: list[bool] = []
    monkeypatch.setattr(
        "services.mining.ar3_dual_core_live.invalidate_ar3_radar_cache",
        lambda *, clear_base=True: inv_calls.append(clear_base),
    )
    monkeypatch.setattr(
        "api.g3.mainwave.save_agent_screening",
        lambda **kwargs: {"decision_date": "2026-11-27", "items_by_code": {"600521": {}}, "generated_at": "2026-11-27T22:00:00+08:00"},
    )
    ing = post_g3_ai_screening_ingest(
        AiScreeningIngestRequest(
            decision_date="2026-11-27",
            items=[AiScreeningItemIn(code="600521", name="华海药业", risk_light="green", catalyst_score=4)],
        )
    )
    assert ing["status"] == "ok"
    assert inv_calls == [False]
