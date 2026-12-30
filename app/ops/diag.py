"""把启动日志翻成人话：判定「这次为什么没起来 / 为什么跑挂」。

和 ops/comfylog.py 的分工：
- comfylog 只回答「哪些 custom node 没 import 起来」，那是**启动成功之后**的体检；
- 这里回答「为什么压根没起来」，也包括跑图阶段的报错。

为什么规则外置成 diag_rules.json：
报错特征跟着 PyTorch、ComfyUI、各节点自己的版本走，写死在代码里就得改代码发版。
放成数据文件后，遇到规则表没收录的报错，加一条 pattern 就能覆盖 —— 界面上
那句「规则表还没收录」本身就是给使用者的一条提示，而不是一句无解的道歉。

为什么按「规则优先」而不是「行优先」匹配：
日志尾部往往同时出现好几种现象（比如 prompt 非法，顺带也打了 traceback）。
按行遍历意味着「谁排在日志最后谁赢」，那不一定是根因。规则表里的顺序才是
我们想要的优先级：具体的现象在前，traceback 这种兜底在后。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import comfylog

_RULES_FILE = Path(__file__).with_name("diag_rules.json")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# 日志读尾部就够：真正的原因总在崩溃那一段，前面几十万行是加载进度
_TAIL_BYTES = 262144
_TAIL_LINES = 800

_CACHE: dict = {"mtime": None, "rules": None}

# 规则文件缺失或写坏时的最小可用集：宁可只认最硬的两条，也不能让预检 500
_FALLBACK = [
    {
        "id": "torch-cpu-build", "layer": "L0", "level": "block",
        "patterns": [r"Torch not compiled with CUDA enabled"],
        "title": "PyTorch 是 CPU 版本",
        "detail": "这个引擎里的 PyTorch 没编 CUDA，显卡完全用不上。",
        "action": {"kind": "exchange-engine", "label": "改用带 CUDA 的引擎"},
    },
    {
        "id": "traceback-generic", "layer": "L1", "level": "block",
        "patterns": [r"Traceback \(most recent call last\)"],
        "title": "启动过程中报错退出",
        "detail": "进程在启动阶段抛了异常，具体位置见完整日志。",
        "action": {"kind": "open-log", "label": "打开完整日志"},
    },
]


def _compile(rules: list[dict]) -> list[dict]:
    out = []
    for r in rules:
        pats = []
        for p in r.get("patterns") or []:
            try:
                pats.append(re.compile(p))
            except re.error:
                # 单条正则写错不该让整张表失效，跳过它继续
                continue
        if pats:
            out.append({**r, "_re": pats})
    return out


def load_rules() -> list[dict]:
    """读规则表，按 mtime 缓存。文件缺失/解析失败回退到最小集，不抛。"""
    try:
        mtime = _RULES_FILE.stat().st_mtime
    except OSError:
        _CACHE["rules"] = _compile(_FALLBACK)
        _CACHE["mtime"] = None
        return _CACHE["rules"]
    if _CACHE["rules"] is not None and _CACHE["mtime"] == mtime:
        return _CACHE["rules"]
    try:
        doc = json.loads(_RULES_FILE.read_text(encoding="utf-8"))
        rules = doc.get("rules") if isinstance(doc, dict) else doc
        if not isinstance(rules, list) or not rules:
            raise ValueError("rules 为空或不是数组")
        compiled = _compile(rules)
    except (OSError, ValueError, json.JSONDecodeError):
        compiled = _compile(_FALLBACK)
    _CACHE["rules"] = compiled
    _CACHE["mtime"] = mtime
    return compiled


def tail_lines(path: Path) -> list[str]:
    """读日志尾部，剥 ANSI。读不到就返回空表（由调用方当作「没有依据」）。"""
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - _TAIL_BYTES))
            raw = f.read()
    except OSError:
        return []
    text = raw.decode("utf-8", errors="replace")
    return [_ANSI.sub("", ln) for ln in text.splitlines()][-_TAIL_LINES:]


_EXC = re.compile(r"^\s*(?:\[ERROR\]\s*)?([A-Za-z_][\w.]*(?:Error|Exception|Warning)?)\s*:\s*(.*)$")
_LAST_EXC = re.compile(r"^\s*([A-Za-z_][\w.]*(?:Error|Exception))\s*:\s*(.+)$")


def _last_exception(lines: list[str]) -> str:
    """兜底：日志里没被规则收录时，把最后一条「XXXError: 内容」挑出来。"""
    for ln in reversed(lines):
        m = _LAST_EXC.match(ln)
        if m:
            return f"{m.group(1)}: {m.group(2).strip()[:300]}"
    return ""


def _build(rule: dict, hit_line: str, path: Path) -> dict:
    try:
        at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime))
    except OSError:
        at = ""
    return {
        "ok": False,
        "kind": rule.get("id") or "",
        "layer": rule.get("layer") or "",
        "level": rule.get("level") or "warn",
        "title": rule.get("title") or "",
        "detail": rule.get("detail") or "",
        "action": rule.get("action") or {"kind": "text", "label": ""},
        "evidence": hit_line.strip()[:300],
        "log": str(path),
        "at": at,
    }


def check(dirs: dict, name: str) -> dict | None:
    """判定这个环境最近一次启动为什么失败。

    返回 None 表示「没有依据或没看出问题」——调用方不该为 None 显示任何红黄条。
    只读，不改盘。
    """
    p = comfylog.latest_log(dirs, name)
    if p is None:
        return None
    lines = tail_lines(p)
    if not lines:
        return None

    rules = load_rules()
    # 规则优先：先把整张表从前往后试完，再考虑顺序更靠后的兜底规则
    for rule in rules:
        for ln in lines:
            for rx in rule["_re"]:
                if rx.search(ln):
                    return _build(rule, ln, p)

    # 表里一条都没命中，但日志里确有异常：说清楚「没收录」，并给出异常摘要
    exc = _last_exception(lines)
    if exc:
        return {
            "ok": False,
            "kind": "unlisted",
            "layer": "",
            "level": "warn",
            "title": "报错未收录",
            "detail": "日志里有异常，但判定表还没收录这种报错。把这段发给我，加一条规则就能认。",
            "action": {"kind": "open-log", "label": "打开完整日志"},
            "evidence": exc,
            "log": str(p),
            "at": time.strftime("%Y-%m-%d %H:%M:%S",
                                time.localtime(p.stat().st_mtime)) if p.exists() else "",
        }
    return None


def summary(doc: dict | None) -> str:
    """给 preflight 用的一句话。"""
    if not doc:
        return ""
    return doc.get("title") or ""


def main(argv: list[str] | None = None) -> int:
    import sys

    from . import paths

    argv = argv or sys.argv[1:]
    if not argv:
        print("用法: python -m ops.diag <环境名>")
        return 2
    cfg = paths.load_config()
    dirs = paths.data_dirs(cfg)
    doc = check(dirs, argv[0])
    if not doc:
        print("没看出问题（或尚无启动日志）")
        return 0
    print(json.dumps({k: doc.get(k) for k in
                      ("kind", "layer", "level", "title", "detail", "evidence", "log", "at")},
                     ensure_ascii=False, indent=2))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
