"""环境级依赖层（overlay）：引擎只背底座，工作流专属依赖按环境装。

为什么不装进引擎：引擎是**共享**的（音乐-ACE-Step 与 SUNO-测试 用同一个 py313 引擎）。
往引擎里装某个环境的依赖，等于顺手改了另一个环境的运行时——这条线永远不要跨。

overlay 的形状：`profiles\\<名>\\deps\\`，启动时前置到 PYTHONPATH。
PYTHONPATH 排在 site-packages 之前，所以同名包以 overlay 为准；环境之间互不可见。

两趟落地（为什么不是一趟）：
1. pypi 能装的：`uv pip install --target`，版本钉死、可复现、删目录即回滚。
2. pypi 装不上的（本地编译轮子，如 sageattention / triton_windows）：从源整合包的
   site-packages 复制「顶层包目录 + dist-info」。复制件记进 manifest，来源写清楚，
   换机重建时知道该去哪找——这类包不能靠 pypi 复现，是 overlay 唯一的脏区。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from . import engine as _engine
from . import paths as _paths

CHUNK = 30

# top_level.txt 里偶尔混进包外的杂物目录（sam2 就写了 `training`，那是仓库训练脚本，
# 不是可导入包）。复制到 overlay 根上会变成顶层模块，白白污染别的环境，这里挡掉。
BLOCK_TOPS = {"training", "test", "tests", "scripts", "examples", "tools", "docs"}

# 引擎的底座，overlay 一律不许碰。原因：`uv pip install --target` 不认引擎里已有什么，
# 只要某个包声明依赖 torch，就会从 pypi 拉来 **CPU 版 torch** 塞进 deps；
# 而 PYTHONPATH 又排在 site-packages 前面 —— 结果整个环境静默变 CPU 版（实测踩到：
# deps\torch 516 MB、torch.__version__ 变成 2.16.0+cpu，引擎里的 2.13.0+cu130 被盖住）。
SHIELD = ("torch", "torchvision", "torchaudio", "torchgen")


def _dists(pyexe: Path) -> dict[str, str]:
    code = (
        "import json,importlib.metadata as m\n"
        "d={}\n"
        "for dist in m.distributions():\n"
        "    try: d[(dist.metadata['Name'] or '').lower()]=dist.version\n"
        "    except Exception: pass\n"
        "print(json.dumps(d))\n"
    )
    out = subprocess.run(
        [str(pyexe), "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"},
    )
    try:
        return json.loads((out.stdout or "").strip().splitlines()[-1])
    except Exception:
        raise SystemExit(f"取包清单失败：{pyexe}\n{(out.stdout or '')[-400:]}{(out.stderr or '')[-400:]}")


def plan(source_py: Path, engine_py: Path) -> dict:
    src = _dists(source_py)
    eng = _dists(engine_py)
    missing = [{"name": n, "version": v} for n, v in sorted(src.items()) if n not in eng]
    drift = [
        {"name": n, "source": v, "engine": eng[n]}
        for n, v in sorted(src.items())
        if n in eng and v != eng[n]
    ]
    extra = [n for n in sorted(eng) if n not in src]
    return {
        "source_python": str(source_py),
        "engine_python": str(engine_py),
        "source_count": len(src),
        "engine_count": len(eng),
        "missing": missing,
        "drift": drift,
        "engine_only": extra,
    }


def _idx(env: dict) -> str:
    """本批安装该走哪个索引。

    env 是 `_engine._env_for_uv` 造的，里面的 `UV_INDEX_URL` 已经是 `config.net.pypi_index`
    （缺省 pypi 官方）。命令行的 `--index-url` 以前写死 pypi.org，换镜像时就漏了这几处；
    从 env 读可以保证两处永远一致。
    """
    return env.get("UV_INDEX_URL") or _paths.DEFAULT_PYPI


def _uv_install_target(uv: Path, pyexe: Path, target: Path, specs: list[str], log_file: Path, env: dict) -> tuple[list[str], list[str]]:
    """一批一批装进 --target；失败的退回逐个试，确认到底是哪几个装不上。"""
    ok: list[str] = []
    bad: list[str] = []
    target.mkdir(parents=True, exist_ok=True)
    for i in range(0, len(specs), CHUNK):
        batch = specs[i : i + CHUNK]
        cmd = [
            str(uv), "pip", "install",
            "--target", str(target),
            "--python", str(pyexe),
            "--index-url", _idx(env),
            "--link-mode", "copy",
            *batch,
        ]
        rc = _engine._run(cmd, log_file, env=env)
        if rc == 0:
            ok.extend(batch)
            continue
        for one in batch:
            cmd_one = [
                str(uv), "pip", "install",
                "--target", str(target),
                "--python", str(pyexe),
                "--index-url", _idx(env),
                "--link-mode", "copy",
                one,
            ]
            if _engine._run(cmd_one, log_file, env=env) == 0:
                ok.append(one)
            else:
                bad.append(one)
    return ok, bad


def _site_packages(pyexe: Path) -> Path:
    return Path(pyexe).parent / "Lib" / "site-packages"


def _dist_dirs(sp: Path, name: str) -> tuple[list[str], Path | None]:
    """按 dist 名找顶层包目录与 dist-info；顶层目录靠 top_level.txt，没有再猜。"""
    norm = name.lower().replace("-", "_")
    # 两边都归一成下划线再比：dist-info 目录名是 `absl_py-2.3.1.dist-info`，
    # 归一后是 `absl_py_2.3.1.dist_info`，前缀分隔符是下划线不是连字符（踩过：写成 norm+"-" 全部匹配为空）
    prefix = norm + "_"
    info = None
    for d in sp.glob("*.dist-info"):
        if d.name.lower().replace("-", "_").startswith(prefix):
            info = d
            break
    tops: list[str] = []
    if info:
        tl = info / "top_level.txt"
        if tl.exists():
            tops = [x.strip() for x in tl.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()]
        tops = [t for t in tops if t.lower() not in BLOCK_TOPS]
    if not tops:
        for cand in (name, name.replace("-", "_"), norm):
            if (sp / cand).is_dir():
                tops = [cand]
                break
    return tops, info


def _pin_pass(uv: Path, pyexe: Path, target: Path, specs: list[str], log_file: Path, env: dict) -> None:
    """最后一遍「只钉版本、不解析依赖」：把来源包钉的版本强压回去。

    为什么需要：分批 install 之间互相不认识，后一批的依赖可以把前一批装的包**升级掉**
    （实测：来源包 kornia 0.8.2，装完 deps 里成了 0.9.2，节点 `from kornia... import pad`
    直接炸）。`--no-deps` + 全量 spec 一遍压平，既不引新依赖也不改依赖树。
    """
    if not specs:
        return
    for i in range(0, len(specs), CHUNK):
        cmd = [
            str(uv), "pip", "install",
            "--target", str(target),
            "--python", str(pyexe),
            "--index-url", _idx(env),
            "--link-mode", "copy",
            "--no-deps",
            *specs[i : i + CHUNK],
        ]
        _engine._run(cmd, log_file, env=env)


def _shield_clean(deps: Path) -> list[str]:
    """把 shield 包（连同 nvidia-* 依赖）从 deps 里删掉，删了什么写进清单。"""
    killed: list[str] = []
    if not deps.exists():
        return killed
    for p in list(deps.iterdir()):
        low = p.name.lower()
        hit = any(low == s or low.startswith(s + "-") or low.startswith(s + "_") for s in SHIELD)
        if low.startswith("nvidia"):
            hit = True
        if hit:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)
            killed.append(p.name)
    return killed


def build(cfg: dict, dirs: dict, name: str, source_py: Path, engine_py: Path, dry_run: bool = False) -> dict:
    profile_dir = dirs["profiles"] / name
    deps = profile_dir / "deps"
    log_file = profile_dir / "state" / "overlay.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)

    p = plan(source_py, engine_py)
    print(f"源包 {p['source_count']} 包 / 引擎 {p['engine_count']} 包 / 差 {len(p['missing'])} 个")
    if dry_run:
        for row in p["missing"]:
            print(f"   {row['name']:<28} {row['version']}")
        return {"plan": p, "dry_run": True}

    uv = _engine.uv_bin(cfg)
    env = _engine._env_for_uv(cfg, deps, _paths.pypi_index(cfg))
    shielded = [r["name"] for r in p["missing"] if r["name"].lower() in SHIELD]
    specs = [
        f"{r['name']}=={r['version']}"
        for r in p["missing"]
        if r["name"].lower() not in SHIELD
    ]
    ok, bad = _uv_install_target(uv, engine_py, deps, specs, log_file, env)
    if not dry_run:
        # 装完再钉一遍：分批之间会互相升级（kornia 0.8.2 被升到 0.9.2 就是这么来的）
        # 顺带把「引擎里有但版本不同」的包也按来源包钉进 overlay ——
        # 漂移不能一律让引擎赢：kornia 0.8.2 -> 0.9.2 就让节点的 `import pad` 直接崩。
        drift_pins = [
            f"{d['name']}=={d['source']}"
            for d in p["drift"]
            if d["name"].lower() not in SHIELD
        ]
        _pin_pass(uv, engine_py, deps, specs + drift_pins, log_file, env)
    # 装完立刻清 shield：别的包可能顺手把 CPU torch 拖进来（必须清，不清就静默变 CPU）
    killed = _shield_clean(deps)

    # pypi 装不上的，从源包 site-packages 复制（本地编译轮子唯一的来源）
    sp = _site_packages(source_py)
    copied: list[dict] = []
    still_missing: list[str] = []
    for spec in bad:
        nm = spec.split("==")[0]
        tops, info = _dist_dirs(sp, nm)
        if not info:
            still_missing.append(spec)
            continue
        for top in tops:
            src = sp / top
            if src.is_dir():
                dst = deps / top
                if dst.exists():
                    shutil.rmtree(dst, ignore_errors=True)
                shutil.copytree(src, dst)
        dst_info = deps / info.name
        if dst_info.exists():
            shutil.rmtree(dst_info, ignore_errors=True)
        shutil.copytree(info, dst_info)
        copied.append({"spec": spec, "tops": tops, "from": str(sp)})

    manifest = {
        "profile": name,
        "engine_python": str(engine_py),
        "source_python": str(source_py),
        "built": datetime.now().isoformat(timespec="seconds"),
        "pypi_installed": ok,
        "shielded": shielded,
        "shield_killed": killed,
        "copied_from_package": copied,
        "unresolved": still_missing,
        "drift": p["drift"],
        "size_gb": round(_engine.size_gb(deps), 2) if deps.exists() else 0,
    }
    (deps / "overlay.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"pypi 装成 {len(ok)} 个；从源包复制 {len(copied)} 个；仍未解决 {len(still_missing)} 个")
    if shielded or killed:
        print(f"   底座隔离：清单内 {len(shielded)} 个归引擎（{', '.join(shielded) or '无'}）；deps 里清掉 {len(killed)} 项")
    for row in copied:
        print(f"   复制 {row['spec']}  ->  {', '.join(row['tops']) or '(仅 dist-info)'}")
    if still_missing:
        print("   未解决：" + " ".join(still_missing))
    print(f"overlay 体积 {manifest['size_gb']} GB  ->  {deps}")
    _paths.log(cfg, f"overlay build {name}: pypi={len(ok)} copy={len(copied)} bad={len(still_missing)} size={manifest['size_gb']}GB")
    return manifest


def verify(profile_dir: Path, engine_py: Path, mods: list[str]) -> dict:
    """用 overlay 的 PYTHONPATH 做 import 冒烟：不初始化 CUDA、只验「找得到且能导入」。"""
    deps = profile_dir / "deps"
    code = (
        "import importlib,json,sys\n"
        "mods=json.loads(sys.argv[1])\n"
        "out={}\n"
        "for m in mods:\n"
        "    try:\n"
        "        mod=importlib.import_module(m)\n"
        "        out[m]='OK ' + (getattr(mod,'__version__','') or '')\n"
        "    except Exception as e:\n"
        "        out[m]='FAIL ' + type(e).__name__ + ': ' + str(e)[:120]\n"
        "print(json.dumps(out, ensure_ascii=False))\n"
    )
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
    env["PYTHONPATH"] = str(deps)
    res = subprocess.run(
        [str(engine_py), "-c", code, json.dumps(mods)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    try:
        return json.loads((res.stdout or "").strip().splitlines()[-1])
    except Exception:
        return {"_raw": (res.stdout or "")[-600:] + (res.stderr or "")[-600:]}