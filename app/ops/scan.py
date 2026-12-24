"""只读扫描：把一个既有整合包（绘世/便携）读成一份事实清单。

铁律：本模块 **不写任何东西到被扫描的目录**，也不 import 目标环境里的任何包。
版本号一律读 dist-info 目录名，不 import torch（import 会初始化 CUDA，还可能改缓存）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

NODE_MIN_MB = 0.0  # 节点体积全部记录，过滤留给展示层

COMPILED_SUFFIX = (".pyd", ".so", ".dll")

# 快照身份标记：由 comfyver.snapshot() 写在快照根（快照不带 .git，靠它认版本）
SNAP_STAMP = ".farm-comfyver.json"


def _run(cmd: list[str], timeout: int = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as exc:  # noqa: BLE001 - 扫描不允许因单点失败中断
        return -1, str(exc)


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def site_packages(pkg: Path) -> Path | None:
    for cand in (pkg / "python" / "Lib" / "site-packages", pkg / "python_embeded" / "Lib" / "site-packages"):
        if cand.is_dir():
            return cand
    return None


def dist_versions(sp: Path | None) -> dict[str, str]:
    """dist-info 目录名 -> 版本。键统一小写，'-' 归一为 '_'。"""
    out: dict[str, str] = {}
    if not sp or not sp.is_dir():
        return out
    for entry in os.scandir(sp):
        if not entry.is_dir() or not entry.name.endswith(".dist-info"):
            continue
        stem = entry.name[: -len(".dist-info")]
        if "-" not in stem:
            continue
        name, _, ver = stem.rpartition("-")
        out[name.lower().replace("-", "_")] = ver
    return out


def python_version(pkg: Path) -> dict:
    exe = pkg / "python" / "python.exe"
    if not exe.exists():
        exe = pkg / "python_embeded" / "python.exe"
    if not exe.exists():
        return {"exe": None, "version": None}
    _rc, out = _run([str(exe), "--version"], timeout=15)
    text = out.strip().splitlines()[-1] if out.strip() else ""
    ver = text.replace("Python", "").strip()
    return {"exe": str(exe), "version": ver or None}


def git_info(path: Path, allow_name_hint: bool = False) -> dict:
    r"""只有在 path 自己就是仓库（.git 存在，目录或 worktree 文件）时才取。

    坑：节点目录没有独立 .git 时，`git -C <节点>` 会向上找到 ComfyUI 主仓，
    返回主仓的 HEAD 与 remote —— 数值看着正常，其实张冠李戴。

    例外（v0.11.30）：`comfyver.snapshot()` 摊出的快照按设计**不带 .git**，
    身份写在根上的 `.farm-comfyver.json` 里。这里读它并标 `pinned=True`：
    `is_repo` 仍旧 False（它确实不是仓库），但版本是可复现的——只要裸镜像还在，
    `git archive <sha>` 能把同一份源码原样取回。判「能不能还原版本」的地方
    应当同时看 `is_repo` 与 `pinned`，只看 `is_repo` 会把快照误判成不可复现。

    `allow_name_hint`（v1.0.1）：v0.11.30 之前摊出的老快照既没有 `.git`、也没有
    `.farm-comfyver.json`，但目录名按 `materialize.source_key` 的约定就是 commit
    （`sources\wt\<commit12>`）。这种快照此前被当成「无版本」，`profile` 里 `comfyui`
    写成空、预检报「不是 git 仓库，无法按 commit 还原」——把「没记版本」当成了
    「不可还原」。开启后按目录名推定，标 `assumed`，下游按「推定」显示，不冒充真 commit。

    只对 ComfyUI 主源码开启：`scan_nodes()` 也走这个函数，若一并开启，碰巧像 12 位
    哈希的节点目录会被误认成快照。
    """
    marker = path / ".git"
    if not marker.exists():
        stamp = path / SNAP_STAMP
        if stamp.is_file():
            try:
                doc = json.loads(stamp.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                doc = {}
            sha = str(doc.get("sha") or "").strip()
            if sha:
                # short 必须是 sha 前缀：`serve.py` 的「版本漂移」拿它与 profile 的
                # comfyui 字段做前缀比对（清单 a75193d vs 当前 a75193d3fb72）。
                # tag 另放一个字段给展示层用，别拿它冒充 short。
                return {
                    "is_repo": False,
                    "pinned": True,
                    "head": sha[:40],
                    "short": sha[:7],
                    "tag": str(doc.get("tag") or ""),
                    "url": "",
                    "dirty": False,
                    "source": "snapshot",
                }
        # 老快照兜底：目录名就是 commit（约定见 materialize.source_key）。
        # 放在 marker 判定之后、`{"is_repo": False}` 之前，所以真仓库与带标记的快照
        # 都不会走到这里。`source` 用 name-hint 与真快照的 snapshot 区分开，便于追溯。
        if allow_name_hint and re.fullmatch(r"[0-9a-fA-F]{7,40}", path.name):
            sha = path.name.lower()
            return {
                "is_repo": False,
                "pinned": True,
                "assumed": True,
                "head": sha[:40],
                "short": sha[:7],
                "tag": "",
                "url": "",
                "dirty": False,
                "source": "name-hint",
            }
        return {"is_repo": False}
    rc, out = _run(["git", "-C", str(path), "rev-parse", "HEAD"])
    head = out.strip() if rc == 0 else ""
    rc2, out2 = _run(["git", "-C", str(path), "remote", "get-url", "origin"])
    url = out2.strip() if rc2 == 0 else ""
    rc3, out3 = _run(["git", "-C", str(path), "status", "--porcelain"])
    dirty = bool(out3.strip()) if rc3 == 0 else None
    return {"is_repo": True, "head": head[:40], "short": head[:7], "url": url, "dirty": dirty}


def scan_nodes(comfy: Path, sizes: bool = True) -> list[dict]:
    r"""列 custom_nodes。sizes=False 时跳过体积统计。

    为什么要这个开关（v0.11.0 实测）：一个 179 GB / 24.7 万文件的包里，
    `_dir_size` 要把 python\Lib\site-packages 与每个节点全走一遍；本机上 3 分钟
    还没出清单（进程 CPU 只累计 11 秒，其余全耗在 metadata 上）。而体积只是给人看的，
    判定共享/私有只靠 `is_repo` 与 `collected_compiled`，用不着它——跳过之后 28.7 秒出清单。
    """
    root = comfy / "custom_nodes"
    out: list[dict] = []
    if not root.is_dir():
        return out
    entries = [e for e in sorted(os.scandir(root), key=lambda e: e.name.lower()) if e.is_dir() and e.name != "__pycache__"]
    for i, entry in enumerate(entries, 1):
        node = Path(entry.path)
        info = git_info(node)
        compiled = False
        for _r, _d, files in os.walk(node):
            if any(f.endswith(COMPILED_SUFFIX) for f in files):
                compiled = True
                break
        out.append(
            {
                "name": entry.name,
                "is_repo": info.get("is_repo", False),
                "head": info.get("head", ""),
                "short": info.get("short", ""),
                "url": info.get("url", ""),
                "dirty": info.get("dirty"),
                "has_requirements": (node / "requirements.txt").exists(),
                "collected_compiled": compiled,
                "size_mb": round(_dir_size(node) / 1048576, 1) if sizes else None,
            }
        )
        if i % 10 == 0 or i == len(entries):
            print(f"  节点 {i}/{len(entries)} {entry.name[:28]}", flush=True)
    return out


_WEIGHT_EXT = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".sft", ".onnx")


def _model_kind(name: str, size: int) -> str:
    """models\\ 下的文件分三类：weight（真权重）/ placeholder（源码占位说明）/ aux（配置、示例图）。

    为什么要分：从 GitHub 拉一版 ComfyUI 源码后，models\\ 里会有 36 个文件，但一个权重都没有——
    25 个是 `put_xxx_here` 占位说明，11 个是 `configs/*.yaml` 这类辅助配置。
    不分开的话预检会报「36 个文件 / 0.0 GB」，新用户看到就以为模型齐了。
    """
    low = name.lower()
    if size < 1048576 and low.startswith("put_") and "_here" in low:
        return "placeholder"
    if low.endswith(_WEIGHT_EXT):
        return "weight"
    return "aux"


def scan_models(comfy: Path) -> dict:
    root = comfy / "models"
    files: list[dict] = []
    totals: dict[str, int] = {}
    empty = {"files": [], "totals": {}, "count": 0, "bytes": 0, "weight_count": 0,
             "weight_bytes": 0, "placeholder_count": 0, "aux_count": 0}
    if not root.is_dir():
        return empty
    for cat in sorted(os.scandir(root), key=lambda e: e.name.lower()):
        if not cat.is_dir():
            continue
        cat_bytes = 0
        for r, _d, names in os.walk(cat.path):
            for name in names:
                full = os.path.join(r, name)
                try:
                    size = os.path.getsize(full)
                except OSError:
                    continue
                cat_bytes += size
                if size >= NODE_MIN_MB * 1048576:
                    files.append(
                        {
                            "category": cat.name,
                            "path": os.path.relpath(full, root).replace("\\", "/"),
                            "bytes": size,
                            "kind": _model_kind(name, size),
                        }
                    )
        totals[cat.name] = cat_bytes
    files.sort(key=lambda x: -x["bytes"])
    w = [f for f in files if f["kind"] == "weight"]
    ph = sum(1 for f in files if f["kind"] == "placeholder")
    return {
        "files": files,
        "totals": totals,
        # count/bytes 保持原语义（含占位与配置），避免影响物化那边「哪些分类有内容」的判断；
        # 给人看的真实权重数另放 weight_count / weight_bytes。
        "count": len(files),
        "bytes": sum(totals.values()),
        "weight_count": len(w),
        "weight_bytes": sum(f["bytes"] for f in w),
        "placeholder_count": ph,
        "aux_count": len(files) - len(w) - ph,
    }


def scan_package(pkg: Path, fast: bool = False) -> dict:
    """fast=True：跳过三处全树遍历（ComfyUI 本体、python、每个节点）的体积累计。

    判据（谁在用什么）一个都不少；少的只是给人看的 MB 数，换取「24.7 万文件的包也能秒出清单」。
    """
    pkg = pkg.resolve()
    comfy = pkg / "ComfyUI"
    sp = site_packages(pkg)
    dists = dist_versions(sp)
    py = python_version(pkg)
    sizes = not fast
    if fast:
        print("  fast 模式：跳过体积统计（只算判定用的字段）", flush=True)
    return {
        "package": {"path": str(pkg), "name": pkg.name},
        "legacy": {
            "launcher": next(
                (n for n in ("绘世启动器.exe", "A启动器.exe", "run_nvidia_gpu.bat") if (pkg / n).exists()),
                None,
            ),
            "has_dot_launcher": (pkg / ".launcher").is_dir(),
            "has_git_bundle": (pkg / "git").is_dir(),
        },
        "python": py,
        "dists": dists,
        "comfyui": {
            "path": str(comfy),
            **(git_info(comfy, allow_name_hint=True) if comfy.is_dir() else {"is_repo": False}),
            "has_requirements": (comfy / "requirements.txt").exists(),
            "size_mb": round(_dir_size(comfy) / 1048576, 1) if (comfy.is_dir() and sizes) else None,
        },
        "nodes": scan_nodes(comfy, sizes=sizes),
        "models": scan_models(comfy),
        "python_size_mb": round(_dir_size(pkg / "python") / 1048576, 1) if ((pkg / "python").is_dir() and sizes) else None,
    }