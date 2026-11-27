"""G3 AI 排雷与催化评分快照 API。"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from services.g3.ai_screening import (
    load_saved_screening,
    save_agent_screening,
)

router = APIRouter()


class AiScreeningItemIn(BaseModel):
    code: str
    name: str = ""
    industry: str = ""
    risk_light: str = Field(default="yellow", description="green | yellow | red")
    risk_flags: list[str] = Field(default_factory=list)
    catalyst_score: int = Field(default=3, ge=1, le=5)
    catalyst_type: str = Field(default="逻辑催化")
    one_line_thesis: str = ""
    source: str = "agent_enriched"


class AiScreeningIngestRequest(BaseModel):
    decision_date: str
    summary_note: Optional[str] = None
    agent_name: str = "antigravity_agent"
    items: list[AiScreeningItemIn] = Field(default_factory=list)


class AiScreeningTriggerRequest(BaseModel):
    codes: list[str] = Field(default_factory=list, description="可选指定代码；留空则自动扫描当前雷达全部待排雷标的")
    auto_triggered: bool = Field(default=False, description="是否由进入基本面业绩列表自动触发")
    force_rescreen: bool = Field(default=False, description="是否强制重排指定标的")


def _invalidate_radar_after_screening() -> None:
    try:
        from services.mining.ar3_dual_core_live import invalidate_ar3_radar_cache

        invalidate_ar3_radar_cache(clear_base=False)
    except Exception:  # noqa: BLE001
        pass


@router.get("/ai-screening")
def get_g3_ai_screening(decision_date: Optional[str] = Query(default=None)) -> dict[str, Any]:
    """读取已落盘的 AI 候选股排雷与催化评分快照。"""
    doc = load_saved_screening(decision_date=decision_date)
    return doc or {"schema": "g3_ai_screening/1", "decision_date": decision_date, "items_by_code": {}}


@router.post("/ai-screening/ingest")
def post_g3_ai_screening_ingest(req: AiScreeningIngestRequest) -> dict[str, Any]:
    """Scoped-write：供现有 Agent / 定时工作流提交结构化排雷与催化分析结果。"""
    if not req.items:
        raise HTTPException(status_code=400, detail="items 不能为空")
    doc = save_agent_screening(
        decision_date=req.decision_date,
        items=[it.model_dump() for it in req.items],
        summary_note=req.summary_note,
        agent_name=req.agent_name,
    )
    _invalidate_radar_after_screening()
    return {
        "status": "ok",
        "decision_date": doc["decision_date"],
        "count": len(doc["items_by_code"]),
        "generated_at": doc["generated_at"],
    }


@router.post("/ai-screening/trigger")
def post_g3_ai_screening_trigger(req: AiScreeningTriggerRequest) -> dict[str, Any]:
    """Scoped-write：一键排雷 / 进入基本面业绩列表时自动为待排雷（unknown）候选派发 AI Bus 深度排雷。"""
    from api.g3.mining import _resolve_live_gate_and_panic
    from services.mining.ar3_dual_core_live import build_ar3_dual_core_radar
    from services.mining.ar47_cleandual_service import trigger_ar47_ai_screening

    gate, panic = _resolve_live_gate_and_panic()
    radar = build_ar3_dual_core_radar(
        market_gate=gate,
        panic_signal=panic,
        force_refresh=False,
        include_live_quotes=False,
    )
    return trigger_ar47_ai_screening(
        radar=radar,
        codes=req.codes,
        auto_triggered=req.auto_triggered,
        force_rescreen=req.force_rescreen,
    )
