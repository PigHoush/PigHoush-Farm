"""空白新建：只有 ComfyUI 源码、没有自带 python 的包，改成「源码 + 引擎池里的引擎」。

与「整包导入」的区别只有两处，其余链路（清单 → 物化 → 启动 → 依赖层）完全同一套：
  1) 来源是源码目录，不是整合包根：没有 python/ ，也没有 site-packages，所以 dists 为空；
  2) 运行时事实来自所选引擎（engine.json），不是从来源包里读 —— 清单里的 engine 由用户点名，
     不能像整包导入那样「从 dists 里猜」。

铁律：只读来源目录。本模块只写 <DATA>\\profiles\\<名字>。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import scan
from .pool import pick_exe


def check_source(src: Path) -> dict:
    """源码目录的最低要求：能当 ComfyUI 跑起来（main.py + comfy/ 都在）。"""
    src = src.resolve()
    if not src.is_dir():
        raise SystemExit(f"源码目录不存在：{src}")
    if not (src / "main.py").is_file():
        raise SystemExit(f"不像 ComfyUI 源码（缺 main.py）：{src}")
    if not (src / "comfy").is_dir():
        raise SystemExit(f"不像 ComfyUI 源码（缺 comfy\\ 目录）：{src}")
    return {"path": str(src), "name": src.name}


def engine_meta(dirs: dict, eng_id: str) -> dict:
    """读引擎池里那台的 engine.json。空白新建必须点名一台，猜不出来也不猜。"""
    meta_path = dirs["engines"] / eng_id / "engine.json"
    if not meta_path.exists():
        raise SystemExit(f"引擎池里没有这台引擎：{eng_id}")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise SystemExit(f"引擎元数据读不了：{meta_path}（{exc}）") from exc
    exe = pick_exe(meta, dirs["engines"] / eng_id)
    if not exe.is_file():
        # 说清是哪一种坏法：借用型的来源包被删/搬走了，还是这台引擎自己缺 exe。
        hint = ""
        if meta.get("borrowed"):
            hint = f"（借用型引擎，来源包 {meta.get('python_dir') or '未记录'} 可能已被删除或搬走）"
        raise SystemExit(f"这台引擎找不到 python.exe：{exe}{hint}")
    return {**meta, "exe": str(exe)}


def describe(src: Path, eng_meta: dict) -> dict:
    """拼出一份「和整包扫描同构」的 scan 文档，好让清单渲染 / 预检 / 物化都直接复用。

    python 与 dists 这两块填的是**引擎的事实**，不是来源包的（来源包根本没有）。
    这样预检里的「python / torch 是否就绪」仍然有意义，而不是一律报阻断。
    """
    comfy = src
    models = scan.scan_models(comfy)
    # 快照目录名就是 commit 时（`sources\wt\<commit12>` 这条约定由 materialize.source_key 定），
    # 把名字当版本记下来。这种快照按设计不带 .git，老快照还常常没有 .farm-comfyver.json，
    # 于是清单里 comfyui 永远空着、预检还多拦一句「不是 git 仓库」——把「没记版本」当成了
    # 「不可还原」。带 assumed 标记，预检那边按「推定」处理，不冒充真 commit。
    git = scan.git_info(comfy)
    if not git.get("head") and re.fullmatch(r"[0-9a-fA-F]{7,40}", comfy.name):
        git = {**git, "head": comfy.name.lower(), "short": comfy.name.lower()[:7],
               "pinned": True, "assumed": True}
    return {
        "origin": "blank",
        "package": {"path": str(src.resolve()), "name": src.name, "kind": "source"},
        "legacy": {"launcher": None, "has_dot_launcher": False, "has_git_bundle": False},
        "python": {"exe": eng_meta["exe"], "version": eng_meta.get("python") or ""},
        "dists": {
            "torch": eng_meta.get("torch") or "",
            "torchvision": eng_meta.get("torchvision") or "",
            "torchaudio": eng_meta.get("torchaudio") or "",
        },
        "comfyui": {
            "path": str(comfy.resolve()),
            **git,
            "has_requirements": (comfy / "requirements.txt").exists(),
            "size_mb": round(scan._dir_size(comfy) / 1048576, 1),
        },
        "nodes": scan.scan_nodes(comfy),
        "models": models,
        "python_size_mb": 0,
    }