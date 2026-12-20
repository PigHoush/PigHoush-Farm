"""节点开关（环境视图用）：启停 base\\custom_nodes 里的单个节点。

两种形态分开处理，别混：
  junction（共享源码）→ 停用就是删链接本身（rmdir 对 junction 是安全操作），源码与 nodepack 分毫不动；
  copy（私有副本 / 编译型 / 无独立仓）→ 停用是改名成 `<名字>.disabled`，字节留在原地。

不碰一行业务代码、不卸载包 —— 停用一个节点只是让它不被 ComfyUI 扫到，
所以这是所有操作里最可逆的一种：停错了点一下就能回来。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import materialize


def _manifest(pdir: Path) -> dict[str, dict]:
    f = pdir / "state" / "materialize.json"
    if not f.exists():
        return {}
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return {e["node"]: e for e in doc.get("custom_nodes") or [] if e.get("node")}


def _requirements(root: Path) -> bool:
    return (root / "requirements.txt").is_file()


def env_nodes(cfg: dict, dirs: dict, name: str) -> dict:
    pdir = dirs["profiles"] / name
    base = pdir / "base" / "custom_nodes"
    man = _manifest(pdir)
    rows: list[dict] = []
    seen: set[str] = set()

    for node, entry in man.items():
        seen.add(node)
        kind = entry.get("kind", "copy")
        live = base / node
        off = base / f"{node}.disabled"
        if kind == "junction":
            enabled = os.path.lexists(live)
            root = Path(entry.get("target") or live)
        else:
            enabled = live.is_dir() and not off.is_dir()
            root = live if enabled else off
        rows.append({
            "node": node,
            "kind": kind,
            "enabled": enabled,
            "managed": True,
            "has_requirements": _requirements(root),
            "target": str(root),
            "dangling": kind == "junction" and enabled and not Path(entry.get("target") or "").exists(),
        })

    # 清单之外自己长出来的节点（用户直接在 ComfyUI 里装的）：照样要给开关，不然只能手动删
    if base.is_dir():
        for e in sorted(os.scandir(base), key=lambda x: x.name.lower()):
            if not e.is_dir():
                continue
            nm = e.name
            disabled = nm.endswith(".disabled")
            node = nm[: -len(".disabled")] if disabled else nm
            if node in seen or node.startswith(".") or node == "__pycache__":
                continue
            # 有 .disabled 孪生兄弟时，以「停用态」那一行报出来，不要出现两条
            if not disabled and (base / f"{node}.disabled").is_dir():
                continue
            seen.add(node)
            rows.append({
                "node": node,
                "kind": "manual",
                "enabled": not disabled,
                "managed": False,
                "has_requirements": _requirements(Path(e.path)),
                "target": str(Path(e.path)),
                "dangling": False,
            })

    rows.sort(key=lambda r: (not r["enabled"], r["node"].lower()))
    return {
        "name": name,
        "base": str(base),
        "rows": rows,
        "on": sum(1 for r in rows if r["enabled"]),
        "off": sum(1 for r in rows if not r["enabled"]),
        "missing_requirements": sum(1 for r in rows if not r["has_requirements"]),
    }


def set_enabled(cfg: dict, dirs: dict, name: str, node: str, enabled: bool) -> dict:
    pdir = dirs["profiles"] / name
    base = pdir / "base" / "custom_nodes"
    if not base.is_dir():
        raise SystemExit(f"还没物化，没有 custom_nodes：{base}")
    man = _manifest(pdir)
    entry = man.get(node)
    live = base / node
    off = base / f"{node}.disabled"

    if entry and entry.get("kind") == "junction":
        target = Path(entry.get("target") or "")
        if not target.exists():
            raise SystemExit(f"链接目标不存在，先重新物化：{target}")
        if enabled:
            materialize.junction(live, target)
        else:
            materialize.remove_link(live)
        return {"node": node, "enabled": enabled, "kind": "junction", "target": str(target)}

    # copy / manual：靠改名，字节不搬家
    if enabled:
        if not off.is_dir():
            raise SystemExit(f"没有可恢复的停用目录：{off}")
        if os.path.lexists(live):
            raise SystemExit(f"目标已存在，拒绝覆盖：{live}")
        os.rename(off, live)
    else:
        if not live.is_dir():
            raise SystemExit(f"这个节点本来就是停用的：{live}")
        if os.path.lexists(off):
            raise SystemExit(f"已有同名的停用目录，先处理掉：{off}")
        os.rename(live, off)
    return {"node": node, "enabled": enabled, "kind": entry.get("kind") if entry else "manual", "target": str(live)}


def requirements_of(cfg: dict, dirs: dict, name: str, node: str) -> list[str]:
    """读这个节点的 requirements.txt（只读，用于「装依赖」前先给用户看清单）。"""
    pdir = dirs["profiles"] / name
    base = pdir / "base" / "custom_nodes"
    for cand in (base / node, base / f"{node}.disabled"):
        req = cand / "requirements.txt"
        if req.is_file():
            out = []
            for line in req.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if s and not s.startswith("#"):
                    out.append(s)
            return out
    return []