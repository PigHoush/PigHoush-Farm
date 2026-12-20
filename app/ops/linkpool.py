r"""资产库：把「同内容多路径」收进库，并在库内用 hardlink 摊平（可预览 / 可撤销）。

为什么不能就地清来源包：实验对象在 G 盘，只读。所以本模块的方向是「搬一次进库」，
不是「修剪别人的包」：

1. 对每组同内容文件，选一个 canonical 路径，`copy2` 进 `<DATA>\assets\<相对路径>`
   （跨卷没法 hardlink，只能复制一次；同卷则直接建链，零复制）。
2. 组内其它相对路径，在**库内**用 `os.link` 指向同一个物理文件 —— 同卷，必然成功，零额外空间。
3. 每一步都写进 `<DATA>\profiles\<名>\state\linkpool.json`，`undo` 就按它反向还原：
   - `link` 动作：直接 unlink（只是链接，不损数据）；
   - `copy` 动作：走回收站删（用户规则：清理送回收站，不强删）。

库内文件数不变、占用不翻倍，这是 NTFS hardlink 的性质：多条路径共享一个 MFT 记录。
校验用 `st_nlink` 与「逻辑体积 / 实际体积」两个数，不靠肉眼。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import assets as assets_mod


def _free_bytes(path: Path) -> int:
    anchor = path
    while not anchor.exists():
        anchor = anchor.parent
    usage = shutil.disk_usage(str(anchor))
    return usage.free


def _to_recycle_bin(path: Path) -> bool:
    """走 Windows 回收站删除单个文件（不永久删除）。非 Windows 平台直接 unlink。"""
    if sys.platform != "win32":
        path.unlink(missing_ok=True)
        return True
    ps = (
        "Add-Type -AssemblyName Microsoft.VisualBasic; "
        f"[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile('{path}',"
        "'OnlyErrorDialogs','SendToRecycleBin')"
    )
    try:
        subprocess.run(["pwsh", "-NoProfile", "-Command", ps], check=True, capture_output=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def plan(models_root: Path, lib_root: Path, min_bytes: int) -> dict:
    """只算不动：要复制多少、库内要造多少条链接、能省多少。"""
    rep = assets_mod.find_duplicates(models_root, min_bytes=min_bytes)
    groups = []
    copy_bytes = 0
    logical = 0
    for g in rep["groups"]:
        rels = g["paths"]
        canonical = sorted(rels)[0]
        copy_bytes += g["bytes"]
        logical += g["bytes"] * len(rels)
        groups.append(
            {
                "bytes": g["bytes"],
                "fingerprint": g["fingerprint"],
                "canonical": canonical,
                "others": [r for r in rels if r != canonical],
                "lib_canonical": str((lib_root / canonical)),
            }
        )
    return {
        "models_root": str(models_root),
        "lib_root": str(lib_root),
        "groups": groups,
        "copy_bytes": copy_bytes,
        "logical_bytes": logical,
        "saved_bytes": logical - copy_bytes,
        "free_bytes": _free_bytes(lib_root),
    }


def adopt(models_root: Path, lib_root: Path, profile_dir: Path, min_bytes: int) -> dict:
    """执行入库：复制 canonical、库内 hardlink 摊平、写事务日志。"""
    p = plan(models_root, lib_root, min_bytes)
    if not p["groups"]:
        return {"actions": [], "report": ["没有需要入库的重复组"], "plan": p}

    if p["copy_bytes"] > p["free_bytes"] * 0.9:
        raise SystemExit(
            f"空间不够：需复制 {p['copy_bytes'] / 1073741824:.2f} GB，"
            f"可用 {p['free_bytes'] / 1073741824:.2f} GB（保留 10% 余量）"
        )

    lib_root.mkdir(parents=True, exist_ok=True)
    state = profile_dir / "state"
    state.mkdir(parents=True, exist_ok=True)
    journal = state / "linkpool.json"

    actions: list[dict] = []
    report: list[str] = []

    for g in p["groups"]:
        src = Path(models_root) / g["canonical"]
        dst = Path(lib_root) / g["canonical"]
        dst.parent.mkdir(parents=True, exist_ok=True)

        if dst.exists():
            report.append(f"跳过（库内已有） {g['canonical']}")
        else:
            same_volume = os.path.splitdrive(str(src))[0].lower() == os.path.splitdrive(str(dst))[0].lower()
            if same_volume:
                os.link(src, dst)
                actions.append({"mode": "link", "path": str(dst), "target": str(src), "bytes": g["bytes"]})
            else:
                shutil.copy2(src, dst)
                actions.append({"mode": "copy", "path": str(dst), "target": str(src), "bytes": g["bytes"]})
            report.append(f"{'链接' if same_volume else '复制'} {g['canonical']}  {g['bytes'] / 1073741824:.2f} GB")

        for rel in g["others"]:
            alias = Path(lib_root) / rel
            alias.parent.mkdir(parents=True, exist_ok=True)
            if alias.exists():
                report.append(f"跳过（库内已有） {rel}")
                continue
            try:
                os.link(dst, alias)
                actions.append({"mode": "link", "path": str(alias), "target": str(dst), "bytes": 0})
                report.append(f"链接 {rel} -> {g['canonical']}（0 额外空间）")
            except OSError as exc:
                report.append(f"链接失败 {rel}: {exc}")

    doc = {
        "models_root": str(models_root),
        "lib_root": str(lib_root),
        "actions": actions,
    }
    journal.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    report.append(f"事务日志 -> {journal}")
    return {"actions": actions, "report": report, "plan": p, "journal": str(journal)}


def undo(profile_dir: Path) -> dict:
    """按事务日志反向撤销：链接直接删，复制件走回收站。"""
    journal = profile_dir / "state" / "linkpool.json"
    if not journal.exists():
        raise SystemExit(f"没有事务日志：{journal}")
    doc = json.loads(journal.read_text(encoding="utf-8"))
    report: list[str] = []
    for act in reversed(doc.get("actions", [])):
        path = Path(act["path"])
        if not path.exists():
            report.append(f"已不存在 {path}")
            continue
        if act["mode"] == "link":
            path.unlink()
            report.append(f"删除链接 {path.name}")
        else:
            ok = _to_recycle_bin(path)
            report.append(f"{'送回收站' if ok else '回收站失败，保留'} {path.name}")
    doc["actions"] = []
    doc["undone"] = True
    journal.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"report": report}


def verify(lib_root: Path) -> dict:
    """库内校验：物理占用 vs 逻辑体积、链接数分布。"""
    total = 0
    logical = 0
    linked = 0
    files = 0
    for dirpath, _dirnames, filenames in os.walk(lib_root):
        for name in filenames:
            p = Path(dirpath) / name
            try:
                st = p.stat()
            except OSError:
                continue
            files += 1
            logical += st.st_size
            if st.st_nlink > 1:
                linked += 1
                total += st.st_size / st.st_nlink
            else:
                total += st.st_size
    return {
        "files": files,
        "logical_bytes": logical,
        "physical_bytes": int(round(total)),
        "linked_files": linked,
    }