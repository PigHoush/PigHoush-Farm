"""配置与路径：<ROOT> / <DATA> token 展开。

代码根 = 本文件上两级（app/ops/paths.py -> 工程根）；数据根 = config.json 的 data_root。
任何路径字段只允许写 token，读时展开，不做 "写死盘符" 的例外。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load_config() -> dict:
    cfg_path = ROOT / "config.json"
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["_root"] = str(ROOT)
    # data_root 允许写 token：单目录便携包 = "<ROOT>"（代码与数据同一根），
    # 分离式开发 = "<ROOT>/../PigHoushFarm" 之类。只认 <ROOT>，此时 <DATA> 还没定。
    raw = str(cfg.get("data_root") or "").replace("<ROOT>", str(ROOT))
    cfg["_data"] = str(Path(raw).resolve()) if raw else str(ROOT)
    return cfg


def cfg_path(cfg: dict, *keys: str, default: str = "") -> Path:
    """读 config.json 里的路径字段：支持 token，读时展开，绝不写死盘符。"""
    node: object = cfg
    for k in keys:
        node = node.get(k) if isinstance(node, dict) else None
    raw = str(node if node is not None else default)
    return Path(expand(raw, cfg)) if raw else Path("")


def expand(value: str, cfg: dict) -> str:
    return (
        str(value)
        .replace("<ROOT>", cfg["_root"])
        .replace("<DATA>", cfg["_data"])
        .replace("/", os.sep)
    )


def data_dirs(cfg: dict) -> dict[str, Path]:
    return {name: Path(expand(p, cfg)) for name, p in cfg["paths"].items()}


def ensure_dirs(cfg: dict) -> dict[str, Path]:
    d = data_dirs(cfg)
    for path in d.values():
        path.mkdir(parents=True, exist_ok=True)
    return d


def log(cfg: dict, message: str) -> None:
    """管理器自身日志：只写 <DATA>/logs/farm.log，不动 profile 日志。"""
    from datetime import datetime

    logs = data_dirs(cfg)["logs"]
    logs.mkdir(parents=True, exist_ok=True)
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}\n"
    with open(logs / "farm.log", "a", encoding="utf-8") as f:
        f.write(line)
    print(message)