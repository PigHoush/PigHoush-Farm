"""单节点装依赖：把某个节点的 requirements.txt 装进**本环境的 overlay**。

为什么不是装进引擎：引擎是共享的（音乐-ACE-Step 与 SUNO-测试 共用一台 py313），
往引擎里装东西等于顺手改了另一个环境的运行时。所以这里只写 `profiles\\<名>\\deps`。

与 overlay.build 的关系：同一套安全规则，不是同一份代码路径。
  - 同一套规则：SHIELD 挡 CPU torch、装完清 nvidia-*、末尾 `--no-deps` 钉版本回压；
  - 不同入口：build 是「源包有、引擎没有」的批量差集，本模块是「用户点名的一个节点」的定点安装。
两者都写 `deps\\overlay.json`，所以**读改写**，谁后写都不能把对方那段冲掉。

明确不做：不装 ComfyUI 本身、不改引擎、不猜包名（requirements 里 `-r`/`git+`/URL 这几类
原样记账不硬装——猜错就是给环境塞进一个来历不明的包，日后查不出来）。
"""
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime
from pathlib import Path

from . import engine as _engine
from . import overlay as _overlay
from . import paths as _paths

BATCH = 30
# requirements.txt 里这几类写法不能盲装：要么指向别的文件，要么是本地路径/特殊索引。
SKIP_PREFIX = ("-r", "--requirement", "-c", "--constraint", "-e", "--editable", "--index-url", "--extra-index-url", "--find-links")
SKIP_HINT = {
    "file": "本地路径/文件引用，需手工确认",
    "vcs": "git 源，需手工指定分支或提交",
    "other": "未识别的行，跳过",
}


def _norm_line(s: str) -> str:
    return s.split("#", 1)[0].strip() if not s.strip().startswith("#") else ""


def parse(req_text: str) -> dict:
    """把 requirements.txt 拆成「能装」与「跳过（附理由）」。"""
    specs: list[str] = []
    skipped: list[dict] = []
    for raw in req_text.splitlines():
        s = _norm_line(raw)
        if not s:
            continue
        low = s.lower()
        if low.startswith(SKIP_PREFIX):
            skipped.append({"line": s, "why": "requirements 指令/索引选项，Farm 不代跑"})
            continue
        if low.startswith(("git+", "hg+", "svn+", "bzr+")) or "://" in s:
            skipped.append({"line": s, "why": SKIP_HINT["vcs"] if low.startswith(("git+", "hg+", "svn+", "bzr+")) else "URL 直链，需手工确认"})
            continue
        if low.startswith((".", "/", "~", "..")) or " @ " in s:
            skipped.append({"line": s, "why": SKIP_HINT["file"]})
            continue
        specs.append(s)
    return {"specs": specs, "skipped": skipped}


def preview(dirs: dict, name: str, node: str) -> dict:
    """只读：给界面弹层用，装之前先让人看清要装什么。"""
    root = node_dir(dirs, name, node)
    req = root / "requirements.txt"
    if not req.is_file():
        return {"node": node, "root": str(root), "exists": False, "specs": [], "skipped": []}
    p = parse(req.read_text(encoding="utf-8", errors="replace"))
    shielded = [s for s in p["specs"] if _shielded(s)]
    return {
        "node": node,
        "root": str(root),
        "exists": True,
        "specs": p["specs"],
        "skipped": p["skipped"],
        "shielded": shielded,
        "deps": str(dirs["profiles"] / name / "deps"),
    }


def node_dir(dirs: dict, name: str, node: str) -> Path:
    base = dirs["profiles"] / name / "base" / "custom_nodes"
    for cand in (base / node, base / f"{node}.disabled"):
        if cand.is_dir() or os.path.lexists(cand):
            return cand
    raise SystemExit(f"找不到这个节点：{node}（{base}）")


def _shielded(spec: str) -> bool:
    """torch 底座归引擎；只要 requirements 里点名它，就不许进 deps。

    不挡的后果是硬伤：deps 在 PYTHONPATH 前面，装进来的 CPU torch 会静默盖掉
    引擎里那份 cu130（overlay.build 踩过：整个环境变成 CPU 版，跑起来不报错只是极慢）。
    """
    head = spec.replace(" ", "")
    for sep in ("==", ">=", "<=", "~=", "!=", ">", "<", "[", ";"):
        head = head.split(sep, 1)[0]
    return head.strip().lower().replace("_", "-") in {
        "torch", "torchvision", "torchaudio", "torchgen", "torch-tb-profiler",
    }


def env_running(dirs: dict, name: str) -> int:
    """装了半截被 ComfyUI 读到最糟：包里一半是旧版本。返回活着的 pid，0 表示没跑。"""
    f = dirs["profiles"] / name / "state" / "run.json"
    if not f.exists():
        return 0
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return 0
    pid = int(doc.get("pid") or 0)
    if not pid:
        return 0
    # 不能用 os.kill(pid, 0) 判活：Windows 上它不是「探活」，实测对别的会话拉起的
    # ComfyUI 会抛 OSError 22（参数错误）——于是这里恒返回 0，「环境正在运行」的拦截
    # 形同虚设，包会直接写进正在被读的 custom_nodes。改走 watchdog 那套 ctypes 探活。
    try:
        from . import watchdog as _wd
        alive = _wd._proc_alive(pid)
    except Exception:  # noqa: BLE001
        alive = False
    if not alive:
        # 再兜一层：run.json 记的端口还在听，就说明这个环境确实在跑
        port = int(doc.get("port") or 0)
        if port:
            try:
                from . import launch as _launch
                alive = not _launch.port_free(port)
            except Exception:  # noqa: BLE001
                alive = False
    return pid if alive else 0


def _uv_install(uv: Path, eng_py: Path, deps: Path, specs: list[str], log_file: Path,
                env: dict, constraints: Path | None) -> tuple[list[str], list[str], list[str]]:
    """先带引擎约束装，装不动再放开。

    **为什么要约束**：`deps` 在 PYTHONPATH 前面，deps 里出现 numpy 2.5 就会把引擎的
    2.3.5 盖掉，同一个环境里别的节点开始莫名异常，报错位置离原因十万八千里（实测装
    ComfyUI-GGUF 一下把 11 个包全盖了）。把引擎现有版本写成 constraints，uv 优先用
    「引擎里已经有的那份」，真正装不进去才放开——复用优先，冲突才隔离。

    返回 (装成, 装不上, 被迫放开约束的)。
    """
    ok: list[str] = []
    bad: list[str] = []
    escaped: list[str] = []
    deps.mkdir(parents=True, exist_ok=True)

    def _run(batch: list[str], pinned: bool) -> int:
        # 索引从 env 里读，不再写死 pypi.org：env 由 `_engine._env_for_uv` 造，其中的
        # UV_INDEX_URL 已经是 `config.net.pypi_index`（缺省官方源），两处各写一份会不同步。
        index = env.get("UV_INDEX_URL") or _paths.DEFAULT_PYPI
        cmd = [str(uv), "pip", "install", "--target", str(deps), "--python", str(eng_py),
               "--index-url", index, "--link-mode", "copy"]
        if pinned and constraints and constraints.exists():
            cmd += ["-c", str(constraints)]
        return _engine._run(cmd + batch, log_file, env=env)

    for i in range(0, len(specs), BATCH):
        if _engine.stopping(log_file):
            # 用户点了「中止任务」：剩下的包一个都不再试，直接收工。
            # 只靠 _run 返回 -1 也能退出，但那要空转一整轮重试，日志里会刷一屏假失败。
            bad.extend(specs[i:])
            break
        batch = specs[i : i + BATCH]
        if _run(batch, True) == 0:
            ok.extend(batch)
            continue
        if _run(batch, False) == 0:
            ok.extend(batch)
            escaped.extend(batch)
            continue
        for one in batch:
            if _run([one], True) == 0:
                ok.append(one)
            elif _run([one], False) == 0:
                ok.append(one)
                escaped.append(one)
            else:
                bad.append(one)
    return ok, bad, escaped


def _write_constraints(eng_py: Path, out: Path) -> int:
    """把引擎现有版本写成 constraints。torch/nvidia 整条排除：它们不在 pypi 上，
    写进去会让 uv 判成「找不到满足约束的版本」，直接整批失败。"""
    dists = _engine_dists(eng_py)
    lines = [
        f"{name}=={ver}"
        for name, ver in sorted(dists.items())
        if not _shielded(name) and not name.startswith("nvidia-")
    ]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(lines)


def install(cfg: dict, dirs: dict, name: str, node: str, specs: list[str] | None = None) -> dict:
    """把一个节点的 requirements 装进本环境 deps。specs 为空则读 requirements.txt 全量。"""
    pid = env_running(dirs, name)
    if pid:
        raise SystemExit(f"环境正在运行（pid {pid}），请先停止再安装：装到一半被读到就是半残状态")

    pdir = dirs["profiles"] / name
    root = node_dir(dirs, name, node)
    req = root / "requirements.txt"
    skipped: list[dict] = []
    if specs is None:
        if not req.is_file():
            raise SystemExit(f"这个节点没有 requirements.txt：{root}")
        parsed = parse(req.read_text(encoding="utf-8", errors="replace"))
        specs, skipped = parsed["specs"], parsed["skipped"]

    eng_py = engine_python(dirs, name)
    deps = pdir / "deps"
    deps.mkdir(parents=True, exist_ok=True)
    log_file = pdir / "state" / "nodedeps.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)

    shielded = [s for s in specs if _shielded(s)]
    todo = [s for s in specs if not _shielded(s)]
    uv = _engine.uv_bin(cfg)
    env = _engine._env_for_uv(cfg, deps, _paths.pypi_index(cfg))

    # uv 装进已有 --target 会告警「target 已存在」，这是正常现象，不是失败
    constraints = pdir / "state" / "engine-constraints.txt"
    try:
        n_cons = _write_constraints(eng_py, constraints)
    except SystemExit:
        n_cons = 0
    before = _deps_dists(deps) if deps.is_dir() else {}
    ok, bad, escaped = _uv_install(uv, eng_py, deps, todo, log_file, env, constraints)
    if ok:
        # 钉版本回压：requirements 里常见 `foo==1.2`，而解析依赖时可能被升到 1.3
        _overlay._pin_pass(uv, eng_py, deps, ok, log_file, env)
    killed = _overlay._shield_clean(deps)
    # 装之前记一份包清单，装完再看一眼差在哪。装坏了要能回到操作前，但 deps 动辄
    # 几个 GB，拷目录比装还慢，所以只记「名字 + 版本」，回滚时按清单删新增的那些。
    rb = _write_rollback(pdir, name, node, before, _deps_dists(deps) if deps.is_dir() else {})

    installed = _versions(deps, [s for s in ok])
    smoke = _import_smoke(eng_py, deps, installed)
    shadow = _shadow(eng_py, deps)

    rec = {
        "node": node,
        "node_root": str(root),
        "requirements": str(req) if req.exists() else "",
        "at": datetime.now().isoformat(timespec="seconds"),
        "requested": specs,
        "installed": installed,
        "failed": bad,
        "shielded": shielded,
        "shield_killed": killed,
        "constraints": n_cons,
        "escaped": escaped,
        "skipped": skipped,
        "smoke": smoke,
        "shadow": shadow,
        "rollback": rb,
    }
    _merge_manifest(deps, name, node, rec)
    _paths.log(
        cfg,
        f"nodedeps {name} <- {node}: ok={len(installed)} fail={len(bad)} shielded={len(shielded)} kill={len(killed)}",
    )
    return rec


def engine_python(dirs: dict, name: str) -> Path:
    """引擎 python 由清单的 engine 段决定（目录名即身份，见 pool.py 踩过的 id 漂移）。"""
    from . import launch as _launch  # 循环引用：launch 也 import nodes 相关模块

    head = _launch._read_toml_head(dirs["profiles"] / name / "profile.toml")
    eng = head.get("engine", "")
    py = dirs["engines"] / eng / "python" / "python.exe"
    if not py.exists():
        raise SystemExit(f"引擎 python 不在：{py}（清单 engine={eng or '空'}）")
    return py


def _deps_dists(deps: Path) -> dict[str, str]:
    """deps 里有什么：只读目录名，不启 python（装完立刻能用，且不碰运行中的东西）。"""
    out: dict[str, str] = {}
    for d in deps.glob("*.dist-info"):
        stem = d.name[: -len(".dist-info")]
        if "-" not in stem:
            continue
        name, ver = stem.rsplit("-", 1)
        out[name.lower().replace("_", "-")] = ver
    return out


def _shadow(eng_py: Path, deps: Path) -> list[dict]:
    """影子漂移：deps 里也有的包，会把引擎那份盖掉（PYTHONPATH 在 site-packages 前面）。

    这不是错误，是必须让人看见的代价：装一个节点顺带把 numpy 升了，同一环境里别的节点
    可能就开始行为异常，而且报错位置离原因十万八千里。所以装完就摆出来，别等出事再查。
    """
    try:
        eng = _engine_dists(eng_py)
    except SystemExit:
        return []
    dep = _deps_dists(deps)
    return [
        {"name": n, "deps": v, "engine": eng[n]}
        for n, v in sorted(dep.items())
        if n in eng and eng[n] != v
    ]


def _engine_dists(eng_py: Path) -> dict[str, str]:
    from . import overlay as _ov  # 复用同一份「问引擎要包清单」的实现

    raw = _ov._dists(eng_py)
    return {k.lower().replace("_", "-"): v for k, v in raw.items()}


def _versions(deps: Path, specs: list[str]) -> list[dict]:
    """从 deps 里的 dist-info 目录名读版本，不启 python（快，且不碰运行中的环境）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for spec in specs:
        name = spec.split("==")[0].split(">=")[0].split("<")[0].split("~")[0].split("[")[0].strip()
        norm = name.lower().replace("-", "_")
        ver = ""
        for d in deps.glob("*.dist-info"):
            if d.name.lower().replace("-", "_").startswith(norm + "_"):
                parts = d.name[: -len(".dist-info")].split("-")
                ver = parts[-1] if len(parts) > 1 else ""
                break
        key = norm
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": name, "version": ver or "(未落地)"})
    return out


def _import_smoke(eng_py: Path, deps: Path, installed: list[dict], limit: int = 8) -> dict:
    """装完真 import 一遍：能装上但 import 炸（缺 DLL / 缺编译依赖）是最常见的结果，必须验。

    两个必须挡的假阳性（实测踩到）：
      - top_level.txt 里有的包写的是**路径**（sentencepiece 写了 `sentencepiece/__init__`），
        直接当模块名 import 必然 ModuleNotFoundError，等于自己造了一堆假失败；
      - dist 名不等于 import 名（protobuf → google.protobuf）。没有 top_level.txt 时**不猜**，
        宁可少报一条，也不要用假 FAIL 把用户带偏。
    """
    mods: list[str] = []
    for row in installed[:limit]:
        norm = row["name"].lower().replace("-", "_")
        tops: list[str] = []
        for d in deps.glob("*.dist-info"):
            if d.name.lower().replace("-", "_").startswith(norm + "_"):
                tl = d / "top_level.txt"
                if tl.is_file():
                    raw = [x.strip() for x in tl.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()]
                    tops = [x for x in raw if "/" not in x and "\\" not in x and "." not in x]
                break
        mods.extend(tops)
    mods = [m for m in dict.fromkeys(mods) if m not in _overlay.BLOCK_TOPS][:limit]
    if not mods:
        return {}
    return _overlay.verify(deps.parent, eng_py, mods)


def _merge_manifest(deps: Path, name: str, node: str, rec: dict) -> None:
    f = deps / "overlay.json"
    doc: dict = {}
    if f.exists():
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            doc = {}
    doc.setdefault("profile", name)
    doc.setdefault("pypi_installed", [])
    doc["node_deps"] = doc.get("node_deps") or {}
    doc["node_deps"][node] = rec
    doc["size_gb"] = round(_engine.size_gb(deps), 2)
    f.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


ALIAS = {
    # 同一个 import 的多种发行版：装其中任意一个就算这个包在。
    # 典型是 opencv——引擎装 opencv-python，节点 requirements 写
    # opencv-python-headless，两者都提供 cv2，按 dist 名硬比会误报「缺」。
    "opencv-python": "opencv",
    "opencv-contrib-python": "opencv",
    "opencv-python-headless": "opencv",
    "opencv-contrib-python-headless": "opencv",
    "faiss-cpu": "faiss",
    "faiss-gpu": "faiss",
}


def _canon(pkg: str) -> str:
    return ALIAS.get(pkg, pkg)


def _pkg_name(spec: str) -> str:
    """一行 requirement 里的发行包名：去掉 extras、版本算子与尾部的环境标记。

    `.` `_` `-` 统一成 `-`：pypi 侧这三种写法指向同一个发行包
    （ruamel.yaml / ruamel_yaml / ruamel-yaml 是同一个 dist-info）。
    """
    s = spec.split(";", 1)[0].strip()
    s = s.split("[", 1)[0]
    for sep in ("===", "==", ">=", "<=", "~=", "!=", ">", "<"):
        s = s.split(sep, 1)[0]
    return s.strip().replace("_", "-").replace(".", "-").lower()


def _dist_index(bases: list[Path]) -> set[str]:
    """bases 里所有已装包的归一化名字。一次遍历建集合，别按包逐个 glob。

    预检要几百毫秒内出结果；`*.dist-info` 的目录名读起来不启解释器，
    一个 base 几百个目录也就十几毫秒。
    """
    out: set[str] = set()
    for base in bases:
        if not base.is_dir():
            continue
        for d in base.glob("*.dist-info"):
            stem = d.name[: -len(".dist-info")]
            # dist-info 目录名是 <name>-<version>，且 name 里的 - 已被规范化成 _，
            # 「最后一个 - 之后是版本号」这条判据因此是安全的；不成立就整串当名字。
            if "-" in stem:
                head, tail = stem.rsplit("-", 1)
                if tail and tail[0].isdigit():
                    out.add(_canon(head.replace("_", "-").replace(".", "-").lower()))
                    continue
            out.add(_canon(stem.replace("_", "-").replace(".", "-").lower()))
    return out


def missing(dirs: dict, name: str, max_nodes: int = 200) -> dict:
    """静态比对：节点包 requirements.txt 点名、但「引擎 + 本环境 deps」都没有的包。

    为什么必须静态做：这类缺失只有真启动才暴露，而且报出来的常常不是真名。
    实测 SUNO：`soundfile` 写在 HeartMuLa_ComfyUI 与 XB_ToolBox 两家 requirements
    里，两个包同时 IMPORT FAILED，而 XB 报的是
    「No module named 'utils.audio_utils'」——相对导入失败把「缺第三方包」
    伪装成「缺自己的子模块」，顺着报错查会一路查到节点自己的目录结构上。
    当时预检 17 项全绿，什么都没看出来。

    判据刻意保守，宁可少报：
      - 带环境标记（`;`）的行跳过：marker 求值要真解释器，静态猜容易误报；
      - torch 系跳过：由引擎提供，不属于 deps（`_shielded` 同一套判据）；
      - 包名归一化后比 dist-info，不吃版本号——版本对不对是「依赖配套」那项的事。
    """
    pdir = dirs["profiles"] / name
    cn = pdir / "base" / "custom_nodes"
    if not cn.is_dir():
        return {"level": "info", "item": "节点依赖", "detail": "尚未物化 custom_nodes，跳过"}

    bases: list[Path] = []
    try:
        # 引擎是 standalone 布局：<id>\python\Lib\site-packages。
        # 少数整合包把 python 摊在 <id> 根上，把 <id>\Lib\site-packages 也当候选，
        # 两种情况都在就先都算进去——少算一个 base 的后果是「已装的包全被判成缺」，
        # 实测漏掉 python 这一层时 SUNO 报了 71 个假缺失（accelerate / aiohttp / chardet…）。
        py_exe = engine_python(dirs, name)
        for cand in (py_exe.parent / "Lib" / "site-packages",
                     py_exe.parent.parent / "Lib" / "site-packages"):
            if cand.is_dir():
                bases.append(cand)
    except SystemExit:
        pass
    deps = pdir / "deps"
    if deps.is_dir():
        bases.append(deps)
    if not bases:
        return {"level": "info", "item": "节点依赖", "detail": "找不到引擎 python，无法比对"}

    have = _dist_index(bases)
    lack: dict[str, list[str]] = {}
    scanned = lines = 0
    for root in sorted(cn.iterdir()):
        if scanned >= max_nodes:
            break
        if not root.is_dir() or root.name.startswith("__pycache__"):
            continue
        req = root / "requirements.txt"
        if not req.is_file():
            continue
        scanned += 1
        try:
            parsed = parse(req.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        for spec in parsed["specs"]:
            if ";" in spec or _shielded(spec):
                continue
            pkg = _canon(_pkg_name(spec))
            if not pkg:
                continue
            lines += 1
            if pkg not in have:
                nodes = lack.setdefault(pkg, [])
                if root.name not in nodes:
                    nodes.append(root.name)

    if not scanned:
        return {"level": "info", "item": "节点依赖", "detail": "节点包都没带 requirements.txt"}
    if not lack:
        return {"level": "ok", "item": "节点依赖",
                "detail": f"{scanned} 个节点包的 {lines} 条依赖均已装"}

    parts = [
        f"{pkg}（{'、'.join(nodes[:2])}{'…' if len(nodes) > 2 else ''}）"
        for pkg, nodes in sorted(lack.items())
    ]
    more = len(parts) - 6
    detail = f"缺 {len(lack)} 个：" + "、".join(parts[:6]) + (f"（还有 {more} 个）" if more > 0 else "")
    return {
        "level": "warn",
        "item": "节点依赖",
        "detail": detail,
        # 缺件涉及的节点名：预检行上直接给成可点的「装 xxx」，省掉
        # 「读详情 → 找节点表 → 找到那一行 → 点按钮」这一步。只给名字不给数量，
        # 前端按名字打开该节点的安装弹层（openNd），不在这里猜要装哪几条。
        "nodes": sorted({n for names in lack.values() for n in names})[:12],
        "fix": "在对应节点的卡上点「装依赖」，只写进本环境 deps，不动引擎。"
               "这类包多为节点用 try/except 兜住的可选功能：缺了不影响启动，只是那部分功能不可用",
    }


def _write_rollback(pdir: Path, name: str, node: str, before: dict, after: dict) -> dict:
    """把这次装依赖的「前后差」落到 state/deps-rollback.json。

    只保留最近一次：回滚永远只回「上一步」。攒一串历史没人能正确理解——
    用户说的是「刚才那下别生效」，不是「回到三天前」。
    """
    added = {k: v for k, v in after.items() if k not in before}
    changed = {k: [before[k], after[k]] for k in after if k in before and before[k] != after[k]}
    gone = sorted(k for k in before if k not in after)
    doc = {
        "profile": name,
        "node": node,
        "at": datetime.now().isoformat(timespec="seconds"),
        "before_count": len(before),
        "after_count": len(after),
        "added": added,
        "changed": changed,
        "gone": gone,
        "how": "回滚只删 added 里的包；changed 的旧版本文件已被覆盖，没做目录快照就还原不了",
    }
    f = pdir / "state" / "deps-rollback.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"added": len(added), "changed": len(changed), "gone": len(gone), "file": str(f)}


def _dist_dir(deps: Path, pkg: str) -> Path | None:
    """按归一化包名（lower + `_`→`-`）找到 deps 里那个 dist-info。"""
    for d in deps.glob("*.dist-info"):
        stem = d.name[: -len(".dist-info")]
        head = stem.rsplit("-", 1)[0] if "-" in stem else stem
        if head.lower().replace("_", "-") == pkg:
            return d
    return None


def _top_levels(dist_dir: Path) -> list[str]:
    """一个 dist-info 占用的顶层名字（目录或单个模块文件）。

    优先 top_level.txt；没有就退回 RECORD 的第一段。两条路都拿不到就返回空——
    **不猜**。猜错一个名字，回滚就会删掉别人的包。
    """
    tl = dist_dir / "top_level.txt"
    if tl.is_file():
        raw = [x.strip() for x in tl.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()]
        return [x for x in raw if "/" not in x and "\\" not in x and "." not in x]
    rec = dist_dir / "RECORD"
    if not rec.is_file():
        return []
    out: set[str] = set()
    for line in rec.read_text(encoding="utf-8", errors="replace").splitlines():
        p = line.split(",", 1)[0].strip().replace("\\", "/")
        if not p or p.startswith(".."):
            continue
        first = p.split("/", 1)[0]
        if not first or first.endswith((".dist-info", ".data", ".pth", ".egg-info")):
            continue
        # bin / Scripts 是脚本目录，不是 Python 包：多个包都往同一个目录里扔 exe，
        # 回滚删掉就是把别人的命令行工具删了（实测 numpy 与 gguf 都声明了 bin）。
        if first.lower() in {"bin", "scripts"}:
            continue
        out.add(first)
    return sorted(out)


def rollback(cfg: dict, dirs: dict, name: str, dry_run: bool = False) -> dict:
    """回到上一次「装依赖」之前：删掉那一次新增的包。

    能力边界要说清楚，别让人以为是还原点：
      - 只删 **added**（那次新装的）。版本被顶掉的包（changed）还原不了——旧版本的
        文件已经被 uv 覆盖掉了，光凭名字和版本号找不回来；
      - 要真正的字节级还原，得在装之前对 deps 做目录快照，那是几 GB 的拷贝，
        比装一次还慢，而且写盘高峰期会把环境拖成半残。不做。

    删的时候要先让开「共用顶层目录」：google / backports 这类 namespace 是多个包
    往同一个目录里放东西，只看一个包的 top_level.txt 就删会把别人带走。
    """
    pdir = dirs["profiles"] / name
    deps = pdir / "deps"
    f = pdir / "state" / "deps-rollback.json"
    if not f.is_file():
        raise SystemExit("没有可回滚的记录：装过一次依赖才会有 state/deps-rollback.json")
    pid = env_running(dirs, name)
    if pid:
        raise SystemExit(f"环境正在运行（pid {pid}），先停再回滚：删到一半被读到就是半残状态")
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise SystemExit(f"回滚记录读不出来（{exc}）：删掉 state/deps-rollback.json 重装一次即可") from exc

    added: dict = doc.get("added") or {}
    changed: dict = doc.get("changed") or {}
    if not added:
        return {"ok": True, "node": doc.get("node", ""), "dry_run": dry_run,
                "removed": [], "kept": [], "changed": changed,
                "msg": "上次操作没有新增包，本来就在操作前"}

    others: set[str] = set()
    for d in deps.glob("*.dist-info"):
        stem = d.name[: -len(".dist-info")]
        pkg = (stem.rsplit("-", 1)[0] if "-" in stem else stem).replace("_", "-").lower()
        if pkg in added:
            continue
        others |= set(_top_levels(d))

    removed: list[str] = []
    kept: list[str] = []
    for pkg in sorted(added):
        dd = _dist_dir(deps, pkg)
        if dd is None:
            kept.append(f"{pkg}（dist-info 已不在，跳过）")
            continue
        for top in _top_levels(dd):
            if top in others:
                kept.append(f"{top} ← {pkg}（还有别的包在用这个目录，保留）")
                continue
            p = deps / top
            if dry_run:
                continue
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists():
                p.unlink()
        if not dry_run:
            shutil.rmtree(dd, ignore_errors=True)
        removed.append(pkg)

    if not dry_run:
        f.unlink(missing_ok=True)
        _paths.log(cfg, f"nodedeps rollback {name} <- {doc.get('node', '')}: removed={len(removed)} kept={len(kept)}")
    return {"ok": True, "node": doc.get("node", ""), "dry_run": dry_run,
            "removed": removed, "kept": kept, "changed": changed}