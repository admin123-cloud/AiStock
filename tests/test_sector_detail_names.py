# -*- coding: utf-8 -*-
"""板块详情与成分股接口回归测试（防止 ClickHouse stocks.id=0 触发实体身份映射串名）。"""

from __future__ import annotations

from types import SimpleNamespace

from api import sectors as sectors_api


class _FakeQuery:
    def __init__(self, result):
        self._result = result

    def outerjoin(self, *args, **kwargs):
        return self

    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def offset(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def first(self):
        return self._result[0] if isinstance(self._result, list) and self._result else self._result

    def count(self):
        return len(self._result) if isinstance(self._result, list) else 0

    def all(self):
        return list(self._result) if isinstance(self._result, list) else []


class _FakeSession:
    def __init__(self, sector, detail_rows, stocks_rows):
        self._sector = sector
        self._detail_rows = detail_rows
        self._stocks_rows = stocks_rows
        self.calls: list[tuple] = []

    def query(self, *entities):
        self.calls.append(entities)
        if len(entities) == 1 and entities[0] is sectors_api.Sector:
            return _FakeQuery([self._sector])
        if len(entities) == 1 and entities[0] is sectors_api.SectorStock:
            return _FakeQuery(self._detail_rows)
        if len(entities) == 3:
            return _FakeQuery(self._detail_rows)
        if len(entities) == 5:
            return _FakeQuery(self._stocks_rows)
        return _FakeQuery([])

    def close(self):
        return None


def test_get_sector_detail_and_stocks_project_scalar_columns(monkeypatch) -> None:
    sector = SimpleNamespace(code="880904.SH", name="机器人概念", type="theme", stock_count=2)
    detail_rows = [
        ("000002.SZ", "万 科Ａ", "SZ"),
        ("000008.SZ", "神州高铁", "SZ"),
    ]
    stocks_rows = [
        ("000002.SZ", "万 科Ａ", "SZ", "stock", "房地产"),
        ("000008.SZ", "神州高铁", "SZ", "stock", "交运设备"),
    ]
    fake_session = _FakeSession(sector, detail_rows, stocks_rows)

    monkeypatch.setattr(sectors_api.db, "get_session", lambda: iter([fake_session]))
    monkeypatch.setattr(sectors_api, "_latest_stock_trade_date_from_clickhouse", lambda: "2026-12-03")
    monkeypatch.setattr(
        sectors_api,
        "_daily_rows_for_codes_on_date_from_clickhouse",
        lambda codes, dt: [
            {"code": "000002.SZ", "change_pct": 1.2, "volume": 1000, "amount": 5000.0},
            {"code": "000008.SZ", "change_pct": -0.5, "volume": 2000, "amount": 8000.0},
        ],
    )

    detail = sectors_api.get_sector_detail("880904.SH")
    assert [(s["code"], s["name"]) for s in detail["stocks"]] == [
        ("000002.SZ", "万 科Ａ"),
        ("000008.SZ", "神州高铁"),
    ]

    listed = sectors_api.get_sector_stocks("880904.SH")
    assert [(s["code"], s["name"]) for s in listed["stocks"]] == [
        ("000002.SZ", "万 科Ａ"),
        ("000008.SZ", "神州高铁"),
    ]
    # 确认没有传入 ORM 实体类 (SectorStock, Stock)
    assert all(
        not (len(c) == 2 and c[0] is sectors_api.SectorStock and c[1] is sectors_api.Stock)
        for c in fake_session.calls
    )
