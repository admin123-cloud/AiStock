"""AR4.8 每日 19:00「每天自省」数据聚合与 AI Bus 投递服务。"""
from __future__ import annotations

import json
import logging
import os
import urllib.request as _urlreq
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from services.g3.ai_bus import submit_ai_job
from utils.common.paths import runtime_path

BJ_TZ = timezone(timedelta(hours=8))
logger = logging.getLogger("daily_self_reflection")

SECTIONS = (
    "① 今日大事记",
    "② 当日买卖点复盘",
    "③ 暴露问题与改进方向",
    "④ 页面巡检与内容异常检查",
    "⑤ AR4.8 策略一致性推进",
)


def _fetch_json_safe(
    url: str,
    *,
    timeout: float = 15.0,
    fetcher: Optional[Callable[[str, float], Any]] = None,
) -> dict[str, Any]:
    """容错拉取本地 HTTP JSON，失败返回错误摘要 dict 而不抛出异常。"""
    try:
        if fetcher is not None:
            data = fetcher(url, timeout)
            return data if isinstance(data, dict) else {"raw": data}
        opener = _urlreq.build_opener(_urlreq.ProxyHandler({}))
        req = _urlreq.Request(url, method="GET")
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"raw": parsed}
    except Exception as exc:  # noqa: BLE001
        return {"_error": f"{type(exc).__name__}: {exc}", "_url": url}


def _read_today_jsonl_summary(
    path: Path,
    *,
    today_iso: str,
    limit: int = 20,
) -> dict[str, Any]:
    """容错读取 JSONL 中属于今日的记录摘要（按 ts/created_at/at/date 前缀匹配）。"""
    if not path.is_file():
        return {"exists": False, "count": 0, "items": []}
    matched: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            ts_val = str(
                obj.get("ts")
                or obj.get("created_at")
                or obj.get("at")
                or obj.get("date")
                or obj.get("time")
                or ""
            )
            if today_iso in ts_val or today_iso.replace("-", "") in ts_val:
                matched.append(obj)
    except Exception as exc:  # noqa: BLE001
        return {"exists": True, "error": str(exc), "count": 0, "items": []}
    return {
        "exists": True,
        "count": len(matched),
        "items": matched[-limit:],
    }


def collect_daily_self_reflection_context(
    *,
    today_bj: Optional[datetime] = None,
    base_url: Optional[str] = None,
    rt_root: Optional[Path] = None,
    http_fetcher: Optional[Callable[[str, float], Any]] = None,
) -> dict[str, Any]:
    """聚合当日自省所需的全景上下文，单步容错绝不抛出异常。"""
    now = today_bj or datetime.now(BJ_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=BJ_TZ)
    today_iso = now.strftime("%Y-%m-%d")
    today_ymd = now.strftime("%Y%m%d")
    base = (base_url or os.getenv("AISTOCK_LOCAL_BASE_URL", "http://127.0.0.1:3000")).rstrip("/")

    endpoints = {
        "rebalance_plan_acct1": f"{base}/api/g3/mining/ar3/rebalance-plan?account_id=acct1&smooth_step=true",
        "rebalance_plan_acct2": f"{base}/api/g3/mining/ar3/rebalance-plan?account_id=acct2&smooth_step=true",
        "market_gate": f"{base}/api/g3/market-gate",
        "radar": f"{base}/api/g3/mining/ar3/radar",
        "strategy_health": f"{base}/api/g3/mining/ar3/strategy-health",
        "runtime_health": f"{base}/api/health/runtime",
    }
    snapshots: dict[str, Any] = {}
    for key, url in endpoints.items():
        snapshots[key] = _fetch_json_safe(url, fetcher=http_fetcher)

    def _rt(*parts: str) -> Path:
        return (rt_root.joinpath(*parts)) if rt_root is not None else runtime_path(*parts)

    weixin_outbound = _read_today_jsonl_summary(
        _rt("weixin_ilink", "inbox", "outbound_index.jsonl"),
        today_iso=today_iso,
    )
    weixin_chat = _read_today_jsonl_summary(
        _rt("weixin_ilink", "inbox", "chat_history.jsonl"),
        today_iso=today_iso,
    )
    ai_bus_history = _read_today_jsonl_summary(
        _rt("ai_bus", "history.jsonl"),
        today_iso=today_iso,
    )
    sync_alerts = _read_today_jsonl_summary(
        _rt("t_tracker", "broker_state_sync_alerts.jsonl"),
        today_iso=today_iso,
    )

    return {
        "date": today_iso,
        "date_ymd": today_ymd,
        "generated_at": now.isoformat(timespec="seconds"),
        "snapshots": snapshots,
        "logs": {
            "weixin_outbound": weixin_outbound,
            "weixin_chat": weixin_chat,
            "ai_bus_history": ai_bus_history,
            "sync_alerts": sync_alerts,
        },
        "review_output_path": str(_rt("daily_review", f"review_{today_ymd}.md")),
    }


def build_daily_self_reflection_prompt(ctx: Mapping[str, Any]) -> str:
    """构造固定 5 段结构且含落盘/微信推送/respond-job 归档要求的 AI Bus Prompt。"""
    today_iso = str(ctx.get("date") or "")
    today_ymd = str(ctx.get("date_ymd") or today_iso.replace("-", ""))
    review_path = str(ctx.get("review_output_path") or rf"F:\Aistock\runtime\daily_review\review_{today_ymd}.md")
    dedup_key = f"daily_self_reflection_{today_iso}"
    return (
        f"请执行 {today_iso}（AR4.8 实盘日终）每天自省闭环任务：\n"
        "请严格按以下固定 5 段结构输出复盘报告：\n"
        f"1. {SECTIONS[0]}（大盘五态、关键告警、今日同步与调度事件）\n"
        f"2. {SECTIONS[1]}（acct1 / acct2 计划单 vs 实盘成交、执行滑点与 T+1 约束）\n"
        f"3. {SECTIONS[2]}（暴露出的系统/数据/执行问题与下一步改进项）\n"
        f"4. {SECTIONS[3]}（/g3/desk、/g3/signals、/g3/strategy-health、/api/health/runtime 等页面与数据异常检查）\n"
        f"5. {SECTIONS[4]}（AR4.8 实盘执行与策略规则一致性推进，冻结期内严禁改动参数）\n\n"
        "交付动作（必须依次完成）：\n"
        f"- 将完整版 Markdown 写入 `{review_path}`（供 GET /api/g3/review/daily 展示）；\n"
        f"- 将精简 5 段版通过 `http://127.0.0.1:8789/send` 推送微信（必须携带 `dedup_key=\"{dedup_key}\"`）；\n"
        "- 最后调用 `respond-job` 完成本 AI Bus 任务归档。"
    )


def submit_daily_self_reflection(
    *,
    today_bj: Optional[datetime] = None,
    base_url: Optional[str] = None,
    rt_root: Optional[Path] = None,
    http_fetcher: Optional[Callable[[str, float], Any]] = None,
    job_submitter: Callable[..., dict[str, Any]] = submit_ai_job,
) -> dict[str, Any]:
    """聚合当日自省上下文并投递 AI Bus `daily_self_reflection` 任务。"""
    ctx = collect_daily_self_reflection_context(
        today_bj=today_bj,
        base_url=base_url,
        rt_root=rt_root,
        http_fetcher=http_fetcher,
    )
    prompt = build_daily_self_reflection_prompt(ctx)
    res = job_submitter(
        kind="daily_self_reflection",
        prompt=prompt,
        context=ctx,
        source="pipeline_scheduler",
        wait_timeout_sec=0.0,
    )
    logger.info(
        "[daily_self_reflection] AI Bus 投递结果: ok=%s status=%s job_id=%s",
        res.get("ok"),
        res.get("status"),
        res.get("job_id"),
    )
    return {
        "ok": bool(res.get("ok")),
        "job": res,
        "date": ctx["date"],
        "prompt": prompt,
        "context": ctx,
    }
