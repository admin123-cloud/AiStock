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
import logging
import os
import re
import sys
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import parse_qs, urlparse

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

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
    safe_title = title if "QMT" in title else f"【QMT·AR4.7】{title}"
    if channel == "ilink_bridge":
        base = os.getenv("AISTOCK_WEIXIN_BRIDGE_URL", "http://127.0.0.1:8789").rstrip("/")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        raw = json.dumps({"title": safe_title, "text": body, "source": "qmt_ar47_auto"}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/send",
            data=raw,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            resp = opener.open(req, timeout=10.0)
            try:
                res = json.loads(resp.read().decode("utf-8", errors="replace"))
            finally:
                resp.close()
            return {"ok": bool(res.get("ok")), "channel": channel, "detail": str(res)}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "channel": channel, "detail": f"{type(exc).__name__}: {exc}"}

    from services.trading.t_notify import load_notify_config, send_wechat_notification

    cfg = load_notify_config()
    cfg["channel"] = channel
    return send_wechat_notification(safe_title, body, config=cfg)


def _safe_acct_key(account_id: Any) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_-]+", "_", str(account_id or "").strip())
    return cleaned or "default"


def _read_json_optional(path: Path) -> Optional[dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        return doc if isinstance(doc, dict) else None
    except Exception:
        return None


class QmtBridgeStateService(object):
    """封装 QMT 本地桥接状态落盘、双向 HTTP 状态同期、幂等成交写入与故障双通道告警。"""

    def __init__(
        self,
        base_dir: Optional[Path] = None,
        notify_fn: Optional[Callable[[str, str, str], dict[str, Any]]] = None,
        fault_cooldown_sec: float = 900.0,
    ):
        self.base_dir = qmt_bridge_dir(base_dir)
        self.notify_fn = notify_fn or _default_dual_channel_notify
        self.fault_cooldown_sec = float(fault_cooldown_sec)
        self._lock = threading.Lock()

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
        with self._lock:
            inserted = _append_jsonl_idempotent(self.base_dir / f"qmt_fills_{today}.jsonl", row, dedup_key)
        return {"ok": True, "inserted": inserted, "dedup_key": dedup_key}

    def handle_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """幂等记录委托生命周期状态快照至 `qmt_orders_YYYY-MM-DD.jsonl`。"""
        today = str(payload.get("trade_date") or datetime.now(BJ_TZ).strftime("%Y-%m-%d"))[:10]
        remark = str(payload.get("active_remark") or payload.get("order_remark") or "").strip()
        sys_id = str(payload.get("order_sys_id") or "").strip()
        code = str(payload.get("code") or "").strip()
        status = str(payload.get("status") or "").strip().upper()
        filled_shares = int(payload.get("filled_shares") or 0)
        if not code or not status:
            return {"ok": False, "error": "invalid_order_payload"}
        dedup_key = f"{today}:{remark or sys_id}:{code}:{status}:{filled_shares}"
        row = {
            "recorded_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "trade_date": today,
            "account_id": str(payload.get("account_id") or ""),
            "order_sys_id": sys_id,
            "order_remark": remark,
            "code": code,
            "side": str(payload.get("side") or "").upper(),
            "target_shares": int(payload.get("target_shares") or 0),
            "filled_shares": filled_shares,
            "limit_price": float(payload.get("limit_price") or 0.0),
            "retry_count": int(payload.get("retry_count") or 0),
            "status": status,
            "last_error": str(payload.get("last_error") or ""),
            "dry_run": bool(payload.get("dry_run", True)),
        }
        with self._lock:
            inserted = _append_jsonl_idempotent(self.base_dir / f"qmt_orders_{today}.jsonl", row, dedup_key)
        return {"ok": True, "inserted": inserted, "dedup_key": dedup_key}

    def handle_state_get(self, account_id: str = "") -> dict[str, Any]:
        """向 QMT 返回非密配置 + 5 日锁状态 + 当日 OMS 断点（彻底绕开 QMT `rb` 禁读沙箱）。"""
        with self._lock:
            acct_doc = _read_json_optional(self.base_dir / "account_local.json") or {}
            cfg_doc = _read_json_optional(self.base_dir / "qmt_runtime_config.json") or {}
            req_acct = str(account_id or "").strip()
            if req_acct == "YOUR_QMT_ACCOUNT_ID":
                req_acct = ""
            resolved_acct = str(req_acct or cfg_doc.get("account_id") or acct_doc.get("account_id") or "").strip()
            acct_key = _safe_acct_key(resolved_acct)
            lock_state = _read_json_optional(self.base_dir / f"etf_rebal_lock_{acct_key}.json") or {}
            oms_state = _read_json_optional(self.base_dir / f"oms_state_{acct_key}.json") or {}
            safe_cfg = {
                "account_id": resolved_acct,
                "open_gate": str(cfg_doc.get("open_gate") or "always"),
                "exclude_588_etf": bool(cfg_doc.get("exclude_588_etf", False)),
                "panic_mirror_mode": str(cfg_doc.get("panic_mirror_mode") or "DEFENSIVE_ONLY"),
                "max_single_order_yuan": float(cfg_doc.get("max_single_order_yuan") or 120000.0),
                "max_daily_orders": int(cfg_doc.get("max_daily_orders") or 20),
                "hard_ma20_gate": bool(cfg_doc.get("hard_ma20_gate", True)),
            }
            return {
                "ok": True,
                "account_id": resolved_acct,
                "lock_state": lock_state,
                "oms_state": oms_state,
                "runtime_config": safe_cfg,
            }

    def handle_state_post(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """原子写入 5 日锁或 OMS 状态（按 account_id 隔离持久化）。"""
        acct = str(payload.get("account_id") or "").strip()
        if not acct:
            acct_doc = _read_json_optional(self.base_dir / "account_local.json") or {}
            acct = str(acct_doc.get("account_id") or "").strip()
        acct_key = _safe_acct_key(acct)
        updated: list[str] = []
        with self._lock:
            if isinstance(payload.get("lock_state"), Mapping):
                lock_doc = dict(payload["lock_state"])
                lock_doc["saved_at"] = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
                _atomic_write_json(self.base_dir / f"etf_rebal_lock_{acct_key}.json", lock_doc)
                updated.append("lock_state")
            if isinstance(payload.get("oms_state"), Mapping):
                oms_doc = dict(payload["oms_state"])
                oms_doc["saved_at"] = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
                _atomic_write_json(self.base_dir / f"oms_state_{acct_key}.json", oms_doc)
                updated.append("oms_state")
        return {"ok": True, "account_id": acct, "updated": updated}

    def handle_reconcile(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """保存并核对 QMT 真实持仓与 AiStock 目标 ETF 代码一致性。"""
        holdings_raw = payload.get("holdings") or {}
        held_codes = sorted([str(k) for k, v in holdings_raw.items() if isinstance(v, Mapping) and int(v.get("volume") or 0) > 0])
        target_codes = sorted([str(x) for x in (payload.get("target_codes") or []) if x])
        missing = sorted([c for c in target_codes if c not in held_codes])
        extra = sorted([c for c in held_codes if c not in target_codes])
        doc = {
            "updated_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "account_id": str(payload.get("account_id") or ""),
            "dry_run": bool(payload.get("dry_run", True)),
            "balance": payload.get("balance"),
            "available": payload.get("available"),
            "held_codes": held_codes,
            "target_codes": target_codes,
            "missing_targets": missing,
            "extra_holdings": extra,
            "aligned": (len(missing) == 0 and len(extra) == 0),
        }
        with self._lock:
            _atomic_write_json(self.base_dir / "qmt_reconcile_latest.json", doc)
        return {"ok": True, **doc}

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

    def get_status(self, account_id: str = "") -> dict[str, Any]:
        hb = _read_json_optional(self.base_dir / "qmt_heartbeat.json")
        reconcile = _read_json_optional(self.base_dir / "qmt_reconcile_latest.json")
        today = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
        fills_path = self.base_dir / f"qmt_fills_{today}.jsonl"
        orders_path = self.base_dir / f"qmt_orders_{today}.jsonl"
        fills_count = 0
        if fills_path.is_file():
            fills_count = sum(1 for ln in fills_path.read_text(encoding="utf-8").splitlines() if ln.strip())
        orders_count = 0
        if orders_path.is_file():
            orders_count = sum(1 for ln in orders_path.read_text(encoding="utf-8").splitlines() if ln.strip())
        state_snap = self.handle_state_get(account_id=account_id)
        return {
            "ok": True,
            "bridge_dir": str(self.base_dir),
            "heartbeat": hb,
            "today_fills_count": fills_count,
            "today_orders_count": orders_count,
            "reconcile": reconcile,
            "lock_state": state_snap.get("lock_state"),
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
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            acct = (qs.get("account_id") or [""])[0]
            if parsed.path == "/qmt/status":
                self._send_json(200, service.get_status(account_id=acct))
                return
            if parsed.path == "/qmt/state":
                self._send_json(200, service.handle_state_get(account_id=acct))
                return
            self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            route = urlparse(self.path).path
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
            elif route == "/qmt/order":
                res = service.handle_order(payload)
                self._send_json(200 if res.get("ok") else 400, res)
            elif route == "/qmt/state":
                res = service.handle_state_post(payload)
                self._send_json(200, res)
            elif route == "/qmt/reconcile":
                res = service.handle_reconcile(payload)
                self._send_json(200, res)
            elif route == "/qmt/alert/fault":
                res = service.handle_fault_alert(payload)
                self._send_json(200, res)
            else:
                self._send_json(404, {"ok": False, "error": "not_found"})

    return QmtBridgeRequestHandler


def serve_forever(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, base_dir: Optional[Path] = None) -> None:
    svc = QmtBridgeStateService(base_dir=base_dir)
    log_path = svc.base_dir / "bridge_server.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.FileHandler(str(log_path), encoding="utf-8")],
    )
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((host, int(port)), make_http_handler(svc))
    logging.info("QMT Bridge listening on http://%s:%s -> %s", host, port, svc.base_dir)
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
