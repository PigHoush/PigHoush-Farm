"""只读发现：在一个根目录里找出「可导入的 ComfyUI 包」，供向导列表点选。

铁律：只读。不执行目标目录里的任何 exe / python，不 import 任何包，不写目标目录。
体积统计带时间预算——本机的整合包动辄几百 GB，扫描不能把界面卡死。

判定两级：
  package = 有 `ComfyUI\\main.py` 且自带 python（`python\\python.exe` 或 `python_embeded\\python.exe`）
            → 可以整包导入（python / torch / 节点 / 模型 都能扫出来）
  source  = 只有 ComfyUI 源码、没有自带 python
            → 不能整包导入，只能「源码 + 引擎池里的引擎」拼环境（空白新建）
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

LAUNCHERS = (
    "绘世启动器.exe",
    "A启动器.exe",
    "启动器.exe",
    "run_nvidia_gpu.bat",
    "run_cpu.bat",
)

# 扫目录时直接跳过的名字：都不是 ComfyUI 包，进去纯浪费时间
SKIP_DIRS = {
    "$recycle.bin",
    "system volume information",
    "windows",
    "windows.old",
    "program files",
    "program files (x86)",
    "programdata",
    "appdata",
    "node_modules",
    "__pycache__",
    ".git",
    ".cache",
    ".venv",
    "venv",
    "site-packages",
    "recovery",
    "perflogs",
}


def _skip(name: str) -> bool:
    low = name.lower()
    return low in SKIP_DIRS or low.startswith(".")


def _is_package(d: Path) -> bool:
    return (d / "ComfyUI" / "main.py").is_file()


def _is_source(d: Path) -> bool:
    return (d / "main.py").is_file() and (d / "comfy").is_dir()


def _python(d: Path) -> dict:
    """只看文件名推断 python 版本，不执行——执行会拉起目标环境的进程，违反只读。"""
    for base in (d / "python", d / "python_embeded"):
        exe = base / "python.exe"
        if not exe.is_file():
            continue
        ver = ""
        for dll in sorted(base.glob("python3*.dll")):
            m = re.match(r"python(\d)(\d+)", dll.stem)
            if m:
                ver = f"{m.group(1)}.{m.group(2)}"
                break
        return {"exe": str(exe), "version": ver}
    return {"exe": None, "version": ""}


def _comfy_version(comfy: Path) -> str:
    f = comfy / "comfyui_version.py"
    if f.is_file():
        try:
            m = re.search(r"__version__\s*=\s*[\"']([^\"']+)", f.read_text(encoding="utf-8", errors="replace"))
            if m:
                return m.group(1)
        except OSError:
            pass
    return ""


def _commit(comfy: Path) -> str:
    """直接读 .git/HEAD，比 `git rev-parse` 快一个数量级，也不受 PATH 影响。"""
    head = comfy / ".git" / "HEAD"
    try:
        text = head.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if text.startswith("ref:"):
        ref = comfy / ".git" / text[4:].strip()
        try:
            return ref.read_text(encoding="utf-8", errors="replace").strip()[:7]
        except OSError:
            return ""
    return text[:7]


def _size(path: Path, budget: float = 2.5) -> tuple[int, bool]:
    """返回 (字节数, 是否因超时只算了一部分)。超大整合包不能无限等。"""
    if not path.is_dir():
        return 0, False
    start = time.time()
    total = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [x for x in dirs if not _skip(x)]
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
        if time.time() - start > budget:
            return total, True
    return total, False


def _nodes(comfy: Path) -> int:
    root = comfy / "custom_nodes"
    if not root.is_dir():
        return 0
    n = 0
    for e in os.scandir(root):
        if e.is_dir() and e.name != "__pycache__" and not e.name.startswith("."):
            n += 1
    return n


def _used_by(profiles_dir: Path) -> dict[str, list[str]]:
    """来源包路径 -> 已被哪些环境引用。用于列表里标「已有环境在用」。"""
    out: dict[str, list[str]] = {}
    if not profiles_dir.is_dir():
        return out
    for toml in profiles_dir.glob("*/profile.toml"):
        try:
            for line in toml.read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(r'\s*source_package\s*=\s*"(.+)"', line)
                if m:
                    key = m.group(1).replace("\\\\", "\\").replace("/", "\\").lower()
                    out.setdefault(key, []).append(toml.parent.name)
                    break
        except OSError:
            pass
    return out


def _describe(d: Path, comfy: Path, kind: str, used: dict[str, list[str]]) -> dict:
    py = _python(d)
    models_dir = comfy / "models"
    size, partial = _size(models_dir)
    try:
        mtime = time.strftime("%Y-%m-%d", time.localtime(d.stat().st_mtime))
    except OSError:
        mtime = ""
    key = str(d).replace("/", "\\").lower()
    return {
        "kind": kind,
        "root": str(d),
        "name": d.name,
        "comfy": str(comfy),
        "comfy_version": _comfy_version(comfy),
        "commit": _commit(comfy),
        "python": py["version"],
        "python_exe": py["exe"] or "",
        "nodes": _nodes(comfy),
        "models_gb": round(size / 1073741824, 1),
        "models_partial": partial,
        "launcher": next((n for n in LAUNCHERS if (d / n).exists()), ""),
        "mtime": mtime,
        "used_by": used.get(key, []),
    }


def scan_root(root: Path, profiles_dir: Path, depth: int = 2, limit: int = 80) -> dict:
    """在 root 下最多下潜 depth 层找包。找到包就不再往里走（避免把包内的 python 也当候选）。"""
    root = root.resolve()
    if not root.is_dir():
        raise SystemExit(f"扫描根目录不存在：{root}")
    used = _used_by(profiles_dir)
    started = time.time()
    items: list[dict] = []
    truncated = False

    def walk(d: Path, level: int) -> None:
        nonlocal truncated
        if len(items) >= limit:
            truncated = True
            return
        if _is_package(d):
            items.append(_describe(d, d / "ComfyUI", "package", used))
            return
        if _is_source(d):
            items.append(_describe(d, d, "source", used))
            return
        if level >= depth:
            return
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name.lower())
        except OSError:
            return
        for e in entries:
            if not e.is_dir(follow_symlinks=False) or _skip(e.name):
                continue
            walk(Path(e.path), level + 1)

    walk(root, 0)
    items.sort(key=lambda x: (x["kind"] != "package", x["name"].lower()))
    return {
        "root": str(root),
        "items": items,
        "took": round(time.time() - started, 2),
        "depth": depth,
        "truncated": truncated,
    }