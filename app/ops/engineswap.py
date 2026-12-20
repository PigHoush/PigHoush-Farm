"""环境换引擎：改清单里的 engine 指针，并判断依赖层（deps）要不要重建。

判据（这是本模块唯一的技术依据，别凭直觉加规则）：
deps 是 `uv pip install --target profiles\\<name>\\deps` 装出来的，uv 按「引擎 python 的
abi」挑轮子，落盘的扩展模块名带 cp312 / cp313 这种标签。

  · 换到同主次版本的 python（3.12.16 → 3.12.10）：纯 python 包照用，cp312 扩展照用 → 只改指针。
  · 换到不同主次版本（3.12 → 3.13）：deps 里每个 cp312 扩展 import 都会报
    「不是有效的 Win32 程序」→ deps 必须清空重装。

torch 的版本差不构成独立判据：torch / torchvision / torchaudio 都在引擎里，名字在
overlay 的 SHIELD 名单里被挡着，根本进不了 deps。换 torch 影响的是节点自己 import 的
算子，那归「依赖预览 → 装依赖」那条路，不在这里判。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import comfyver as _cv
from . import launch, nodedeps


def _abi(pyver: str) -> str:
    """'3.12.16' → '3.12'；取不到就原样（宁可判成不变，也不乱清目录）。"""
    parts = str(pyver or "").split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else str(pyver or "")


def _engine_meta(dirs: dict, eng_id: str) -> dict:
    if not eng_id:
        return {}
    f = dirs["engines"] / eng_id / "engine.json"
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _has_native(d: Path, depth: int) -> bool:
    """看这个顶层目录里有没有 .pyd/.so —— 只探两层，deps 可能几 GB，不能 rglob 到底。"""
    if depth <= 0:
        return False
    try:
        subs = list(d.iterdir())
    except OSError:
        return False
    for e in subs:
        if e.is_file() and e.suffix.lower() in (".pyd", ".so"):
            return True
    for e in subs:
        if e.is_dir() and _has_native(e, depth - 1):
            return True
    return False


def _deps_stat(deps: Path) -> dict:
    if not deps.exists():
        return {"exists": False, "pkgs": 0, "native": 0, "tops": 0}
    pkgs = native = tops = 0
    for d in deps.iterdir():
        if d.name.endswith(".dist-info"):
            pkgs += 1
            continue
        if not d.is_dir():
            continue
        tops += 1
        if _has_native(d, 2):
            native += 1
    return {"exists": True, "pkgs": pkgs, "native": native, "tops": tops}


def deps_of(dirs: dict, name: str) -> dict:
    """这个环境依赖层的规模（给界面显示「重建要清多少」用）。"""
    return _deps_stat(dirs["profiles"] / name / "deps")


def plan(cfg: dict, dirs: dict, name: str, target_id: str) -> dict:
    """换过去会怎样：只读，不动任何文件。"""
    pdir = dirs["profiles"] / name
    toml = pdir / "profile.toml"
    if not toml.exists():
        raise ValueError(f"没有这个环境：{name}")
    if not target_id:
        raise ValueError("要指定目标引擎")
    head = launch._read_toml_head(toml)
    cur = str(head.get("engine") or "").strip()
    if target_id == cur:
        raise ValueError(f"{name} 已经用这台引擎了：{cur}")
    if not (dirs["engines"] / target_id / "python" / "python.exe").exists():
        raise ValueError(f"引擎池里没有这台（或缺 python）：{target_id}")

    cmeta = _engine_meta(dirs, cur)
    tmeta = _engine_meta(dirs, target_id)
    py_now = str(cmeta.get("python") or "")
    py_new = str(tmeta.get("python") or "")
    abi_now, abi_new = _abi(py_now), _abi(py_new)
    abi_changed = bool(abi_now and abi_new and abi_now != abi_new)

    deps = _deps_stat(pdir / "deps")
    running = nodedeps.env_running(dirs, name)

    warn: list[str] = []
    if cur and not cmeta:
        warn.append(f"当前引擎 {cur} 在池里查不到 engine.json，python 版本未知，只能按目标引擎算")
    if tmeta.get("borrowed"):
        warn.append("目标引擎是借用型：它的 python 在别人目录里，这台引擎的版本由那边决定")
    if running:
        warn.append(f"环境正在跑（pid {running}）：换引擎必须先停")
    if abi_changed and deps["exists"] and deps["native"]:
        warn.append(f"依赖层里 {deps['native']} 个包带原生扩展（cp{abi_now.replace('.', '')}），"
                    f"换到 python {abi_new} 后全部失效，必须重建")
    if not cmeta and not py_now:
        warn.append("拿不到旧 python 版本，无法判断 abi 是否变化；按「同版本」处理，只改指针")

    action = "rebuild" if (abi_changed and deps["exists"]) else "pointer"
    return {
        "name": name,
        "current": cur,
        "target": target_id,
        "py_now": py_now,
        "py_new": py_new,
        "abi_now": abi_now,
        "abi_new": abi_new,
        "abi_changed": abi_changed,
        "torch_now": str(cmeta.get("torch") or ""),
        "torch_new": str(tmeta.get("torch") or ""),
        "cuda_new": str(tmeta.get("cuda") or ""),
        "borrowed": bool(tmeta.get("borrowed")),
        "running": running,
        "deps": deps,
        "action": action,
        "warn": warn,
    }


def apply(cfg: dict, dirs: dict, name: str, target_id: str, rebuild: bool = False,
          recycle=None) -> dict:
    """改指针（可选：顺手把旧 deps 送回收站）。重装不在这里做——调用方起后台 overlay。"""
    info = plan(cfg, dirs, name, target_id)
    if info["running"]:
        raise ValueError(f"{name} 正在跑（pid {info['running']}）：先停再换")

    toml = dirs["profiles"] / name / "profile.toml"
    raw = toml.read_text(encoding="utf-8")
    # 只替换顶部这一行，不整份重写：清单里的注释与段顺序都是环境的一部分
    new, n = re.subn(r'(?m)^engine\s*=\s*".*?"[ \t]*$', f'engine = "{target_id}"', raw, count=1)
    if n != 1:
        raise ValueError("清单里找不到 engine 这一行，拒绝盲改")
    toml.write_text(new, encoding="utf-8")

    recycled = None
    if rebuild:
        deps = dirs["profiles"] / name / "deps"
        if deps.exists():
            fn = recycle or _cv._recycle_dir
            ok, how = fn(deps)
            if not ok:
                # 指针已经改了，这里失败必须让调用方知道环境现在是裸的
                raise ValueError(f"指针已改，但清 deps 失败：{how}")
            recycled = how

    return {
        "ok": True,
        "name": name,
        "from": info["current"],
        "to": target_id,
        "action": info["action"],
        "abi_changed": info["abi_changed"],
        "need_rebuild": info["action"] == "rebuild" and not rebuild,
        "recycled": recycled,
    }