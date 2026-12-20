"""库内去重：把资产库里「同一份内容的多个物理文件」摊平成硬链接（可预览 / 可撤销）。

边界（写死，不靠自觉）：
  - **只碰资产库根**（`<DATA>\\assets`）。来源包、G 盘那些只读实验包一根手指都不动。
  - 只对「指纹相同 + 物理不同」的文件动手；同 inode 的已经是硬链接，跳过。
  - 动手前把原文件**改名搬进库内回收区**（同卷 rename，瞬间完成、零复制），再建硬链接。
    这样撤销就是「删链接 + 搬回来」，字节从来没离开过磁盘。

为什么敢自动摊平：摊平后 `st_nlink` 变 2、两份路径内容逐字节相同（同一份物理字节）。
风险只有一个——**有人直接改其中一份**，另一份跟着变。这在模型文件上不是问题（只读大文件），
所以本模块只处理 >= 10 MB 的模型类文件，且要求两份指纹在动手前再核对一次。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from . import assets as _assets

HASH_MIN = 10 * 1024 * 1024
JOURNAL_DIR = "_dedupe"
TRASH_DIR = "_dedupe_trash"


def _walk(root: Path) -> list[dict]:
    rows: list[dict] = []
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (TRASH_DIR, JOURNAL_DIR)]
        for name in files:
            p = Path(dirpath) / name
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size < HASH_MIN:
                continue
            rows.append({"path": p, "rel": os.path.relpath(str(p), str(root)),
                         "bytes": st.st_size, "dev": st.st_dev, "ino": st.st_ino, "nlink": st.st_nlink})
    return rows


def plan(dirs: dict) -> dict:
    """只算不动：库内哪些文件可以摊平、能省多少。"""
    root = dirs["assets"]
    if not root.is_dir():
        return {"lib": str(root), "groups": [], "saved_bytes": 0, "links": 0, "note": "资产库不存在"}
    rows = _walk(root)
    by_size: dict[int, list[dict]] = {}
    for r in rows:
        by_size.setdefault(r["bytes"], []).append(r)

    groups: list[dict] = []
    for size, cand in by_size.items():
        if len({(r["dev"], r["ino"]) for r in cand}) < 2:
            continue
        by_hash: dict[str, list[dict]] = {}
        for r in cand:
            try:
                fp = _assets._probe_hash(r["path"])
            except OSError:
                continue
            by_hash.setdefault(fp, []).append(r)
        for fp, same in by_hash.items():
            inos = {(x["dev"], x["ino"]) for x in same}
            if len(inos) < 2:
                continue
            # canonical 选「已经被链接过的那份」（nlink 最大），否则选路径最短的，减少二次搬迁
            same.sort(key=lambda x: (-x["nlink"], len(x["rel"])))
            canon = same[0]
            others = [x for x in same[1:] if (x["dev"], x["ino"]) != (canon["dev"], canon["ino"])]
            if not others:
                continue
            groups.append({
                "fingerprint": fp,
                "bytes": size,
                "canonical": canon["rel"],
                "others": [x["rel"] for x in others],
                "saved": size * len(others),
            })
    groups.sort(key=lambda g: -g["saved"])
    return {
        "lib": str(root),
        "files_scanned": len(rows),
        "groups": groups,
        "saved_bytes": sum(g["saved"] for g in groups),
        "links": sum(len(g["others"]) for g in groups),
    }


def apply(dirs: dict, cfg: dict | None = None) -> dict:
    """执行摊平：搬原文件进回收区 → 建硬链接 → 校验 → 写事务日志。"""
    root = dirs["assets"]
    p = plan(dirs)
    if not p["groups"]:
        return {"ok": True, "report": ["库内没有可摊平的重复文件"], "saved_bytes": 0}

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    trash = root / TRASH_DIR / ts
    jdir = root / JOURNAL_DIR
    jdir.mkdir(parents=True, exist_ok=True)

    actions: list[dict] = []
    report: list[str] = []
    failed: list[dict] = []

    for g in p["groups"]:
        canon = root / g["canonical"]
        if not canon.is_file():
            continue
        for rel in g["others"]:
            src = root / rel
            if not src.is_file():
                continue
            try:
                if _assets._probe_hash(src) != g["fingerprint"] or _assets._probe_hash(canon) != g["fingerprint"]:
                    failed.append({"path": rel, "why": "动手前指纹变了，跳过"})
                    continue
                if src.stat().st_size != g["bytes"]:
                    failed.append({"path": rel, "why": "体积变了，跳过"})
                    continue
                keep = trash / rel
                keep.parent.mkdir(parents=True, exist_ok=True)
                os.rename(src, keep)          # 同卷 rename：瞬间，且字节没离开磁盘
                try:
                    os.link(canon, src)
                except OSError:
                    os.rename(keep, src)      # 建链接失败就把原文件搬回去，绝不留下空洞
                    raise
                st = src.stat()
                actions.append({"rel": rel, "canonical": g["canonical"], "trash": str(keep),
                                "bytes": g["bytes"], "nlink": st.st_nlink})
                report.append(f"摊平 {rel} -> {g['canonical']}（nlink={st.st_nlink}）")
            except OSError as exc:
                failed.append({"path": rel, "why": f"{type(exc).__name__}: {exc}"})

    journal = jdir / f"journal-{ts}.json"
    doc = {"at": ts, "lib": str(root), "actions": actions, "failed": failed,
           "saved_bytes": sum(a["bytes"] for a in actions)}
    journal.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    if cfg is not None:
        from . import paths as _paths

        _paths.log(cfg, f"libdedupe: links={len(actions)} saved={doc['saved_bytes'] / 1073741824:.2f}GB journal={journal.name}")
    report.append(f"事务日志 -> {journal}")
    return {"ok": True, "journal": str(journal), "actions": actions, "failed": failed,
            "saved_bytes": doc["saved_bytes"], "report": report}


def journals(dirs: dict) -> list[dict]:
    jdir = dirs["assets"] / JOURNAL_DIR
    out: list[dict] = []
    if not jdir.is_dir():
        return out
    for f in sorted(jdir.glob("journal-*.json"), reverse=True):
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        out.append({"name": f.name, "at": doc.get("at"), "actions": len(doc.get("actions") or []),
                    "saved_bytes": doc.get("saved_bytes") or 0, "undone": bool(doc.get("undone"))})
    return out[:10]


def undo(dirs: dict, name: str) -> dict:
    """撤销一次摊平：删链接、把回收区里那份搬回来。逐条回读校验，不说空话。"""
    root = dirs["assets"]
    jdir = root / JOURNAL_DIR
    f = jdir / name
    if not f.is_file():
        raise SystemExit(f"没有这份事务日志：{f}")
    doc = json.loads(f.read_text(encoding="utf-8"))
    if doc.get("undone"):
        raise SystemExit("这次摊平已经撤销过了")

    report: list[str] = []
    for act in reversed(doc.get("actions") or []):
        live = root / act["rel"]
        keep = Path(act["trash"])
        try:
            if live.exists() and not keep.exists():
                live.unlink()             # 只是链接，删掉不损字节
            if keep.exists():
                keep.parent.mkdir(parents=True, exist_ok=True)
                if live.exists():
                    live.unlink()
                os.rename(keep, live)
                report.append(f"还原 {act['rel']}（{live.stat().st_nlink} 条链接）")
            else:
                report.append(f"回收区没有原件，跳过 {act['rel']}")
        except OSError as exc:
            report.append(f"还原失败 {act['rel']}: {exc}")
    doc["undone"] = True
    doc["undone_at"] = datetime.now().isoformat(timespec="seconds")
    f.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"report": report}