"""引擎自建：用 uv 装一份独立 CPython + 钉死版本的 torch 栈，落成 <engines>/<id>/python/python.exe。

为什么必须是这个形状：`launch.py` 只认 `<引擎>/python/python.exe`，借用引擎也长这样。
自建引擎照同一形状落地，下游（物化、启动、预检）一行都不用改。

- borrowed=true  ：python/ 是指向别人整合包的 junction，原包升级就跟着变，不可信。
- borrowed=false ：python/ 是本 Farm 自建的可搬迁 CPython，版本由 engine.json 钉死。

做法要点（都踩过）：
- python 运行时用 `uv python install -i <staging> --no-bin` 装进引擎目录内部，
  不用 uv 全局目录，否则「整个引擎目录拷走」就只剩个空壳。
- torch 从 pytorch 专用索引装（cu130/cu129 的本地版本号 `+cu130` 只有那个索引有），
  但同时要 `--extra-index-url pypi` 才能拿到 numpy/typing-extensions 这类依赖；
  两源并用必须 `--index-strategy unsafe-best-match`，否则 uv 只会用第一个源。
- ComfyUI 的 requirements.txt 里带 `torch/torchvision/torchaudio` 裸名，直接喂给 uv
  会把刚装好的 cu130 版换成 pypi 的 CPU 版。**必须先过滤掉这三行再装。**
- `--link-mode copy`：缓存盘与引擎目录可能不同卷，hardlink 会失败；copy 慢一点但不会中途炸。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

TORCH_LINE = ("torch", "torchvision", "torchaudio", "torchsde")


# ── 中止写侧任务 ───────────────────────────────────────────────────────────
# 装依赖 / 物化 / 装节点依赖全是「后台线程 + uv 子进程」。线程本身没法从外面强杀，
# 所以中止要分两刀，缺一刀都会变成「点了中止还在转圈」：
#   1) 杀掉正在跑的 uv 进程树 —— 让当前那个包立刻停下，不必等到联网重试三次超时；
#   2) 给这个环境打一个中止标记 —— `_uv_install` 是「一批失败就逐包重试」的循环，
#      只杀进程的话循环会拿 rc!=0 当普通失败，接着装下一个包，一装一晚上。
# `_run` 每开一条命令前先看标记，命中就直接返回 -1，循环几轮内自然收口。
_LIVE: dict[str, subprocess.Popen] = {}   # log_file 字符串 -> 正在跑的进程
_KILL: set[str] = set()                   # 环境名（小写），已请求中止


def job_env(log_file) -> str:
    """从日志路径嗅出所属环境：.../profiles/<名>/state/xxx.log → <名>。"""
    parts = Path(log_file).parts
    for i, seg in enumerate(parts):
        if seg.lower() == "profiles" and i + 1 < len(parts):
            return parts[i + 1]
    return ""


def _kill_tree(pid: int) -> None:
    """连子孙一起杀：uv 会再起子进程做实际下载，只杀父进程会留下孤儿继续跑。"""
    try:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                       capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        pass


def request_stop(env_name: str) -> list[int]:
    """请求中止某环境的写侧任务，返回被杀掉的 pid 列表。"""
    key = (env_name or "").strip().lower()
    if not key:
        return []
    _KILL.add(key)
    killed: list[int] = []
    for lf, proc in list(_LIVE.items()):
        if job_env(lf).lower() != key:
            continue
        try:
            if proc.poll() is None:
                _kill_tree(proc.pid)
                killed.append(proc.pid)
        except OSError:
            pass
    return killed


def clear_stop(env_name: str) -> None:
    """新任务开跑前清掉中止标记，否则这个环境以后每次装包都会立刻退出。"""
    _KILL.discard((env_name or "").strip().lower())


def stopping(log_file) -> bool:
    return job_env(log_file).lower() in _KILL


def _uv_candidates(cfg: dict) -> list[Path]:
    """uv 的可能位置，按优先级：配置指定 → 工具根 tools/bin → PATH 上的 uv。"""
    from .paths import expand

    raw = (cfg.get("runtime") or {}).get("uv") or ""
    cands = []
    if raw:
        cands.append(Path(expand(raw, cfg)))
    cands.append(Path(expand("<ROOT>/tools/bin/uv.exe", cfg)))
    which = shutil.which("uv")
    if which:
        cands.append(Path(which))
    return cands


def uv_missing(cfg: dict) -> str:
    """uv 不可用时返回一句人话，可用返回空串。

    和 uv_bin 共用同一套候选顺序，但**不抛 SystemExit**：HTTP 接口要在用户点下
    「开始装」的当下就告诉他缺什么，而 SystemExit 在请求线程里抛出去会直接打断连接，
    前端拿到的是「网络错误」而不是一句提示。
    """
    cands = _uv_candidates(cfg)
    for p in cands:
        if p.exists():
            return ""
    return f"找不到 uv：{cands[0]}（把 uv.exe 放 tools\\bin\\，或改 config.json 的 runtime.uv）"


def uv_bin(cfg: dict) -> Path:
    """uv 的位置：配置写 token（<ROOT>/tools/bin/uv.exe），便携包里跟着目录走。"""
    cands = _uv_candidates(cfg)
    for p in cands:
        if p.exists():
            return p
    raise SystemExit(uv_missing(cfg))


def _base_version(v: str) -> str:
    """去掉 PEP 440 本地版本段（+cu130）：uv 钉版本不能带它，索引会自己给对的那个。"""
    return str(v).split("+")[0].strip()


def _run(cmd: list[str], log_file: Path, cwd: Path | None = None, env: dict | None = None) -> int:
    """跑一条命令，输出原样追加到引擎自己的 install.log，屏幕上只回显最后几行。

    env 必须传：本机环境变量里有 `UV_DEFAULT_INDEX=镜像`、`PIP_INDEX_URL=镜像`，
    不覆盖的话 uv 会绕开命令行给的 --index-url 去镜像抓包——torch 就是这么被抓成 CPU 版的。
    """
    log_file.parent.mkdir(parents=True, exist_ok=True)
    tail: list[str] = []
    with open(log_file, "a", encoding="utf-8", errors="replace") as f:
        # 已请求中止：不再起新命令，直接告诉调用方失败（rc=-1），让上层循环尽快收口。
        if stopping(log_file):
            f.write("\n$ (已中止：用户点了「中止任务」，跳过这条命令)\n")
            f.flush()
            return -1
        f.write(f"\n$ {' '.join(cmd)}\n")
        f.flush()
        # 流式而不是 subprocess.run：一个 requirements 要装三五分钟，整段缓冲意味着
        # 界面上只能看到「正在装」三个字干等；逐行写文件后，跟随线程能报「装到哪一个包」。
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        _LIVE[str(log_file)] = proc   # 登记：/api/job/stop 靠它找到要杀的进程
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    f.write(line)
                    f.flush()
                    tail.append(line)
                    if len(tail) > 4:
                        tail.pop(0)
        finally:
            proc.wait()
            _LIVE.pop(str(log_file), None)
        rc = proc.returncode
    for ln in [x for x in tail if x.strip()]:
        print("   " + ln.strip())
    return rc


def _env_for_uv(cfg: dict, staging: Path, default_index: str) -> dict:
    env = dict(os.environ)
    # uv 的缓存目录必须挪出 C 盘默认位置：`%LOCALAPPDATA%\uv\cache` 被本机安全软件挡住 rename，
    # uv 会打「damaged cache / access denied (os error 5)」并无限重试 —— 表现就是「下载零进度、也不报错」。
    from .paths import cfg_path

    # cfg_path(cfg, *keys) —— keys 一个都不给时它会原样返回 cfg 本身（dict），
    # 拼进路径就是 `{'_readme': [...], 'app': {...}}/cache/uv`，uv 直接报
    # 「文件名、目录名或卷标语法不正确 (os error 123)」。必须把键路径写全。
    if cfg.get("cache_dir"):
        cache_dir = cfg_path(cfg, "cache_dir") / "uv"
    else:
        cache_dir = cfg_path(cfg, "paths", "cache", default="<DATA>/cache") / "uv"
    cache_dir.mkdir(parents=True, exist_ok=True)
    env["UV_CACHE_DIR"] = cache_dir.as_posix()
    env["UV_LINK_MODE"] = "copy"
    env["UV_NO_CONFIG"] = "1"
    # 这两个必须显式压掉：本机全局设了 `UV_DEFAULT_INDEX` / `PIP_INDEX_URL` 指向国内镜像，
    # 镜像的 torch 是 CPU 轮子。不压掉，--index-url 会被镜像顶掉（实测装出 2.13.0+cpu）。
    env["UV_DEFAULT_INDEX"] = default_index
    env["UV_INDEX_URL"] = default_index
    env.pop("PIP_INDEX_URL", None)
    env.pop("UV_EXTRA_INDEX_URL", None)
    # 引擎目录内的 python 安装位：只在 build 时短暂使用，最终会被搬进引擎
    env["UV_PYTHON_INSTALL_DIR"] = str(staging / "_py")
    # 代理：config.net.proxy 是「本工具自己的请求」的唯一开关，git（comfyver / packpin）、
    # urllib（fetch / repo / dlq / wfpacks）都显式读它，只有 uv 这条路原来漏了 ——
    # 结果是填了代理也白填：git 能拉、模型能下，偏偏装 torch 的 3 GB 轮子不按这个设置走，
    # 而是继承 Farm 进程启动时的系统环境。新机第一关（建一台引擎）就卡在这。
    # 留空时不注入任何东西，现在能直连的机器行为一字不变。
    px = str((cfg.get("net") or {}).get("proxy") or "").strip()
    if px:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[k] = px
        # 本地服务不该被代理：本机踩过「设了 HTTP_PROXY 之后请求 127.0.0.1 被拦成 502」。
        env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    return env


def filter_requirements(src: Path, dst: Path) -> int:
    """拷一份 ComfyUI requirements，剔掉 torch 三件套与 torchsde（torchsde 归引擎装）。"""
    kept = 0
    lines_out: list[str] = []
    for raw in src.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name = line.split("==")[0].split(">=")[0].split("<")[0].split("[")[0].strip().lower()
        if name in TORCH_LINE:
            continue
        lines_out.append(line)
        kept += 1
    dst.write_text("\n".join(lines_out) + "\n", encoding="utf-8")
    return kept


def build(
    cfg: dict,
    dirs: dict,
    eng_id: str,
    python_version: str,
    torch_version: str,
    torchvision_version: str,
    torchaudio_version: str,
    torch_index: str,
    requirements_from: Path | None,
    extra: list[str] | None = None,
    keep_staging: bool = False,
    torch_wheels: Path | None = None,
    on_step=None,
) -> Path:
    """在 <engines>/.build-<id> 里把引擎从头装好；不改动已存在的同名引擎。

    返回 staging 路径。验收通过后再调 activate() 换上去。
    """
    uv = uv_bin(cfg)
    staging = dirs["engines"] / f".build-{eng_id}"
    log_file = staging / "install.log"

    # 普通 Python 包的索引（numpy / pillow / ComfyUI 基础依赖 / 额外依赖）统一走 config.net.pypi_index，
    # 缺省是 pypi 官方。torch 三件套不在这里：它下面单独用 torch_index 装。
    from .paths import pypi_index

    env_py = _env_for_uv(cfg, staging, pypi_index(cfg))
    env_torch = _env_for_uv(cfg, staging, torch_index)
    def step(msg: str) -> None:
        # 装一台引擎要好几分钟，界面得看得见走到哪一步：每步都往回调里塞一行
        print(f"[engine] {msg}", flush=True)
        if on_step:
            try:
                on_step(msg)
            except Exception:  # noqa: BLE001 — 回调只是显示，坏了不能拖累安装
                pass

    # 0. 复用已有的 CPython（重建时别再把 21MB 运行时下一遍，走代理时它要 4 分钟）
    reuse_py = (staging / "python" / "python.exe").exists()
    if not reuse_py and staging.exists():
        shutil.rmtree(staging, ignore_errors=True)

    # 1. 独立 CPython
    if reuse_py:
        step(f"复用已有 CPython：{staging / 'python' / 'python.exe'}")
    else:
        step(f"装 CPython {python_version} -> {staging}")
        staging.mkdir(parents=True, exist_ok=True)
        rc = _run([str(uv), "python", "install", python_version, "--install-dir", str(staging / "_py"), "--no-bin"], log_file, env=env_py)
        if rc != 0:
            raise SystemExit(f"uv python install 失败（见 {log_file}）")
        py_root = staging / "_py"
        # uv 会在安装目录里同时放「精确版本」目录和「次版本别名」目录（cpython-3.13-…），
        # 还带 .lock / .temp / .gitignore。要的是带三个数字的那个，别把别名当解释器。
        cand = [p for p in py_root.iterdir() if p.is_dir() and re.match(r"^cpython-\d+\.\d+\.\d+", p.name)]
        if len(cand) != 1:
            raise SystemExit(f"期望一个 cpython-x.y.z 目录，实际 {[p.name for p in py_root.iterdir()]}")
        cand[0].rename(staging / "python")
        _clear_dir(py_root, keep={"python"})
    pyexe = staging / "python" / "python.exe"
    if not pyexe.exists():
        raise SystemExit(f"python.exe 不在预期位置：{pyexe}")
    step(f"CPython 就位：{pyexe}")

    # 2. torch 栈
    # 两条铁律，都是实测撞出来的：
    # a) uv 不认 `==2.13.0+cu130` 这种带本地版本号的钉法（索引元数据里 version 不带 +cu130，
    #    本地版本只体现在轮子文件名上），会直接判「没有这个版本」。钉基础号即可。
    # b) **绝不能把 pypi 当 extra-index 跟 torch 索引一起解**：两源都是 2.13.0，
    #    unsafe-best-match 会挑 pypi 那个 CPU 轮子，装完 `torch.version.cuda` 是 None，
    #    界面上一切正常、跑图才知道是 CPU 版。正确做法：先只从 torch 索引 `--no-deps` 装三个轮子，
    #    再单独从 pypi 补它们的运行时依赖。
    specs = [
        f"torch=={_base_version(torch_version)}",
        f"torchvision=={_base_version(torchvision_version)}",
        f"torchaudio=={_base_version(torchaudio_version)}",
    ]
    # 重建时先把旧的三件套卸掉，否则 uv 认为同版本已满足、留在 CPU 版上不动
    # （卸载同样要 --break-system-packages，uv 管的解释器不给写，也不给卸）
    _run(
        [
            str(uv), "pip", "uninstall", "--python", str(pyexe),
            "--break-system-packages",
            *[s.split("==")[0] for s in specs],
        ],
        log_file,
        env=env_py,
    )
    step("装 torch 栈（仅 torch 索引 + --no-deps）：" + " ".join(specs))
    if torch_wheels and torch_wheels.is_dir() and any(torch_wheels.glob("*.whl")):
        # 离线直装：uv 走 HTTPS 拉 download.pytorch.org 的 3 GB 轮子时会在 TUN/代理下静默卡死
        # （连接建立、缓存零增长、CPU 几乎不动）。轮子先用 curl 落到本地，这里只从本地目录装。
        step(f"改用本地轮子目录（不联网）：{torch_wheels}")
        torch_cmd = [
            str(uv), "pip", "install",
            "--python", str(pyexe),
            "--no-index",
            "--find-links", str(torch_wheels),
            "--no-deps",
            "--link-mode", "copy",
            "--break-system-packages",
            *specs,
        ]
    else:
        torch_cmd = [
            str(uv), "pip", "install",
            "--python", str(pyexe),
            "--index-url", torch_index,
            "--no-deps",
            "--link-mode", "copy",
            "--break-system-packages",
            *specs,
        ]
    rc = _run(torch_cmd, log_file, env=env_torch)
    if rc != 0:
        raise SystemExit(f"torch 安装失败（见 {log_file}）")

    # 2b. torch 自己的运行时依赖（--no-deps 跳过的部分），从 pypi 补，别碰 torch
    # numpy + pillow 必须在这里：torchvision import 时先 `import numpy`、再 `from PIL import Image`，
    # 不带 requirements_from 建的引擎只有 torch 三件套，少了这两个 `import torchvision` 直接 ModuleNotFound。
    # 实测顺序：缺 numpy → 补上 → 缺 PIL。这两个也正好是 ComfyUI 的必备依赖，不会白装。
    torch_deps = ["filelock", "sympy", "networkx", "jinja2", "fsspec", "typing-extensions",
                  "setuptools", "numpy", "pillow"]
    step("补 torch 依赖：" + ", ".join(torch_deps))
    rc = _run(
        [
            str(uv), "pip", "install",
            "--python", str(pyexe),
            "--index-url", pypi_index(cfg),
            "--link-mode", "copy",
            "--break-system-packages",
            *torch_deps,
        ],
        log_file,
        env=env_py,
    )
    if rc != 0:
        raise SystemExit(f"torch 依赖安装失败（见 {log_file}）")

    # 3. ComfyUI 基础依赖（过滤后的副本随引擎一起留档）
    base_req = staging / "requirements-base.txt"
    if requirements_from and Path(requirements_from).exists():
        n = filter_requirements(Path(requirements_from), base_req)
        step(f"装 ComfyUI 基础依赖 {n} 条（已剔除 torch 三件套）")
        rc = _run(
            [
                str(uv), "pip", "install",
                "--python", str(pyexe),
                "--index-url", pypi_index(cfg),
                "--link-mode", "copy",
                "--break-system-packages",
                "-r", str(base_req),
            ],
            log_file,
            env=env_py,
        )
        if rc != 0:
            raise SystemExit(f"基础依赖安装失败（见 {log_file}）")
    if extra:
        step(f"装额外依赖：{', '.join(extra)}")
        rc = _run(
            [
                str(uv), "pip", "install",
                "--python", str(pyexe),
                "--index-url", pypi_index(cfg),
                "--link-mode", "copy",
                "--break-system-packages",
                *extra,
            ],
            log_file,
            env=env_py,
        )
        if rc != 0:
            raise SystemExit(f"额外依赖安装失败（见 {log_file}）")

    # 4. 记录事实：装完再问解释器自己，不信我们写的版本号
    facts = probe(pyexe)
    if not facts.get("cuda"):
        # 静默装到 CPU 版是这套流程最贵的坑：界面全绿、跑图才发现没卡。宁可这里直接失败。
        raise SystemExit(
            f"torch 装成了 CPU 版（torch={facts.get('torch')} cuda={facts.get('cuda')}），"
            f"不切换。查 {log_file} 里 torch 的下载来源。"
        )
    meta = {
        "id": eng_id,
        "borrowed": False,
        "python_dir": str(staging / "python"),
        "exe": str(pyexe),
        "python": facts.get("python"),
        "torch": facts.get("torch"),
        "torchvision": facts.get("torchvision"),
        "torchaudio": facts.get("torchaudio"),
        "cuda": facts.get("cuda"),
        "torch_index": torch_index,
        "torch_wheels": str(torch_wheels) if torch_wheels else None,
        "base_requirements": str(requirements_from) if requirements_from else None,
        "extra": extra or [],
        "uv": _uv_version(cfg),
        "packages": facts.get("packages", 0),
        "note": "uv 自建引擎；python 与依赖都在本目录内，可整目录拷走。",
        "created": datetime.now().isoformat(timespec="seconds"),
    }
    (staging / "engine.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    step(f"事实登记：python {meta['python']} / torch {meta['torch']} / cuda {meta['cuda']} / {meta['packages']} 个包")

    if not keep_staging:
        step(f"停在 staging，未切换：{staging}")
    return staging


def _clear_dir(root: Path, keep: set[str] | None = None) -> None:
    """清掉 uv 安装目录里剩下的别名 junction / 锁文件。junction 只能 unlink，不能 rmtree。"""
    keep = keep or set()
    for child in list(root.iterdir()):
        if child.name in keep:
            continue
        try:
            if child.is_dir() and not child.is_symlink():
                if os.name == "nt" and (child.stat().st_file_attributes & 0x400):
                    os.rmdir(child)  # 目录 junction
                else:
                    shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        root.rmdir()
    except OSError:
        pass


def probe(pyexe: Path) -> dict:
    """问解释器要事实：版本、CUDA 编译版本、包数量。不初始化 CUDA 上下文，不占显存。"""
    code = (
        "import json,sys,importlib.metadata as m\n"
        "d={'python':sys.version.split()[0],'cuda':None,'torch':None,'torchvision':None,'torchaudio':None}\n"
        "try:\n"
        "    import torch\n"
        "    d['torch']=torch.__version__; d['cuda']=torch.version.cuda\n"
        "except Exception as e:\n"
        "    d['torch']='IMPORT FAILED: %s' % e\n"
        "for n,k in (('torchvision','torchvision'),('torchaudio','torchaudio')):\n"
        "    try: d[k]=m.version(n)\n"
        "    except Exception: pass\n"
        "d['packages']=len(list(m.distributions()))\n"
        "print(json.dumps(d))\n"
    )
    proc = subprocess.run(
        [str(pyexe), "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"},
    )
    out = (proc.stdout or "").strip()
    try:
        return json.loads(out.splitlines()[-1])
    except Exception:
        return {"raw": out, "torch": "PROBE FAILED"}


def _uv_version(cfg: dict) -> str:
    try:
        p = subprocess.run([str(uv_bin(cfg)), "--version"], capture_output=True, text=True, timeout=30)
        return (p.stdout or "").strip()
    except Exception:
        return "unknown"


def activate(cfg: dict, dirs: dict, eng_id: str, staging: Path | None = None) -> dict:
    """把 staging 换到正式位置。旧引擎不删，改名留作回退（<id>@borrowed-<时间>）。"""
    staging = staging or dirs["engines"] / f".build-{eng_id}"
    if not (staging / "engine.json").exists():
        raise SystemExit(f"staging 里没有 engine.json，先 build：{staging}")
    target = dirs["engines"] / eng_id
    moved = None
    if target.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = dirs["engines"] / f"{eng_id}@old-{stamp}"
        target.rename(backup)
        moved = str(backup)
    staging.rename(target)
    meta = json.loads((target / "engine.json").read_text(encoding="utf-8"))
    meta["python_dir"] = str(target / "python")
    meta["exe"] = str(target / "python" / "python.exe")
    meta["activated"] = datetime.now().isoformat(timespec="seconds")
    if moved:
        meta["replaced"] = moved
    (target / "engine.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def size_gb(path: Path) -> float:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.stat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return round(total / (1024 ** 3), 2)


def listing(dirs: dict) -> list[dict]:
    rows = []
    for meta_path in sorted(dirs["engines"].glob("*/engine.json")):
        # `@old-<时间>` / `@native-<时间>` 是切换时留的回退副本，不是独立引擎，别混进池子
        if "@" in meta_path.parent.name:
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        eng = meta_path.parent
        exe = Path(meta.get("exe") or (eng / "python" / "python.exe"))
        rows.append(
            {
                "id": meta.get("id") or eng.name,
                "borrowed": bool(meta.get("borrowed")),
                "python": meta.get("python"),
                "torch": meta.get("torch"),
                "cuda": meta.get("cuda"),
                "exe_ok": exe.exists(),
                "size_gb": size_gb(eng),
                "from": meta.get("python_dir"),
            }
        )
    return rows