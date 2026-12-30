"""PigHoush Farm 本地管理界面（端口取 config.json，默认 8819）。

只用标准库：本机没有系统 python，服务由任一已登记的引擎解释器拉起。
职责刻意收窄——**看状态、看日志、按一下启停**；扫描 / 物化 / 去重仍然走 CLI，
避免把长任务塞进 HTTP 请求里做出半截状态。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ops import basedeps, catalog, comfyver, comfylog, diag, discover, dlq, drives, engine, enginemgr, engineswap, envmgr, libintake, librunner, libscan, modellib, modelroots, nettest, outdirs, packpin, packrunner, launch, launchargs, launchpresets, libdedupe, materialize, newenv, nodedeps, nodes, overview, overlay, paths, pool, profile, repo as repo_mod, scan, smoke, uvboot, watchdog, wfpacks, workflow  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


def _dir_bytes(p: Path) -> int:
    """真实占用：hardlink 的同一份文件按链接数摊分，避免把库放大成逻辑体积。"""
    total = 0
    if not p.is_dir():
        return 0
    for dirpath, _dirnames, filenames in __import__("os").walk(p):
        for name in filenames:
            try:
                st = (Path(dirpath) / name).stat()
            except OSError:
                continue
            total += st.st_size if st.st_nlink <= 1 else st.st_size / st.st_nlink
    return int(round(total))


def _gpu() -> dict:
    try:
        import subprocess

        rc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=6,
        )
        if rc.returncode != 0:
            return {}
        name, used, total, util = [x.strip() for x in rc.stdout.strip().splitlines()[0].split(",")]
        return {"name": name, "used": int(used), "total": int(total), "util": int(util)}
    except Exception:
        return {}


# ---------------- 系统监控（基座 /api/stats 契约，纯标准库） ----------------
# 字段与 _PigHoush UI 基座\template\monitor.js 的 refreshStats() 严格对齐：
#   cpu / gpu_util / gpu_temp / gpu_power / gpu_name / vram_used|total /
#   mem_used|total / swap_used|total / proc_ram（百分比与 MB）
_STATS_CACHE: dict = {"t": 0.0, "doc": None}
_STATS_TTL = 1.0          # monitor.js 默认 500ms 一刷，这里压到 1s 一次真采样
_CPU_PREV: list = []      # [(idle, total)]，GetSystemTimes 差分用


def _cpu_pct() -> float:
    """Windows GetSystemTimes 差分算 CPU 占用；首次调用无基线，返回 0.0。"""
    if os.name != "nt":
        return 0.0
    try:
        import ctypes
        from ctypes import wintypes

        class _FT(ctypes.Structure):
            _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

        idle, kern, user = _FT(), _FT(), _FT()
        if not ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)
        ):
            return 0.0

        def _v(ft):
            return (ft.high << 32) | ft.low

        cur = (_v(idle), _v(kern) + _v(user))   # kernel 含 idle，故 total = kernel + user
        prev = _CPU_PREV[0] if _CPU_PREV else None
        _CPU_PREV[:] = [cur]
        if not prev:
            return 0.0
        d_idle, d_total = cur[0] - prev[0], cur[1] - prev[1]
        if d_total <= 0:
            return 0.0
        return round(max(0.0, min(100.0, (1 - d_idle / d_total) * 100)), 1)
    except Exception:
        return 0.0


def _mem_swap() -> dict:
    """物理内存与页面文件（与 psutil 在 Windows 上同源：GlobalMemoryStatusEx）。"""
    if os.name != "nt":
        return {}
    try:
        import ctypes
        from ctypes import wintypes

        class _MS(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        m = _MS()
        m.dwLength = ctypes.sizeof(_MS)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return {}
        mb = 1024 * 1024
        return {
            "mem_used": (m.ullTotalPhys - m.ullAvailPhys) // mb,
            "mem_total": m.ullTotalPhys // mb,
            "swap_used": (m.ullTotalPageFile - m.ullAvailPageFile) // mb,
            "swap_total": m.ullTotalPageFile // mb,
        }
    except Exception:
        return {}


def _proc_ram() -> int:
    """本进程工作集 MB（基座详情行用法）。"""
    if os.name != "nt":
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        class _PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        c = _PMC()
        c.cb = ctypes.sizeof(_PMC)
        ctypes.windll.kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        fn = getattr(ctypes.windll.kernel32, "K32GetProcessMemoryInfo", None)
        if fn is None:
            fn = ctypes.windll.psapi.GetProcessMemoryInfo
        fn.restype = wintypes.BOOL
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]
        if fn(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(c), c.cb):
            return c.WorkingSetSize // (1024 * 1024)
    except Exception:
        pass
    return 0


def _gpu_full() -> dict:
    """一条 nvidia-smi 拿全 GPU：利用率/温度/功耗/名称/显存。"""
    try:
        import subprocess

        rc = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=utilization.gpu,temperature.gpu,power.draw,name,memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if rc.returncode != 0:
            return {}
        cols = [x.strip() for x in rc.stdout.strip().splitlines()[0].split(",")]

        def _num(s, default=0):
            try:
                return float(s)
            except Exception:
                return default        # 空载时 power.draw 常回 [N/A]

        return {
            "gpu_util": int(_num(cols[0])),
            "gpu_temp": int(_num(cols[1])),
            "gpu_power": round(_num(cols[2]), 1),
            "gpu_name": cols[3],
            "vram_used": int(_num(cols[4])),
            "vram_total": int(_num(cols[5])),
        }
    except Exception:
        return {}


def _stats() -> dict:
    now = time.time()
    if _STATS_CACHE["doc"] is not None and now - _STATS_CACHE["t"] < _STATS_TTL:
        return _STATS_CACHE["doc"]
    doc = {
        "cpu": _cpu_pct(), "gpu_util": 0, "gpu_temp": 0, "gpu_power": 0.0,
        "gpu_name": "—", "vram_used": 0, "vram_total": 0,
        "mem_used": 0, "mem_total": 0, "swap_used": 0, "swap_total": 0,
        "proc_ram": _proc_ram(), "ts": now,
    }
    doc.update(_gpu_full())
    doc.update(_mem_swap())
    _STATS_CACHE["t"], _STATS_CACHE["doc"] = now, doc
    return doc


def _listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.35)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _tail(path: Path, lines: int = 12) -> list[str]:
    if not path.exists():
        return []
    try:
        rows = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    # 两处清洗：注册表拉取进度是噪音；ComfyUI 日志带 ANSI 颜色码，直接塞进 <pre> 会变成乱码。
    ansi = __import__("re").compile(r"\x1b\[[0-9;]*m")
    rows = [ansi.sub("", r) for r in rows if "FETCH ComfyRegistry" not in r]
    return rows[-lines:]


def _ver_tuple(text: str) -> tuple[int, ...]:
    """版本串折成可比元组。`17.0.0+cu129` 这类本地标记先切掉，免得把 cu129 当修订号。"""
    core = str(text).split("+", 1)[0]
    return tuple(int(x) for x in re.findall(r"\d+", core)) or (0,)


def _installed_ver(bases: list[Path], pkg: str) -> tuple[str | None, Path | None]:
    """在若干 site-packages 里找 `<pkg>-<ver>.dist-info`。

    后传的 base 优先（环境 deps 盖引擎）。只看 dist-info 目录名，不起子进程——
    预检要能在几百毫秒内出结果，`importlib.metadata` 每次都要拉一个解释器。
    """
    key = pkg.lower().replace("-", "_")
    hit: tuple[str, Path] | None = None
    for base in bases:
        if not base.is_dir():
            continue
        for d in base.glob(f"{key}-*.dist-info"):
            hit = (d.name[len(key) + 1: -len(".dist-info")], base)
    return hit or (None, None)


def _deps_compat(dirs: dict, name: str, head: dict) -> dict:
    """快照 requirements.txt 钉了版本的包，跟「引擎 + 环境 deps」实装的版本对不对得上。

    一套引擎伺候多个快照时，必然有快照要得比引擎装的新。本机实测：SUNO 的快照
    0.37.0 要 comfy-aimdo==0.5.5 / comfy-kitchen==0.2.35 / av>=17.0.0，引擎里只有
    0.4.11 / 0.2.26 / 16.1.0，一路启动到 `import comfy.storage` 才崩，报的还是
    `No module named 'comfy_aimdo.storage'` 这种看不出所以然的一句话。
    这些版本全在 requirements.txt 里写死着，没必要等点了启动才知道。
    """
    sha = str(head.get("comfyui") or "").strip()
    req = dirs["sources"] / "wt" / sha[:12] / "requirements.txt"
    if not sha or not req.is_file():
        return {"level": "info", "item": "依赖配套", "detail": "快照中无 requirements.txt，已跳过"}
    bases = [dirs["engines"] / str(head.get("engine") or "") / "python" / "Lib" / "site-packages"]
    deps = dirs["profiles"] / name / "deps"
    if deps.is_dir():
        bases.append(deps)
    bad: list[str] = []
    missing: list[str] = []
    checked = 0
    try:
        lines = req.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return {"level": "info", "item": "依赖配套", "detail": f"requirements.txt 无法读取：{exc}"}
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        m = re.match(r"^([A-Za-z0-9_.\-]+)\s*(==|>=|~=)\s*(\d[0-9A-Za-z_.\-]*)$", line)
        if not m:
            continue
        pkg, op, want = m.group(1), m.group(2), m.group(3)
        have, where = _installed_ver(bases, pkg)
        checked += 1
        if have is None:
            missing.append(pkg)
            continue
        hv, wv = _ver_tuple(have), _ver_tuple(want)
        if op == "==" and hv[: len(wv)] != wv:
            bad.append(f"{pkg} 要 {op}{want}，实装 {have}")
        elif op in (">=", "~=") and hv < wv:
            bad.append(f"{pkg} 要 {op}{want}，实装 {have}")
    if not checked:
        return {"level": "info", "item": "依赖配套", "detail": "requirements.txt 中无固定版本包"}
    if bad or missing:
        parts = bad[:3]
        if missing:
            parts.append("没装：" + "、".join(missing[:3]))
        more = len(bad) + len(missing) - len(parts)
        detail = "；".join(parts) + (f"（共 {len(bad) + len(missing)} 项）" if more > 0 else "")
        return {
            "level": "warn",
            "item": "依赖配套",
            "detail": detail,
            "fix": "按快照 requirements.txt 装到 profiles\\<名>\\deps 覆盖引擎；或给这个环境换配套的引擎",
        }
    return {"level": "ok", "item": "依赖配套", "detail": f"{checked} 个固定版本包均匹配"}


def _preflight(cfg: dict, dirs: dict, name: str) -> dict:
    """环境级预检：清单预检（来自 scan.json）+ 四项运行期检查。

    只判断、不动盘；结果直接喂界面。检查项之所以分「清单」和「运行期」两组，
    是因为前者回答「这个包能不能被复述成清单」，后者回答「现在还能不能起」。
    """
    pdir = dirs["profiles"] / name
    rows: list[dict] = []
    scan_path = pdir / "state" / "scan.json"
    scan_doc: dict = {}
    if scan_path.exists():
        try:
            doc = json.loads(scan_path.read_text(encoding="utf-8"))
            # 物化时写的是 {cfg_data_root, scan:{...}} 的包装；早期文件是裸 scan。
            scan_doc = doc.get("scan") if isinstance(doc.get("scan"), dict) else doc
            rows = profile.preflight(scan_doc, cfg)
        except (json.JSONDecodeError, OSError, KeyError) as exc:
            rows = [{"level": "block", "item": "清单", "detail": f"scan.json 无法读取：{exc}"}]
    else:
        rows = [{"level": "warn", "item": "清单", "detail": "无 state\\scan.json，仅执行运行期检查"}]

    head = launch._read_toml_head(pdir / "profile.toml")
    port = int(head.get("port") or 0)

    # 运行期四项
    rows.append({
        "level": "ok" if (pdir / "state" / "materialize.json").exists() else "warn",
        "item": "物化",
        "detail": "已物化" if (pdir / "state" / "materialize.json").exists() else "未物化，无法启动",
    })
    # 基础依赖：空白新建的环境没装 yaml / torchsde，启动会被 launch.start 的前置探测拦下。
    # 摆在预检里，是为了让「会被拦」这件事在点启动之前就看得见，而不是点了才收到一句拒绝。
    bd = basedeps.status(dirs, name)
    bd_state = bd.get("status")
    bd_v = bd.get("verify") or {}
    if bd_state == "idle":
        rows.append({"level": "warn", "item": "基础依赖",
                     "detail": "尚未安装，启动将在依赖探测阶段被拦截",
                     "fix": "点「装基础依赖」"})
    elif bd_state == "unknown":
        rows.append({"level": "info", "item": "基础依赖",
                     "detail": bd.get("msg") or "判不出来"})
    elif bd_state == "error" and bd.get("source") == "probe":
        # 没有安装记录、但实测导入失败：这是真的缺包，不是「上次装挂了」
        rows.append({"level": "warn", "item": "基础依赖",
                     "detail": f"依赖层实测导入失败：{bd_v.get('msg') or '未知'}",
                     "fix": "点「装基础依赖」补齐"})
    elif bd_state == "error":
        rows.append({"level": "warn", "item": "基础依赖",
                     "detail": f"上次安装失败：{(bd.get('failed') or ['未知'])[0]}",
                     "fix": "重试「装基础依赖」，过程看 state\\basedeps.log"})
    elif not bd_v.get("ok"):
        rows.append({"level": "warn", "item": "基础依赖",
                     "detail": f"已安装但检查未通过：{bd_v.get('msg') or '导入失败'}",
                     "fix": "看 state\\basedeps.json 的 verify"})
    else:
        got = bd.get("installed")
        lead = f"已装 {got} 个" if got else "实测可导入"
        if bd.get("source") == "probe":
            lead += "（没有安装记录，按实测判断）"
        if bd_v.get("light"):
            # 轻量探针不下 torch 结论（import torch 冷启动 30 秒），只报「deps 里有没有 torch 副本」
            sh = bd_v.get("shadow_torch") or []
            tail = ("deps 里没有 torch 副本，引擎那份不会被盖" if not sh
                    else f"deps 里有 {sh[0]}，会盖掉引擎那份 → 点「装基础依赖」清理")
            rows.append({"level": "ok" if not sh else "warn", "item": "基础依赖",
                         "detail": f"{lead}（yaml/torchsde/aiohttp 均可导入）· {tail}"})
        else:
            rows.append({
                "level": "ok" if bd_v.get("cuda") else "warn",
                "item": "基础依赖",
                "detail": f"{lead} · torch {bd_v.get('torch') or '?'} · CUDA "
                          + ("可用" if bd_v.get("cuda") else "不可用（查 deps 是不是把引擎那份盖了）"),
            })
    rows.append(_deps_compat(dirs, name, head))
    # 节点包自带的 requirements：这里缺什么，只有真启动到节点 import 那一刻才会炸，
    # 而且报出来的常常不是真名——相对导入失败会把「缺第三方包」伪装成「缺子模块」。
    # 摆在预检里，是为了让它在点启动之前就看得见。
    rows.append(nodedeps.missing(dirs, name))
    yml = pdir / "base" / "extra_model_paths.yaml"
    rows.append({
        "level": "ok" if yml.exists() else "warn",
        "item": "模型路径",
        "detail": "extra_model_paths.yaml 就绪" if yml.exists() else "缺少 extra_model_paths.yaml",
    })
    if port:
        free = launch.port_free(port)
        # 端口不空闲不一定是「别人占了」：本环境自己正跑着，当然占着自己的端口。
        # 这种时候报 warn 会让人以为撞车，去关一个根本不存在的第二个实例。
        # 判据要两条同时成立才算「本环境在跑」：run.json 记的端口就是现在这个，
        # 且那个 pid 还活着——只对 pid 不对端口的话，改完配置就会误判。
        self_running = False
        own_pid = 0
        run_path = pdir / "state" / "run.json"
        if not free and run_path.exists():
            try:
                run = json.loads(run_path.read_text(encoding="utf-8"))
                own_pid = int(run.get("pid") or 0)
                self_running = bool(own_pid) and int(run.get("port") or 0) == port and launch.pid_alive(own_pid)
            except (ValueError, OSError, json.JSONDecodeError):
                self_running = False
        if free:
            detail = f"{port} 空闲"
        elif self_running:
            detail = f"{port} · 本环境正在运行（pid {own_pid}）"
        else:
            detail = f"{port} 已被占用（可能另一个实例在跑）"
        rows.append({
            "level": "ok" if (free or self_running) else "warn",
            "item": "端口",
            "detail": detail,
        })
    src = head.get("source_package", "")
    rows.append({
        "level": "ok" if (src and Path(src).is_dir()) else "warn",
        "item": "来源包",
        "detail": "仍可读" if (src and Path(src).is_dir()) else "不可读（只影响重新物化，已物化的环境仍可启动）",
    })

    # 版本漂移：清单记的 commit 与当前扫描结果不一致时提醒。
    # 比 head（完整 sha）而不是 short：short 只有 7 位、且历史清单里可能是 tag
    # （v0.11.30 修快照身份时踩过——short 一度返回 v0.49.3，这条就误报「清单 a75193d ≠ 当前 v0.49.3」）。
    if scan_doc:
        _c = scan_doc.get("comfyui") or {}
        cur = str(_c.get("head") or _c.get("short") or "")
        pinned = str(head.get("comfyui") or "")
        n = min(len(cur), len(pinned))
        if cur and pinned and cur[:n].lower() != pinned[:n].lower():
            rows.append({"level": "warn", "item": "版本漂移",
                         "detail": f"清单 {cur[:12]} ≠ 当前 {pinned[:12]}（清单为建环境时记录，版本变更后将不一致）"})

    # 节点 import 体检：判据是 ComfyUI 自己上次启动的日志（见 ops/comfylog.py）。
    # 没启动过就只是「没有依据」，不算问题，别把它做成红条吓人。
    ic = smoke.last(dirs, name)
    if not ic:
        # 没缓存（或缓存是旧版坏档，smoke.last 已过滤）就现算一次：纯读日志，毫秒级
        ic = smoke.check(cfg, dirs, name)
    if not ic or ic.get("ok") is None:
        # 没有日志、或日志里还没出现导入总结（partial）——都不算故障，照实说「还没依据」
        rows.append({"level": "info", "item": "节点导入",
                     "detail": (ic or {}).get("msg") or "还没有启动日志，启动一次后自动生成体检依据"})
    elif ic.get("ok"):
        rows.append({"level": "ok", "item": "节点导入",
                     "detail": ic.get("msg") or f"{ic.get('total')} 个节点全部 import 成功"})
    else:
        bad = ic.get("failed") or []
        names = "、".join(x.get("node", "") for x in bad[:2])
        more = f" 等 {len(bad)} 个" if len(bad) > 2 else ""
        rows.append({"level": "warn", "item": "节点导入",
                     "detail": f"{ic.get('total')} 个里 {len(bad)} 个 import 失败：{names}{more}",
                     "fix": "看「节点导入」详情，按原因补依赖"})

    # 故障判定：把启动日志翻成人话（规则见 ops/diag_rules.json）。
    # 只读日志、不动盘；没有依据或没看出问题时为 None，此时不该多出一条红黄条吓人。
    # 刻意不往 rows 里塞一条：那是「逐项检查」的列表，故障判定是一条结论，
    # 界面上单独一块更清楚，也不会让人在两个地方读到同一件事。
    dg = diag.check(dirs, name)
    if dg and dg.get("kind") == "node-import-failed":
        # 节点级故障顺手把节点名挂上：前端会渲染成「装 <节点>」，
        # 点一下就走已有的单节点依赖安装，不必回节点表里再找一遍。
        bad = [x.get("node", "") for x in ((ic or {}).get("failed") or [])][:4]
        dg["nodes"] = [n for n in bad if n]

    n_block = sum(1 for r in rows if r["level"] == "block")
    n_warn = sum(1 for r in rows if r["level"] == "warn")
    if dg:
        # 结论也算进计数：否则界面上写着「0 项阻断」，底下却摊着一条红结论
        if dg.get("level") == "block":
            n_block += 1
        elif dg.get("level") == "warn":
            n_warn += 1

    return {
        "name": name,
        "rows": rows,
        "block": n_block,
        "warn": n_warn,
        "ok": sum(1 for r in rows if r["level"] == "ok"),
        "diag": dg,
    }


def _job_path(dirs: dict, name: str) -> Path:
    d = dirs["profiles"] / name / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d / "web_job.json"


def _write_job(dirs: dict, name: str, doc: dict) -> None:
    # 用户点了「中止任务」之后，后台线程还会照常收尾写 done / error（它并不知道自己被中止了）。
    # 那种覆盖会让人以为「中止没生效、任务还是跑完了」。这里拦一道：已 aborted 的，
    # 只允许再写 aborted，不许被 done / error 顶掉 —— 不必去改十几个 run_* 的收尾分支。
    if doc.get("status") in ("done", "error"):
        prev = _read_job(dirs, name) or {}
        if prev.get("status") == "aborted":
            doc = {**prev, "at": datetime.now().isoformat(timespec="seconds")}
    _job_path(dirs, name).write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_job(dirs: dict, name: str) -> dict:
    p = _job_path(dirs, name)
    if not p.exists():
        return {"status": "idle"}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"status": "idle"}


# ── 本机模型库扫描（只读） ───────────────────────────────────────────────
# 扫描要遍历整机目录树，几秒到几十秒不等。放进 HTTP 请求里会让界面像卡死（浏览器
# 那边还容易超时），所以走后台线程 + 一份状态文件：POST 只负责起步，GET 读状态。
# 状态文件放 cache：它不是账本，删了最多丢一次扫描结果，重新扫一次就好。
_LIBSCAN = {"running": False, "thread": None}


def _libscan_path(dirs: dict) -> Path:
    d = dirs["cache"]
    d.mkdir(parents=True, exist_ok=True)
    return d / "libscan.json"


def _read_libscan(dirs: dict) -> dict:
    p = _libscan_path(dirs)
    if not p.exists():
        return {"status": "idle"}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"status": "idle"}


def run_libscan(cfg: dict, dirs: dict, roots: list[str] | None = None,
                depth: int | None = None) -> None:
    """后台跑一次扫描并把结果落盘。**只读**，不动任何模型文件。"""
    out = _libscan_path(dirs)
    kw = {"roots": roots or None}
    if depth:
        kw["depth"] = max(1, min(int(depth), 8))
    try:
        out.write_text(json.dumps({"status": "running", "started": time.strftime("%Y-%m-%d %H:%M:%S")},
                                  ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    try:
        res = libscan.scan(**kw)
        doc = {"status": "done", **res}
    except Exception as exc:  # noqa: BLE001 — 盘掉线/权限都可能炸，不能把线程带崩
        doc = {"status": "error", "msg": f"{type(exc).__name__} {exc}",
               "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    try:
        out.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    finally:
        _LIBSCAN["running"] = False


def save_extra_roots(cfg: dict, roots: list[str]) -> list[str]:
    """把勾选的外部库根写回 config.json（**只写配置，不动模型**）。

    写回的是用户勾选的原样路径：不强制转绝对、不解析符号链接——配置跟着盘符走，
    盘符变了失效就静默跳过（`paths.lib_roots` 里已经按「目录不存在就不挂」处理）。
    重复勾选同一目录会被去重（忽略大小写与末尾分隔符）。
    """
    cfg_path = Path(cfg["_root"]) / "config.json"
    doc = {}
    try:
        doc = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"读不了 config.json：{exc}") from exc
    assets = doc.get("assets")
    if not isinstance(assets, dict):
        assets = {}
        doc["assets"] = assets
    seen: set[str] = set()
    clean: list[str] = []
    for raw in roots:
        text = str(raw or "").strip()
        if not text:
            continue
        key = text.replace("/", "\\").rstrip("\\").lower()
        if key in seen:
            continue
        seen.add(key)
        clean.append(text)
    assets["extra_roots"] = clean
    cfg_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # 内存里的 cfg 同步一份：之后同一进程内再点「重挂库」要能立刻看到新根
    live = cfg.setdefault("assets", {})
    if isinstance(live, dict):
        live["extra_roots"] = clean
    return clean


def remove_extra_root(cfg: dict, target: str) -> list[str]:
    """从 config.json 的 `assets.extra_roots` 摘掉一条登记（**只动配置，不动目录**）。

    为什么必须有这条通道：被删掉的目录扫不出来，界面上的勾选框里也就没有它，
    于是"取消勾选"永远取消不到它——登记会一直躺在配置里。失效记录只能按路径
    精确摘除，不能指望重新扫描来顺带清掉。
    """
    cfg_path = Path(cfg["_root"]) / "config.json"
    try:
        doc = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"读不了 config.json：{exc}") from exc
    assets = doc.get("assets")
    if not isinstance(assets, dict):
        return []
    raw = assets.get("extra_roots") or []
    if isinstance(raw, str):
        raw = [raw]
    want = paths._norm_key(Path(paths.expand(target, cfg)))
    keep: list[str] = []
    gone: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if not text:
            continue
        try:
            key = paths._norm_key(Path(paths.expand(text, cfg)))
        except (OSError, ValueError):
            key = ""
        if key == want:
            gone.append(text)
            continue
        keep.append(text)
    if not gone:
        return []
    assets["extra_roots"] = keep
    doc["assets"] = assets
    cfg_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    live = cfg.setdefault("assets", {})
    if isinstance(live, dict):
        live["extra_roots"] = keep
    return gone


def _ask_directory(title: str, initial: str = "") -> str:
    """在本机桌面弹一个系统选目录框，返回选中的绝对路径（取消返回空串）。

    为什么要在服务端弹：浏览器 `<input webkitdirectory>` 只给相对文件列表，拿不到
    可直接写进 config.json 的绝对路径。做法与 PigHoush Tela 的 `/api/pick-folder`
    一致（tkinter `askdirectory` + 置顶）。请求线程会被阻塞到用户选完为止——
    服务是 ThreadingHTTPServer，一请求一线程，不挡其他操作。
    """
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    try:
        root.withdraw()
        root.wm_attributes("-topmost", True)
        kwargs: dict = {"title": title or "选目录", "mustexist": True}
        if initial and Path(initial).is_dir():
            kwargs["initialdir"] = str(Path(initial))
        chosen = filedialog.askdirectory(parent=root, **kwargs)
    finally:
        try:
            root.destroy()
        except Exception:  # noqa: BLE001 — 关窗失败不该把请求变成 500
            pass
    return str(chosen or "").replace("/", "\\")


# 启动单独一本账：启动是「一次性动作 + 结果」，不是装包那种带 rows 的批次任务。
# 混进 web_job.json 会把上一次「工作流安装结果」的 rows 冲掉（前端那个面板就直接空了），
# 所以另放 state\start_job.json，由 /api/job 作为 start 字段附送给界面。
def _start_job_path(dirs: dict, name: str) -> Path:
    d = dirs["profiles"] / name / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d / "start_job.json"


def _write_start_job(dirs: dict, name: str, doc: dict) -> None:
    _start_job_path(dirs, name).write_text(
        json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_start_job(dirs: dict, name: str) -> dict:
    p = _start_job_path(dirs, name)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def run_propose(cfg: dict, dirs: dict, name: str, package: str) -> None:
    """扫描 + 生成清单；顺带把 scan.json 落下来，界面预检才有料可用。

    注意：CLI 的 propose 不写 scan.json（只有 materialize 写），这里补上是有意的——
    否则界面点「预检」会只剩运行期四项，用户会以为预检功能坏了。
    """
    _write_job(dirs, name, {"kind": "propose", "status": "running", "at": datetime.now().isoformat(timespec="seconds")})
    pdir = dirs["profiles"] / name
    try:
        pkg = Path(package)
        if not (pkg / "ComfyUI").is_dir():
            raise SystemExit(f"不是整合包（缺 ComfyUI 目录）：{pkg}")
        data = scan.scan_package(pkg)
        port = profile.next_port(cfg, dirs["profiles"])
        toml_path = profile.write_profile(dirs["profiles"], name, data, port, cfg)
        (pdir / "state").mkdir(parents=True, exist_ok=True)
        (pdir / "state" / "scan.json").write_text(
            json.dumps({"cfg_data_root": cfg["data_root"], "scan": data}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        rows = profile.preflight(data, cfg)
        _write_job(dirs, name, {
            "kind": "propose", "status": "done", "at": datetime.now().isoformat(timespec="seconds"),
            "toml": str(toml_path), "engine": profile.engine_id(data), "port": port, "rows": rows,
        })
        paths.log(cfg, f"web propose {name}: engine={profile.engine_id(data)} port={port}")
    except SystemExit as exc:
        _write_job(dirs, name, {"kind": "propose", "status": "error", "msg": str(exc)})
    except Exception as exc:  # noqa: BLE001 — 线程里任何异常都要落成可读状态，不能静默
        _write_job(dirs, name, {"kind": "propose", "status": "error", "msg": f"{type(exc).__name__}: {exc}"})


def _basedeps_needed(dirs: dict, name: str) -> tuple[bool, str]:
    """物化后要不要顺手装基础依赖。

    判断标准是「现在能不能 import yaml / torchsde / aiohttp」，不是「有没有装过记录」——
    老环境（这个入口出现前就建好的）本来就能跑，不能每次物化都白跑五六分钟。
    """
    st = basedeps.status(dirs, name)
    state = st.get("status")
    v = st.get("verify") or {}
    if v.get("ok") and not (v.get("shadow_torch") or []):
        return False, ("实测可导入" if st.get("source") == "probe"
                       else f"已装 {st.get('installed')} 个")
    if state == "idle":
        return True, "还没装"
    return True, f"{state}：{(v.get('msg') or '导入没过')[:60]}"


def _follow_basedeps_log(dirs: dict, name: str, stop: threading.Event, log: Path) -> None:
    """把 basedeps.log 的动静推进 web_job —— 装六分钟，得让人看得见在干什么。

    uv 的同一批里常常只有一行「Resolved」，一小时里都不变，所以带上日志体积：
    体积在涨就说明还在装，不用猜是不是卡了。
    """
    last = ""
    while not stop.wait(2):
        try:
            if not log.exists():
                continue
            size = log.stat().st_size
            with log.open("rb") as f:
                f.seek(max(0, size - 4000))
                chunk = f.read().decode("utf-8", "replace")
        except OSError:
            continue
        line = next((ln.strip() for ln in reversed(chunk.splitlines()) if ln.strip()), "")
        if not line:
            continue
        msg = f"正在装基础依赖（约 5–8 分钟）· 日志 {max(1, size // 1024)} KB：{line[:80]}"
        if msg == last:
            continue
        last = msg
        _write_job(dirs, name, {
            "kind": "materialize", "status": "running", "stage": "basedeps",
            "at": datetime.now().isoformat(timespec="seconds"),
            "msg": msg,
        })


def _auto_basedeps(cfg: dict, dirs: dict, name: str) -> str:
    """物化完成后紧接着把基础依赖补上，返回一句给人看的结果。

    为什么要连在物化后面：新环境十次有九次缺 yaml / torchsde，留一个「点一下按钮再等
    六分钟」的断点，等于把零点击流程停在最后一步。失败不抛——物化本身是成功的，
    依赖没装上就照实体检里报 warn，别把整个任务判成 error。
    """
    need, why = _basedeps_needed(dirs, name)
    if not need:
        return f"跳过（{why}）"
    _write_job(dirs, name, {
        "kind": "materialize", "status": "running", "stage": "basedeps",
        "at": datetime.now().isoformat(timespec="seconds"),
        "msg": f"物化完成，正在安装 ComfyUI 基础依赖（{why}），约 5–8 分钟",
    })
    log = dirs["profiles"] / name / "state" / "basedeps.log"
    stop = threading.Event()
    threading.Thread(target=_follow_basedeps_log, args=(dirs, name, stop, log), daemon=True).start()
    try:
        doc = basedeps.install(cfg, dirs, name)
        v = doc.get("verify") or {}
        bad = doc.get("failed") or []
        if v.get("ok"):
            return (f"已装 {doc.get('installed')} 个 · torch {v.get('torch') or '?'} · CUDA "
                    + ("可用" if v.get("cuda") else "不可用"))
        return f"装完但体检没过：{(v.get('msg') or '导入失败')[:70]}" + (f"；失败 {len(bad)} 个" if bad else "")
    except SystemExit as exc:
        return f"没做成：{exc}"
    except Exception as exc:  # noqa: BLE001 — 自动环节不能把物化拖成失败
        return f"异常：{type(exc).__name__}: {exc}"
    finally:
        stop.set()


def run_materialize(cfg: dict, dirs: dict, name: str, package: str) -> None:
    _write_job(dirs, name, {"kind": "materialize", "status": "running", "at": datetime.now().isoformat(timespec="seconds")})
    try:
        pdir = dirs["profiles"] / name
        scan_doc = json.loads((pdir / "state" / "scan.json").read_text(encoding="utf-8"))
        data = scan_doc["scan"] if isinstance(scan_doc.get("scan"), dict) else scan_doc
        # 清单里已经写明 engine 就用它：空白新建的环境（）的 engine 是用户在引擎池里
        # 选的那台，目录名可能叫 py312-torch2.8-probe，而 engine_id() 只会按
        # python/torch/cuda 推出 py312-torch2.8-cu129 —— 拿推导名去拼路径必然找不到。
        # 老清单没有 engine 字段时才退回推导。
        try:
            declared = str(launch._read_toml_head(pdir / "profile.toml").get("engine") or "")
        except OSError:
            declared = ""
        cfg["_engine_id"] = declared or profile.engine_id(data)
        cfg["_sharing"] = profile.classify_nodes(data["nodes"])
        result = materialize.materialize(cfg, dirs, name, data)
        # 物化完先把基础依赖补上，再体检——新环境缺 yaml/torchsde 是常态，留着让人点一下
        # 再等六分钟，零点击就断在最后一步。装失败只记一句话，不影响物化本身的结论。
        dep = _auto_basedeps(cfg, dirs, name)
        # 物化只回答「目录抄对了没有」；「现在能不能起」得当场算一遍——
        # 否则用户还要再点一次「预检」，才知道缺基础依赖、端口被占、来源包已不可读。
        pf = _preflight(cfg, dirs, name)
        _write_job(dirs, name, {
            "kind": "materialize", "status": "done", "at": datetime.now().isoformat(timespec="seconds"),
            "report": result["report"],
            "deps": dep,
            "preflight": {
                "block": pf.get("block"), "warn": pf.get("warn"), "ok": pf.get("ok"),
                "rows": pf.get("rows") or [],
            },
        })
        paths.log(cfg, f"web materialize {name}: worktree={result['worktree']} deps={dep}")
    except SystemExit as exc:
        _write_job(dirs, name, {"kind": "materialize", "status": "error", "msg": str(exc)})
    except Exception as exc:  # noqa: BLE001
        _write_job(dirs, name, {"kind": "materialize", "status": "error", "msg": f"{type(exc).__name__}: {exc}"})


def _wfnew_path(dirs: dict, name: str) -> Path:
    return dirs["profiles"] / name / "state" / "wfnew.json"


def _write_wfnew(dirs: dict, name: str, doc: dict) -> None:
    p = _wfnew_path(dirs, name)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def _read_wfnew(dirs: dict, name: str) -> dict:
    p = _wfnew_path(dirs, name)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def run_wfnew(cfg: dict, dirs: dict, name: str, source: str, engine: str, doc: dict | None) -> None:
    """一条链把「一份工作流」变成「一个能跑的环境」。

    create → 物化（内含补基础依赖与一次预检）→ 按工作流算缺包 → 装包 → 再预检。
    每步都写进 `state/wfnew.json`，前端只读这一个文件就知道走到哪儿。
    任一失败就停在那一步，后面的不做——半成品环境比明说失败更难收拾。
    """
    def stamp() -> str:
        return datetime.now().isoformat(timespec="seconds")

    st: dict = {"kind": "wfnew", "name": name, "status": "running", "step": "create",
                "at": stamp(), "msg": "", "port": "", "steps": [], "preflight": None,
                "missing": None, "install": None}

    def save() -> None:
        _write_wfnew(dirs, name, st)

    def mark(key: str, label: str, status: str, msg: str = "") -> None:
        st["step"] = key
        for s in st["steps"]:
            if s["key"] == key:
                s.update(status=status, msg=msg)
                break
        else:
            st["steps"].append({"key": key, "label": label, "status": status, "msg": msg})
        save()

    def stop_at(key: str, label: str, msg: str) -> None:
        mark(key, label, "error", msg)
        st["status"] = "error"
        st["msg"] = msg
        save()
        paths.log(cfg, f"web wfnew {name}: 停在 {key}：{msg}")

    # 1) 建：扫源码 → 清单 → 分配端口
    mark("create", "扫描源码、生成清单", "running")
    run_create(cfg, dirs, name, source, engine)
    job = _read_job(dirs, name)
    if job.get("status") != "done":
        stop_at("create", "扫描源码、生成清单", str(job.get("msg") or "建环境失败"))
        return
    st["port"] = str(job.get("port") or "")
    mark("create", "扫描源码、生成清单", "done", f"端口 {st['port']}")

    # 2) 物化（run_materialize 内部会补基础依赖、再做一次预检）
    mark("materialize", "物化 base、补基础依赖", "running")
    run_materialize(cfg, dirs, name, source)
    job = _read_job(dirs, name)
    if job.get("status") != "done":
        stop_at("materialize", "物化 base、补基础依赖", str(job.get("msg") or "物化失败"))
        return
    mark("materialize", "物化 base、补基础依赖", "done", str(job.get("deps") or ""))

    # 3) 没给工作流就到这儿：环境本身已经能起，缺什么留给工作流体检
    if not doc:
        st["status"] = "done"
        st["msg"] = "环境已建好（没带工作流，缺什么去工作流体检看）"
        st["preflight"] = job.get("preflight")
        save()
        paths.log(cfg, f"web wfnew {name}: done(blank) port={st['port']}")
        return

    mark("analyze", "按工作流算缺包", "running")
    try:
        ana = workflow.analyze(dirs, name, doc, with_models=False)
    except SystemExit as exc:
        stop_at("analyze", "按工作流算缺包", str(exc))
        return
    keys = list((ana.get("missing_by_package") or {}).keys())
    need = {k: list(v) for k, v in (ana.get("missing_by_package") or {}).items()}
    unknown = ana.get("missing_unknown") or []
    # 工作流没记 cnr_id/aux_id 的那批节点，靠社区映射表猜来源。
    # 只认「唯一候选」：表会滞后，多候选时挑一个装进去等于把错包写进环境，让人自己点更稳。
    guessed: dict[str, list[str]] = {}
    if unknown:
        try:
            pl = wfpacks.plan(cfg, dirs, name, [], missing={}, unknown_nodes=unknown)
        except Exception:  # noqa: BLE001 — 映射表拿不到就当猜不出来，不影响主流程
            pl = {"rows": []}
        for r in pl.get("rows") or []:
            cands = r.get("candidates") or []
            if r.get("action") != "guess" or len(cands) != 1:
                continue
            key = str(cands[0].get("key") or cands[0].get("repo") or "")
            if key:
                guessed.setdefault(key, []).extend(r.get("need") or [])
    for k, v in guessed.items():
        if k not in keys:
            keys.append(k)
        need[k] = list(dict.fromkeys((need.get(k) or []) + list(v)))
    st["missing"] = {"keys": keys, "unknown": unknown, "guessed": sorted(guessed)}
    note = f"缺 {len(keys)} 个包"
    if guessed:
        note += f"（其中 {len(guessed)} 个按社区映射表推定）"
    if unknown:
        covered = sum(len(v) for v in guessed.values())
        rest = max(0, len(unknown) - covered)
        if rest:
            note += f"；另有 {rest} 个节点说不出来源，建好后需手动补"
    # 新环境是从零链接节点包的（不会自动继承别的环境装过的东西），缺得多是必然的。
    # 装过的包会留在共享池 nodepacks 里，下一个环境装同一个包时直接链接，不再重新下载。
    pool_n = len(ana.get("packages_installed") or [])
    if pool_n <= 8:
        note += f"。本环境现有 {pool_n} 个节点包，装过的会留在共享池，下次直接链接"
    mark("analyze", "按工作流算缺包", "done", note)

    label = f"装 {len(keys)} 个节点包"
    if keys:
        mark("install", label, "running")
        run_wfinstall(cfg, dirs, name, keys, True, need, False)
        job = _read_job(dirs, name)
        if job.get("status") != "done":
            stop_at("install", label, str(job.get("msg") or "装包失败"))
            return
        okn = job.get("ok")
        bad = job.get("failed") or []
        okn = okn if isinstance(okn, int) else (len(keys) - len(bad))
        st["install"] = {"ok": okn, "failed": bad}
        mark("install", label, "done", f"成功 {okn} 个" + (f"，失败 {len(bad)} 个" if bad else ""))
    else:
        mark("install", "装节点包", "done", "没有缺的包")

    # 4) 收尾预检：装完包必须重算，否则报的还是装之前的状态
    mark("preflight", "收尾预检", "running")
    pf = _preflight(cfg, dirs, name)
    st["preflight"] = {"block": pf.get("block"), "warn": pf.get("warn"), "ok": pf.get("ok"),
                       "rows": pf.get("rows") or []}
    block = pf.get("block") or 0
    # 旁路/静音节点上的缺失既不装包也不拦执行，但打开界面会看到它们标红。
    # 只说「可以直接启动」，用户进 ComfyUI 看到一片红节点会以为环境建坏了——
    # 实测一份 97 节点的工作流就有 5 种 12 个红节点，必须在这里先讲清楚。
    parked_nodes = int(ana.get("missing_parked") or 0)
    parked_models = int(ana.get("models_missing_parked") or 0)
    parked_note = ""
    if parked_nodes or parked_models:
        bits = []
        if parked_nodes:
            bits.append(f"{parked_nodes} 种节点")
        if parked_models:
            bits.append(f"{parked_models} 个模型")
        parked_note = f"；另有 {'、'.join(bits)}只在旁路/静音节点上，界面里会标红，不影响运行"
    mark("preflight", "收尾预检", "done", "可以直接启动" if not block else f"还有 {block} 项要处理")
    st["status"] = "done"
    st["msg"] = ("环境建好了，可以直接启动" if not block else f"环境建好了，但预检还有 {block} 项阻塞") + parked_note
    save()
    paths.log(cfg, f"web wfnew {name}: done port={st['port']} keys={len(keys)} block={block}")


def _profile_runtime(dirs: dict, name: str) -> tuple[Path, Path]:
    """按清单取「源包 python」和「引擎 python」——overlay 要拿这两个对比/安装。"""
    pdir = dirs["profiles"] / name
    head = launch._read_toml_head(pdir / "profile.toml")
    src = Path(head.get("source_package") or "")
    src_py = src / "python" / "python.exe"
    if not src_py.exists():
        raise SystemExit(f"来源包缺 python：{src_py}")
    eng_py = dirs["engines"] / head.get("engine", "") / "python" / "python.exe"
    if not eng_py.exists():
        raise SystemExit(f"引擎不存在：{eng_py}（清单里的 engine 对不上引擎池）")
    return src_py, eng_py


def run_nodedeps(cfg: dict, dirs: dict, name: str, node: str) -> None:
    """单节点装依赖：写 deps\\overlay.json（读改写，不许冲掉 overlay.build 那段）。"""
    _write_job(dirs, name, {"kind": "node-deps", "status": "running", "node": node,
                            "at": datetime.now().isoformat(timespec="seconds")})
    try:
        rec = nodedeps.install(cfg, dirs, name, node)
        _write_job(dirs, name, {
            "kind": "node-deps", "status": "done", "node": node,
            "at": datetime.now().isoformat(timespec="seconds"),
            "installed": len(rec["installed"]),
            "failed": rec["failed"],
            "shielded": rec["shielded"],
            "skipped": len(rec["skipped"]),
            "escaped": rec.get("escaped") or [],
            "smoke": rec["smoke"],
            "shadow": rec.get("shadow") or [],
            # 带回「这次新增了几个包」：界面据此决定要不要给「回到操作前」的入口。
            # 没新增（全部失败）就不给——本来就还在操作前，没有可回的东西。
            "rollback": rec.get("rollback") or {},
        })
        paths.log(cfg, f"web node-deps {name} <- {node}: ok={len(rec['installed'])} fail={len(rec['failed'])}")
    except SystemExit as exc:
        _write_job(dirs, name, {"kind": "node-deps", "status": "error", "node": node, "msg": str(exc)})
    except Exception as exc:  # noqa: BLE001
        _write_job(dirs, name, {"kind": "node-deps", "status": "error", "node": node,
                                "msg": f"{type(exc).__name__}: {exc}"})


def run_wfinstall(cfg: dict, dirs: dict, name: str, keys: list[str], with_deps: bool,
                  need: dict | None = None, resume: bool = False) -> None:
    """缺失包批量装：clone/复用 → junction → 各自依赖。逐包落 job，界面能看着走。"""
    _write_job(dirs, name, {"kind": "wf-install", "status": "running", "keys": keys,
                            "at": datetime.now().isoformat(timespec="seconds")})

    def prog(i: int, n: int, key: str) -> None:
        _write_job(dirs, name, {"kind": "wf-install", "status": "running", "keys": keys,
                                "step": f"{i}/{n}", "current": key,
                                "at": datetime.now().isoformat(timespec="seconds")})

    try:
        res = wfpacks.install(cfg, dirs, name, keys, with_deps=with_deps, progress=prog,
                              missing=need or {}, resume=resume)
        _write_job(dirs, name, {"kind": "wf-install", "status": "done",
                                "at": datetime.now().isoformat(timespec="seconds"), **res})
        paths.log(cfg, f"web wf-install {name}: ok={res['ok']} fail={res['failed']}")
    except SystemExit as exc:
        _write_job(dirs, name, {"kind": "wf-install", "status": "error", "msg": str(exc)})
    except comfyver.NoGit as exc:
        # 整批装不下去，但要说清是缺 git，而不是丢一串 WinError 2
        _write_job(dirs, name, {"kind": "wf-install", "status": "error",
                                "msg": str(exc), "no_git": True})
    except Exception as exc:  # noqa: BLE001
        _write_job(dirs, name, {"kind": "wf-install", "status": "error",
                                "msg": f"{type(exc).__name__}: {exc}"})


def _wf_doc(body: dict) -> tuple[dict | None, str]:
    """界面格式 / API 格式都认；粘贴的 doc 优先于路径。"""
    doc = body.get("doc")
    if not doc and body.get("path"):
        p = Path(str(body["path"]))
        if not p.is_file():
            return None, f"文件不存在：{p}"
        try:
            doc = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except ValueError as exc:
            return None, f"这个文件不是合法 JSON：{exc}"
    if not isinstance(doc, dict):
        return None, "缺工作流内容（粘贴 JSON 或给个文件路径）"
    return doc, ""


def run_overlay(cfg: dict, dirs: dict, name: str, mode: str) -> None:
    _write_job(dirs, name, {"kind": f"overlay-{mode}", "status": "running", "at": datetime.now().isoformat(timespec="seconds")})
    try:
        src_py, eng_py = _profile_runtime(dirs, name)
        p = overlay.plan(src_py, eng_py)
        head = {
            "source_count": p["source_count"],
            "engine_count": p["engine_count"],
            "missing": len(p["missing"]),
            "drift": len(p["drift"]),
        }
        if mode == "plan":
            _write_job(dirs, name, {
                "kind": "overlay-plan", "status": "done", "at": datetime.now().isoformat(timespec="seconds"),
                **head,
                "sample": [f"{r['name']} {r['version']}" for r in p["missing"][:12]],
            })
            return
        man = overlay.build(cfg, dirs, name, src_py, eng_py)
        _write_job(dirs, name, {
            "kind": "overlay-build", "status": "done", "at": datetime.now().isoformat(timespec="seconds"),
            **head,
            "installed": len(man.get("pypi_installed") or []),
            "copied": len(man.get("copied_from_package") or []),
            "unresolved": man.get("unresolved") or [],
            "size_gb": man.get("size_gb"),
        })
        paths.log(cfg, f"web overlay-build {name}: {man.get('size_gb')} GB")
    except SystemExit as exc:
        _write_job(dirs, name, {"kind": f"overlay-{mode}", "status": "error", "msg": str(exc)})
    except Exception as exc:  # noqa: BLE001
        _write_job(dirs, name, {"kind": f"overlay-{mode}", "status": "error", "msg": f"{type(exc).__name__}: {exc}"})


def run_basedeps(cfg: dict, dirs: dict, name: str) -> None:
    """把这份 ComfyUI 源码的 requirements 装进本环境 deps。

    单独一个后台任务而不是挂在物化里：装依赖要联网、几百 MB、可能失败；物化本身是
    「抄目录」，几秒钟的事。混在一起，物化的成败就说不清了。
    """
    _write_job(dirs, name, {"kind": "basedeps", "status": "running", "at": datetime.now().isoformat(timespec="seconds")})
    try:
        doc = basedeps.install(cfg, dirs, name)
        _write_job(dirs, name, {
            "kind": "basedeps", "status": "done", "at": datetime.now().isoformat(timespec="seconds"),
            "installed": doc.get("installed"),
            "failed": doc.get("failed") or [],
            "verify": doc.get("verify"),
        })
        paths.log(cfg, f"web basedeps {name}: 装 {doc.get('installed')} 个，失败 {len(doc.get('failed') or [])} 个")
    except SystemExit as exc:
        _write_job(dirs, name, {"kind": "basedeps", "status": "error", "msg": str(exc)})
    except Exception as exc:  # noqa: BLE001
        _write_job(dirs, name, {"kind": "basedeps", "status": "error", "msg": f"{type(exc).__name__}: {exc}"})


def run_create(cfg: dict, dirs: dict, name: str, source: str, engine: str) -> None:
    """空白新建：只有源码的包 → 清单（引擎由用户点名）。

    与 run_propose 的差别：engine 不猜，来自请求；origin 记成 blank，
    以后看清单就知道这台环境的运行时是「外挂引擎」而不是「原包自带」。
    """
    _write_job(dirs, name, {"kind": "create", "status": "running", "at": datetime.now().isoformat(timespec="seconds")})
    pdir = dirs["profiles"] / name
    try:
        if (pdir / "profile.toml").exists():
            raise SystemExit(f"环境已存在：{name}")
        src = newenv.check_source(Path(source))["path"]
        meta = newenv.engine_meta(dirs, engine)
        data = newenv.describe(Path(src), meta)
        port = profile.next_port(cfg, dirs["profiles"])
        toml_path = profile.write_profile(dirs["profiles"], name, data, port, cfg, engine=engine, origin="blank")
        (pdir / "state").mkdir(parents=True, exist_ok=True)
        (pdir / "state" / "scan.json").write_text(
            json.dumps({"cfg_data_root": cfg["data_root"], "scan": data}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        rows = profile.preflight(data, cfg)
        _write_job(dirs, name, {
            "kind": "create", "status": "done", "at": datetime.now().isoformat(timespec="seconds"),
            "toml": str(toml_path), "engine": engine, "port": port, "rows": rows,
        })
        paths.log(cfg, f"web create {name}: source={src} engine={engine} port={port}")
    except SystemExit as exc:
        _write_job(dirs, name, {"kind": "create", "status": "error", "msg": str(exc)})
    except Exception as exc:  # noqa: BLE001
        _write_job(dirs, name, {"kind": "create", "status": "error", "msg": f"{type(exc).__name__}: {exc}"})


def _engines(dirs: dict) -> list[dict]:
    """给向导用的轻量引擎清单：只读 engine.json，不算体积（算体积要遍历几 GB）。"""
    rows: list[dict] = []
    root = dirs["engines"]
    if not root.is_dir():
        return rows
    for p in sorted(root.glob("*/engine.json")):
        if "@" in p.parent.name:
            continue
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        exe = pool.pick_exe(meta, p.parent)
        borrowed = bool(meta.get("borrowed"))
        src = str(meta.get("python_dir") or "").strip()
        try:
            src_ok = (not borrowed) or (bool(src) and Path(src).is_dir())
        except OSError:
            src_ok = False
        rows.append({
            "id": p.parent.name,  # 与清单对齐：engine 写的是目录名，不是 engine.json 里的 id
            "borrowed": borrowed,
            "python": meta.get("python") or "",
            "torch": meta.get("torch") or "",
            "cuda": meta.get("cuda") or "",
            "from": src,
            "exe_ok": exe.is_file(),
            "src_ok": src_ok,
        })
    return rows


def _wf_count(wfdir: Path) -> int:
    """这个环境界面左侧「工作流」里能看到几份。目录不存在就 0，不为了数数去建目录。"""
    try:
        return sum(1 for p in wfdir.iterdir() if p.is_file() and p.suffix.lower() == ".json")
    except OSError:
        return 0


def _env(cfg: dict, dirs: dict, pdir: Path) -> dict:
    toml = pdir / "profile.toml"
    head = launch._read_toml_head(toml)
    port = int(head.get("port") or 0)
    run = pdir / "state" / "run.json"
    running = bool(port) and _listening(port)
    pid = ""
    if run.exists():
        try:
            pid = json.loads(run.read_text(encoding="utf-8")).get("pid", "")
        except (json.JSONDecodeError, OSError):
            pid = ""
    man = pdir / "state" / "materialize.json"
    mat = {}
    if man.exists():
        try:
            mat = json.loads(man.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            mat = {}
    logs = sorted((pdir / "state" / "logs").glob("comfy-*.log")) if (pdir / "state" / "logs").is_dir() else []
    nodes = mat.get("custom_nodes") or []
    # profile.toml 里的 comfyui 可能是空串（早期版本创建时拿不到 commit 就写空了）。
    # 界面直接显示空会让人以为"没装好"，而实际来源就记在物化记录里，取目录名当版本。
    comfy = (head.get("comfyui", "") or "")
    if not comfy:
        wt = str(mat.get("source_worktree") or "")
        if wt:
            comfy = Path(wt).name
    ovl = pdir / "deps" / "overlay.json"
    ov = {}
    if ovl.exists():
        try:
            ov = json.loads(ovl.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            ov = {}
    return {
        "name": head.get("name") or pdir.name,
        "engine": head.get("engine", ""),
        "comfyui": comfy[:8],
        "port": port,
        "materialized": head.get("materialized") == "true",
        "source_package": head.get("source_package", ""),
        "running": running,
        "pid": pid,
        "models_gb": round(float(mat.get("models_shared_gb") or 0), 1),
        "nodes_shared": sum(1 for n in nodes if n.get("kind") in ("link", "junction")),
        "nodes_private": sum(1 for n in nodes if n.get("kind") == "copy"),
        "overlay_pkgs": len(ov.get("pypi_installed") or []) + len(ov.get("copied_from_package") or []),
        "overlay_gb": round(float(ov.get("size_gb") or 0), 2),
        "overlay_unresolved": len(ov.get("unresolved") or []),
        "overlay_built": (ov.get("built") or "")[:16],
        "log_file": str(logs[-1]) if logs else "",
        "log_tail": _tail(logs[-1], 16) if logs else [],
        "base": str(pdir / "base"),
        # 写侧任务（装依赖/物化/装节点）现在是不是在跑 —— 界面靠它决定「中止任务」能不能点。
        # 直接读 state\web_job.json，不依赖 dirs，profile 摘要函数在别的调用点也用得上。
        "job": _job_status_of(pdir),
        # 本环境 ComfyUI 界面「工作流」面板里有多少份（就是 base\user\default\workflows 下的 .json）
        "wf_count": _wf_count(pdir / "base" / "user" / "default" / "workflows"),
    }


def _job_status_of(pdir: Path) -> str:
    """只读 web_job.json 的 status，读不到当 idle。"""
    f = pdir / "state" / "web_job.json"
    try:
        return str(json.loads(f.read_text(encoding="utf-8")).get("status") or "idle")
    except (OSError, ValueError):
        return "idle"


def _count_native_engines(dirs: dict) -> int:
    """引擎池里自建（engine.json 的 borrowed=false）有几个。借用型是指到来源包 python 的 junction。"""
    root = dirs["engines"]
    if not root.is_dir():
        return 0
    n = 0
    for d in root.iterdir():
        if not d.is_dir() or d.name.startswith(".") or "@old-" in d.name:
            continue
        f = d / "engine.json"
        if not f.exists():
            continue
        try:
            if json.loads(f.read_text(encoding="utf-8")).get("borrowed") is False:
                n += 1
        except (json.JSONDecodeError, OSError):
            pass
    return n


def _count_engines(dirs: dict) -> int:
    """引擎池里有效引擎数。

    不能直接数 engines\\ 下的条目：构建中途会留下 .build-<id> 半截目录，
    换引擎会留下 @old-<id> 备份，手放进来的杂物也在同一个目录里。
    判据与 _count_native_engines 一致——必须是带 engine.json 的真实目录。
    """
    root = dirs["engines"]
    if not root.is_dir():
        return 0
    n = 0
    for d in root.iterdir():
        if not d.is_dir() or d.name.startswith(".") or "@old-" in d.name:
            continue
        if (d / "engine.json").exists():
            n += 1
    return n


def _count_broken_engines(dirs: dict) -> int:
    """引擎池里跑不起来的个数（python\\python.exe 不存在）。

    为什么要有这个数：_count_engines 只数「带 engine.json 的真实目录」，
    而借用型引擎是指向别的整合包 python 目录的 junction —— 那个包被删/换盘之后，
    junction 变悬空，目录和 engine.json 都还在，计数照旧把它算成一台好引擎。
    引擎池页自己会按 exe_ok 标「来源已失效」，但总览的体检行只看 engines 总数，
    于是出现「引擎 5 个 ✓ 可用」而实际三台点起来就跑不动。
    判据与 /api/enginepool 的 exe_ok 保持一致：看这台自己的 python.exe 在不在。
    """
    root = dirs["engines"]
    if not root.is_dir():
        return 0
    n = 0
    for d in root.iterdir():
        if not d.is_dir() or d.name.startswith(".") or "@old-" in d.name:
            continue
        if not (d / "engine.json").exists():
            continue
        if not (d / "python" / "python.exe").exists():
            n += 1
    return n


def _count_sources(dirs: dict) -> int:
    """源码快照数。

    sources\\ 下除了 wt\\（快照）还有 mirror\\（裸镜像），直接数条目会把它们
    加在一起——1 个镜像 + 1 个快照目录就报「2 个快照」，与界面上的快照列表对不上。
    真正的快照在 sources\\wt\\<commit 前 12 位>。
    """
    wt = dirs["sources"] / "wt"
    if not wt.is_dir():
        return 0
    return sum(1 for d in wt.iterdir() if d.is_dir() and not d.name.startswith("."))


def _disk(dirs: dict) -> dict:
    """数据根所在盘的剩余空间，只回答「还装得下吗」这一件事。

    刻意不估「还能建几个环境」：每个环境多大取决于那份工作流要多少模型，
    拿平均数去推就是编数字。前端也只按这个数说「充足 / 偏紧 / 不够」。
    """
    try:
        root = dirs["profiles"].parent
        u = shutil.disk_usage(str(root))
        return {
            "path": str(root),
            "drive": root.drive or "",
            "free_gb": round(u.free / 1073741824, 1),
            "total_gb": round(u.total / 1073741824, 1),
        }
    except OSError:
        return {}


def collect(cfg: dict, dirs: dict) -> dict:
    envs = []
    pdir = dirs["profiles"]
    if pdir.is_dir():
        for toml in sorted(pdir.glob("*/profile.toml")):
            envs.append(_env(cfg, dirs, toml.parent))
    shared = {
        "engines": _count_engines(dirs),
        "engines_native": _count_native_engines(dirs),
        # 跑不起来的（python.exe 不在；典型是借用型 junction 的来源包被删或换盘）。
        # 总览靠它决定报「✓ 可用」还是「! N 个失效」，只看 engines 总数会误报。
        "engines_broken": _count_broken_engines(dirs),
        "nodepacks": len(list(dirs["nodepacks"].iterdir())) if dirs["nodepacks"].is_dir() else 0,
        "assets_bytes": _dir_bytes(dirs["assets"]),
        "sources": _count_sources(dirs),
        # 只给快照 id（目录名），不扫体积：源码树几万文件，为了一个列表去遍历不值
        "source_ids": sorted(
            d.name for d in (dirs["sources"] / "wt").iterdir()
            if d.is_dir() and not d.name.startswith(".")
        ) if (dirs["sources"] / "wt").is_dir() else [],
    }
    return {
        "app": {
            "name": cfg["app"]["name"],
            "version": cfg["app"]["version"],
            "subtitle": cfg["app"].get("subtitle", ""),
            "port": cfg["app"]["port"],
        },
        "envs": envs,
        "shared": shared,
        # 装包走哪个源：界面拿这个在引擎池旁边显示一行，国内用户看得出该改哪里。
        # torch 索引不在这里——它固定 pytorch 官方，改 pypi 镜像不影响它。
        "net": {
            "pypi_index": paths.pypi_index(cfg),
            "pypi_mirror": paths.is_mirror_index(cfg),
            "proxy": bool(str((cfg.get("net") or {}).get("proxy") or "").strip()),
        },
        "gpu": _gpu(),
        "disk": _disk(dirs),
        "now": datetime.now().strftime("%H:%M:%S"),
        "farm_log": _tail(dirs["logs"] / "farm.log", 10),
    }


# 拖进界面的模型权重要落到 ComfyUI 真正挂载的那一层。中央库（paths.lib_root）就是
# extra_model_paths.yaml 里 farm_assets 的 base_path，写这里所有环境都看得见；
# 写 profile\base\models 反而不在 yaml 里，落了也白落——v0.11.13 那次
# 「模型下完了 ComfyUI 里看不见」差的就是这一层。
MODEL_EXTS = {".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".onnx", ".sft"}

_CAT_RULES = (
    ("vae", ("vae",)),
    ("loras", ("lora", "lycoris")),
    ("controlnet", ("controlnet", "control_", "t2i-adapter")),
    ("upscale_models", ("upscale", "esrgan", "ultrasharp", "swinir", "hat_", "4x", "2x", "8x")),
    ("text_encoders", ("text_encoder", "text-encoder", "t5", "umt5", "clip_l", "clip_g",
                       "qwen", "-vl", "llama", "gemma", "byt5")),
    ("insightface", ("insightface", "buffalo")),
    ("embeddings", ("embedding", "textual_inversion")),
    ("diffusion_models", ("unet", "diffusion", "transformer", "minimax", "flux", "sd3")),
)


def model_cat_guess(fn: str) -> str:
    """按文件名猜该进哪个分类。猜不准不算错：前端把它当下拉框默认值，用户可以改。"""
    n = fn.lower()
    for cat, keys in _CAT_RULES:
        if any(k in n for k in keys):
            return cat
    return "checkpoints"


class Handler(BaseHTTPRequestHandler):
    server_version = "PigHoushFarm"

    def log_message(self, fmt, *args):  # 静音，避免刷屏
        return

    def _json(self, doc: dict, code: int = 200) -> None:
        body = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path: Path) -> None:
        if not path.is_file():
            self.send_error(404)
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(path.suffix.lower(), "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        cfg = paths.load_config()
        dirs = paths.ensure_dirs(cfg)
        if u.path in ("/", "/index.html"):
            self._file(WEB / "index.html")
        elif u.path.startswith("/static/"):
            target = (WEB / u.path.lstrip("/")).resolve()
            if WEB.resolve() in target.parents:
                self._file(target)
            else:
                self.send_error(403)
        elif u.path == "/api/state":
            self._json(collect(cfg, dirs))
        elif u.path == "/api/stats":
            self._json(_stats())
        elif u.path == "/api/overview":
            base = collect(cfg, dirs)
            self._json({"ok": True, **overview.build(cfg, dirs, base["envs"]),
                        "app": base["app"], "shared": base["shared"], "gpu": base["gpu"]})
        elif u.path == "/api/comfyver":
            # 只读：本地快照 + 谁在用 + 远端 tag。远端走代理，失败就退缓存
            doc = comfyver.tags(cfg, dirs, refresh=("refresh" in parse_qs(u.query)))
            loc = comfyver.local(dirs, with_size=True)
            refs: dict[str, list[str]] = {}
            for e in collect(cfg, dirs)["envs"]:
                # collect 给的是短 sha（8 位），快照目录是 12 位，按前缀对
                c = (e.get("comfyui") or "").strip()
                if c:
                    refs.setdefault(c, []).append(e["name"])
            for r in loc:
                r["envs"] = [n for c, names in refs.items() if r["commit"].startswith(c) for n in names]
            mirror = dirs["sources"] / "git" / "ComfyUI.git"
            self._json({"ok": True, "local": loc, "tags": doc.get("tags") or [],
                        "tags_ok": doc.get("ok"), "tags_at": doc.get("at"),
                        "tags_msg": doc.get("msg") or "",
                        "mirror": mirror.exists()})
        elif u.path == "/api/sources":
            # 源码快照页的只读清单：版本 / 体积 / 谁在用。
            # 不调 comfyver.tags()：那会顺手去碰远端 tag（走代理、可能几十秒），
            # 这一页只看本地盘上有什么。
            loc = comfyver.local(dirs, with_size=True)
            refs: dict[str, list[str]] = {}
            for e in collect(cfg, dirs)["envs"]:
                c = (e.get("comfyui") or "").strip()
                if c:
                    refs.setdefault(c, []).append(e["name"])
            for r in loc:
                r["envs"] = [n for c, names in refs.items() if r["commit"].startswith(c) for n in names]
            self._json({"ok": True, "items": loc})
        elif u.path == "/api/comfyver/gc":
            self._json({"ok": True, **comfyver.gc_plan(dirs, collect(cfg, dirs)["envs"])})
        elif u.path == "/api/packver":
            repo = (parse_qs(u.query).get("repo") or [""])[0]
            if not repo:
                self._json({"ok": False, "msg": "缺少 repo"}, 400)
                return
            try:
                self._json({"ok": True, **packpin.versions(dirs, cfg, repo)})
            except comfyver.NoGit as exc:
                # 池内版本的 commit 信息也是 git 读出来的，没装 git 时这条一起说人话
                self._json({"ok": False, "msg": str(exc), "no_git": True}, 400)
            except FileNotFoundError as exc:
                self._json({"ok": False, "msg": str(exc)}, 404)
        elif u.path == "/api/packupd":
            qs2 = parse_qs(u.query)
            repo = (qs2.get("repo") or [""])[0]
            ver = (qs2.get("ver") or [""])[0]
            if not repo or not ver:
                self._json({"ok": False, "msg": "缺少 repo / ver"}, 400)
                return
            try:
                res = packpin.updates(cfg, dirs, repo, ver)
            except comfyver.NoGit as exc:
                # 没装 git 时 FileNotFoundError 原本落进下面的 OSError 分支，
                # 显示成「[WinError 2] 系统找不到指定的文件」。单独接住，直接给能照着做的话。
                self._json({"ok": False, "msg": str(exc), "no_git": True}, 400)
                return
            except (subprocess.TimeoutExpired, OSError) as exc:
                self._json({"ok": False, "msg": f"查询上游失败：{exc}"}, 400)
                return
            paths.log(cfg, f"packupd {repo}/{ver}: behind={res.get('behind')} ok={res.get('ok')}")
            self._json(res)
        elif u.path == "/api/reveal":
            # 在资源管理器里打开成片目录。what=all → <DATA>\outputs 总根（每个工作流一个文件夹）；
            # 否则 → outputs\<name>（这个工作流的家，里面就是 output）。
            # dry=1 只回路径、不弹窗，验收和脚本用这个，免得抢用户的鼠标。
            # 注意：GET 分支没有 qs 这个变量（那只在 POST 里定义），这里自己解析。
            gq = parse_qs(u.query)
            what = (gq.get("what") or [""])[0]
            nm = (gq.get("name") or [""])[0]
            lib = (gq.get("lib") or [""])[0]
            srcid = (gq.get("src") or [""])[0]
            try:
                if srcid:
                    # 源码快照页的「打开目录」：只允许 sources\wt 下真实存在的快照目录，
                    # 不认任意路径，也不 mkdir（快照不存在就是不存在，别造个空目录骗人）。
                    if not re.fullmatch(r"[0-9a-f]{7,40}", srcid):
                        self._json({"ok": False, "msg": "快照 id 不合法"}, 400)
                        return
                    dest = dirs["sources"] / "wt" / srcid
                    if not dest.is_dir():
                        self._json({"ok": False, "msg": f"快照不存在：{srcid}"}, 404)
                        return
                elif lib:
                    # 模型库页的「打开」：只允许已登记的库根。任意路径一律拒绝，
                    # 免得这个只读页变成"能弹出电脑上任何文件夹"的口子。
                    dest = Path(lib)
                    if paths._norm_key(dest) not in modellib.known_roots(dirs, cfg):
                        self._json({"ok": False, "msg": "只能打开已登记的模型库根"}, 400)
                        return
                else:
                    dest = outdirs.out_root(dirs) if what == "all" else outdirs.env_home(dirs, nm)
            except ValueError as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            if not srcid:
                dest.mkdir(parents=True, exist_ok=True)
            dry = (gq.get("dry") or [""])[0] not in ("", "0")
            if not dry:
                try:
                    os.startfile(str(dest))  # type: ignore[attr-defined] — 只有 Windows 有
                except Exception as exc:  # noqa: BLE001 — 没有桌面会话/被策略拦
                    self._json({"ok": False, "msg": f"打不开资源管理器：{exc}", "path": str(dest)}, 500)
                    return
            self._json({"ok": True, "path": str(dest), "opened": not dry})
        elif u.path == "/api/env/survey":
            # 删环境前的代价清单：体积、私有节点、junction、素材、有没有在跑
            nm = (parse_qs(u.query).get("name") or [""])[0]
            if not nm or not (dirs["profiles"] / nm / "profile.toml").exists():
                self._json({"ok": False, "msg": f"环境不存在：{nm}"}, 400)
                return
            info = envmgr.survey(dirs, nm)
            port = info.get("port") or 0
            owner = launch.port_owner(port) if port else None
            job = (_read_job(dirs, nm) or {}).get("status", "")
            info["running"] = bool(owner)
            info["owner"] = {"pid": owner[0], "proc": owner[1]} if owner else None
            info["job"] = job
            info["can_remove"] = not owner and job != "running"
            if owner:
                info["block_reason"] = f"环境还在跑（pid {owner[0]} {owner[1]}），先点「停止」"
            elif job == "running":
                info["block_reason"] = "这个环境正在跑后台任务（构建/装依赖）：可以等它结束，也可以点「中止任务」把它停掉"
            else:
                info["block_reason"] = ""
            self._json(info)
        elif u.path == "/api/preflight":
            name = (parse_qs(u.query).get("name") or [""])[0]
            if not name or not (dirs["profiles"] / name / "profile.toml").exists():
                self._json({"ok": False, "msg": f"环境不存在：{name}"}, 400)
                return
            self._json(_preflight(cfg, dirs, name))
        elif u.path == "/api/importcheck":
            # GET：只回上次结果；没跑过就现算一次（毫秒级，纯读日志）
            name = (parse_qs(u.query).get("name") or [""])[0]
            if not name or not (dirs["profiles"] / name).is_dir():
                self._json({"ok": None, "msg": f"环境不存在：{name}"}, 400)
                return
            self._json(smoke.last(dirs, name) or smoke.check(cfg, dirs, name))
        elif u.path == "/api/job":
            name = (parse_qs(u.query).get("name") or [""])[0]
            doc = _read_job(dirs, name)
            # 启动进度单独附一份：web_job.json 是「装包/物化」的账，
            # 启动不能覆盖它，否则上一次工作流安装结果的 rows 会当场消失。
            if isinstance(doc, dict):
                sj = _read_start_job(dirs, name)
                if sj:
                    doc = {**doc, "start": sj}
            self._json(doc)
        elif u.path == "/api/wfnew":
            # 建环境进度：环境可能还没建好，只读 state/wfnew.json + 当前 job 摘要
            name = (parse_qs(u.query).get("name") or [""])[0]
            st = _read_wfnew(dirs, name)
            if not st:
                self._json({"ok": False, "msg": "这个环境还没有建环境记录"}, 404)
                return
            job = _read_job(dirs, name)
            self._json({"ok": True, **st,
                        "job": {"kind": job.get("kind"), "status": job.get("status"),
                                "msg": job.get("msg"), "step": job.get("step"),
                                "current": job.get("current")}})
        elif u.path == "/api/outputs/orphans":
            # 成片目录里没有环境认领的那些：删环境留下的、建环境前就存在的。
            # 不给入口的话，它们既不在侧栏也不在「成片」的跳转链里，只能靠人翻盘。
            try:
                rows = outdirs.orphans(dirs)
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "msg": f"{type(exc).__name__} {exc}"}, 500)
                return
            self._json({"ok": True, "items": rows, "count": len(rows),
                        # 顶栏那个数只数「真有成片」的目录；空壳目录单列一个数，
                        # 免得写成「无主成片 3」点进去三行全是 0 文件。
                        "count_files": sum(1 for r in rows if not r.get("empty")),
                        "root": str(outdirs.out_root(dirs))})
        elif u.path == "/api/launchargs":
            name = (parse_qs(u.query).get("name") or [""])[0]
            if not name or not (dirs["profiles"] / name / "profile.toml").exists():
                self._json({"ok": False, "msg": f"环境不存在：{name}"}, 400)
                return
            self._json(launchargs.describe(dirs, name))
        elif u.path == "/api/discover":
            qs2 = parse_qs(u.query)
            root = (qs2.get("root") or [""])[0].strip()
            if not root:
                roots = cfg.get("scan_roots") or []
                root = roots[0] if roots else ""
            if not root:
                self._json({"ok": False, "msg": "尚未设置扫描根目录：请在向导中填写，或在 config.json 的 scan_roots 中配置"}, 400)
                return
            try:
                # 默认下潜 3 层：本机自家的源码快照在 <DATA>\sources\wt\<commit>，正好第三层
                doc = discover.scan_root(Path(root), dirs["profiles"], depth=int((qs2.get("depth") or ["3"])[0]))
            except SystemExit as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            self._json({"ok": True, **doc})
        elif u.path == "/api/engines":
            self._json({"ok": True, "items": _engines(dirs)})
        elif u.path == "/api/uvboot":
            self._json(uvboot.probe(cfg))
        elif u.path == "/api/enginepool":
            self._json({"ok": True, "items": pool.engines(dirs)})
        elif u.path == "/api/nodepacks":
            self._json({"ok": True, "items": pool.nodepacks(dirs)})
        elif u.path == "/api/assets":
            doc = catalog.build(dirs, cfg)
            t = doc.get("totals") or {}
            try:
                (dirs["cache"] / "assets-summary.json").write_text(json.dumps({
                    "logical_gb": round(int(t.get("logical_bytes") or 0) / 1073741824, 1),
                    "actual_gb": round(int(t.get("physical_bytes") or 0) / 1073741824, 1),
                    "reclaim_gb": round(int(t.get("waste_bytes") or 0) / 1073741824, 1),
                    "files": int(t.get("files") or 0),
                    "at": datetime.now().isoformat(timespec="seconds"),
                }, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass
            self._json({"ok": True, **doc})
        elif u.path == "/api/assets/roots":
            # 当前生效的模型库根（主库 + 外部库）与最近一次扫描结果。
            # 这里只列目录名、不算体积：资产页真正的体积账在 /api/assets。
            # include_missing=True：被删掉的外部库根也要列出来，否则登记还在、界面
            # 上却找不到它，用户没有入口清理这条失效记录。
            roots, fell = paths.lib_roots(cfg, include_missing=True)
            items = []
            for r in roots:
                p: Path = r["path"]
                try:
                    cats = sorted(x.name for x in p.iterdir() if x.is_dir()) if p.is_dir() else []
                except OSError:
                    cats = []
                items.append({
                    "path": str(p),
                    "label": r["label"],
                    "writable": bool(r["writable"]),
                    "extra": bool(r["extra"]),
                    "exists": p.is_dir(),
                    "missing": not p.is_dir(),
                    "categories": cats,
                })
            self._json({"ok": True, "roots": items, "main_fallback": fell,
                        "scan": _read_libscan(dirs), "scanning": bool(_LIBSCAN["running"])})
        elif u.path == "/api/nettest":
            # 下载源连通性：六条路各探一次。和 /api/drives 一样是「点一下才知道」的
            # 只读探测——不写配置、不碰环境。每项 6 秒超时且并发，最慢约 6 秒返回。
            self._json(nettest.scan(cfg))
        elif u.path == "/api/drives":
            # 「点盘就扫」那排盘条的数据：整机所有盘（含一个库都没有的盘）+ 每块盘上
            # 已经登记了几个库。以前界面只列"有库的盘"，没库的盘直接不出现，于是想加
            # 一个盘上的库只能去点「选目录加库」弹系统目录框 —— 用户明确嫌这套不方便。
            # 这里只读：盘信息走 drives 缓存，库数取 modellib 缓存，不触发新扫描。
            gq = parse_qs(u.query)
            fresh = (gq.get("fresh") or [""])[0] not in ("", "0")
            dt = drives.scan(dirs["cache"], fresh=fresh)
            rows = drives.as_list(dt)
            try:
                ml = modellib.cached(dirs, cfg)
            except Exception:  # noqa: BLE001 — 库清单读坏了也不能让盘条打不开
                ml = {}
            by: dict[str, dict] = {}
            for g in ((ml or {}).get("drives") or []):
                by[str(g.get("drive") or "")] = g
            for r in rows:
                g = by.get(r["letter"]) or {}
                r["libs"] = len(g.get("roots") or [])
                r["lib_files"] = int(g.get("files") or 0)
                r["lib_bytes"] = int(g.get("bytes") or 0)
                r["lib_missing"] = int(g.get("missing") or 0)
            self._json({"ok": True, "drives": rows, "summary": drives.summarize(dt),
                        "libs_at": str((ml or {}).get("at") or "")})
        elif u.path == "/api/modellib":
            # 独立模型库页：盘 → 库 → 分类 → 文件，一屏直白看完"模型散在哪"。
            # fresh=1 跳过 5 分钟内存缓存（点「重扫」时用）。GET 分支没有 qs 变量，自己解析。
            gq = parse_qs(u.query)
            fresh = (gq.get("fresh") or [""])[0] not in ("", "0")
            self._json(modellib.cached(dirs, cfg, fresh=fresh))
        elif u.path == "/api/modelroots":
            # 某个环境挂哪些模型库、什么顺序。顺序就是 extra_model_paths.yaml 的段落
            # 顺序，也就是 ComfyUI 的搜索优先级（同名文件先出现者胜）。
            # 不传 name 时返回环境列表，让前端先让人挑环境。
            gq = parse_qs(u.query)
            name = (gq.get("name") or [""])[0].strip()
            fresh = (gq.get("fresh") or [""])[0] not in ("", "0")
            envs: list[str] = []
            try:
                envs = sorted(p.name for p in dirs["profiles"].iterdir()
                              if p.is_dir() and (p / "profile.toml").exists())
            except OSError:
                envs = []
            if name not in envs:
                self._json({"ok": False, "msg": f"环境不存在：{name}" if name else "还没选环境",
                            "envs": envs}, 404 if name else 200)
                return
            pdir = dirs["profiles"] / name
            dt = drives.scan(dirs["cache"], fresh=fresh)
            try:
                rows = modelroots.candidates(pdir, dirs, cfg)
            except Exception as exc:  # noqa: BLE001 — 清单读坏了要看到原因，不能只给 500
                self._json({"ok": False, "msg": f"读模型库清单失败：{exc}", "envs": envs}, 500)
                return
            for r in rows:
                letter = (Path(r["path"]).drive or "").upper()
                info = drives.of(letter, dt)
                r["drive"] = letter or "?"
                r["media"] = info.get("media") or ""
                r["bus"] = info.get("bus") or ""
                r["drive_model"] = info.get("model") or ""
                r["role_text"] = modelroots.ROLE_TEXT.get(r["role"], "外部库")
                # 能不能「删除」这条引用：中央库是本体（下载落盘位置），摘了下载器没处放。
                # 其余包括导入包自带的 models 都能删——前端按这个置灰，别给死键。
                r["can_forget"] = r["role"] != "assets"
            self._json({
                "ok": True, "name": name, "envs": envs, "roots": rows,
                "drives": dt, "drive_summary": drives.summarize(dt),
                "yaml": str(pdir / "base" / "extra_model_paths.yaml"),
                "list_file": str(modelroots.state_path(pdir)),
                "on_count": sum(1 for r in rows if r["on"]),
            })
        elif u.path == "/api/libdedupe":
            self._json({"ok": True, **libdedupe.plan(dirs), "journals": libdedupe.journals(dirs)})
        elif u.path == "/api/engine/presets":
            pr = enginemgr.presets(dirs)
            # 这里绝不用 engine.listing()：它要对每台引擎走一遍全目录算体积，
            # 五台几 GB 的引擎能把请求拖过 30 秒。体积只在 enginepool 里按需算。
            engs = []
            for mp in sorted(dirs["engines"].glob("*/engine.json")):
                if "@" in mp.parent.name:
                    continue
                try:
                    m = json.loads(mp.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                engs.append({"id": m.get("id") or mp.parent.name, "borrowed": bool(m.get("borrowed")),
                             "python": m.get("python"), "torch": m.get("torch"), "cuda": m.get("cuda")})
            staging = []
            for d in sorted(dirs["engines"].glob(".build-*")):
                staging.append({"name": d.name, "id": d.name[len(".build-"):]})
            self._json({"ok": True, "presets": pr, "engines": engs,
                        "staging": staging, "job": _read_ejob(dirs)})
        elif u.path == "/api/engine/job":
            self._json({"ok": True, **_read_ejob(dirs)})
        elif u.path == "/api/envengine":
            # 换引擎的只读预判：对池里每台别的引擎各算一遍「要不要重建依赖层」。
            # 只读 engine.json + 扫 deps 两层，不碰 engine.listing()（那个会遍历全目录算体积）。
            e_name = (parse_qs(u.query).get("name") or [""])[0]
            if not e_name:
                self._json({"ok": False, "msg": "缺少 name"}, 400)
                return
            pdir = dirs["profiles"] / e_name
            if not (pdir / "profile.toml").exists():
                self._json({"ok": False, "msg": f"环境不存在：{e_name}"}, 400)
                return
            cur_eng = str(launch._read_toml_head(pdir / "profile.toml").get("engine") or "")
            opts = []
            for mp in sorted(dirs["engines"].glob("*/engine.json")):
                eid = mp.parent.name
                if "@" in eid:
                    continue
                try:
                    m = json.loads(mp.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                row = {"id": eid, "python": m.get("python"), "torch": m.get("torch"),
                       "cuda": m.get("cuda"), "borrowed": bool(m.get("borrowed")),
                       "current": eid == cur_eng, "action": None, "why": None}
                if eid != cur_eng:
                    try:
                        p = engineswap.plan(cfg, dirs, e_name, eid)
                        row["action"] = p["action"]
                        row["abi_changed"] = p["abi_changed"]
                    except ValueError as exc:
                        row["why"] = str(exc)
                opts.append(row)
            self._json({"ok": True, "name": e_name, "current": cur_eng, "options": opts,
                        "deps": engineswap.deps_of(dirs, e_name)})
        elif u.path == "/api/packqueue":
            qs3 = parse_qs(u.query)
            nm = (qs3.get("name") or [""])[0]
            if not nm:
                # 不带 name = 跨环境的装包队列（全局），带 name 仍是那个环境自己的续装清单
                st = packrunner.read_state(dirs)
                self._json({"ok": True, "queue": st, "running": packrunner.is_running()})
                return
            q = wfpacks.queue_read(dirs, nm)
            self._json({"ok": True, "queue": q, "pending": wfpacks.pending(dirs, nm)})
        elif u.path == "/api/downloads":
            # 全局：模型下载队列 + 中央库实际落盘根（library 不存在时是回落根）
            self._json({"ok": True, "queue": dlq.read_state(dirs), "running": dlq.is_running(),
                        "lib": dlq.lib_info(cfg)})
        elif u.path == "/api/lib/intake":
            # 只读规划：把各来源包 models 里的模型收进中央库要复制多少、能硬链接多少。
            # 真入库走 POST（在同一路径，见 do_POST）——这里一个字节都不写。
            # ?fresh=1 跳过 30 秒缓存（界面上「重扫」用它）。
            try:
                self._json(libintake.plan(cfg, dirs, fresh="fresh=1" in (u.query or "")))
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "msg": f"计算失败：{type(exc).__name__} {exc}"}, 500)
        elif u.path == "/api/lib/queue":
            # 入库队列进度：running 那一条的 got/speed/eta 来自内存，不落盘
            self._json({"ok": True, "queue": librunner.read_state(dirs),
                        "running": librunner.is_running()})
        elif u.path == "/api/repo":
            # 列仓库里的文件：/api/repo?text=owner/repo[&site=hf|ms][&rev=main]
            qs4 = parse_qs(u.query)
            text = (qs4.get("text") or [""])[0]
            try:
                res = repo_mod.list_files(cfg, text,
                                          site=(qs4.get("site") or [""])[0],
                                          rev=(qs4.get("rev") or [""])[0])
            except ValueError as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "msg": f"列举失败：{type(exc).__name__} {exc}"}, 502)
                return
            # 顺带标出哪些库里已经有实体，界面就不用再发一轮请求
            for f in res["files"]:
                try:
                    kind, rel, dest = dlq.plan_dest(cfg, f["path"])
                except ValueError:
                    f["kind"], f["exists"] = "", False
                    continue
                f["kind"] = kind
                f["exists"] = dest.exists()
            self._json({"ok": True, **res, "lib": dlq.lib_info(cfg)["root"]})
        elif u.path == "/api/envnodes":
            name = (parse_qs(u.query).get("name") or [""])[0]
            if not name or not (dirs["profiles"] / name / "profile.toml").exists():
                self._json({"ok": False, "msg": f"环境不存在：{name}"}, 400)
                return
            self._json({"ok": True, **nodes.env_nodes(cfg, dirs, name)})
        elif u.path == "/api/envnodedeps":
            name = (parse_qs(u.query).get("name") or [""])[0]
            node = (parse_qs(u.query).get("node") or [""])[0]
            if not node:
                self._json({"ok": False, "msg": "缺少 node"}, 400)
                return
            try:
                self._json({"ok": True, **nodedeps.preview(dirs, name, node)})
            except SystemExit as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
        elif u.path == "/api/modelfile":
            # 拖文件归位第一步：只回答「这个文件该进哪个分类」，前端拿它渲下拉框。
            # 权限/是否真传由 POST 那一步决定，这里一个字节都不落盘。
            fn = Path((parse_qs(u.query).get("file") or [""])[0]).name
            lib, fallback = paths.lib_root(cfg)
            cat = model_cat_guess(fn) if fn else ""
            self._json({"ok": True, "file": fn, "cat": cat,
                        "cats": list(materialize.LIB_CATS),
                        "lib": str(lib), "lib_fallback": fallback,
                        "exists": bool(fn and cat and (lib / cat / fn).exists())})
        else:
            self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        name = (qs.get("name") or [""])[0]
        cfg = paths.load_config()
        dirs = paths.ensure_dirs(cfg)
        # 这个函数体里 `engine` 已经被当成「引擎 id 字符串」用了（选引擎的接口要读它），
        # 直接写 engine.request_stop 会变成 UnboundLocalError，HTTP 层表现为连接被掐断，
        # 前端只看到「请求失败」。所以模块另起一个名字。
        from ops import engine as engine_ops  # noqa: PLC0415
        ENGINE_PATHS = ("/api/engine/build", "/api/engine/remove", "/api/engine/staging")
        GLOBAL_PATHS = ("/api/comfyver/gc", "/api/comfyver/pull", "/api/packqueue/ctl", "/api/download",
                        "/api/downloads/ctl", "/api/repo/enqueue", "/api/relib",
                        "/api/lib/intake", "/api/lib/queue", "/api/lib/queue/ctl",
                        "/api/wfpeek",
                        "/api/assets/scan", "/api/assets/roots",
                        "/api/modellib/forget",
                        "/api/pick-folder",
                        "/api/outputs/orphan/remove",
                        "/api/modelfile",
                        "/api/reveal",
                        "/api/modelroots",
                        "/api/launchpresets",
                        "/api/shutdown",
                        "/api/uvboot")  # 不属于某个环境的全局动作（入库规划/入库是跨环境的；wfpeek 是还没建环境时先看工作流；拉 ComfyUI 源码与补 uv 是给还没有环境的机器用的；reveal 带 what=all 时没有 name；modelroots 的 name 在 body 里，自己校验环境是否存在）
        if not name and u.path not in GLOBAL_PATHS and u.path not in ENGINE_PATHS:  # gc/引擎池/队列控制是全局的
            self._json({"ok": False, "msg": "缺少 name"}, 400)
            return

        # propose / create 是「造环境」，此时 profile 还不存在，不能套用「环境必须已存在」的校验。
        if u.path not in ("/api/propose", "/api/create", "/api/wfnew") + GLOBAL_PATHS + ENGINE_PATHS:
            if not (dirs["profiles"] / name / "profile.toml").exists():
                self._json({"ok": False, "msg": f"环境不存在：{name}"}, 400)
                return

        if u.path == "/api/outputs/orphan/remove":
            # 只处理「outputs 下有目录、profiles 下没同名环境」的那种目录。
            # 环境还在的话这里直接拒——那种情况该走「删除环境」的勾选，别绕过它。
            try:
                res = outdirs.remove_orphan(cfg, dirs, name)
            except (ValueError, FileNotFoundError) as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "msg": f"{type(exc).__name__} {exc}"}, 500)
                return
            self._json({"ok": True, **res})
            return

        if u.path == "/api/env/remove":
            # 整个环境目录送回收站。共享池一个字节都不动——回收站删除不跟随 junction
            # （2026-12-22 用假目标实测过，见 ops/envmgr.py 的模块说明）。
            info = envmgr.survey(dirs, name)
            port = info.get("port") or 0
            owner = launch.port_owner(port) if port else None
            if owner:
                self._json({"ok": False, "msg": f"环境还在跑（pid {owner[0]} {owner[1]}），先停止再删"}, 409)
                return
            if (_read_job(dirs, name) or {}).get("status") == "running":
                self._json({"ok": False, "msg": "这个环境正在跑后台任务，等它结束再删"}, 409)
                return
            try:
                with_out = (qs.get("with_outputs") or [""])[0] not in ("", "0")
                res = envmgr.remove(cfg, dirs, name, with_outputs=with_out)
            except (ValueError, FileNotFoundError) as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            except Exception as exc:  # noqa: BLE001 — 占用中/权限/回收站都可能炸
                self._json({"ok": False, "msg": f"{type(exc).__name__} {exc}"}, 500)
                return
            self._json({"ok": True, **res})
            return

        if u.path == "/api/env/purge":
            # 只清本环境私有的东西（deps / 私有节点 / 素材），环境本身留着。
            # 共享池的引擎、快照、节点包不在白名单里——那是各自入口的事，从这边删会拆坏别人的环境。
            head = envmgr._toml_head(dirs["profiles"] / name / "profile.toml")
            port = head.get("port") or 0
            owner = launch.port_owner(port) if port else None
            if owner:
                self._json({"ok": False, "msg": f"环境还在跑（pid {owner[0]} {owner[1]}），先停止再清"}, 409)
                return
            if (_read_job(dirs, name) or {}).get("status") == "running":
                self._json({"ok": False, "msg": "这个环境正在跑后台任务，等它结束再清"}, 409)
                return
            tg = (parse_qs(u.query).get("targets") or [""])[0]
            try:
                res = envmgr.purge(cfg, dirs, name, [x for x in tg.split(",") if x])
            except (ValueError, FileNotFoundError) as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            except Exception as exc:  # noqa: BLE001 — 占用中/权限/回收站都可能炸
                self._json({"ok": False, "msg": f"{type(exc).__name__} {exc}"}, 500)
                return
            self._json({"ok": True, **res})
            return

        if u.path == "/api/importcheck":
            # 重新解析最近一份启动日志（纯读文件，毫秒级）
            self._json(smoke.check(cfg, dirs, name))
            return

        if u.path == "/api/uvboot":
            # 同步做，不做成 job：15 MB、一次就够，而且「装引擎」本来就等着它。
            try:
                res = uvboot.install(cfg)
            except Exception as exc:  # noqa: BLE001 — 下载/解压/杀软都可能在任意一步炸
                self._json({"ok": False, "msg": f"{type(exc).__name__} {exc}"}, 500)
                return
            paths.log(cfg, f"web uvboot: {'ok' if res.get('ok') else 'fail'} {res.get('msg', '')}")
            self._json(res, 200 if res.get("ok") else 400)
            return

        if u.path in ("/api/engine/build", "/api/engine/remove", "/api/engine/staging"):
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                body = {}
            if u.path == "/api/engine/build":
                job = _read_ejob(dirs)
                if job.get("status") == "running":
                    self._json({"ok": False, "msg": f"已有引擎正在构建：{job.get('id')}"}, 409)
                    return
                try:
                    enginemgr.check_spec(dirs, body)
                    # uv 缺失放在这里拦，而不是等后台线程跑到第一步才在 job 里报错：
                    # 新机第一次点「开始装」十有八九就是缺 uv，先说自己缺什么。
                    _uv_ready(cfg)
                except (ValueError, RuntimeError) as exc:
                    self._json({"ok": False, "msg": str(exc)}, 400)
                    return
                threading.Thread(target=run_engbuild, args=(cfg, dirs, dict(body)), daemon=True).start()
                self._json({"ok": True, "msg": f"开始装 {body.get('id')}：完成后自动切换，日志位于 engines\\.build-{body.get('id')}\\install.log"})
                return
            if u.path == "/api/engine/remove":
                try:
                    res = enginemgr.remove(cfg, dirs, str(body.get("id") or ""), force=bool(body.get("force")))
                except (ValueError, RuntimeError, FileNotFoundError) as exc:
                    self._json({"ok": False, "msg": str(exc)}, 400)
                    return
                self._json({"ok": True, **res, "msg": f"{res['id']} 已送进回收站（{res['freed_gb']} GB）"})
                return
            try:
                cleaned = enginemgr.clean_staging(dirs, str(body.get("id") or "") or None)
            except OSError as exc:
                self._json({"ok": False, "msg": f"清理失败：{exc}"}, 400)
                return
            self._json({"ok": True, "done": cleaned,
                        "msg": "已清理 " + ("、".join(cleaned) if cleaned else "无残留目录")})
            return

        if u.path == "/api/assets/scan":
            # 起步一次全机扫描（只读）。结果落 cache/libscan.json，前端轮询 GET。
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                body = {}
            if _LIBSCAN["running"]:
                self._json({"ok": False, "msg": "上一次扫描还没结束，稍等它跑完再看"}, 409)
                return
            roots = body.get("roots")
            if roots is not None and not isinstance(roots, list):
                self._json({"ok": False, "msg": "roots 必须是路径数组（不传=扫全部盘符）"}, 400)
                return
            _LIBSCAN["running"] = True
            _LIBSCAN["thread"] = threading.Thread(
                target=run_libscan, args=(cfg, dirs, roots, body.get("depth")), daemon=True
            )
            _LIBSCAN["thread"].start()
            self._json({"ok": True, "status": "running",
                        "note": "扫描在后台跑，几秒到一分钟；期间可以继续别的操作。"})
            return

        if u.path == "/api/assets/roots":
            # 保存勾选的外部库根。只写 config.json，不挂载、不改模型——
            # 要让 ComfyUI 真看见，还得在环境页点「重挂库」（会重写 extra_model_paths.yaml）。
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            roots = body.get("roots")
            remove = str(body.get("remove") or "").strip()
            add = body.get("add")
            if remove:
                # 移除一条失效登记：目录本来就不在了，这里只摘配置里的路径，不碰磁盘。
                try:
                    gone = remove_extra_root(cfg, remove)
                except (OSError, ValueError) as exc:
                    self._json({"ok": False, "msg": f"移除登记失败：{exc}"}, 400)
                    return
                if not gone:
                    self._json({"ok": False, "msg": "配置里没有这条外部库登记（可能已经移除过）"}, 404)
                    return
                modellib.invalidate()
                self._json({"ok": True, "removed": gone,
                            "note": "已从配置摘掉这条库根登记，磁盘上没有删任何文件。"
                                    "到环境页点「重挂库」让 extra_model_paths.yaml 同步。"})
                return
            if add is not None:
                # 追加一条登记（选目录加库用）。追加而不是覆盖：扫描只扫了一个目录，
                # 全量覆盖会把没参与这次扫描的已登记库一起冲掉。
                if not isinstance(add, list):
                    self._json({"ok": False, "msg": "add 必须是路径数组"}, 400)
                    return
                cur = (cfg.get("assets") or {}).get("extra_roots") or []
                if isinstance(cur, str):
                    cur = [cur]
                try:
                    clean = save_extra_roots(cfg, [str(x) for x in cur] + [str(x) for x in add])
                except ValueError as exc:
                    self._json({"ok": False, "msg": str(exc)}, 400)
                    return
                modellib.invalidate()
                self._json({"ok": True, "extra_roots": clean,
                            "note": "已加入配置。到环境页点「重挂库」后重启 ComfyUI 才会挂上这些库。"})
                return
            if not isinstance(roots, list):
                self._json({"ok": False, "msg": "roots 必须是路径数组"}, 400)
                return
            try:
                clean = save_extra_roots(cfg, roots)
            except ValueError as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            modellib.invalidate()
            self._json({"ok": True, "extra_roots": clean,
                        "note": "已写入配置。到环境页点「重挂库」后重启 ComfyUI 才会挂上这些库。"})
            return

        if u.path == "/api/modellib/forget":
            # 把一个库从「本机已知库」里摘掉：各环境清单里的 external 项 + config 的外部库登记。
            # 只改配置，磁盘上一个文件都不动。整合包本体（source）与中央库不给摘。
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                body = {}
            if not isinstance(body, dict):
                body = {}
            path = str(body.get("path") or "").strip()
            if not path:
                self._json({"ok": False, "msg": "需要 path"}, 400)
                return
            try:
                main = paths._norm_key(Path(modelroots.main_lib(cfg) or ""))
            except (OSError, ValueError):
                main = ""
            if main and paths._norm_key(Path(path)) == main:
                self._json({"ok": False, "msg": "这是 Farm 的中央库（收库目录），不能删。"
                                                "不想用某个环境就别在那个环境里勾它。"}, 400)
                return
            try:
                pdirs = sorted((p for p in dirs["profiles"].iterdir()
                                if (p / "profile.toml").exists()), key=lambda p: p.name.lower())
            except OSError:
                pdirs = []
            touched, blocked = [], []
            for pdir in pdirs:
                try:
                    roots = modelroots.ensure(pdir, cfg)
                except (OSError, ValueError):
                    continue
                idx = modelroots.find(roots, path)
                if idx < 0:
                    continue
                # 整合包自带的 models 也照删：它和别的库一样只是一条引用，用户完全可能
                # 「模型都在 E 盘、这份导入包自带的不用」。以前这里把它列进 blocked，
                # 结果就是界面上那个红键永远点不动。磁盘文件一个都不动。
                try:
                    modelroots.save(pdir, modelroots.remove(roots, path))
                except (OSError, ValueError):
                    continue
                touched.append(pdir.name)
            from_cfg = False
            try:
                from_cfg = bool(remove_extra_root(cfg, path))
            except (OSError, ValueError):
                from_cfg = False
            if not touched and not from_cfg:
                if blocked:
                    self._json({"ok": False, "msg": "这是「" + "、".join(blocked)
                                + "」的整合包自带模型目录，删了那个环境就没模型根了。"
                                "不想用就别在那个环境里勾它。"}, 400)
                else:
                    self._json({"ok": False, "msg": "没找到这条库根（可能已经删过）"}, 404)
                return
            for n in touched:
                try:
                    materialize.regen_model_paths(cfg, dirs, n)
                except (OSError, ValueError):
                    pass
            modellib.invalidate()
            self._json({"ok": True, "envs": touched, "blocked": blocked,
                        "from_config": from_cfg,
                        "note": "已从配置里摘掉这条库根，磁盘上没删任何文件。"
                                "开着的引擎要重启才会不再扫它。"})
            return

        if u.path == "/api/modelroots":
            # 改某个环境的模型库清单：这个环境挂哪些库、什么顺序。
            # 改完立刻重写 extra_model_paths.yaml —— 顺序是 ComfyUI 的搜索优先级，
            # 存着不落盘等于没改。但 ComfyUI 只在启动时读一次 yaml，所以要重启引擎生效。
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                body = {}
            if not isinstance(body, dict):
                body = {}
            name = str(body.get("name") or "").strip()
            action = str(body.get("action") or "").strip()
            path = str(body.get("path") or "").strip()
            pdir = dirs["profiles"] / name if name else None
            if pdir is None or not (pdir / "profile.toml").exists():
                self._json({"ok": False, "msg": f"环境不存在：{name or '（没传 name）'}"}, 404)
                return
            try:
                roots = modelroots.ensure(pdir, cfg)
                if action == "toggle":
                    if not path:
                        self._json({"ok": False, "msg": "toggle 需要 path"}, 400)
                        return
                    roots = modelroots.toggle(roots, path, bool(body.get("on", True)))
                elif action == "move":
                    roots = modelroots.move(roots, path, int(body.get("delta") or 0))
                elif action == "add":
                    if not path:
                        self._json({"ok": False, "msg": "add 需要 path"}, 400)
                        return
                    if not Path(path).is_dir():
                        self._json({"ok": False, "msg": f"目录不存在：{path}"}, 400)
                        return
                    roots = modelroots.add(roots, path, str(body.get("role") or "external"))
                elif action == "remove":
                    roots = modelroots.remove(roots, path)
                elif action == "reset":
                    # 丢掉清单、重新按现 yaml 反推（把手工改过的 yaml 认回来）
                    roots = modelroots.reset(pdir, cfg)
                elif action == "order":
                    # 整表覆盖（拖拽/批量排序）：只认清单里已有的路径，不接受任意目录
                    want = body.get("paths")
                    if not isinstance(want, list):
                        self._json({"ok": False, "msg": "order 需要 paths 数组"}, 400)
                        return
                    by = {modelroots._norm(r["path"]): r for r in roots}
                    ordered = []
                    for p in want:
                        k = modelroots._norm(str(p))
                        if k in by:
                            ordered.append(by.pop(k))
                    roots = ordered + [r for r in roots if modelroots._norm(r["path"]) in by]
                else:
                    self._json({"ok": False, "msg": f"不认识的操作：{action or '（空）'}"}, 400)
                    return
                modelroots.save(pdir, roots)
                one = materialize.regen_model_paths(cfg, dirs, name)
            except (OSError, ValueError) as exc:
                self._json({"ok": False, "msg": f"保存失败：{exc}"}, 400)
                return
            modellib.invalidate()
            # 回一份最新的完整清单，前端直接重绘，不用再打一次 GET
            dt = drives.scan(dirs["cache"])
            rows = modelroots.candidates(pdir, dirs, cfg)
            for r in rows:
                letter = (Path(r["path"]).drive or "").upper()
                info = drives.of(letter, dt)
                r["drive"] = letter or "?"
                r["media"] = info.get("media") or ""
                r["bus"] = info.get("bus") or ""
                r["drive_model"] = info.get("model") or ""
                r["role_text"] = modelroots.ROLE_TEXT.get(r["role"], "外部库")
                # 能不能「删除」这条引用：中央库是本体（下载落盘位置），摘了下载器没处放。
                # 其余包括导入包自带的 models 都能删——前端按这个置灰，别给死键。
                r["can_forget"] = r["role"] != "assets"
            # 口径统一：on_count 一律是本环境「勾上的库」个数（与 GET 一致）。
            # written 才是真正写进 yaml 的段数——路径不存在的会被跳过，两者可能不等，
            # 前端要按 on_count 报数，别拿段数当库数骗人。
            sections = [r["label"] for r in roots if r["on"]]
            self._json({
                "ok": True, "name": name, "roots": rows, "envs": sorted(
                    p.name for p in dirs["profiles"].iterdir()
                    if p.is_dir() and (p / "profile.toml").exists()),
                "yaml": str(one.get("yaml") or ""),
                "on_count": sum(1 for r in rows if r["on"]),
                "written": len(sections),
                "sections": sections,
                "need_restart": True,
                "note": "已写入清单并重写 extra_model_paths.yaml。"
                        "ComfyUI 只在启动时读这份文件，重启该环境的引擎后才生效。",
            })
            return

        if u.path == "/api/pick-folder":
            # 服务端在桌面弹系统选目录框（与 PigHoush Tela 的 /api/pick-folder 同款）。
            # 会阻塞这次请求直到用户选完或取消，一请求一线程，不挡别的操作。
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                body = {}
            title = str(body.get("title") or "选一个目录")
            initial = str(body.get("initial") or "")
            try:
                chosen = _ask_directory(title, initial)
            except Exception as exc:  # noqa: BLE001 — 没桌面/没 tk 都要能报出来
                self._json({"ok": False, "msg": f"弹不出选目录框：{type(exc).__name__} {exc}"}, 500)
                return
            self._json({"ok": True, "cancelled": not chosen, "path": chosen})
            return

        if u.path == "/api/lib/intake":
            # 真入库。body 带 "async": true 就丢后台队列（能看进度、能停），
            # 不带就走同步小批量（脚本用，单次 20 个 / 20 GB）。
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            try:
                kw = dict(smallest=int(body.get("smallest") or 0),
                          max_bytes=int(body.get("max_bytes") or 0),
                          picks=body.get("picks") or None)
                res = libintake.enqueue(cfg, dirs, **kw) if body.get("async") else libintake.apply(cfg, dirs, **kw)
            except ValueError as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "msg": f"入库失败：{type(exc).__name__} {exc}"}, 500)
                return
            self._json(res)
            return

        if u.path == "/api/lib/queue/ctl":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            try:
                st = librunner.ctl(cfg, dirs, str(body.get("action") or ""))
            except ValueError as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            self._json({"ok": True, "queue": st, "running": librunner.is_running()})
            return

        if u.path == "/api/envengine":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                body = {}
            job = _read_job(dirs, name)
            if job.get("status") == "running":
                self._json({"ok": False, "msg": f"这个环境正在跑 {job.get('kind')}，请等待其结束后再切换"}, 409)
                return
            try:
                res = engineswap.apply(cfg, dirs, name, str(body.get("engine") or ""),
                                       rebuild=bool(body.get("rebuild")))
            except ValueError as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            rebound = bool(body.get("rebuild"))
            if rebound:
                # 依赖层清空了就必须重装，否则环境启动就报「不是有效的 Win32 程序」
                threading.Thread(target=run_overlay, args=(cfg, dirs, name, "build"), daemon=True).start()
            paths.log(cfg, f"web envengine {name}: {res['from']} -> {res['to']} rebuild={rebound}")
            msg = f"已换到 {res['to']}"
            if rebound:
                msg += "，依赖层已清空，正在按新引擎重装（看「依赖」那条状态）"
            elif res["need_rebuild"]:
                msg += "——python 版本变了，依赖层还没重建，启动前必须重建"
            self._json({"ok": True, **res, "msg": msg})
            return

        if u.path == "/api/modelfile":
            # 把拖进来的权重直接写进中央库 models\<分类>\。
            # 走原始字节 body（不是 multipart）：前端 XHR 直接发 File，浏览器不用组表单，
            # 服务端也不用解析分片头——模型动辄十几 GB，能少一层是一层。
            # 全程 .part 临时文件 + rename，中途断了不会留半个坏文件冒充可用模型。
            cat = (qs.get("cat") or [""])[0]
            fn = Path((qs.get("file") or [""])[0]).name  # 只取文件名，挡掉 ..\ 之类的路径穿越
            if not fn:
                self._json({"ok": False, "msg": "缺少 file"}, 400)
                return
            if cat not in materialize.LIB_CATS:
                self._json({"ok": False, "msg": f"分类不认识：{cat}"}, 400)
                return
            lib, _fallback = paths.lib_root(cfg)
            dst_dir = lib / cat
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst = dst_dir / fn
            if dst.exists():
                self._json({"ok": False, "msg": f"库里已有同名文件，不覆盖：{dst}"}, 409)
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                self._json({"ok": False, "msg": "没收到内容"}, 400)
                return
            tmp = dst.with_name(dst.name + ".part")
            got = 0
            try:
                with tmp.open("wb") as fh:
                    left = length
                    while left > 0:
                        chunk = self.rfile.read(min(1 << 20, left))
                        if not chunk:
                            break
                        fh.write(chunk)
                        got += len(chunk)
                        left -= len(chunk)
                if got != length:
                    tmp.unlink(missing_ok=True)
                    self._json({"ok": False, "msg": f"只收到 {got}/{length} 字节，已丢弃"}, 400)
                    return
                tmp.replace(dst)
            except OSError as exc:
                tmp.unlink(missing_ok=True)
                self._json({"ok": False, "msg": f"写盘失败：{exc}"}, 500)
                return
            paths.log(cfg, f"web modelfile {fn} -> models/{cat} ({got} 字节)")
            self._json({"ok": True, "path": str(dst), "bytes": got,
                        "msg": f"已归位到 models/{cat}/{fn}"})
            return

        if u.path == "/api/start":
            # 显存被占时不再硬拒：先回 need_confirm，由前端问一句「仍要启动？」，
            # 确认后带 force=1 再来。原来的硬拒会让「另一个环境在跑」「浏览器占掉 3 GB」
            # 这两类很常见的情况在网页上完全走不通，而 CLI 的 start 本来就是提示后继续。
            # 带 cfg 才读得到 config.json 的 launch.gpu_busy_mb。
            busy = launch.gpu_busy(cfg)
            force = (qs.get("force") or [""])[0] == "1"
            if busy and not force:
                self._json({"ok": False, "need_confirm": True,
                            "msg": f"显存已被占用：{busy}"}, 409)
                return
            if busy and force:
                paths.log(cfg, f"web start {name} 用户确认后强制启动（{busy}）")

            def run() -> None:
                notes: list[str] = []
                stop = threading.Event()

                def snap(msg: str, status: str, **extra) -> None:
                    _write_start_job(dirs, name, {
                        "kind": "start", "status": status,
                        "at": datetime.now().isoformat(timespec="seconds"),
                        "msg": msg, "notes": list(notes), **extra,
                    })

                def tick() -> None:
                    # 启动要 1–4 分钟（依赖探测 20s、ComfyUI 加载几十秒到几分钟）。
                    # 每 2 秒把「现在走到哪一步」刷进 start job：否则界面只有一句
                    # 「已提交启动」，跟点了没反应一样——这正是人报的那个毛病。
                    while not stop.wait(2):
                        snap(notes[-1] if notes else "已开始启动", "running")

                snap("已开始启动", "running")
                threading.Thread(target=tick, daemon=True).start()
                try:
                    rc = launch.start(cfg, dirs, name, notes=notes)
                except SystemExit as exc:
                    # 只写日志的话，前端只会看到「转了一圈还是没起来」，原因藏在 farm.log 里。
                    # 启动前的依赖探测（缺 yaml/torchsde）就是靠这条把人话送到界面上。
                    msg = str(exc)
                    paths.log(cfg, f"web start {name} 失败：{msg}")
                    snap(msg, "error", rc=1)
                except Exception as exc:  # noqa: BLE001
                    msg = f"{type(exc).__name__}: {exc}"
                    paths.log(cfg, f"web start {name} 崩了：{msg}")
                    snap(msg, "error", rc=1)
                else:
                    # 返回码语义（launch.start）：0 就绪或本来就在跑、2 起来就退出、
                    # 3 等超时没开端口。以前这些只 print 到控制台，界面一片沉默；
                    # 现在把最后一步的原话随 job 送回，人能直接看到卡在哪。
                    tail = notes[-1] if notes else ""
                    if rc == 2:
                        snap(f"启动失败：进程起来就退出了 —— {tail}", "error", rc=rc)
                    elif rc == 3:
                        snap(f"还没开端口：{tail}", "error", rc=rc)
                    else:
                        snap(tail or "已就绪", "done", rc=rc)
                finally:
                    stop.set()

            threading.Thread(target=run, daemon=True).start()
            paths.log(cfg, f"web start {name}")
            self._json({"ok": True, "msg": "已开始启动，就绪后刷新状态"})
        elif u.path == "/api/create":
            source = (qs.get("source") or [""])[0]
            engine = (qs.get("engine") or [""])[0]
            if not source or not engine:
                self._json({"ok": False, "msg": "缺少 source 或 engine"}, 400)
                return
            threading.Thread(target=run_create, args=(cfg, dirs, name, source, engine), daemon=True).start()
            self._json({"ok": True, "msg": "已开始扫描源码并生成清单"})
        elif u.path == "/api/wfnew":
            # 从一份工作流直接长出一个环境：建 → 物化 → 装缺的包 → 预检，后端串行跑
            if not re.fullmatch(r"[^\\/:*?\"<>|]{1,40}", name):
                self._json({"ok": False, "msg": f"环境名不能含路径字符，且不超过 40 字：{name}"}, 400)
                return
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            source = str(body.get("source") or "")
            eng = str(body.get("engine") or "")
            if not source or not eng:
                self._json({"ok": False, "msg": "缺少 source 或 engine"}, 400)
                return
            if (dirs["profiles"] / name / "profile.toml").exists():
                self._json({"ok": False, "msg": f"环境已存在：{name}"}, 409)
                return
            if _read_job(dirs, name).get("status") == "running":
                self._json({"ok": False, "msg": f"这个环境已有任务在跑：{_read_job(dirs, name).get('kind')}"}, 409)
                return
            doc, err = (None, "")
            if body.get("doc") or body.get("path"):
                doc, err = _wf_doc(body)
            if err:
                self._json({"ok": False, "msg": err}, 400)
                return
            _write_wfnew(dirs, name, {
                "kind": "wfnew", "name": name, "status": "running", "step": "create",
                "at": datetime.now().isoformat(timespec="seconds"), "msg": "", "port": "",
                "steps": [], "preflight": None, "missing": None, "install": None,
            })
            threading.Thread(target=run_wfnew, args=(cfg, dirs, name, source, eng, doc), daemon=True).start()
            self._json({"ok": True, "msg": "已开始：建 → 物化 → 装缺的包 → 预检"})
        elif u.path == "/api/propose":
            package = (qs.get("package") or [""])[0]
            if not package:
                self._json({"ok": False, "msg": "缺少 package"}, 400)
                return
            if not (dirs["profiles"] / name / "profile.toml").exists() and not Path(package).is_dir():
                self._json({"ok": False, "msg": f"来源包不存在：{package}"}, 400)
                return
            threading.Thread(target=run_propose, args=(cfg, dirs, name, package), daemon=True).start()
            self._json({"ok": True, "msg": "已开始扫描并生成清单"})
        elif u.path == "/api/materialize":
            package = (qs.get("package") or [""])[0]
            if not (dirs["profiles"] / name / "state" / "scan.json").exists():
                self._json({"ok": False, "msg": "请先执行扫描生成清单"}, 400)
                return
            engine_ops.clear_stop(name)
            threading.Thread(target=run_materialize, args=(cfg, dirs, name, package), daemon=True).start()
            self._json({"ok": True, "msg": "已开始物化，通常 1–3 分钟"})
        elif u.path == "/api/job/stop":
            # 中止写侧任务。必须能在「线程还活着、uv 在重试、或者进程早死了状态没清」三种情况下都管用：
            #   进程在跑 → engine.request_stop 杀掉 uv 进程树并打标记，循环几轮内退出；
            #   进程已死但 web_job 还是 running → 照样把状态改成 aborted，解开界面的锁。
            if not (dirs["profiles"] / name).is_dir():
                self._json({"ok": False, "msg": f"环境不存在：{name}"}, 400)
                return
            job = _read_job(dirs, name) or {}
            was = job.get("status") or "idle"
            pids = engine_ops.request_stop(name)
            if was == "running":
                _write_job(dirs, name, {
                    **job,
                    "status": "aborted",
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "msg": (f"已中止（终止 {len(pids)} 个进程）" if pids
                            else "已中止（任务进程已不在，仅清理状态）"),
                })
            paths.log(cfg, f"job stop {name}: was={was} pids={pids}")
            self._json({"ok": True, "was": was, "kind": job.get("kind", ""), "pids": pids,
                        "msg": (f"已终止 {len(pids)} 个进程" if pids else "任务已中止，状态已清理")})
        elif u.path == "/api/basedeps":
            engine_ops.clear_stop(name)
            threading.Thread(target=run_basedeps, args=(cfg, dirs, name), daemon=True).start()
            self._json({"ok": True, "msg": "已开始安装 ComfyUI 基础依赖，通常 2–5 分钟"})
        elif u.path == "/api/overlay":
            mode = (qs.get("mode") or ["plan"])[0]
            if mode not in ("plan", "build"):
                self._json({"ok": False, "msg": f"mode 只能是 plan / build：{mode}"}, 400)
                return
            job = _read_job(dirs, name)
            if job.get("status") == "running":
                self._json({"ok": False, "msg": f"已有任务正在运行：{job.get('kind')}"}, 409)
                return
            engine_ops.clear_stop(name)
            threading.Thread(target=run_overlay, args=(cfg, dirs, name, mode), daemon=True).start()
            self._json({"ok": True, "msg": "已开始计算差异" if mode == "plan" else "已开始安装依赖，约数百 MB，需数分钟"})
        elif u.path == "/api/launchargs":
            # name 会直接拼进路径，且 write_launch 现在会按需建目录 ——
            # 不挡住 ..\xxx 这类名字，一个 POST 就能往任意位置落 profile.toml。
            # 比「不含分隔符」更严：解析后父目录必须正好是 profiles（. 和 .. 也一并挡掉）
            prof = (dirs["profiles"] / name).resolve() if name else None
            if not prof or prof.parent != dirs["profiles"].resolve() or not prof.is_dir():
                self._json({"ok": False, "msg": f"环境不存在：{name}"}, 400)
                return
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            args = [str(x) for x in (body.get("args") or []) if str(x).strip()]
            env = {str(k): str(v) for k, v in (body.get("env") or {}).items()}
            # 等号写法（--port=8188）argparse 认，光比完整 token 会漏掉
            bad = [a for a in args if a.split("=")[0] in launchargs.RESERVED]
            if bad:
                self._json({"ok": False, "msg": f"以下参数由 Farm 接管，不可修改：{' '.join(bad)}"}, 400)
                return
            launchargs.write_launch(dirs["profiles"] / name / "profile.toml", args, env)
            paths.log(cfg, f"launch args {name}: {' '.join(args) or '(空)'}")
            self._json({"ok": True, "msg": f"已保存 {len(args)} 个参数，下次启动生效"})
        elif u.path == "/api/launchpresets":
            # 「我的预设」增删改：名字和备注都由使用者自己填，工具不替他命名。
            # 存的是参数快照（args/env 原样），套用到哪个环境由前端按该版本的
            # cli_args.py 现裁，所以同一套预设可以跨环境、跨 ComfyUI 版本复用。
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            op = str(body.get("op") or "save")
            if op == "delete":
                pid = str(body.get("id") or "").strip()
                if not pid:
                    self._json({"ok": False, "msg": "缺少要删除的预设 id"}, 400)
                    return
                gone = launchpresets.delete(ROOT, pid)
                paths.log(cfg, f"launch preset delete {pid}: {'ok' if gone else 'not found'}")
                self._json({"ok": True, "msg": "已删除" if gone else "这条预设已经不在了",
                            "items": launchpresets.list_all(ROOT)})
                return
            try:
                row = launchpresets.save(
                    ROOT,
                    name=str(body.get("name") or ""),
                    note=str(body.get("note") or ""),
                    args=body.get("args") or [],
                    env=body.get("env") or {},
                    pid=str(body.get("id") or ""),
                )
            except ValueError as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            paths.log(cfg, f"launch preset save «{row['name']}»: {' '.join(row['args'])}")
            self._json({"ok": True, "msg": f"已保存预设「{row['name']}」",
                        "item": row, "items": launchpresets.list_all(ROOT)})
        elif u.path == "/api/shutdown":
            # 只关 Farm 自己，一个 ComfyUI 都不碰。
            #
            # 这一条是用户 2026-12-27 明确纠正过的：他说的「结束 Farm 不干净」指 Farm 本体
            # 没退干净（关了窗口还剩一个 serve 占着 8819，下次起不来），不是嫌引擎留着。
            # 起来的 ComfyUI 要继续跑——关 Farm 之后用浏览器直接开那个端口就能接着用，
            # 关 Farm 也不该把正在生成的活打断。
            #
            # 曾经这里调过 stop_all() 把全部引擎 taskkill 掉，方向错了，已撤（见更新日志
            # v1.3.1）。要停某个环境仍然走环境页那颗「停止」（先清队列、再杀）。
            #
            # 顺序要紧：先把响应写出去，再调度退出。反过来请求的 socket 会被一起掐掉，
            # 前端只看到「请求失败」。
            want_exit = (qs.get("exit") or ["1"])[0] not in ("", "0")
            self._json({"ok": True, "exit": want_exit,
                        "msg": "Farm 正在退出；ComfyUI 引擎不受影响，仍可用浏览器直接打开对应端口"})
            if want_exit:
                paths.log(cfg, "shutdown: 只关 Farm 本体，引擎保持运行")
                threading.Timer(1.0, _bye).start()
        elif u.path == "/api/envnode":
            node = (qs.get("node") or [""])[0]
            on = (qs.get("on") or ["1"])[0] in ("1", "true", "yes")
            if not node:
                self._json({"ok": False, "msg": "缺少 node"}, 400)
                return
            try:
                res = nodes.set_enabled(cfg, dirs, name, node, on)
            except SystemExit as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            except OSError as exc:
                self._json({"ok": False, "msg": f"{type(exc).__name__}: {exc}"}, 400)
                return
            paths.log(cfg, f"web node {name}: {node} -> {'on' if on else 'off'}")
            self._json({"ok": True, "msg": f"{node} 已{'启用' if on else '停用'}，下次启动/重载生效", **res})
        elif u.path == "/api/wfpeek":
            # 无环境也能用的只读预览：给「新建环境」向导看这份工作流要什么
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            doc, err = _wf_doc(body)
            if err:
                self._json({"ok": False, "msg": err}, 400)
                return
            try:
                res = workflow.peek(doc)
            except SystemExit as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            paths.log(cfg, f"web wfpeek: nodes={res['nodes']} types={len(res['types'])}")
            self._json({"ok": True, **res})
        elif u.path == "/api/wfanalyze":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            doc, err = _wf_doc(body)
            if err:
                self._json({"ok": False, "msg": err}, 400)
                return
            try:
                res = workflow.analyze(dirs, name, doc)
            except SystemExit as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            paths.log(cfg, f"web wfanalyze {name}: types={res['total_types']} "
                           f"blocking={res['missing_blocking']} parked={res['missing_parked']}")
            if str(body.get("path") or ""):
                try:
                    overview.record_check(dirs, name, str(body["path"]), res)
                except OSError:
                    pass
            # res 里的 ok 是「命中几种」，会和信封的 ok（成功与否）撞名 —— 展开时把命中数换名 hit，
            # 否则命中 0 种时前端会把它当失败（v0.11.54 修）。
            self._json({"ok": True, **{k: v for k, v in res.items() if k != "ok"}, "hit": res["ok"]})
        elif u.path == "/api/wfopen":
            # 把一份工作流放进这个环境 ComfyUI 的工作流目录（base\user\default\workflows），
            # 界面左侧「工作流」面板就能直接点开。只复制文件：不改工作流内容、不装节点、不自动排片。
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            pdir = dirs["profiles"] / name
            if not (pdir / "profile.toml").exists():
                self._json({"ok": False, "msg": f"环境不存在：{name}"}, 400)
                return
            base = pdir / "base"
            if not base.is_dir():
                self._json({"ok": False, "msg": "这个环境还没物化（没有 base 目录），先把环境建出来"}, 400)
                return
            src = str(body.get("path") or "").strip()
            if src:
                f = Path(src)
                if not f.is_file():
                    self._json({"ok": False, "msg": f"文件不存在：{src}"}, 400)
                    return
                try:
                    text = f.read_text(encoding="utf-8-sig")
                except OSError as exc:
                    self._json({"ok": False, "msg": f"读不了这个文件：{exc}"}, 400)
                    return
                except UnicodeDecodeError:
                    self._json({"ok": False, "msg": "这个文件不是 UTF-8 文本，不像 ComfyUI 工作流"}, 400)
                    return
                stem = f.stem
                raw_from = f     # 有原文件就按字节复制：write_text 会把 LF 统一成 CRLF，
                                 # 一份 26 万字节的工作流凭空胖出 9 KB，之后谁 diff 谁懵
            else:
                doc, err = _wf_doc(body)
                if err:
                    self._json({"ok": False, "msg": err}, 400)
                    return
                text = json.dumps(doc, ensure_ascii=False, indent=2)
                stem = str(body.get("name") or "workflow")
                raw_from = None
            stem = re.sub(r'[\\/:*?"<>|]+', "_", stem).strip() or "workflow"
            wfdir = base / "user" / "default" / "workflows"
            wfdir.mkdir(parents=True, exist_ok=True)
            dst = wfdir / f"{stem}.json"
            # 同名不覆盖：用户可能已经在 ComfyUI 里改过、存过这份。
            # 直接 write_text 会把他的改动冲掉，而且是静默的 —— 这里改存带序号的新文件。
            renamed = ""
            if dst.exists():
                n = 2
                while (wfdir / f"{stem}-{n}.json").exists():
                    n += 1
                dst = wfdir / f"{stem}-{n}.json"
                renamed = f"已存在同名文件，这份存成 {dst.name}"
            if raw_from is not None:
                raw = raw_from.read_bytes()
                # 原样搬字节（换行别动），但 BOM 要去掉：ComfyUI 那边是 json.load，
                # 带 BOM 会直接 Unexpected UTF-8 BOM 打不开
                if raw.startswith(b"\xef\xbb\xbf"):
                    raw = raw[3:]
                dst.write_bytes(raw)
            else:
                dst.write_bytes(text.encode("utf-8"))
            port = int(launch._read_toml_head(pdir / "profile.toml").get("port") or 0)
            running = bool(port) and not launch.port_free(port)
            paths.log(cfg, f"web wfopen {name}: {dst} running={running}")
            self._json({
                "ok": True, "saved": str(dst), "port": port, "running": running,
                "renamed": renamed,
                "url": f"http://127.0.0.1:{port}/" if port else "",
                "msg": (renamed + "；" if renamed else "")
                       + ("已放进工作流目录：界面左侧「工作流」里点开这一份"
                          if running else
                          "已放进工作流目录；这个环境还没启动，起来后界面左侧「工作流」里就能看到"),
            })
        elif u.path == "/api/wfplan":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            doc, err = _wf_doc(body)
            if err:
                self._json({"ok": False, "msg": err}, 400)
                return
            try:
                ana = workflow.analyze(dirs, name, doc, with_models=False)
            except SystemExit as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            keys = list((ana.get("missing_by_package") or {}).keys())
            unknown = ana.get("missing_unknown") or []
            # 预演就把「环境正在运行」说出来：真装第一句就是 raise，
            # 让用户一路点到「开始安装」才被拒，等于白点一遍
            pid_run = nodedeps.env_running(dirs, name)
            if not keys and not unknown:
                self._json({"ok": True, "env": name, "rows": [], "keep": 0, "reuse": 0,
                            "swap": 0, "relink": 0, "stale": 0,
                            "clone": 0, "skip": 0, "guess": 0, "unknown_nodes": [],
                            "env_running": pid_run,
                            "msg": "无缺失项", })
                return
            self._json({"ok": True, **wfpacks.plan(cfg, dirs, name, keys,
                                                   missing=ana.get("missing_by_package"),
                                                   unknown_nodes=unknown),
                        "env_running": pid_run,
                        "unknown_nodes": unknown})
        elif u.path == "/api/wfinstall":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            job = _read_job(dirs, name)
            if job.get("status") == "running":
                self._json({"ok": False, "msg": f"该环境已有任务正在运行：{job.get('kind')}"}, 409)
                return
            pid = nodedeps.env_running(dirs, name)
            if pid:
                self._json({"ok": False, "msg": f"环境正在运行（pid {pid}），请先停止再安装"}, 409)
                return
            keys = [str(k) for k in (body.get("keys") or []) if str(k).strip()]
            need = {str(k): list(v) for k, v in (body.get("need") or {}).items()}
            # 续装要在「从工作流推 keys」之前判：resume 请求本来就不带 keys，
            # 落到下面那条「缺工作流内容」就永远走不到队列。
            resume = bool(body.get("resume"))
            if resume and not keys:
                keys = [r["key"] for r in wfpacks.pending(dirs, name)]
                if not keys:
                    self._json({"ok": False, "msg": "队列中无安装失败的包"}, 400)
                    return
            if not keys:
                doc, err = _wf_doc(body)
                if err:
                    self._json({"ok": False, "msg": err}, 400)
                    return
                ana = workflow.analyze(dirs, name, doc, with_models=False)
                keys = list((ana.get("missing_by_package") or {}).keys())
                # 从工作流直接装时，缺失节点名也得一起带下去：否则判断不了「池内这一版够不够」
                need = need or {k: list(v) for k, v in (ana.get("missing_by_package") or {}).items()}
            if not keys:
                self._json({"ok": False, "msg": "无待安装的包"}, 400)
                return
            threading.Thread(
                target=run_wfinstall,
                args=(cfg, dirs, name, keys, bool(body.get("deps", True)), need, resume),
                daemon=True,
            ).start()
            self._json({"ok": True, "resume": resume,
                        "msg": (f"继续装上次没成的 {len(keys)} 个" if resume
                                else f"已开始装 {len(keys)} 个节点包")})
        elif u.path == "/api/packqueue":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            keys = [str(k) for k in (body.get("keys") or []) if str(k).strip()]
            need = {str(k): list(v) for k, v in (body.get("need") or {}).items()}
            resume = bool(body.get("resume"))
            if resume and not keys:
                keys = [r["key"] for r in wfpacks.pending(dirs, name)]
            if not keys:
                doc, err = _wf_doc(body)
                if err:
                    self._json({"ok": False, "msg": err}, 400)
                    return
                ana = workflow.analyze(dirs, name, doc, with_models=False)
                keys = list((ana.get("missing_by_package") or {}).keys())
                need = need or {k: list(v) for k, v in (ana.get("missing_by_package") or {}).items()}
            try:
                res = packrunner.enqueue(dirs, name, keys, need,
                                         deps=bool(body.get("deps", True)), resume=resume)
            except ValueError as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            packrunner.start(cfg, dirs)
            self._json({"ok": True, "item": res["item"], "dup": res["dup"],
                        "msg": ("该条目已在队列中" if res["dup"]
                                else f"已排进队列：{name} 的 {len(keys)} 个包")})
        elif u.path == "/api/packqueue/ctl":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                body = {}
            action = str(body.get("action") or "")
            try:
                res = packrunner.ctl(dirs, action)
            except ValueError as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            if action in ("resume", "retry"):
                packrunner.start(cfg, dirs)
            paths.log(cfg, f"web packqueue {action}: {res}")
            self._json({"ok": True, **res, "running": packrunner.is_running()})
        elif u.path == "/api/download":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            try:
                res = dlq.enqueue(cfg, dirs, body)
            except ValueError as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            dlq.start(cfg, dirs)
            self._json({"ok": True, "item": res["item"], "dup": res["dup"], "lib": dlq.lib_info(cfg),
                        "msg": "该条目已在队列中" if res["dup"] else res["msg"]})
        elif u.path == "/api/downloads/ctl":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                body = {}
            action = str(body.get("action") or "")
            try:
                res = dlq.ctl(cfg, dirs, action, str(body.get("id") or ""))
            except ValueError as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            if action in ("resume", "retry"):
                dlq.start(cfg, dirs)
            paths.log(cfg, f"web downloads {action}: {res}")
            self._json({"ok": True, **res, "running": dlq.is_running()})
        elif u.path == "/api/repo/enqueue":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                self._json({"ok": False, "msg": "请求体不是合法 JSON"}, 400)
                return
            site = str(body.get("site") or "hf")
            rep = str(body.get("repo") or "")
            rev = str(body.get("rev") or "")
            sel = [str(x) for x in (body.get("paths") or [])]
            try:
                spec = repo_mod.parse(rep, site=site, rev=rev)
                res = dlq.enqueue_many(cfg, dirs, spec["site"], spec["repo"], spec["rev"], sel,
                                      sizes={str(k): int(v or 0) for k, v in (body.get("sizes") or {}).items()})
            except ValueError as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            dlq.start(cfg, dirs)
            paths.log(cfg, f"web repo enqueue {spec['repo']} @{spec['rev']}: {res['msg']}")
            self._json({"ok": True, "added": len(res["added"]), "dup": len(res["dup"]),
                        "skipped": len(res["skipped"]), "msg": res["msg"]})
        elif u.path == "/api/relib":
            # 只重写 extra_model_paths.yaml：库根换了、或库里多出新分类目录时才需要
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                body = {}
            target = str(body.get("name") or name or "")
            try:
                if target:
                    one = materialize.regen_model_paths(cfg, dirs, target)
                    paths.log(cfg, f"web relib {target}: {one['lib_cats']}")
                    self._json({"ok": True, "one": one,
                                "msg": f"{target} 已重挂：库 {one['lib']}（{len(one['lib_cats'])} 个分类）"})
                    return
                res = materialize.regen_all(cfg, dirs)
            except (ValueError, OSError) as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            paths.log(cfg, f"web relib all: {len(res['done'])} 个环境，{len(res['errors'])} 个失败")
            self._json({"ok": True, **res,
                        "msg": f"{len(res['done'])} 个环境已重挂"
                               + (f"，{len(res['errors'])} 个失败" if res["errors"] else "")})
        elif u.path == "/api/envnodedeps":
            node = (qs.get("node") or [""])[0]
            if not node:
                self._json({"ok": False, "msg": "缺少 node"}, 400)
                return
            job = _read_job(dirs, name)
            if job.get("status") == "running":
                self._json({"ok": False, "msg": f"该环境已有任务正在运行：{job.get('kind')}"}, 409)
                return
            pid = nodedeps.env_running(dirs, name)
            if pid:
                self._json({"ok": False, "msg": f"环境正在运行（pid {pid}），请先停止再安装"}, 409)
                return
            engine_ops.clear_stop(name)
            threading.Thread(target=run_nodedeps, args=(cfg, dirs, name, node), daemon=True).start()
            self._json({"ok": True, "msg": f"已开始装 {node} 的依赖，约数百 MB，预计数分钟"})
        elif u.path == "/api/nodedeps-rollback":
            # 回到上一次装依赖之前：删掉那次新装的包。只删 added——版本被顶掉的包
            # 旧文件已被 uv 覆盖，凭名字还原不了，所以界面文案不写「还原」而写
            # 「回到操作前」，返回里也把 changed 原样交出去让人自己重装。
            job = _read_job(dirs, name)
            if job.get("status") == "running":
                self._json({"ok": False, "msg": f"该环境已有任务正在运行：{job.get('kind')}"}, 409)
                return
            pid = nodedeps.env_running(dirs, name)
            if pid:
                self._json({"ok": False, "msg": f"环境正在运行（pid {pid}），请先停止再回滚"}, 409)
                return
            try:
                res = nodedeps.rollback(cfg, dirs, name)
            except SystemExit as exc:
                self._json({"ok": False, "msg": str(exc)}, 400)
                return
            paths.log(cfg, f"web nodedeps-rollback {name}: removed={len(res.get('removed') or [])} kept={len(res.get('kept') or [])}")
            self._json({"ok": True, **res})
        elif u.path == "/api/comfyver":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                body = {}
            ref = str(body.get("ref") or "").strip()
            if not ref:
                self._json({"ok": False, "msg": "缺少 ref（tag 名或 commit）"}, 400)
                return
            pid = nodedeps.env_running(dirs, name)
            if pid:
                self._json({"ok": False, "msg": f"环境正在运行（pid {pid}），请先停止再切换版本"}, 409)
                return
            try:
                res = comfyver.apply(cfg, dirs, name, ref,
                                     progress=lambda m: paths.log(cfg, f"comfyver {name}: {m}"))
            except (RuntimeError, ValueError, FileNotFoundError) as exc:
                paths.log(cfg, f"web comfyver {name} -> {ref} 失败：{exc}")
                self._json({"ok": False, "msg": str(exc)[:400]}, 400)
                return
            was = (res.get("was") or "")[:12]
            paths.log(cfg, f"web comfyver {name}: {was} -> {res['now'][:12]} ({res.get('tag') or res.get('version')})")
            self._json(res)
        elif u.path == "/api/comfyver/pull":
            # 新机的第一块砖：机器上还没有任何环境时，也要能把一版 ComfyUI 源码拉下来。
            # 与 POST /api/comfyver 的分界：那个是「给已有环境换版本」，必须先点环境名，
            # 走 comfyver.apply() 改 profile.toml 指针；这个是「往 sources\wt 落一份快照」，
            # 只认 ref，落完把路径交回去给「新建环境」当 source 用。
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                body = {}
            ref = str(body.get("ref") or (qs.get("ref") or [""])[0]).strip()
            if not ref:
                self._json({"ok": False, "msg": "缺少 ref（tag 名或 commit，例如 v0.49.3）"}, 400)
                return
            try:
                res = comfyver.snapshot(cfg, dirs, ref,
                                        progress=lambda m: paths.log(cfg, f"comfyver pull {ref}: {m}"))
            except (RuntimeError, ValueError, FileNotFoundError) as exc:
                paths.log(cfg, f"web comfyver pull {ref} 失败：{exc}")
                self._json({"ok": False, "msg": str(exc)[:400]}, 400)
                return
            paths.log(cfg, f"web comfyver pull {ref}: {res['commit12']} tag={res.get('tag') or '-'} "
                           f"v{res.get('version') or '-'} created={res['created']} -> {res['path']}")
            self._json({"ok": True, **res})
        elif u.path == "/api/comfyver/gc":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                body = {}
            what = str(body.get("what") or "all")
            # 单条删：源码快照页每行的「送回收站」用这个。只接受没人引用的那份，
            # 服务端重新算一遍 plan 再动手，不信任前端传来的路径。
            one = str(body.get("commit") or "").strip()
            # 有环境在跑就别动盘：删的虽然都是没人用的东西，但不在运行中去动
            running = [e["name"] for e in collect(cfg, dirs)["envs"] if e.get("running")]
            if running:
                self._json({"ok": False, "msg": f"这些环境在跑：{'、'.join(running)}，请先停止再清理"}, 409)
                return
            if one:
                res = comfyver.gc_one(dirs, collect(cfg, dirs)["envs"], one)
                for d in res["done"]:
                    paths.log(cfg, f"comfyver gc one {d['commit']} -{d['mb']} MB")
                self._json(res)
                return
            if what not in ("orphan", "gitdir", "all"):
                self._json({"ok": False, "msg": "what 只能是 orphan / gitdir / all"}, 400)
                return
            res = comfyver.gc_apply(dirs, collect(cfg, dirs)["envs"], what)
            for d in res["done"]:
                paths.log(cfg, f"comfyver gc {d['kind']} {d['commit']} -{d['mb']} MB")
            self._json(res)
        elif u.path == "/api/packpin":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            except ValueError:
                body = {}
            node = str(body.get("node") or "").strip()
            ver = str(body.get("ver") or "").strip()
            if not node or not ver:
                self._json({"ok": False, "msg": "缺少 node / ver"}, 400)
                return
            try:
                res = packpin.pin(cfg, dirs, name, node, ver, force=bool(body.get("force")))
            except (RuntimeError, ValueError, FileNotFoundError) as exc:
                paths.log(cfg, f"web packpin {name} {node}->{ver} 失败：{exc}")
                self._json({"ok": False, "msg": str(exc)[:300]}, 400)
                return
            paths.log(cfg, f"web packpin {name}: {node} {Path(res['was']).name} -> {ver} changed={res['changed']}")
            self._json(res)
        elif u.path == "/api/stop":
            launch.stop(cfg, dirs, name)
            paths.log(cfg, f"web stop {name}")
            # 停服后这次启动的日志已经写全，顺势体检一遍节点导入（读日志，毫秒级）。
            # 放这里而不是物化后面：物化时不启动 ComfyUI，没有当次日志可读。
            try:
                smoke.check(cfg, dirs, name)
            except OSError as exc:
                paths.log(cfg, f"importcheck {name} 停止后体检失败：{exc}")
            self._json({"ok": True, "msg": "已停止"})
        else:
            self.send_error(404)


# 引擎池的写侧任务不属于任何环境，job 单独放 services 下，不跟 web_job.json 混
def _ejob_path(dirs: dict):
    return dirs["services"] / "engine_job.json"


def _write_ejob(dirs: dict, doc: dict) -> None:
    p = _ejob_path(dirs)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({**doc, "at": datetime.now().isoformat(timespec="seconds")},
                            ensure_ascii=False, indent=2), encoding="utf-8")


def _read_ejob(dirs: dict) -> dict:
    p = _ejob_path(dirs)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _uv_ready(cfg: dict) -> None:
    """装引擎前先确认 uv 在，缺了就抛 ValueError 让接口回 400 并说清缺什么。

    为什么不直接在 do_POST 里写 `engine.uv_missing(...)`：do_POST 的 /api/create 分支里有
    `engine = qs.get("engine")`，Python 会因此把整个函数里的 `engine` 当成局部变量，
    写在别处就 UnboundLocalError。放进模块级函数，名字解析到导入的那个模块。
    """
    msg = engine.uv_missing(cfg)
    if msg:
        # tools\bin\ 不进 git，新机只有源码时这个文件本来就不在，所以这句必须指向补它的入口，
        # 而不是让人去读文档手工下载。
        raise ValueError(f"{msg}。新机只有源码时这个目录是空的——点界面上「下载 uv」自动补上（POST /api/uvboot，约 15 MB）")


def run_engbuild(cfg: dict, dirs: dict, spec: dict) -> None:
    """后台装一台引擎。步骤串由 engine.build 的 on_step 抛上来，界面按它显示走到哪。"""
    spec = dict(spec)
    eng_id = str(spec.get("id") or "")

    def on_step(msg: str) -> None:
        _write_ejob(dirs, {"kind": "engine-build", "status": "running", "id": eng_id, "stage": msg})

    _write_ejob(dirs, {"kind": "engine-build", "status": "running", "id": eng_id, "stage": "开始 …"})
    try:
        meta = enginemgr.build_engine(cfg, dirs, spec, progress=on_step)
        _write_ejob(dirs, {"kind": "engine-build", "status": "done", "id": eng_id,
                           "meta": meta, "stage": "装完并已切换"})
        paths.log(cfg, f"engine build ok {eng_id}: torch={meta.get('torch')} cuda={meta.get('cuda')}")
    except BaseException as exc:  # noqa: BLE001 — engine.build 失败抛的是 SystemExit
        # 只说人话：SystemExit / RuntimeError 是本项目内部收口用的类型名，甩到界面上
        # 只会让人以为程序崩了。异常自己带着说明（如「torch 安装失败（见 …）」）就用它，
        # 只有 str 为空（裸 raise）时才把类型名顶上。
        text = str(exc).strip() or type(exc).__name__
        _write_ejob(dirs, {"kind": "engine-build", "status": "error", "id": eng_id,
                           "msg": text[:400]})
        paths.log(cfg, f"engine build fail {eng_id}: {exc}")


# 收工时要从请求线程里把主线程的 serve_forever 停掉，只能靠这个引用：
# main() 里 bind 成功后赋上值，「结束服务」处理完响应再调度 shutdown。
_SERVER: ThreadingHTTPServer | None = None


def _bye() -> None:
    """让 serve_forever 返回，走 main() 里那条正常退出路径。

    不直接 os._exit：那条路会跳过 atexit，watchdog 也就留不下「收工」这条记录，
    下次又变成「凭空消失」。
    """
    srv = _SERVER
    if srv is None:
        return
    try:
        srv.shutdown()
    except Exception:  # noqa: BLE001 — 收工失败也不该把线程炸出响声
        pass


class _ExclusiveServer(ThreadingHTTPServer):
    """独占端口的 HTTP 服务。

    Windows 上 `SO_REUSEADDR` 的语义与 Linux 完全不同：它允许**另一个进程也绑同一
    端口**。而 `http.server.HTTPServer` 默认 `allow_reuse_address = 1`，于是两个
    `serve.py` 能同时 LISTEN 127.0.0.1:8819 —— 内核把每条新连接随机派给其中之一，
    表现成界面时好时坏、或者用户说的「启动不了」。Linux 上这个选项只影响 TIME_WAIT
    复用，所以在那边看不出毛病。

    这里显式改用 Windows 的 `SO_EXCLUSIVEADDRUSE`：第二个实例在 bind 时就失败，
    调用方据此报「端口被占用」，而不是悄悄多跑一个实例。
    """

    def server_bind(self) -> None:
        self.allow_reuse_address = False
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def main() -> int:
    paths.console_safe()  # 英文 Windows 的 cp1252 控制台打中文会抛 UnicodeEncodeError，服务直接起不来
    cfg = paths.load_config()
    dirs = paths.ensure_dirs(cfg)
    port = int(cfg["app"]["port"])
    try:
        srv = _ExclusiveServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        # 端口被别的进程（多半是上一个还没退干净的 serve）占着。以前这里会静默重绑成功，
        # 两个实例并存抢请求；现在直接说清楚并退出，让启动脚本去判「已经在跑」。
        print(f"端口 {port} 已经被占用，这次没有起来：{exc}")
        print(f"如果这个目录的 Farm 已经在跑，直接打开 http://127.0.0.1:{port} 就行。")
        print("要同时再起一个：把 config.json 的 app.port 改成别的数字。")
        return 2

    # 进程被谁带走时要留下痕迹：启动一条、心跳 30 s 一次、退出时一条。
    # 记录本身失败不影响服务（ops/watchdog.py 里所有异常都吞掉），所以放在 bind 之后、
    # serve_forever 之前——端口都占上了，说明这次启动是真成立的。
    global _SERVER
    _SERVER = srv
    wd = watchdog.install(cfg, dirs, version=str(cfg["app"].get("version") or ""))

    print(f"PigHoush Farm {cfg['app']['version']} · http://127.0.0.1:{port}")
    print(f"数据根 {cfg['data_root']}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
        wd.bye("Ctrl+C")
    except SystemExit:
        wd.bye("信号退出")
        raise
    except BaseException as exc:  # noqa: BLE001 — 崩了也要留一条，否则又是一个「凭空消失」
        wd.bye(f"异常 {type(exc).__name__}: {str(exc)[:160]}")
        raise
    else:
        wd.bye("serve_forever 返回")
    finally:
        try:
            srv.server_close()
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
