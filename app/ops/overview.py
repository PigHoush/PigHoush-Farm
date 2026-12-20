"""首页总览：把「现在该干什么」算出来，而不是摆一堆死数字。

主页要回答的问题只有一个：**我现在缺什么、下一步点哪儿**。所以这里不做展示层的活，
只把各个状态的「差一点」抽成待办（todo），每条都带一个可执行的动作，点下去就到位：

  check_bad    上次体检缺项      → 去体检这份工作流
  check_old    体检结果过期      → 复检
  never_check  有工作流没体检过  → 体检第一份
  pool_multi   同仓多版本        → 去节点包池看谁在用
  deps_gap     overlay 有未解析  → 去依赖预览
  assets_gc    可回收 > 1 GB     → 去资产库
  src_orphan   源码快照没人用    → 去换版本弹层看
  src_git      快照里带 .git     → 同上（老快照从整合包拷来的，.git 占一多半）

规矩：**只报盘上算得出来的事**。算不出来的（比如「该升级了」）宁可不说，也不许编一条
待办去凑数——假待办比没有待办更耗人。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from . import comfyver

CHECK_FILE = "wfcheck.json"
CHECKS_KEEP = 40
CHECK_TTL_DAYS = 7


def _read_json(f: Path, default):
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return default


def _dir_mb(p: Path) -> float:
    total = 0
    for dirpath, _dirs, names in os.walk(p):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(dirpath, n))
            except OSError:
                pass
    return round(total / 1048576, 1)


def checks(dirs: dict, name: str) -> list[dict]:
    """这个环境的历史体检记录（新的在前）。"""
    doc = _read_json(dirs["profiles"] / name / "state" / CHECK_FILE, {})
    rows = doc.get("rows") if isinstance(doc, dict) else None
    return rows if isinstance(rows, list) else []


def record_check(dirs: dict, name: str, path: str, res: dict) -> None:
    """体检一次留一条痕：主页的「缺几项」全靠它，否则每次都得重跑体检。"""
    f = dirs["profiles"] / name / "state" / CHECK_FILE
    doc = _read_json(f, {})
    rows = [r for r in (doc.get("rows") or []) if isinstance(r, dict) and r.get("path") != path]
    rows.insert(0, {
        "path": path,
        "at": datetime.now().isoformat(timespec="seconds"),
        "total": int(res.get("total_types") or 0),
        "ok": int(res.get("ok") or 0),
        "missing": int(res.get("missing") or 0),
        "ui_only": int(res.get("ui_only") or 0),
    })
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"profile": name, "rows": rows[:CHECKS_KEEP]},
                            ensure_ascii=False, indent=2), encoding="utf-8")


def workflows(dirs: dict, name: str) -> list[Path]:
    wf = dirs["profiles"] / name / "base" / "user" / "default" / "workflows"
    if not wf.is_dir():
        return []
    return sorted(wf.rglob("*.json"))


def _age_days(iso: str) -> float:
    try:
        return (datetime.now() - datetime.fromisoformat(iso)).total_seconds() / 86400
    except (TypeError, ValueError):
        return 9999.0


def _multi_version_packs(dirs: dict) -> list[dict]:
    """池里同一个仓有多个 commit 的（一个 commit 一份源码，这是**正常设计**）。

    所以不能每个仓报一条待办——那会把首页刷成 8 条噪音（实测过）。真正值得提的只有
    「这些版本里没有一版被两个环境共用」：说明两份明明能共享的源码各存了一份。
    按仓算可合并字节，最后聚成一条。
    """
    root = dirs["nodepacks"]
    if not root.is_dir():
        return []
    out = []
    for d in sorted(os.scandir(root), key=lambda x: x.name.lower()):
        if not d.is_dir():
            continue
        vers = [v for v in os.scandir(d.path) if v.is_dir() and not v.name.startswith(".")]
        if len(vers) < 2:
            continue
        users = []
        for toml in (dirs["profiles"]).glob("*/state/materialize.json"):
            doc = _read_json(toml, {})
            for row in doc.get("custom_nodes") or []:
                t = str(row.get("target") or "")
                if f"\\{d.name}\\" in t or f"/{d.name}/" in t:
                    users.append({"env": toml.parent.parent.name, "ver": Path(t).name})
        used = {u["ver"] for u in users}
        if len(used) < 2:
            continue  # 只有一个版本在服役：多出来的是历史版本，不算「该合并」
        sizes = {}
        for v in vers:
            if v.name in used:
                total = 0
                for dirpath, _dirs, names in os.walk(v.path):
                    for n in names:
                        try:
                            total += os.path.getsize(os.path.join(dirpath, n))
                        except OSError:
                            pass
                sizes[v.name] = total
        # 可省的字节＝除最大那一版之外的所有版本（最省的做法：全并到最大那份）
        if len(sizes) < 2:
            continue
        spare = sum(sizes.values()) - max(sizes.values())
        out.append({"repo": d.name, "versions": sorted(used), "users": users,
                    "spare_mb": round(spare / 1048576, 1)})
    return out


def build(cfg: dict, dirs: dict, envs: list[dict]) -> dict:
    """envs 由 serve 的 collect 传进来，避免把目录再走一遍。"""
    pdir = dirs["profiles"]
    names = [e["name"] for e in envs]
    by_name = {e["name"]: e for e in envs}
    todo: list[dict] = []
    checks_by_env: dict[str, list] = {}

    for name in names:
        rows = checks(dirs, name)
        checks_by_env[name] = rows
        wfs = workflows(dirs, name)
        bad = [r for r in rows if int(r.get("missing") or 0) > 0]
        for r in bad[:3]:
            todo.append({
                "kind": "check_bad", "env": name, "level": "warn",
                "text": f"{Path(r['path']).name} 缺 {r['missing']} 个节点",
                "detail": f"上次体检 {r['at'][:16].replace('T', ' ')} · 命中 {r['ok']}/{r['total']}",
                "action": {"type": "check", "env": name, "path": r["path"]},
            })
        old = [r for r in rows if _age_days(r.get("at")) > CHECK_TTL_DAYS]
        for r in old[:1]:
            todo.append({
                "kind": "check_old", "env": name, "level": "info",
                "text": f"{Path(r['path']).name} 的体检结果是 {int(_age_days(r['at']))} 天前的",
                "detail": "节点包换过版本之后，旧结论就不作数了",
                "action": {"type": "check", "env": name, "path": r["path"]},
            })
        if wfs and not rows:
            todo.append({
                "kind": "never_check", "env": name, "level": "info",
                "text": f"{name} 有 {len(wfs)} 个工作流，一次都没体检过",
                "detail": "离线判断缺哪些节点，不用起 ComfyUI",
                "action": {"type": "check", "env": name, "path": str(wfs[0])},
            })
        if int(by_name[name].get("overlay_unresolved") or 0) > 0:
            todo.append({
                "kind": "deps_gap", "env": name, "level": "warn",
                "text": f"{name} 有 {by_name[name]['overlay_unresolved']} 个依赖没解析出来",
                "detail": f"overlay {by_name[name].get('overlay_pkgs', 0)} 包 / "
                          f"{by_name[name].get('overlay_gb', 0)} GB",
                "action": {"type": "deps", "env": name},
            })

    multi = [p for p in _multi_version_packs(dirs) if p["spare_mb"] >= 5]
    if multi:
        spare = sum(p["spare_mb"] for p in multi)
        todo.append({
            "kind": "pool_multi", "env": "", "level": "info",
            "text": f"节点包池 {len(multi)} 个仓存了多份版本，可省 {spare:.0f} MB",
            "detail": " / ".join(f"{p['repo']}({p['spare_mb']:.0f}MB)" for p in multi[:3]),
            "action": {"type": "packs", "env": ""},
        })

    # 源码快照：没人引用的（换版本换下来的），以及老快照里那坨 .git
    try:
        snaps = comfyver.local(dirs, with_size=True)
    except OSError:
        snaps = []
    used = {(e.get("comfyui") or "").strip() for e in envs}
    used = {u for u in used if u}
    orphan = [s for s in snaps if not any(s["commit"].startswith(u) for u in used)]
    if orphan:
        mb = sum(float(s.get("mb") or 0) for s in orphan)
        todo.append({
            "kind": "src_orphan", "env": "", "level": "info",
            "text": f"{len(orphan)} 份源码快照没有环境在用，占 {mb:.0f} MB",
            "detail": " / ".join(f"{s['commit'][:8]}(v{s['version'] or '?'})" for s in orphan[:4]),
            "action": {"type": "comfyver", "env": ""},
        })
    gmb, gcnt = 0.0, 0
    for s in snaps:
        g = Path(s["path"]) / ".git"
        if g.is_dir():
            gmb += _dir_mb(g)
            gcnt += 1
    if gmb >= 20:
        todo.append({
            "kind": "src_git", "env": "", "level": "info",
            "text": f"{gcnt} 份老快照里带着 .git，占 {gmb:.0f} MB",
            "detail": "从整合包拷来的历史包袱；源码本身另有镜像可查，这坨是纯冗余",
            "action": {"type": "comfyver", "env": ""},
        })

    summary = _read_json(dirs["cache"] / "assets-summary.json", {})
    reclaim = float(summary.get("reclaim_gb") or 0)
    if reclaim >= 1:
        todo.append({
            "kind": "assets_gc", "env": "", "level": "info",
            "text": f"资产库有 {reclaim:.1f} GB 重复字节可回收",
            "detail": f"逻辑 {summary.get('logical_gb', 0)} GB / 实占 "
                      f"{summary.get('actual_gb', 0)} GB",
            "action": {"type": "assets", "env": ""},
        })

    order = {"warn": 0, "info": 1}
    todo.sort(key=lambda t: order.get(t["level"], 2))
    return {
        "envs": envs,
        "checks": checks_by_env,
        "assets": summary,
        "todo": todo,
        "counts": {
            "todo": len(todo),
            "warn": sum(1 for t in todo if t["level"] == "warn"),
            "envs": len(names),
            "running": sum(1 for e in envs if e.get("running")),
        },
    }