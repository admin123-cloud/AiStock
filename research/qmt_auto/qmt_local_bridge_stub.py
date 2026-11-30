# -*- coding: utf-8 -*-
"""AiStock <-> 完整版国金 QMT 宿主机轻量桥接原型（阶段 1.5 / 阶段 2 配套）。

定位与职责（严格解耦，绝不替代 AiStock 策略大脑，不泄露 SMTP 凭据至 QMT）：
1. 双通道故障告警代理 (`POST /qmt/alert/fault`):
   - QMT 触发断连、风控熔断或未捕获异常时调用本端点；
   - 宿主机同时直达微信 (`http://127.0.0.1:8789/send`) + QQ 邮箱 (`services.trading.t_notify` `qq_email`)，
     自带冷却窗口去重，严格满足双通道告警铁律。
2. 真实成交回写账本 (`POST /qmt/fill`):
   - 将 QMT `deal_callback` 推送的真实成交价/量/佣金与 `order_remark` 原子追加至
     `F:/Aistock/runtime/qmt_bridge/qmt_fills_YYYY-MM-DD.jsonl` 并维护当日累计持仓流水；
   - 与 `/api/g3/mining/ar3/reconcile` 对齐幂等对账键（`trade_id` / `order_sys_id`）。
3. 心跳与盘中看门狗 (`POST /qmt/heartbeat`, `GET /qmt/status`):
   - 记录国金 QMT 策略在线心跳、账户资产净值快照、DRY_RUN 状态与最近异常，
     供阶段 2 宿主机定时任务或预览页查看。

安全声明：本文件默认仅作为可测试库/手工命令行启动的研发原型，不自动常驻后台。
"""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from utils.common.paths import runtime_path

BJ_TZ = timezone(timedelta(hours=8))
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8791


def qmt_bridge_dir(base_dir: Optional[Path] = None) -> Path:
    root = base_dir if base_dir is not None else runtime_path("qmt_bridge")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _append_jsonl_idempotent(path: Path, row: Mapping[str, Any], dedup_key: str) -> bool:
    """按 dedup_key 幂等追加 JSONL 记录，避免 QMT 重启重推导致重复记账。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_keys: set[str] = set()
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                doc = json.loads(line)
                if doc.get("dedup_key"):
                    existing_keys.add(str(doc["dedup_key"]))
            except ValueError:
                continue
    if dedup_key in existing_keys:
        return False
    record = dict(row)
    record["dedup_key"] = dedup_key
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return True


def _default_dual_channel_notify(channel: str, title: str, body: str) -> dict[str, Any]:
    """调用 AiStock 现有 `t_notify` 执行微信（8789）或 QQ 邮箱双通道通知。"""
    from services.trading.t_notify import load_notify_config, send_wechat_notification

    cfg = load_notify_config()
    if channel == "ilink_bridge":
        cfg["ilink_bridge_url"] = os.getenv("AISTOCK_WEIXIN_BRIDGE_URL", "http://127.0.0.1:8789")
    cfg["channel"] = channel
    # 使用安全标题前缀，确保不触发旧 acct2 屏蔽词同时明确标注 QMT 来源
    safe_title = title if "QMT" in title else f"【QMT·AR4.7】{title}"
    return send_wechat_notification(safe_title, body, config=cfg)


class QmtBridgeStateService(object):
    """封装 QMT 本地桥接状态落盘、幂等成交写入与故障双通道告警逻辑（零端口绑定依赖）。"""

    def __init__(
        self,
        base_dir: Optional[Path] = None,
        notify_fn: Optional[Callable[[str, str, str], dict[str, Any]]] = None,
        fault_cooldown_sec: float = 900.0,
    ):
        self.base_dir = qmt_bridge_dir(base_dir)
        self.notify_fn = notify_fn or _default_dual_channel_notify
        self.fault_cooldown_sec = float(fault_cooldown_sec)

    def handle_heartbeat(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        now_str = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
        doc = {
            "updated_at": now_str,
            "updated_at_epoch": time.time(),
            "account_id": str(payload.get("account_id") or ""),
            "dry_run": bool(payload.get("dry_run", True)),
            "strategy_mode": str(payload.get("strategy_mode") or "AR4.7_ETF_ONLY_MIRROR"),
            "balance": payload.get("balance"),
            "available": payload.get("available"),
            "holdings_count": int(payload.get("holdings_count") or 0),
            "status": str(payload.get("status") or "ok"),
            "detail": payload.get("detail") or "",
        }
        _atomic_write_json(self.base_dir / "qmt_heartbeat.json", doc)
        return {"ok": True, **doc}

    def handle_fill(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        today = str(payload.get("trade_date") or datetime.now(BJ_TZ).strftime("%Y-%m-%d"))[:10]
        trade_id = str(payload.get("trade_id") or "").strip()
        sys_id = str(payload.get("order_sys_id") or "").strip()
        remark = str(payload.get("order_remark") or "").strip()
        code = str(payload.get("code") or "").strip()
        side = str(payload.get("side") or "").upper()
        shares = int(payload.get("shares") or payload.get("volume") or 0)
        price = float(payload.get("price") or 0.0)
        if not code or side not in ("BUY", "SELL") or shares <= 0 or price <= 0.0:
            return {"ok": False, "error": "invalid_fill_payload"}

        dedup_key = f"{today}:{trade_id or sys_id or remark}:{code}:{side}:{shares}"
        row = {
            "recorded_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "trade_date": today,
            "account_id": str(payload.get("account_id") or ""),
            "trade_id": trade_id,
            "order_sys_id": sys_id,
            "order_remark": remark,
            "code": code,
            "side": side,
            "shares": shares,
            "price": price,
            "amount": round(shares * price, 2),
            "fee": float(payload.get("fee") or 0.0),
            "dry_run": bool(payload.get("dry_run", True)),
        }
        inserted = _append_jsonl_idempotent(self.base_dir / f"qmt_fills_{today}.jsonl", row, dedup_key)
        return {"ok": True, "inserted": inserted, "dedup_key": dedup_key}

    def handle_fault_alert(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """双通道故障告警：微信（ilink_bridge）+ QQ 邮箱（qq_email）同步直达。"""
        cooldown_key = str(payload.get("cooldown_key") or "qmt_fault")
        title = str(payload.get("title") or "【QMT·AR4.7】执行引擎故障告警")
        body = str(payload.get("body") or payload.get("text") or "未提供详细错误内容")

        cooldown_file = self.base_dir / "fault_alert_cooldown.json"
        st: dict[str, Any] = {}
        if cooldown_file.is_file():
            try:
                st = json.loads(cooldown_file.read_text(encoding="utf-8"))
            except Exception:
                st = {}

        now_ts = time.time()
        last_ts = float(st.get(cooldown_key) or 0.0)
        if self.fault_cooldown_sec > 0 and (now_ts - last_ts) < self.fault_cooldown_sec:
            return {"ok": True, "skipped": True, "reason": "cooldown"}

        outcomes: dict[str, Any] = {}
        for ch in ("ilink_bridge", "qq_email"):
            try:
                outcomes[ch] = self.notify_fn(ch, title, body)
            except Exception as exc:  # noqa: BLE001
                outcomes[ch] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        st[cooldown_key] = now_ts
        st[f"{cooldown_key}_at"] = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
        _atomic_write_json(cooldown_file, st)
        return {"ok": True, "skipped": False, "outcomes": outcomes}

    def get_status(self) -> dict[str, Any]:
        hb_path = self.base_dir / "qmt_heartbeat.json"
        hb = None
        if hb_path.is_file():
            try:
                hb = json.loads(hb_path.read_text(encoding="utf-8"))
            except Exception:
                hb = None
        today = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
        fills_path = self.base_dir / f"qmt_fills_{today}.jsonl"
        fills_count = 0
        if fills_path.is_file():
            fills_count = sum(1 for ln in fills_path.read_text(encoding="utf-8").splitlines() if ln.strip())
        return {
            "ok": True,
            "bridge_dir": str(self.base_dir),
            "heartbeat": hb,
            "today_fills_count": fills_count,
        }


def make_http_handler(service: QmtBridgeStateService):
    class QmtBridgeRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path.split("?", 1)[0] == "/qmt/status":
                self._send_json(200, service.get_status())
                return
            self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            route = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid_json"})
                return

            if route == "/qmt/heartbeat":
                res = service.handle_heartbeat(payload)
                self._send_json(200, res)
            elif route == "/qmt/fill":
                res = service.handle_fill(payload)
                self._send_json(200 if res.get("ok") else 400, res)
            elif route == "/qmt/alert/fault":
                res = service.handle_fault_alert(payload)
                self._send_json(200, res)
            else:
                self._send_json(404, {"ok": False, "error": "not_found"})

    return QmtBridgeRequestHandler


def serve_forever(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, base_dir: Optional[Path] = None) -> None:
    svc = QmtBridgeStateService(base_dir=base_dir)
    server = ThreadingHTTPServer((host, int(port)), make_http_handler(svc))
    print(f"[QMT Bridge Stub] listening on http://{host}:{port} -> {svc.base_dir}")
    server.serve_forever()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="AiStock QMT 本地桥接服务原型")
    parser.add_argument("--serve", action="store_true", help="启动本地 HTTP 桥接端口")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    if args.serve:
        serve_forever(host=args.host, port=args.port)
    else:
        print(json.dumps(QmtBridgeStateService().get_status(), ensure_ascii=False, indent=2))
