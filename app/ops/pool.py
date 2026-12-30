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


def pick_exe(meta: dict, eng_dir: Path) -> Path:
    """这台引擎真正可用的 python.exe。

    `engine.json` 里的 `exe` 是绝对路径，整个目录搬盘或换机之后就会失效——本机从
    `H:\\PigHoushFarm\\` 搬到 `D:\\PigHoush Studio WebUI\\PigHoush Farm\\` 就是这么坏的：
    文件跟着目录一起搬过来了，元数据却还指着 H 盘，于是这台引擎在界面上被标成「无 python」，
    建环境时还会直接报「引擎目录里没有 python.exe：H:\\...」。

    所以别只信元数据：按「元数据写的 → 引擎目录内的」顺序挑第一个真实存在的文件。
    借用型同理——指向别的整合包那条路断了，才真的算这台引擎不可用。
    """
    cands: list[Path] = []
    raw = str(meta.get("exe") or "").strip()
    if raw:
        try:
            cands.append(Path(raw))
        except (OSError, ValueError):
            pass
    cands.append(eng_dir / "python" / "python.exe")
    for c in cands:
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return cands[-1]  # 都不在：返回目录内那条，报错时指得清楚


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
        exe = pick_exe(meta, p.parent)
        borrowed = bool(meta.get("borrowed"))
        src = str(meta.get("python_dir") or "").strip()
        # 借用型的外挂包被删/搬走后，只剩「无 python」这句话，用户看不出是来源没了。
        # 单独给一个「来源还在不在」，让界面能说清是「引用断了」还是「这台引擎本身缺 exe」。
        try:
            src_ok = (not borrowed) or (bool(src) and Path(src).is_dir())
        except OSError:
            src_ok = False
        rows.append({
            "id": eng_id,
            "meta_id": meta.get("id") or "",
            "id_drift": bool(meta.get("id")) and meta.get("id") != eng_id,
            "borrowed": borrowed,
            "python": meta.get("python") or "",
            "torch": meta.get("torch") or "",
            "torchvision": meta.get("torchvision") or "",
            "cuda": meta.get("cuda") or "",
            "packages": meta.get("packages"),
            "from": src,
            "exe": str(exe),
            "exe_ok": exe.is_file(),
            "src_ok": src_ok,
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