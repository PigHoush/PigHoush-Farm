"""搬迁重挂（relink）：整个 Farm 目录被拷到别的盘/别的机器后，把 junction 重新指对。

为什么必需：NTFS 的目录联接存的是**绝对路径**，不是相对路径。
`engines\\<id>\\python` 指向某个整合包的 python，`profiles\\<名>\\base\\custom_nodes\\<节点>`
指向 `nodepacks\\<仓>\\<commit>`。目录一拷走，这些链接全部指向老位置 →
表现是「环境在、python 找不到、节点全红」，但盘上文件其实一个没少。

所以搬迁的正确姿势是：拷整个文件夹 → 跑一次 relink，按**盘上现存的**池子重新接线。
判据以盘上事实为准（链接能不能真正解析到 python.exe / __init__.py），不看记录里写了什么。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .materialize import junction, remove_link


def _alive(p: Path) -> bool:
    """链接是否真的指到东西（断链 junction 用 exists 判会 False）。"""
    try:
        return p.exists()
    except OSError:
        return False


def relink_engines(dirs: dict) -> list[str]:
    out: list[str] = []
    eng_root = dirs["engines"]
    if not eng_root.is_dir():
        return ["引擎池目录不存在，跳过"]
    for eng in sorted(p for p in eng_root.iterdir() if p.is_dir()):
        link = eng / "python"
        meta = eng / "engine.json"
        if (link / "python.exe").exists():
            out.append(f"引擎 {eng.name}：链接正常")
            continue
        target: Path | None = None
        if meta.exists():
            try:
                target = Path(json.loads(meta.read_text(encoding="utf-8")).get("python_dir") or "")
            except (OSError, json.JSONDecodeError):
                target = None
        if target is None or not (target / "python.exe").exists():
            out.append(f"引擎 {eng.name}：external python 不在盘上（{target}），需要重装引擎或指回原来的整合包")
            continue
        if os.path.lexists(link):
            remove_link(link)
        junction(link, target)
        out.append(f"引擎 {eng.name}：重挂 -> {target}")
    return out


def _nodepack_target(dirs: dict, old_target: str, node: str) -> Path | None:
    """从记录里的老绝对路径取「仓名 + 版本」，落到当前盘上的 nodepacks 里找同名目录。

    只取尾两段：`...\\nodepacks\\<仓名>\\<commit12>`。老盘符、老根一律不认——
    这正是要搬走的理由。仓名找不到时退回按节点名找（某些包名与仓名不同）。
    """
    parts = [p for p in str(old_target).replace("\\", "/").split("/") if p]
    pool = dirs["nodepacks"]
    cands: list[Path] = []
    if len(parts) >= 2:
        cands.append(pool / parts[-2] / parts[-1])
    if len(parts) >= 2:
        cands.append(pool / parts[-2])
    cands.append(pool / node)
    for c in cands:
        if c.is_dir():
            return c
    return None


def relink_profiles(dirs: dict) -> list[str]:
    out: list[str] = []
    proot = dirs["profiles"]
    if not proot.is_dir():
        return ["还没有 profile，跳过"]
    for prof in sorted(p for p in proot.iterdir() if p.is_dir()):
        man = prof / "state" / "materialize.json"
        if not man.exists():
            out.append(f"{prof.name}：没有 materialize.json（未物化），跳过")
            continue
        try:
            data = json.loads(man.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            out.append(f"{prof.name}：materialize.json 读不了（{exc}），跳过")
            continue
        for item in data.get("custom_nodes") or []:
            node = item.get("node") or ""
            link = prof / "base" / "custom_nodes" / node
            if item.get("kind") != "junction":
                if _alive(link):
                    out.append(f"{prof.name}/{node}：私有副本，正常")
                else:
                    out.append(f"{prof.name}/{node}：私有副本不见了（{link}）")
                continue
            if _alive(link) and (link / "__init__.py").exists():
                out.append(f"{prof.name}/{node}：链接正常")
                continue
            target = _nodepack_target(dirs, item.get("target") or "", node)
            if target is None:
                out.append(f"{prof.name}/{node}：节点池里找不到同名包，需要重新装这个包")
                continue
            if os.path.lexists(link):
                remove_link(link)
            junction(link, target)
            out.append(f"{prof.name}/{node}：重挂 -> {target}")
        # 记录里的 target 就地改成新路径，下次再搬不用再猜
        changed = False
        for item in data.get("custom_nodes") or []:
            if item.get("kind") != "junction":
                continue
            link = prof / "base" / "custom_nodes" / (item.get("node") or "")
            if _alive(link):
                real = str(link.resolve())
                if real != item.get("target"):
                    item["target"] = real
                    changed = True
        if changed:
            man.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            out.append(f"{prof.name}：materialize.json 里的链接目标已更新")
    return out


def relink_all(cfg: dict, dirs: dict) -> list[str]:
    lines = [f"工具根 {cfg['_root']}", f"数据根 {cfg['_data']}"]
    lines += relink_engines(dirs)
    lines += relink_profiles(dirs)
    return lines