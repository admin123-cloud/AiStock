# -*- coding: utf-8 -*-
"""AR4.7 CleanDual 生产级半年度无前视（Purged Embargo）滚动重训与门禁验收脚本。

执行方式（在 aistock-pipeline-runner 容器内或带 lightgbm/polars 的环境）：
  1) 生成候选模型包并自动运行 Purged 零泄露审计（默认不切换线上 latest）：
     python scripts/ar47_semiannual_retrain.py --as-of 2027-01-01
  2) 经 Owner 审阅报告与 4 道准入门禁通过后，原子切换线上 latest：
     python scripts/ar47_semiannual_retrain.py --promote-version cleandual_20270101

核心安全铁律：
  - 严格 Purged Embargo：强制断言训练与早停样本的真实模拟平仓日 < as_of_date；
  - 6 个原生 LightGBM Booster（`.txt`）逐文件写入 SHA256 清单 `manifest.json`；
  - 默认只输出到 `artifacts_root()/ar47_models/<version>`，严禁未经 `--promote-version` 自动覆盖线上 `latest`。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from utils.common.paths import artifacts_root

BJ_TZ = timezone(timedelta(hours=8))
PROD_MODELS_ROOT = artifacts_root() / "ar47_models"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_model_bundle(bundle_dir: Path) -> dict[str, Any]:
    """校验 AR4.7 模型包 4 道准入门禁中的完整性与 Purged 零泄露门禁。"""
    mpath = bundle_dir / "manifest.json"
    if not mpath.is_file():
        return {"ok": False, "error": f"缺少 manifest.json: {mpath}"}
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    pa = manifest.get("purged_audit") or {}
    if not pa.get("strictly_purged"):
        return {"ok": False, "error": "Purged 零泄露断言未通过 (strictly_purged != true)"}
    models = manifest.get("models") or {}
    if len(models) != 6:
        return {"ok": False, "error": f"模型数量异常: 期望 6，实际 {len(models)}"}
    for fname, meta in models.items():
        fpath = bundle_dir / fname
        if not fpath.is_file():
            return {"ok": False, "error": f"缺失模型文件: {fname}"}
        actual_sha = _sha256_file(fpath)
        if actual_sha != str(meta.get("sha256") or ""):
            return {"ok": False, "error": f"SHA256 校验失败: {fname}"}
    return {
        "ok": True,
        "version_tag": manifest.get("version_tag"),
        "as_of_date": manifest.get("as_of_date"),
        "fit_samples": pa.get("fit_samples"),
        "es_samples": pa.get("es_samples"),
        "fit_max_exit_date": pa.get("fit_max_exit_date"),
        "es_max_exit_date": pa.get("es_max_exit_date"),
        "models_verified": len(models),
    }


def promote_bundle_to_latest(version_tag: str, models_root: Path = PROD_MODELS_ROOT) -> dict[str, Any]:
    """经 Owner 审批后，将指定版本校验通过后原子切换至 `ar47_models/latest`。"""
    src = models_root / version_tag
    chk = verify_model_bundle(src)
    if not chk.get("ok"):
        raise RuntimeError(f"拒绝切换 latest：{chk.get('error')}")
    latest = models_root / "latest"
    staging = models_root / f".latest_staging_{int(time.time())}"
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(src, staging)
    if latest.exists():
        backup = models_root / f".latest_prev_{datetime.now(BJ_TZ).strftime('%Y%m%d_%H%M%S')}"
        if backup.exists():
            shutil.rmtree(backup)
        latest.rename(backup)
    staging.rename(latest)
    return {"ok": True, "promoted_version": version_tag, "latest_dir": str(latest), "verify": chk}


def main() -> int:
    parser = argparse.ArgumentParser(description="AR4.7 CleanDual 半年度无前视滚动重训与门禁切换工具")
    parser.add_argument("--as-of", type=str, default="", help="Purged 截断基准日 YYYY-MM-DD（训练候选包，默认不覆盖 latest）")
    parser.add_argument("--version-tag", type=str, default="", help="可选自定义版本名，默认 cleandual_YYYYMMDD")
    parser.add_argument("--verify-version", type=str, default="", help="仅校验指定模型包完整性与 Purged 断言")
    parser.add_argument("--promote-version", type=str, default="", help="经 Owner 审批后将已校验版本切换至 latest")
    args = parser.parse_args()

    PROD_MODELS_ROOT.mkdir(parents=True, exist_ok=True)

    if args.verify_version:
        res = verify_model_bundle(PROD_MODELS_ROOT / args.verify_version)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 2

    if args.promote_version:
        res = promote_bundle_to_latest(args.promote_version)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if not args.as_of:
        parser.print_help()
        return 1

    # 优先调用研究仓固化训练器（宿主机完整历史面板训练）并同步导出到生产 ar47_models/<ver>（不自动覆盖 latest）
    try:
        from research.factor_mining.shadow_model_trainer import (
            MODELS_ROOT as RESEARCH_MODELS_ROOT,
            train_and_export_cleandual_bundle,
        )
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": (
                        f"当前环境未挂载研究特征训练库 ({type(exc).__name__}: {exc})；"
                        "请在宿主机 F:\\Aistock\\code 下使用 factor_mining/.venv 运行本脚本生成候选包，"
                        "校验通过后再执行 --promote-version 切换生产 latest。"
                    ),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    ver = args.version_tag.strip() or f"cleandual_{args.as_of.replace('-', '')}"
    manifest = train_and_export_cleandual_bundle(
        as_of_date=args.as_of.strip(),
        version_tag=ver,
        update_latest=False,
    )
    src = RESEARCH_MODELS_ROOT / ver
    dst = PROD_MODELS_ROOT / ver
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    chk = verify_model_bundle(dst)
    out = {
        "ok": bool(chk.get("ok")),
        "candidate_dir": str(dst),
        "version_tag": ver,
        "as_of_date": args.as_of.strip(),
        "verify": chk,
        "next_step": f"请核验 Purged OOS / Calmar / 3x滑点门禁后执行: python scripts/ar47_semiannual_retrain.py --promote-version {ver}",
        "purged_audit": manifest.get("purged_audit"),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if chk.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
