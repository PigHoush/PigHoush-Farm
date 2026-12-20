"""共享池三个页面的只读数据：引擎池 / 节点包池。

刻意不在这里算目录体积——节点包和引擎动辄几个 GB，遍历一次几秒，
界面每 5 秒轮询会把盘打满。体积只在节点包池里按版本算一次（包本身小），
引擎体积继续交给 CLI（`engines` 子命令）按需看。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path


def _profile_heads(dirs: dict) -> list[dict]:
    """所有环境清单的关键字段，供「谁在用」反查。"""
    out: list[dict] = []
    if not dirs["profiles"].is_dir():
        return out
    for toml in sorted(dirs["profiles"].glob("*/profile.toml")):
        doc = {"name": toml.parent.name, "engine": "", "nodes": []}
        try:
            text = toml.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = re.search(r'^\s*engine\s*=\s*"([^"]*)"', text, re.M)
        if m:
            doc["engine"] = m.group(1)
        out.append(doc)
    return out


def _link_targets(dirs: dict, env: str) -> list[str]:
    f = dirs["profiles"] / env / "state" / "materialize.json"
    if not f.exists():
        return []
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    return [e.get("target") or "" for e in doc.get("custom_nodes") or [] if e.get("kind") == "junction"]


def _usage_by_path(dirs: dict) -> dict[str, list[str]]:
    """nodepack 目录（小写） -> 用它的环境名列表。"""
    out: dict[str, list[str]] = {}
    base = dirs["nodepacks"]
    for env in _profile_heads(dirs):
        for t in _link_targets(dirs, env["name"]):
            if not t:
                continue
            try:
                rel = Path(t).resolve().relative_to(base.resolve())
            except (ValueError, OSError):
                continue
            key = str(base / rel.parts[0]).lower()
            out.setdefault(key, []).append(env["name"])
    return out


def engines(dirs: dict) -> list[dict]:
    heads = _profile_heads(dirs)
    rows: list[dict] = []
    root = dirs["engines"]
    if not root.is_dir():
        return rows
    for p in sorted(root.glob("*/engine.json")):
        if "@" in p.parent.name:
            continue
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        eng_id = p.parent.name  # 目录名才是身份：清单里 engine = 目录名，engine.json 的 id 可能滞后
        exe = Path(meta.get("exe") or (p.parent / "python" / "python.exe"))
        rows.append({
            "id": eng_id,
            "meta_id": meta.get("id") or "",
            "id_drift": bool(meta.get("id")) and meta.get("id") != eng_id,
            "borrowed": bool(meta.get("borrowed")),
            "python": meta.get("python") or "",
            "torch": meta.get("torch") or "",
            "torchvision": meta.get("torchvision") or "",
            "cuda": meta.get("cuda") or "",
            "packages": meta.get("packages"),
            "from": meta.get("python_dir") or "",
            "exe_ok": exe.exists(),
            "used_by": [h["name"] for h in heads if h["engine"] == eng_id],
        })
    return rows


def _dir_size(path: Path) -> int:
    total = 0
    for root, _d, files in os.walk(path):
        for n in files:
            try:
                total += os.path.getsize(os.path.join(root, n))
            except OSError:
                pass
    return total


def nodepacks(dirs: dict) -> list[dict]:
    root = dirs["nodepacks"]
    if not root.is_dir():
        return []
    used = _usage_by_path(dirs)
    rows: list[dict] = []
    for pack in sorted(os.scandir(root), key=lambda e: e.name.lower()):
        if not pack.is_dir():
            continue
        versions = []
        for ver in sorted(os.scandir(pack.path), key=lambda e: e.name.lower()):
            if not ver.is_dir():
                continue
            mb = round(_dir_size(Path(ver.path)) / 1048576, 1)
            versions.append({"ver": ver.name, "size_mb": mb})
        rows.append({
            "name": pack.name,
            "path": pack.path,
            "versions": versions,
            "size_mb": round(sum(v["size_mb"] for v in versions), 1),
            "used_by": used.get(str(Path(pack.path)).lower(), []),
        })
    return rows