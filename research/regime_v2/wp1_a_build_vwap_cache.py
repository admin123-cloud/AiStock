# -*- coding: utf-8 -*-
"""WP1-A：构建「开盘后 15/30 分钟 VWAP 相对开盘价」比例缓存（只读 ClickHouse，按月分区裁剪）。

口径：kline_minute_5 的 bar 以结束时间标注（09:35 = 09:30~09:35）。分钟价为另一套复权口径，故只取「比例」：
  r15 = VWAP(09:30~09:45) / 当日首根 5m bar 开盘价；r30 = VWAP(09:30~10:00) / 首根开盘价
  VWAP 用 volume 加权典型价 (H+L+C)/3（与价格复权口径一致）。执行价 = 日线开盘价 × r。
"""
import sys
import time
import pandas as pd

sys.path.insert(0, r"F:\Aistock\code")
from scripts.ar1_alpha_experiment import _ch_query_df as q  # noqa: E402

OUT = r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_research\wp1_open_vwap_ratio_2020_2026.parquet"
parts = []
t0 = time.time()
for y in range(2020, 2027):
    for m in range(1, 13):
        lo = f"{y}-{m:02d}-01 09:00:00"
        hi = f"{y + (m == 12)}-{(m % 12) + 1:02d}-01 00:00:00"
        if lo > "2026-11-30":
            break
        sql = f"""
SELECT code, toString(toDate(datetime, 'Asia/Shanghai')) AS trade_date,
       argMin(open, datetime) AS o1,
       sumIf(volume * (high + low + close) / 3, hm <= 945) AS pv15, sumIf(volume, hm <= 945) AS v15,
       sumIf(volume * (high + low + close) / 3, hm <= 1000) AS pv30, sumIf(volume, hm <= 1000) AS v30,
       count() AS nb
FROM (
  SELECT code, datetime, open, high, low, close, volume,
         toHour(datetime, 'Asia/Shanghai') * 100 + toMinute(datetime, 'Asia/Shanghai') AS hm
  FROM stock.kline_minute_5
  WHERE datetime >= toDateTime('{lo}', 'Asia/Shanghai') AND datetime < toDateTime('{hi}', 'Asia/Shanghai')
    AND match(code, '^(60|68|00|30)[0-9]{{4}}\\\\.(SH|SZ)$')
) WHERE hm >= 931 AND hm <= 1000
GROUP BY code, trade_date"""
        df = q(sql)
        parts.append(df)
        print(y, m, len(df), f"{time.time()-t0:.0f}s", flush=True)
D = pd.concat(parts, ignore_index=True)
D = D[(D["o1"] > 0) & (D["v15"] > 0)]
D["r15"] = D["pv15"] / D["v15"] / D["o1"]
D["r30"] = D["pv30"] / D["v30"] / D["o1"]
D = D[["code", "trade_date", "r15", "r30", "nb"]].drop_duplicates(["code", "trade_date"])
D.to_parquet(OUT)
print(D.describe().to_string())
print("saved", OUT, len(D))

