"""把 ComfyUI 自身的基础依赖装进某个环境的依赖层（`profiles\\<名>\\deps`）。

**为什么要有这一层**：引擎只背 torch 底座和通用工具；`yaml` / `aiohttp` / `torchsde`
这些属于「这个环境跑的那份源码」，不属于引擎。空白新建的环境没有来源包，物化只负责抄
目录不装包，于是 `main.py` 第一屏就 `ModuleNotFoundError`（实测：先缺 yaml，补完再撞
torchsde，两轮才起来）。

**为什么装 deps 不装引擎**：一台引擎会挂多个环境，各环境的 ComfyUI 版本不同、
requirements 也不同，往引擎里装等于顺手改了别的环境的运行时（同 `nodedeps` 开头那段）。

**与 nodedeps 的关系**：同一套安全规则，入口不同——nodedeps 是「用户点名的某个节点」，
这里是「这份 ComfyUI 源码自己的 requirements.txt」。两条都写 `deps/overlay.json`，
所以读改写，谁后写都不能把对方那段冲掉。

**与 filter_requirements 的关系**：`engine.filter_requirements` 给建引擎用，会剃掉
torch 三件套**和 torchsde**（建引擎时装 torchsde 会把 pypi 的 CPU torch 拽回来）。
所以引擎里没有 torchsde 是正常的，补齐的责任在这一层：`_shielded` 不挡 torchsde。
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

from . import engine as _engine
from . import nodedeps as _nodedeps
from . import overlay as _overlay

# 装完拿这几个包验一遍：ComfyUI 起不来时最先崩的就是它们
PROBE = "import yaml, torchsde, aiohttp, torch; print(torch.__version__, torch.cuda.is_available())"


def req_file(dirs: dict, name: str) -> Path:
    """这份环境跑的 ComfyUI 源码的 requirements.txt。

    优先信 `state/materialize.json` 记的 worktree（物化时写死的），退回 `sources\\wt\\<commit>`
    —— 清单里的 comfyui 字段是 commit 短号，与 worktree 目录名同源。
    """
    prof = dirs["profiles"] / name
    mat = prof / "state" / "materialize.json"
    if mat.exists():
        try:
            doc = json.loads(mat.read_text(encoding="utf-8"))
            sw = str(doc.get("source_worktree") or "").strip()
            if sw and (Path(sw) / "requirements.txt").is_file():
                return Path(sw) / "requirements.txt"
        except (json.JSONDecodeError, OSError):
            pass
    from . import launch as _launch  # 循环引用：launch 也会 import 本模块做启动前探测

    head = _launch._read_toml_head(prof / "profile.toml")
    commit = str(head.get("comfyui") or "").strip()
    if commit:
        cand = dirs["sources"] / "wt" / commit / "requirements.txt"
        if cand.is_file():
            return cand
    raise SystemExit(
        "找不到这个环境的 ComfyUI 源码（先物化一次）："
        f"{prof / 'state' / 'materialize.json'}"
    )


def status(dirs: dict, name: str) -> dict:
    """只读：界面用来显示「装过没有、装成什么样」。"""
    f = dirs["profiles"] / name / "state" / "basedeps.json"
    if not f.exists():
        return {"status": "idle"}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"status": "idle"}


def verify(dirs: dict, name: str, eng_py: Path, deps: Path) -> dict:
    """在 PYTHONPATH 前置 deps 的前提下试导入，顺带报 torch 是哪一份。

    这一步不能省：装完不看一眼，就可能出现「包都装上了、torch 却被 deps 里那份盖掉」，
    环境照常起来只是变成 CPU 推理，一声不响。
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = str(deps) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        p = subprocess.run(
            [str(eng_py), "-c", PROBE],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=180,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "msg": f"{type(exc).__name__}: {exc}"}
    out = (p.stdout or "").strip()
    if p.returncode != 0:
        tail = [ln for ln in (p.stderr or "").strip().splitlines() if ln.strip()][-3:]
        return {"ok": False, "msg": "；".join(tail) or f"退出码 {p.returncode}"}
    bits = out.split()
    return {
        "ok": True,
        "torch": bits[0] if bits else "",
        "cuda": (bits[1].lower() == "true") if len(bits) > 1 else False,
    }


def install(cfg: dict, dirs: dict, name: str) -> dict:
    """把这份源码的 requirements 装进本环境 deps，装完做一次导入体检。"""
    pid = _nodedeps.env_running(dirs, name)
    if pid:
        raise SystemExit(f"环境正在运行（pid {pid}），先停再装：装到一半被读到就是半残状态")

    req = req_file(dirs, name)
    prof = dirs["profiles"] / name
    deps = prof / "deps"
    state = prof / "state"
    state.mkdir(parents=True, exist_ok=True)
    log_file = state / "basedeps.log"
    out_json = state / "basedeps.json"

    parsed = _nodedeps.parse(req.read_text(encoding="utf-8", errors="replace"))
    shielded = [s for s in parsed["specs"] if _nodedeps._shielded(s)]
    todo = [s for s in parsed["specs"] if not _nodedeps._shielded(s)]
    if not todo:
        raise SystemExit(f"这份 requirements 里没有可装的包：{req}")

    eng_py = _nodedeps.engine_python(dirs, name)
    uv = _engine.uv_bin(cfg)  # 抛 SystemExit 是可接受的：调用方在后台线程里 catch
    env = _engine._env_for_uv(cfg, deps, "https://pypi.org/simple")

    constraints = state / "engine-constraints.txt"
    try:
        n_cons = _nodedeps._write_constraints(eng_py, constraints)
    except SystemExit:
        n_cons = 0

    ok, bad, escaped = _nodedeps._uv_install(uv, eng_py, deps, todo, log_file, env, constraints)
    if ok:
        # 钉版本回压：requirements 写 `foo==1.2`，解析依赖时可能被升到 1.3
        _overlay._pin_pass(uv, eng_py, deps, ok, log_file, env)
    killed = _overlay._shield_clean(deps)

    doc = {
        "status": "done" if len(bad) == 0 else ("partial" if ok else "error"),
        "at": datetime.now().isoformat(timespec="seconds"),
        "worktree": str(req.parent),
        "engine": str(eng_py.parent.parent.name),
        "deps": str(deps),
        "constraints": n_cons,
        "specs": len(parsed["specs"]),
        "installed": len(ok),
        "failed": bad,
        "escaped": escaped,
        "skipped": parsed["skipped"],
        "shielded": shielded,
        "killed": killed,
        "shadow": _nodedeps._shadow(eng_py, deps),
        "verify": verify(dirs, name, eng_py, deps),
    }
    out_json.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return doc