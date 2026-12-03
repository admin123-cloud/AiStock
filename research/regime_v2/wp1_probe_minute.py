# -*- coding: utf-8 -*-
"""WP1 前置探查：分钟表结构、覆盖与 bar 时间标注口径（只读）。"""
import sys
sys.path.insert(0, r"F:\Aistock\code")
from scripts.ar1_alpha_experiment import _ch_query_df as q

print(q("SELECT name, total_rows, formatReadableSize(total_bytes) AS sz FROM system.tables WHERE database='stock' AND name LIKE 'kline%'").to_string())
for t in ("kline_minute_5", "kline_minute_1"):
    try:
        print(t, q(f"DESCRIBE TABLE stock.{t}")[["name", "type"]].to_string())
    except Exception as e:
        print(t, "ERR", str(e)[:200])
# 覆盖：按年统计（分区裁剪）
print(q("""SELECT toYear(datetime) y, count() n, uniqExact(code) codes FROM stock.kline_minute_5
WHERE datetime >= '2019-12-01 00:00:00' AND datetime <= '2026-12-31 23:59:59' GROUP BY y ORDER BY y""").to_string())
# 单日样本：bar 时间标注
print(q("""SELECT * FROM stock.kline_minute_5 WHERE code='600519.SH'
AND datetime >= '2024-06-03 09:00:00' AND datetime <= '2024-06-03 10:00:00' ORDER BY datetime""").to_string())
print(q("""SELECT trade_date, open, high, low, close, volume, amount FROM stock.kline_daily WHERE code='600519.SH' AND trade_date='2024-06-03'""").to_string())
