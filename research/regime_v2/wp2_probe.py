# -*- coding: utf-8 -*-
"""WP2 前置探查：pit_df 字段、ST/减持/质押相关表是否存在（只读）。"""
import pickle
import sys
sys.path.insert(0, r"F:\Aistock\code")
from scripts.ar1_alpha_experiment import _ch_query_df as q

print(q("""SELECT database, name, total_rows FROM system.tables
WHERE database NOT IN ('system','INFORMATION_SCHEMA','information_schema')
  AND (name ILIKE '%st%' OR name ILIKE '%name%' OR name ILIKE '%pledge%' OR name ILIKE '%holder%' OR name ILIKE '%reduc%' OR name ILIKE '%risk%' OR name ILIKE '%mine%')
ORDER BY database, name""").to_string())
print(q("DESCRIBE TABLE stock.stocks")[["name", "type"]].to_string())
with open(r"F:\Aistock\storage\artifacts\factor_mining\cache\ar46_7yr_sim_env.pkl", "rb") as fh:
    env = pickle.load(fh)
p = env["pit_df"]
print("pit_df", p.shape)
print(list(p.columns))
print(p.head(3).T.to_string())
k = next(iter(env["px_lookup"]))
print("px_lookup sample", k, env["px_lookup"][k])
