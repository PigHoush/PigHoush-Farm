"""启停：按清单拉起 ComfyUI，日志与 pid 落在 profile 的 state 里。

不碰被借用的引擎目录：`-B` + `PYTHONDONTWRITEBYTECODE=1` 保证不往引擎里写 .pyc。
HF 下载缓存按环境分开，避免两个环境争同一份缓存。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

DETACHED = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP


def _read_toml_head(toml_path: Path) -> dict:
    out: dict[str, str] = {}
    for line in toml_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("["):
            continue
        if "=" not in s:
            continue
        k, _, v = s.partition("=")
        out[k.strip()] = v.strip().strip('"')
    return out


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    """这个端口现在能不能被我们监听。

    别用 bind 来判断。Windows 的 SO_REUSEADDR 不是 Linux 那个意思——它允许绑到
    一个已经有人 LISTEN 的端口上，所以「bind 成功 = 空闲」在 Windows 根本不成立。
    原来这里带着 SO_REUSEADDR 做 bind，实测另一个进程占着 8190 时照样返回 True，
    等于这项检查从来没生效过（端口预检那一行也一直是假绿）。
    改成 connect 探活：连得上就是有人在听，连不上（refused / 超时）才算空闲。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        try:
            s.connect((host, port))
        except OSError:
            return True
        return False


def pid_alive(pid: int) -> bool:
    rc = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
    )
    return str(pid) in (rc.stdout or "")


def _proc_name(pid: int) -> str:
    rc = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
    )
    rows = [r for r in (rc.stdout or "").splitlines() if r.strip()]
    if not rows:
        return "?"
    return rows[0].split(",")[0].strip('"') or "?"


def port_owner(port: int):
    """谁在监听这个端口：返回 (pid, 进程名)；查不到返回 None。

    存在的意义只是让报错能指名道姓——别的启动器会顺手把占用者杀掉、或者自动
    换到下一个空端口，Farm 两样都不做：换端口会让环境跑错地方，杀别人的进程
    会毁掉他正在生成的活。查到是谁，交给人决定。
    """
    try:
        rc = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            encoding="mbcs",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for raw in (rc.stdout or "").splitlines():
        parts = raw.split()
        if len(parts) < 5:
            continue
        if parts[0].upper() != "TCP" or parts[3].upper() != "LISTENING":
            continue
        if not parts[1].endswith(f":{port}"):
            continue
        try:
            return int(parts[4]), _proc_name(int(parts[4]))
        except ValueError:
            continue
    return None


def gpu_busy(cfg: dict | None = None) -> str | None:
    """启动前体检：有别的程序占着大块显存就先报告，不抢占。

    阈值按卡容量比例算，不用固定 MB：

    - Windows 上桌面合成、浏览器、微信这类窗口会经 WDDM 占掉 2~3 GB。原来写死
      2048 MB，实测空转时 2329 MB 全来自 dwm / msedge / Weixin，于是「什么都没跑」
      也会被判成有任务，启动直接被拦。
    - 默认取「总显存的 25%」，且不低于 6 GB。真的有大任务（另一份 ComfyUI 加载了
      模型、导演台在生成）会远超这条线，仍然会被拦。
    - config.json 的 launch.gpu_busy_mb 可写死覆盖；设 0 表示不做这项检查。
    """
    cap, ratio = 6144, 0.25
    try:
        raw = ((cfg or {}).get("launch") or {}).get("gpu_busy_mb")
        if raw is not None:
            fixed = int(raw)
            if fixed <= 0:
                return None
            cap, ratio = fixed, 0.0
    except (TypeError, ValueError):
        pass
    try:
        rc = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if rc.returncode != 0:
        return None
    used, total = (x.strip() for x in rc.stdout.strip().splitlines()[0].split(","))
    try:
        used_i, total_i = int(used), int(total)
    except ValueError:
        return None
    limit = cap if ratio == 0.0 else max(cap, int(total_i * ratio))
    if used_i > limit:
        return f"显存已用 {used}/{total} MB（阈值 {limit} MB），可能有任务在跑"
    return None


def start(cfg: dict, dirs: dict, name: str, wait_sec: int = 240,
          notes: list[str] | None = None) -> int:
    pdir = dirs["profiles"] / name

    def note(msg: str) -> None:
        """每个阶段都落 farm.log，并且回传给界面。

        启动是在 serve 的后台线程里跑的。以前这里全是 print——只进那个控制台窗口，
        日志一份不留：人只看到「点了启动没反应」，事后 farm.log 里从「deps=Y」直接
        断掉，卡在哪一步完全查不出来（2026-12-23 00:02 实测就是这样断的）。
        现在每步都落盘，serve 再把最后几条塞进 start job 显示到界面上。
        """
        if notes is not None:
            notes.append(msg)
        try:
            from . import paths as _paths
            _paths.log(cfg, f"start {name}: {msg}")   # 内部已经 print
        except Exception:  # noqa: BLE001 — 记日志失败不该挡住启动
            print(msg)
    toml_path = pdir / "profile.toml"
    if not toml_path.exists():
        raise SystemExit(f"环境不存在：{name}")
    head = _read_toml_head(toml_path)
    manifest_path = pdir / "state" / "materialize.json"
    if not manifest_path.exists():
        raise SystemExit("还没物化，先跑 materialize")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    run_path = pdir / "state" / "run.json"
    if run_path.exists():
        old = json.loads(run_path.read_text(encoding="utf-8"))
        if pid_alive(int(old.get("pid", 0))):
            note(f"它已经在跑了（pid={old['pid']} port={old['port']}），这次没有重新启动")
            return 0
        run_path.unlink()

    port = int(head["port"])
    if not port_free(port):
        own = port_owner(port)
        if own:
            o_pid, o_name = own
            raise SystemExit(
                f"端口 {port} 被 {o_name}（PID {o_pid}）占着：先停掉它，或改清单里的 port。"
                "Farm 不会替你杀——那可能是你正在跑的另一个活"
            )
        raise SystemExit(f"端口 {port} 已被占用（查不到占用进程），先停掉占用者或改清单里的 port")

    busy = gpu_busy(cfg)   # 必须带 cfg：不带就读不到 config.json 的 launch.gpu_busy_mb，
                           # 设了也当没设（此前这条路径一直吃默认阈值，2026-12-26 修）
    if busy:
        note(f"注意：{busy}（继续启动，仅加载阶段占显存）")

    # 引擎以**清单**为准，不以物化时记下的路径为准：
    # 物化之后换引擎（借用的 -> 自建的、换 python 版本）是常规操作，
    # 若还按 state\materialize.json 里的旧路径起，就会静默跑在旧引擎上（实测踩到：
    # 清单已写 native 引擎，启动日志里 python 还是 3.13.11 = 旧借用版）。
    eng_id = head.get("engine", "").strip()
    python: Path | None = None
    if eng_id:
        cand = dirs["engines"] / eng_id / "python" / "python.exe"
        if cand.exists():
            python = cand
    if python is None:
        python = Path(manifest["engine"]) / "python" / "python.exe"
        if eng_id:
            note(f"注意：清单指定的引擎 {eng_id} 不在引擎池里，退回物化时的引擎 {manifest['engine']}")
    main_py = Path(manifest["source_worktree"]) / "main.py"
    base = pdir / "base"
    if not python.exists():
        raise SystemExit(f"引擎里的 python 不存在：{python}")

    logs = pdir / "state" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log_file = logs / f"comfy-{datetime.now():%Y%m%d-%H%M%S}.log"

    env = os.environ.copy()
    env.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "HF_HOME": str(dirs["cache"] / "hf" / name),
            "HF_HUB_CACHE": str(dirs["cache"] / "hf" / name / "hub"),
        }
    )
    # 有些包（llama_cpp 就是）只要看见 CUDA_PATH 就无条件 os.add_dll_directory(CUDA_PATH\bin)，
    # 压根不检查目录在不在。机器上残留一个指向空壳 toolkit 的 CUDA_PATH（本机是 v12.8，
    # 目录在、里面没有 bin）时，节点 import 直接 FileNotFoundError——比没有这个变量更糟。
    # 指向不存在的 bin 就整个剔掉，让这些包走各自 lib 里带的 DLL。
    _cuda = env.get("CUDA_PATH", "")
    if _cuda and not os.path.isdir(os.path.join(_cuda, "bin")):
        for _k in [k for k in list(env) if k == "CUDA_PATH" or k.startswith("CUDA_PATH_V")]:
            env.pop(_k, None)
        try:
            from . import paths as _paths
            _paths.log(cfg, f"launch {name}: CUDA_PATH={_cuda} 下没有 bin，已从子进程环境剔除")
        except Exception:  # noqa: BLE001 — 记日志失败不该挡住启动
            pass
    # 环境级依赖层前置到 PYTHONPATH：引擎只背底座，各环境自己的包放 profiles\<名>\deps。
    # PYTHONPATH 排在 site-packages 之前，所以同名包以本环境 overlay 为准（冲突时不被引擎盖掉）。
    deps = pdir / "deps"
    if deps.is_dir():
        env["PYTHONPATH"] = str(deps) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    # 引擎只背 torch 底座；yaml / torchsde / aiohttp 属于「这份源码」，装在 deps 层里。
    # 空白新建的环境没走过「装基础依赖」，直接起 main.py 只会甩一段 traceback 让用户自己猜
    # （实测连撞 yaml、torchsde 两轮）。先探这三个包，缺哪个人话报哪个人话。
    note("依赖探测中：import yaml / torchsde / aiohttp（通常 20 秒左右，torch 首次加载慢）")
    _t_probe = time.time()
    probe = subprocess.run(
        [str(python), "-c", "import yaml, torchsde, aiohttp"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=180,
    )
    note(f"依赖探测通过（{time.time() - _t_probe:.0f}s）")
    if probe.returncode != 0:
        miss = [
            ln.split("'")[1]
            for ln in (probe.stderr or "").splitlines()
            if "No module named" in ln and "'" in ln
        ]
        raise SystemExit(
            f"依赖层里缺 ComfyUI 的基础依赖（{', '.join(miss) or 'yaml / torchsde / aiohttp'}）："
            "先点这个环境上的「装基础依赖」，装完再启动"
        )

    cmd = [
        str(python),
        "-B",
        str(main_py),
        "--base-directory",
        str(base),
        "--extra-model-paths-config",
        str(base / "extra_model_paths.yaml"),
        # 数据库必须显式指到本环境的 base\user：
        # ComfyUI 的默认值是 `<ComfyUI 源码目录>\user\comfyui.db`，跟 --base-directory 无关。
        # 不指就会往共享源码快照里写（多个环境抢同一个文件），源码快照里没有 user 目录时
        # 直接报 `sqlite3.OperationalError: unable to open database file`（实测踩到）。
        # 三斜杠后面用正斜杠：sqlalchemy 的 sqlite URL 在 Windows 上不认反斜杠。
        "--database-url",
        "sqlite:///" + (base / "user" / "comfyui.db").as_posix(),
        "--listen",
        "127.0.0.1",
        "--port",
        str(port),
    ]
    # 清单里的 [launch] 参数追加在 Farm 自己那几条之后：
    # argparse 后者覆盖前者，所以用户想改 --preview-method 这类能生效；
    # 但路径/端口/数据库是 Farm 的地盘（RESERVED），一律过滤，避免环境跑错地方。
    from ops import launchargs  # 局部导入：launch 只在这一刻需要它

    launch_cfg = launchargs.read_launch(toml_path)
    user_args = [a for a in launch_cfg["args"] if a not in launchargs.RESERVED]
    dropped = [a for a in launch_cfg["args"] if a in launchargs.RESERVED]
    if dropped:
        note(f"注意：清单里有 Farm 接管的参数，已忽略：{' '.join(dropped)}")
    cmd += user_args
    env.update({k: str(v) for k, v in launch_cfg["env"].items()})
    # 把真正传给子进程的依赖层路径记进 farm.log：环境级 overlay 有没有前置成功，
    # 单看 ComfyUI 的「No module named xxx.sub」是判断不出来的——它只报子模块，
    # 不报 PYTHONPATH 值，也看不出加载的是 deps 版还是引擎 site-packages 版。
    note(f"依赖层 deps={'Y' if deps.is_dir() else 'N'} PYTHONPATH={env.get('PYTHONPATH', '')}")

    note(f"正在拉起进程：python={python} 快照={manifest['source_worktree']} 端口={port}")
    with open(log_file, "wb") as out:
        proc = subprocess.Popen(
            cmd,
            cwd=str(Path(manifest["source_worktree"])),
            stdout=out,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=DETACHED,
        )

    run = {
        "pid": proc.pid,
        "port": port,
        "started": datetime.now().isoformat(timespec="seconds"),
        "engine": str(python),
        "overlay": str(deps) if deps.is_dir() else "",
        "log": str(log_file),
        "cmd": cmd,
        "launch_args": user_args,
    }
    run_path.write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")

    url = f"http://127.0.0.1:{port}/system_stats"
    deadline = time.time() + wait_sec
    note(f"已拉起 pid={proc.pid} port={port}，等待就绪（最多 {wait_sec}s）…")
    while time.time() < deadline:
        if proc.poll() is not None:
            tail = log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-15:]
            note("进程起来就退出了，日志尾部：" + " ⏎ ".join(tail[-6:]))
            note(f"完整日志：{log_file}")
            return 2
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                if r.status == 200:
                    note(f"就绪：{url}（{time.time() - deadline + wait_sec:.1f}s），日志：{log_file}")
                    return 0
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(2)
    note(f"等了 {wait_sec}s 还没开端口，进程还在：多半卡在加载，看日志确认：{log_file}")
    return 3


def _post_json(port: int, path: str, payload: dict | None = None, timeout: float = 2.0) -> bool:
    """给已经起来的 ComfyUI 发一条控制请求；连不上就返回 False，不抛异常。"""
    body = json.dumps(payload if payload is not None else {}).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def stop(cfg: dict, dirs: dict, name: str, grace_sec: float = 3.0) -> int:
    """停止环境：先停队列，再杀进程。grace_sec=0 表示直接杀。

    ComfyUI 是用 DETACHED_PROCESS 拉起来的，没有控制台，所以这里的「优雅」做不到
    真正的进程级优雅退出——Windows 没有 SIGTERM，CTRL_BREAK 送不到无 console 的
    进程，taskkill 不带 /F 又只发 WM_CLOSE（没窗口的进程收不到）。能做的只有一步：
    先把待跑队列清空、把当前任务中断，等它把文件句柄放掉，之后再 taskkill /F。
    目的很具体——别让 output 里正在写的图/视频被切成半截。
    """
    pdir = dirs["profiles"] / name
    run_path = pdir / "state" / "run.json"
    if not run_path.exists():
        print("没有运行记录")
        return 0
    run = json.loads(run_path.read_text(encoding="utf-8"))
    pid = int(run["pid"])
    port = int(run.get("port") or 0)
    if not pid_alive(pid):
        run_path.unlink()
        print(f"进程已不在（pid={pid}），清掉运行记录")
        return 0

    if grace_sec > 0 and port:
        cleared = _post_json(port, "/queue", {"clear": True})
        interrupted = _post_json(port, "/interrupt")
        if cleared or interrupted:
            secs = f"{grace_sec:g}"
            print(f"已请求停队列（clear={cleared} interrupt={interrupted}），等 {secs}s 收尾")
            deadline = time.time() + grace_sec
            while time.time() < deadline:
                if not pid_alive(pid):
                    break
                time.sleep(0.5)

    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    for _ in range(20):
        if not pid_alive(pid):
            break
        time.sleep(0.5)
    run_path.unlink()
    print(f"已停止 pid={pid}")
    return 0


def status(cfg: dict, dirs: dict, name: str) -> int:
    pdir = dirs["profiles"] / name
    run_path = pdir / "state" / "run.json"
    if not run_path.exists():
        print(f"{name}: 未运行")
        return 0
    run = json.loads(run_path.read_text(encoding="utf-8"))
    alive = pid_alive(int(run["pid"]))
    print(f"{name}: pid={run['pid']} port={run['port']} alive={alive} since={run['started']}")
    return 0 if alive else 1