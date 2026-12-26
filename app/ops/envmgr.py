"""环境（profiles\\<name>）的盘点与移除。

环境是一层薄壳：``profile.toml`` 是清单，``base\\`` 是一份 ComfyUI（源码按需就位），
``base\\custom_nodes\\*`` 全是指向 ``nodepacks`` 的 junction，``deps\\`` 是本环境私有
的 python 包，``state\\`` 是账本，``base\\input``/``base\\output`` 是素材。所以「删
环境」必须分清三类东西：

  · 共享池（nodepacks / sources / engines）—— 一个字节都不许动；
  · junction —— 只该删链接本身，绝不能顺着链接递归进去；
  · 私有物（deps、私有节点副本、input/output 里的素材）—— 删了就真没了。

整体送回收站为什么安全：2026-12-22 用假目标实测（``cache\\_junctest``），
``Microsoft.VisualBasic.FileIO.FileSystem.DeleteDirectory(..., 'SendToRecycleBin')``
对 junction **不跟随**——删完链接消失，目标目录和里面的文件完好无损。
反例是 ``shutil.rmtree``：它会顺着 junction 进去把目标掏空；``.NET Directory.Delete``
则是删掉就找不回来。两者都不用，统一走 comfyver 里那套回收站。
"""

from __future__ import annotations

import json
import os
import re
import stat as _stat
from datetime import datetime
from pathlib import Path

from . import comfyver as _cv
from . import paths as _paths

# 环境名会拼进路径，这几个字符一个都不许出现（Windows 还禁止尾随的点与空格）
_BAD_CHARS = set('\\/:*?"<>|')


def _is_link(p: Path) -> bool:
    """junction / 符号链接都算。Python 的 is_symlink() 对 junction 返回 False，
    所以必须看文件属性里的 reparse point 位。"""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    if _stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


def _walk_stat(root: Path) -> tuple[int, int, dict]:
    """(文件数, 字节数, 顶层分量)，**不进链接**。

    统计只算本环境自己占的盘：junction 指过去的是共享池的体积，算进来就会把
    「删掉能省多少」报成天文数字（6 个环境共用一个 nodepacks，会被重复计算 6 次）。
    分量按顶层子目录（deps / base / state …）分开记，界面上要能说清「大头是 deps」。
    """
    files = 0
    size = 0
    parts: dict[str, list[int]] = {}
    for cur, dnames, fnames in os.walk(root, followlinks=False):
        dnames[:] = [d for d in dnames if not _is_link(Path(cur) / d)]
        rel = os.path.relpath(cur, root)
        segs = ["."] if rel == "." else rel.split(os.sep)
        # 同时记一级和两级：一级回答「大头在哪个目录」，两级才能把 base 拆成
        # output / input / custom_nodes（否则「私有节点占多少」只能靠猜）
        keys = [segs[0]]
        if len(segs) > 1:
            keys.append("/".join(segs[:2]))
        for top in keys:
            bucket = parts.setdefault(top, [0, 0])
            bucket[0] += len(fnames)
            bucket[1] += sum(_safe_size(os.path.join(cur, f)) for f in fnames)
        for f in fnames:
            size += _safe_size(os.path.join(cur, f))
            files += 1
    out = {k: {"files": v[0], "gb": round(v[1] / 1024 ** 3, 2)} for k, v in parts.items()}
    return files, size, out


def _safe_size(p: str) -> int:
    try:
        return os.path.getsize(p)
    except OSError:
        return 0


def _toml_head(toml: Path) -> dict:
    try:
        txt = toml.read_text(encoding="utf-8")
    except OSError:
        return {}
    out: dict = {}
    for k in ("engine", "comfyui", "source_package"):
        m = re.search(rf'(?m)^{k}\s*=\s*"([^"]*)"', txt)
        if m:
            out[k] = m.group(1)
    m = re.search(r"(?m)^port\s*=\s*(\d+)", txt)
    if m:
        out["port"] = int(m.group(1))
    return out


def _mat(pdir: Path) -> dict:
    """物化账本：这个环境引用了池子里的什么。"""
    f = pdir / "state" / "materialize.json"
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def shared_refs(dirs: dict, name: str) -> dict:
    """这个环境引用了哪些共享资产，每一样还有几个别的环境在用。

    这是「删环境不会伤到别人」的依据：只要引用计数 > 0，删掉本环境对它毫无影响；
    计数归零的，是「删完才变成孤儿」的候选，界面上单独提示去共享池清，不在这里偷偷删。
    """
    pdir = dirs["profiles"] / name
    mat = _mat(pdir)

    others = []
    for p in sorted(dirs["profiles"].glob("*/profile.toml")):
        if p.parent.name != name:
            others.append((p.parent.name, _toml_head(p)))

    eng_path = str(mat.get("engine") or "")
    eng_id = Path(eng_path).name if eng_path else ""
    eng_users = [n for n, h in others if eng_id and (h.get("engine") or "") == eng_id]

    snap_path = str(mat.get("source_worktree") or "")
    snap = Path(snap_path).name if snap_path else ""
    snap_users = [n for n, h in others if snap and str(h.get("comfyui") or "").startswith(snap[:8])]

    packs = []
    for c in (mat.get("custom_nodes") or []):
        if c.get("kind") not in ("junction", "link"):
            continue
        t = Path(str(c.get("target") or ""))
        packs.append({"node": c.get("node", ""), "repo": t.parent.name, "commit": t.name})

    # 每个节点包还被谁用：扫别人的物化账本（6 个环境，毫秒级）
    pack_users: dict[str, list[str]] = {}
    for p in dirs["profiles"].glob("*/state/materialize.json"):
        who = p.parent.parent.name
        if who == name:
            continue
        d = _mat(p.parent.parent)
        for c in (d.get("custom_nodes") or []):
            t = Path(str(c.get("target") or ""))
            pack_users.setdefault(f"{t.parent.name}/{t.name}", []).append(who)

    for pk in packs:
        pk["others"] = pack_users.get(f'{pk["repo"]}/{pk["commit"]}', [])

    return {
        "engine": {"id": eng_id, "others": eng_users},
        "snapshot": {"id": snap, "others": snap_users},
        "packs": packs,
        "private_nodes": sorted(p.name for p in (pdir / "base" / "custom_nodes").iterdir()
                                if p.is_dir() and not _is_link(p)) if (pdir / "base" / "custom_nodes").is_dir() else [],
    }


def survey(dirs: dict, name: str) -> dict:
    """删之前把要付出的代价算清楚，界面靠这个说人话。"""
    pdir = dirs["profiles"] / name
    out = {
        "name": name,
        "path": str(pdir),
        "exists": pdir.is_dir(),
        "total_gb": 0.0,
        "files": 0,
        "junction": 0,
        "private": [],
        "output": {"files": 0, "mb": 0.0},
        "input": {"files": 0, "mb": 0.0},
        "out_home": {"path": "", "exists": False, "files": 0, "gb": 0.0},
        "deps_pkgs": 0,
        "engine": "",
        "comfyui": "",
        "source_package": "",
        "port": 0,
    }
    if not out["exists"]:
        return out

    files, size, parts = _walk_stat(pdir)
    out["files"] = files
    out["total_gb"] = round(size / 1024 ** 3, 2)
    out["parts"] = parts

    cn = pdir / "base" / "custom_nodes"
    if cn.is_dir():
        for d in cn.iterdir():
            if _is_link(d):
                out["junction"] += 1
            elif d.is_dir():
                out["private"].append(d.name)

    for key in ("output", "input"):
        p = pdir / "base" / key
        if p.is_dir():
            f, s, _ = _walk_stat(p)
            # output 可能是挂到 <DATA>\\outputs\\<名>\\output 的 junction：里面的成片
            # 不属于这个环境（删环境也不动它），统计要标出来，否则界面会把它算成
            # 「删掉能省这么多」，实际一分都省不下。
            out[key] = {"files": f, "mb": round(s / 1024 ** 2, 1), "linked": _is_link(p)}

    deps = pdir / "deps"
    if deps.is_dir():
        out["deps_pkgs"] = sum(1 for _ in deps.iterdir())

    # 成片出口 <DATA>\outputs\<名>：物理上不在环境目录里，删环境不跟着走。
    # 所以要单独报一份，让界面能问一句「这份成片要不要一起处理」——不问清楚，
    # 删完就只剩一个侧栏看不见、顶栏也点不到的目录躺在 outputs 里。
    oh = dirs.get("outputs")
    if oh is not None:
        oh = oh / name
        ohs = out["out_home"]
        ohs["path"] = str(oh)
        if oh.is_dir() and not _is_link(oh):
            f2, s2, _ = _walk_stat(oh)
            ohs.update({"exists": True, "files": f2, "gb": round(s2 / 1024 ** 3, 2)})
        elif oh.is_dir():
            ohs["exists"] = True  # 本身是链接：不跟进去统计，只承认它在

    out.update(_toml_head(pdir / "profile.toml"))
    out["shared"] = shared_refs(dirs, name)
    out["rows"] = _rows(out, out["shared"])
    return out


def _rows(info: dict, sh: dict) -> list[dict]:
    """弹层那张表的行：一行一个「能单独决定去留」的东西。

    三类靠 ``kind`` 区分处置方式，不再用左右分栏——分栏分的是资产属性，看着却像
    两个可选区域，读的人自然会问「我该点哪边」。一张表、每行一句结论最省口舌：

      · ``index``  环境本身（profile.toml + state），删掉这个环境才消失；
      · ``private`` 本环境私有，可以只清它、环境留着（清 deps 省空间就是这一类）；
      · ``shared`` 共享池里的，**永远不动**，各自去引擎池 / 源码快照 / 节点包删。
    """
    parts = info.get("parts") or {}

    def part(k: str) -> dict:
        return parts.get(k) or {"files": 0, "gb": 0.0}

    rows: list[dict] = []
    idx, top = part("state"), part(".")
    rows.append({
        "key": "index", "kind": "index", "label": "环境本身",
        "gb": round(idx.get("gb", 0.0) + top.get("gb", 0.0), 2),
        "files": idx.get("files", 0) + top.get("files", 0),
        "can_purge": True, "others": [],
        "note": "profile.toml + state 账本；这一项删了，这个环境就不存在了",
    })

    deps, pkgs = part("deps"), info.get("deps_pkgs") or 0
    rows.append({
        "key": "deps", "kind": "private", "label": "依赖包 deps",
        "gb": deps.get("gb", 0.0), "files": deps.get("files", 0),
        "can_purge": bool(deps.get("files")), "others": [],
        "note": f"{pkgs} 个包；空间大头，清掉后下次启动前要重新装（装基础依赖 / 安装依赖）"
                if deps.get("files") else "空的，没装过依赖",
    })

    pn, priv = part("base/custom_nodes"), (info.get("private") or [])
    rows.append({
        "key": "private_nodes", "kind": "private",
        "label": f"私有节点副本 {len(priv)} 个",
        "gb": pn.get("gb", 0.0), "files": pn.get("files", 0),
        "can_purge": bool(priv), "others": [],
        "note": ("真放在环境里的节点（不是链接）：" + "、".join(priv[:6]) + ("…" if len(priv) > 6 else "")
                 + "；删了要重装") if priv else "没有私有副本，节点全是指向节点池的链接",
    })

    for key, label in (("output", "输出素材"), ("input", "输入素材")):
        o = info.get(key) or {}
        if o.get("linked"):
            # 成片挂在 <DATA>\outputs\<名>\output：它不是这个环境的私产，删环境也带不走。
            # 单独一类，界面上标「不动」，免得有人以为「删环境等于删成片」。
            rows.append({
                "key": key, "kind": "external",
                "label": f"成片 {o.get('files', 0)} 个（外挂）",
                "gb": round((o.get("mb") or 0) / 1024, 2), "files": o.get("files", 0),
                "can_purge": False, "others": [],
                "note": f"在 outputs\\{info.get('name', '')}\\output，不在环境目录里；"
                        "删环境默认不动它 —— 要一起删，勾上面的「连成片目录一起送回收站」",
            })
            continue
        rows.append({
            "key": key, "kind": "private", "label": f"{label} {o.get('files', 0)} 个",
            "gb": round((o.get("mb") or 0) / 1024, 2), "files": o.get("files", 0),
            "can_purge": bool(o.get("files")), "others": [],
            "note": "进回收站还能捞回来" if o.get("files") else "空的",
        })

    eng = (sh or {}).get("engine") or {}
    if eng.get("id"):
        rows.append({"key": "engine", "kind": "shared", "label": f"引擎 {eng['id']}",
                     "gb": None, "files": None, "can_purge": False,
                     "others": eng.get("others") or [],
                     "note": "在共享池 engines\\，要删去「引擎池」", "go": "cardEngines"})
    snap = (sh or {}).get("snapshot") or {}
    if snap.get("id"):
        # 快照目前还没有管理卡片，不给自己编一个跳不到的链接
        rows.append({"key": "snapshot", "kind": "shared", "label": f"ComfyUI 快照 {snap['id']}",
                     "gb": None, "files": None, "can_purge": False,
                     "others": snap.get("others") or [],
                     "note": "在共享池 sources\\wt\\（暂无卡片入口，删目录即可）", "go": None})
    for p in (sh or {}).get("packs") or []:
        rows.append({"key": f"pack:{p.get('repo')}", "kind": "shared", "label": f"节点包 {p.get('repo')}",
                     "gb": None, "files": None, "can_purge": False,
                     "others": p.get("others") or [],
                     "note": f"在共享池 nodepacks\\{p.get('repo')}\\{p.get('commit')}", "go": "cardPacks"})
    return rows


# 只清这些，共享池一项都不在里面
_PURGE_TARGETS = {"deps", "private_nodes", "output", "input"}


def purge(cfg: dict, dirs: dict, name: str, targets: list[str]) -> dict:
    """只清本环境的某些私有内容，环境本身留着。

    对应的真实场景：「这个环境先不用了，但 deps 占 1.6 GB，先清掉」。共享池的引擎 /
    快照 / 节点包**不在这里出现**——从环境这边删一个共用包会把别人的环境拆坏，那些
    各自有入口。白名单之外一律拒。
    """
    if not name or name in (".", "..") or (_BAD_CHARS & set(name)) or name != name.strip():
        raise ValueError(f"环境名不合法：{name!r}")
    pdir = dirs["profiles"] / name
    if not (pdir / "profile.toml").exists():
        raise FileNotFoundError(f"没有这个环境：{name}")

    want: list[str] = []
    for t in targets or []:
        t = str(t).strip()
        if not t:
            continue
        if t not in _PURGE_TARGETS:
            raise ValueError(f"不认识要清理的项：{t!r}（只能选 {sorted(_PURGE_TARGETS)}）")
        if t not in want:
            want.append(t)
    if not want:
        raise ValueError("没选要清理的东西")

    items: list[dict] = []
    total = 0
    for t in want:
        if t == "deps":
            paths = [pdir / "deps"]
        elif t == "output":
            paths = [pdir / "base" / "output"]
        elif t == "input":
            paths = [pdir / "base" / "input"]
        else:  # private_nodes：custom_nodes 下所有不是链接的目录
            cn = pdir / "base" / "custom_nodes"
            paths = [d for d in cn.iterdir() if d.is_dir() and not _is_link(d)] if cn.is_dir() else []

        freed = 0
        nfiles = 0
        names: list[str] = []
        for p in paths:
            if not p.exists():
                continue
            f, s, _ = _walk_stat(p)
            ok, why = _cv._recycle_dir(p)
            if not ok or p.exists():
                raise RuntimeError(f"{p.name} 送回收站失败，目录还在（{why or '原因未知'}）")
            freed += s
            nfiles += f
            names.append(p.name)
        if names:
            total += freed
            items.append({"target": t, "names": names, "files": nfiles,
                          "freed_gb": round(freed / 1024 ** 3, 2)})
        else:
            items.append({"target": t, "names": [], "files": 0, "freed_gb": 0.0, "skipped": True})

    done = [i["target"] for i in items if not i.get("skipped")]
    _paths.log(cfg, f"env purge {name}: {done} → {round(total / 1024 ** 3, 2)} GB 入回收站（环境保留）")
    return {"name": name, "items": items, "total_gb": round(total / 1024 ** 3, 2),
            "at": datetime.now().isoformat(timespec="seconds")}


def remove(cfg: dict, dirs: dict, name: str, with_outputs: bool = False) -> dict:
    """整个环境目录送回收站（不永久删：output 里的素材还能捞回来）。

    共享池一个字节都不动——回收站删除不跟随 junction（见模块说明）。

    ``with_outputs=True`` 时把成片出口 ``<DATA>\\outputs\\<名>`` 也一起送回收站。
    默认不动它：那是跑了几小时的产物，删环境时顺手带走是最贵的误操作。
    """
    if not name or name in (".", "..") or (_BAD_CHARS & set(name)) or name != name.strip():
        raise ValueError(f"环境名不合法：{name!r}")
    target = dirs["profiles"] / name
    if not target.is_dir():
        raise FileNotFoundError(f"没有这个环境：{name}")

    info = survey(dirs, name)
    refs = info.get("shared") or {}
    out_home = info.get("out_home") or {}
    ok, why = _cv._recycle_dir(target)
    if not ok or target.exists():
        raise RuntimeError(f"送回收站失败，目录还在：{target}（{why or '原因未知'}）")

    # 成片目录在环境之外，必须在 profile 删完之后单独处理：profile 已经没了，
    # 这时失败只能如实回报（不能让调用方以为全成），界面据此提示手动清。
    out_res = None
    if with_outputs and out_home.get("exists") and out_home.get("path"):
        ohp = Path(out_home["path"])
        if _is_link(ohp):
            out_res = {"ok": False, "path": str(ohp),
                       "msg": "成片目录是个链接，没动它（只删真实目录）"}
        else:
            ok2, why2 = _cv._recycle_dir(ohp)
            if not ok2 or ohp.exists():
                out_res = {"ok": False, "path": str(ohp),
                           "msg": f"环境已删除，但成片目录没送进回收站（{why2 or '原因未知'}）"}
            else:
                out_res = {"ok": True, "path": str(ohp),
                           "gb": out_home.get("gb") or 0.0, "files": out_home.get("files") or 0}

    # 删完才知道哪些共享资产变成孤儿：引用计数归零的列出来，交给人去共享池清。
    # 这里绝不自动删——别的环境随时可能重建，孤儿只是「暂时没人用」，不是「没用」。
    eng = (refs.get("engine") or {})
    snap = (refs.get("snapshot") or {})
    orphans = []
    if eng.get("id") and not eng.get("others"):
        orphans.append(f"引擎 {eng['id']}（去「引擎池」删）")
    if snap.get("id") and not snap.get("others"):
        orphans.append(f"ComfyUI 快照 {snap['id']}（去「源码快照」清）")
    for p in (refs.get("packs") or []):
        if not p.get("others"):
            orphans.append(f"节点包 {p['repo']}@{p['commit']}（去「节点包」删）")

    _paths.log(
        cfg,
        f"env remove {name}: {info['total_gb']} GB / {info['files']} 文件入回收站"
        f"（junction {info['junction']} 个只删链接、私有节点 {len(info['private'])} 个随之删除）"
        + (f"；成片目录 {out_res['gb']} GB / {out_res['files']} 文件一并入回收站" if (out_res or {}).get("ok") else "")
        + (f"；成片目录未删：{out_res['msg']}" if out_res and not out_res.get("ok") else "")
        + (f"；留下 {len(orphans)} 项无人引用的共享资产待人工清理" if orphans else ""),
    )
    return {
        "name": name,
        "freed_gb": info["total_gb"],
        "files": info["files"],
        "junction": info["junction"],
        "private_nodes": len(info["private"]),
        "out_home": out_res,
        "orphans": orphans,
        "at": datetime.now().isoformat(timespec="seconds"),
    }