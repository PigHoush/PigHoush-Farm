"""配置与路径：<ROOT> / <DATA> token 展开。

代码根 = 本文件上两级（app/ops/paths.py -> 工程根）；数据根 = config.json 的 data_root。
任何路径字段只允许写 token，读时展开，不做 "写死盘符" 的例外。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def console_safe() -> None:
    """让「这台机器的控制台打不出中文」不再把进程打死。

    英文版 Windows 的 stdout 是 cp1252，任何一句中文 print 都会抛
    UnicodeEncodeError（argparse 的 --help 就是死在这里，帮助文本是中文）。
    这里只把编码器改成 errors='replace'：编码本身不动，所以中文 Windows（cp936）
    与新终端（UTF-8）的输出一个字都不会变；装不下的字符退化成 ?，命令照样跑完。
    """
    for s in (sys.stdout, sys.stderr):
        try:
            if s is not None and hasattr(s, "reconfigure"):
                s.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001 — 换不了就算了，不能因为控制台配置把自己搞崩
            pass


def load_config() -> dict:
    cfg_path = ROOT / "config.json"
    if not cfg_path.is_file():
        # 仓库里只带 config.example.json：本机配置（扫描根、资产库位置、代理）因人而异，
        # 不进 git。克隆下来第一次跑就从模板生成一份，省掉「先手动复制」这一步。
        example = ROOT / "config.example.json"
        if not example.is_file():
            raise SystemExit(
                "缺 config.json，也没有 config.example.json 可生成。"
                "把 config.example.json 放回工具根后重试。"
            )
        shutil.copyfile(example, cfg_path)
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


def lib_root(cfg: dict) -> tuple[Path, bool]:
    """中央模型库的**实体根**：返回 (目录, 是否回落)。

    全工程只有这一处判定，原因很实际：库根同时被三处用着——下载器往哪落、
    物化时 `extra_model_paths.yaml` 挂哪个 base_path、资产账扫哪。三处各算一遍
    就会出现「下到 A、ComfyUI 挂 B、账扫 C」这种谁也说不清的局面（v0.11.13 之前
    就是：下载落 assets\\models，yaml 挂 assets，差一层目录，模型下完 ComfyUI 看不见）。

    config.json 的 assets.library 是**用户声明**，盘符会变、目录会被搬；不存在就
    回落到 <DATA>/assets。回落本身要一路显示到界面上，静默换位置比报错更坑。
    """
    raw = str((cfg.get("assets") or {}).get("library") or "")
    if raw:
        p = Path(expand(raw, cfg))
        if p.is_dir():
            return p, False
    return data_dirs(cfg)["assets"], bool(raw)


def log(cfg: dict, message: str) -> None:
    """管理器自身日志：只写 <DATA>/logs/farm.log，不动 profile 日志。"""
    from datetime import datetime

    logs = data_dirs(cfg)["logs"]
    logs.mkdir(parents=True, exist_ok=True)
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}\n"
    with open(logs / "farm.log", "a", encoding="utf-8") as f:
        f.write(line)
    print(message)