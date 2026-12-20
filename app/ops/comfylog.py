"""读 ComfyUI 自己的启动日志，把「哪些 custom node 没 import 起来」捞出来。

为什么不用「另起子进程逐个 import」那套：做过，不准。
同一个解释器里按目录顺序 exec 34 个包，跟 ComfyUI 真实加载不等价——
PromptServer.instance 还没建、sys.path[0] 会把 Farm 自己的 app/ops 带进去撞名、
节点间还会互相污染 sys.modules，实测 34 个报 26~31 个失败，而真实启动只 6 个。
误报比不报更坏：用户会去修根本没坏的东西。

所以这里只做一件事：**承认 ComfyUI 自己启动时打的日志才是唯一真相**，
把它解析成结构化数据给前端和 preflight 用。代价是「必须先启动过一次」，
但这正好符合我们的用法——环境是启动过才需要体检的。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

# [INFO]    0.3 seconds (IMPORT FAILED): H:\...\custom_nodes\ComfyUI-LTXVideo
# 真日志带 ANSI 色码（\x1b[32m[INFO]\x1b[0m），不剥掉一条都匹配不上（实测踩到）
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_RE_SUMMARY = re.compile(r"^\s*\[INFO\]\s+([\d.]+)\s+seconds(?:\s+\(IMPORT FAILED\))?:\s*(.+?)\s*$")
_RE_FAILED = re.compile(r"\(IMPORT FAILED\)")
# [WARNING] Cannot import H:\...\ComfyUI-LayerStyle module for custom nodes: <reason>
_RE_WARN = re.compile(r"Cannot import\s+(.+?)\s+module for custom nodes:\s*(.*)$")


def log_dir(dirs: dict, name: str) -> Path:
    return dirs["profiles"] / name / "state" / "logs"


def latest_log(dirs: dict, name: str) -> Path | None:
    d = log_dir(dirs, name)
    if not d.is_dir():
        return None
    logs = sorted(d.glob("comfy-*.log"), key=lambda p: p.stat().st_mtime)
    return logs[-1] if logs else None


def parse(path: Path) -> dict:
    """解析一份启动日志。返回 failed 列表（按 IMPORT FAILED 汇总行为准）+ 原因。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = [_ANSI.sub("", ln) for ln in text.splitlines()]

    # 1) 先收「原因」：warning 行 + 若原因为空则取后续第一行非空
    reasons: dict[str, str] = {}
    for i, ln in enumerate(lines):
        m = _RE_WARN.search(ln)
        if not m:
            continue
        node_path, reason = m.group(1).strip(), m.group(2).strip()
        # 原因的常见写法是「Failed to import X because of ...:」换行再打真正原因，
        # 所以空着或冒号收尾时都要往下一行找
        if not reason or reason.endswith((":", "：")):
            for nxt in lines[i + 1: i + 4]:
                if nxt.strip():
                    reason = (reason + " " + nxt.strip()).strip()
                    break
        reasons[node_path] = reason[:400]

    # 2) 再收「名单」：汇总段里的 (IMPORT FAILED) 行，这是权威列表
    total = 0
    failed: list[dict] = []
    seen: set[str] = set()
    for ln in lines:
        m = _RE_SUMMARY.match(ln)
        if not m:
            continue
        total += 1
        node_path = m.group(2).strip()
        if not _RE_FAILED.search(ln):
            continue
        name = Path(node_path).name
        if name in seen:
            continue
        seen.add(name)
        failed.append({
            "node": name,
            "path": node_path,
            "sec": float(m.group(1)),
            "reason": reasons.get(node_path, ""),
        })

    # 3) 日志里没汇总段（起一半就死了）时退回用 warning 名单
    if total == 0:
        for node_path, reason in reasons.items():
            name = Path(node_path).name
            if name in seen:
                continue
            seen.add(name)
            failed.append({"node": name, "path": node_path, "sec": None,
                           "reason": reason})
        return {"log": str(path), "partial": True, "total": None,
                "failed_count": len(failed), "ok_count": None, "failed": failed}

    failed.sort(key=lambda x: -(x["sec"] or 0))
    return {
        "log": str(path),
        "at": time.strftime("%Y-%m-%d %H:%M:%S",
                            time.localtime(path.stat().st_mtime)),
        "partial": False,
        "total": total,
        "failed_count": len(failed),
        "ok_count": total - len(failed),
        "failed": failed,
    }


def check(dirs: dict, name: str) -> dict:
    """读该环境最近一次启动日志并解析。没日志就返回 ok=None。"""
    p = latest_log(dirs, name)
    if p is None:
        return {"ok": None, "msg": "还没有启动日志（先启动一次才有体检依据）"}
    try:
        doc = parse(p)
    except OSError as exc:
        return {"ok": None, "msg": f"读日志失败：{exc}"}

    # 顺手把原因归类，前端可以直接给人话
    for f in doc["failed"]:
        r = f.get("reason") or ""
        if "huggingface_hub" in r or "IncompleteSnapshotError" in r:
            f["kind"] = "deps-version"
        elif r.startswith("No module named"):
            f["kind"] = "missing-lib"
        elif not r:
            f["kind"] = "unknown"
        else:
            f["kind"] = "node-error"

    out = dict(doc)
    ok = doc["failed_count"] == 0
    out["ok"] = ok
    out["msg"] = (f"{doc['total']} 个节点全部 import 成功" if ok
                  else f"{doc['total']} 个节点里 {doc['failed_count']} 个 import 失败")
    return out


def state_file(dirs: dict, name: str) -> Path:
    return dirs["profiles"] / name / "state" / "imports.json"


def write_state(dirs: dict, name: str, doc: dict) -> Path:
    p = state_file(dirs, name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def summary(doc: dict | None) -> str:
    """给 preflight 用的一句话。"""
    if not doc:
        return "未体检"
    if doc.get("ok") is None:
        return doc.get("msg") or "未体检"
    if doc.get("ok"):
        return f"{doc.get('total')} 节点全好（{doc.get('at', '')}）"
    return (f"{doc.get('failed_count')}/{doc.get('total')} 节点 import 失败"
            f"（{doc.get('at', '')}）")