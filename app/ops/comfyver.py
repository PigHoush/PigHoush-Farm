"""ComfyUI 源码版本：本地快照清单 / 远端 tag / 按需出快照 / 换指针。

为什么要有这层：一个环境「换 ComfyUI 版本」，本质是换它指向的那份源码快照
（`sources\\wt\\<commit12>\\`）。`profile.toml` 里的 `comfyui` 字段只是指针，
`materialize.json` 的 `source_worktree` 是账本里的同一个指针。

以前快照只能从一个现成的整合包里拷（`materialize.ensure_source`），所以「版本」＝
你手上恰好有哪个包。这里改成：本地养一份 ComfyUI 的 bare 镜像（git 对象库共用一份），
要哪个 tag/commit 就从镜像里 checkout 到 `sources\\wt\\<commit12>`——不重复存历史。

三个动作分得很清楚，别混：
- `tags()`     只读：远端有哪些版本（走代理 ls-remote，缓存 1 天）
- `snapshot()` 写盘：把某个 ref 落成一份快照（幂等，已存在就跳过）
- `apply()`    改指针：换 profile.toml 的 comfyui + 同步 materialize.json（不动快照）
- `gc_plan()` / `gc_apply()`  收空间：空快照整份删、老快照只删 .git（都送回收站，不强删）
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tarfile
import time
from datetime import datetime
from pathlib import Path

REMOTE = "https://github.com/comfyanonymous/ComfyUI.git"
TAGS_TTL_DAYS = 1
VER_RE = re.compile(r'__version__\s*=\s*["\']([^"\']+)')
# 快照根上的身份标记（v0.11.30 起）。文件名带点，ComfyUI 不 import 它。
STAMP = ".farm-comfyver.json"


def _proxy(cfg: dict) -> str:
    net = cfg.get("net") or {}
    return str(net.get("git_proxy") or net.get("proxy") or "").strip()


class NoGit(RuntimeError):
    """本机没有 git。

    继承 RuntimeError 是有意的：`/api/comfyver/pull` 已经 catch RuntimeError 回 400，
    这里只管把话说明白，接口层不用跟着改。缺 git 时 `subprocess` 抛的是
    `FileNotFoundError([WinError 2])`，那句话对着界面念一遍没人知道该干什么。
    """


NOGIT_MSG = (
    "本机没有 git：拉 ComfyUI 源码、建裸镜像都要它。"
    "装一个（https://git-scm.com/download/win）后回来重试；"
    "或者跳过这一步，直接把已有的 ComfyUI 目录当「源码目录」填进新建环境。"
)


def _git(args: list[str], cfg: dict, cwd: Path | None = None, timeout: int = 600) -> subprocess.CompletedProcess:
    """所有 git 调用都走这里：代理只从 config 读，不在别处硬编码。"""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    cmd = ["git"]
    px = _proxy(cfg)
    if px:
        cmd += ["-c", f"http.proxy={px}", "-c", f"https.proxy={px}"]
    cmd += args
    try:
        return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", env=env, timeout=timeout)
    except FileNotFoundError:
        raise NoGit(NOGIT_MSG) from None


def _vkey(tag: str) -> tuple:
    """v0.10.2 这类 tag 按数字比大小，不认识的一律排后面。"""
    m = re.match(r"^v?(\d+)\.(\d+)(?:\.(\d+))?", tag)
    if not m:
        return (0, 0, 0, tag)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), tag)


# ---------------- 远端 tag（只读，带缓存） ----------------

def tags(cfg: dict, dirs: dict, refresh: bool = False) -> dict:
    """远端 tag 清单，新到旧。缓存 cache\\comfyui-tags.json，1 天有效。"""
    f = dirs["cache"] / "comfyui-tags.json"
    if not refresh and f.exists():
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
            if time.time() - float(doc.get("at_ts") or 0) < TAGS_TTL_DAYS * 86400:
                return doc
        except (json.JSONDecodeError, OSError, ValueError):
            pass
    try:
        r = _git(["ls-remote", "--tags", "--refs", REMOTE], cfg, timeout=120)
    except NoGit as exc:
        # 不往上抛：`GET /api/comfyver` 是页面一加载就调的，抛出去整块「版本」区变 500；
        # 回 ok:False + msg 才能把「你没有 git」这句话原样显示在版本下拉里。
        stale: dict = {}
        if f.exists():
            try:
                stale = json.loads(f.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                stale = {}
        return {"ok": False, "msg": str(exc), "tags": stale.get("tags") or [],
                "at_ts": stale.get("at_ts") or 0, "stale": True, "no_git": True}
    if r.returncode != 0:
        stale = {}
        if f.exists():
            try:
                stale = json.loads(f.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                stale = {}
        return {"ok": False, "msg": (r.stderr or r.stdout or "").strip()[:300],
                "tags": stale.get("tags") or [], "at_ts": stale.get("at_ts") or 0, "stale": True}
    out = []
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        sha, ref = parts
        tag = ref.rsplit("/", 1)[-1]
        if tag.startswith("v") and tag.count(".") >= 1:
            out.append({"tag": tag, "sha": sha})
    out.sort(key=lambda x: _vkey(x["tag"]), reverse=True)
    doc = {"ok": True, "at_ts": time.time(),
           "at": time.strftime("%Y-%m-%d %H:%M"), "remote": REMOTE, "tags": out}
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
    return doc


# ---------------- 本地已有快照 ----------------

def _ver_of(wt: Path) -> str:
    f = wt / "comfyui_version.py"
    if not f.exists():
        return ""
    try:
        m = VER_RE.search(f.read_text(encoding="utf-8", errors="replace"))
        return m.group(1) if m else ""
    except OSError:
        return ""


def _size_mb(p: Path) -> float:
    total = 0
    for dirpath, _dirs, names in os.walk(p):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(dirpath, n))
            except OSError:
                pass
    return round(total / 1048576, 1)


def local(dirs: dict, with_size: bool = False) -> list[dict]:
    """sources\\wt 下已有的快照；commit 是目录名（12 位）。"""
    root = dirs["sources"] / "wt"
    if not root.is_dir():
        return []
    out = []
    for d in sorted((x for x in root.iterdir() if x.is_dir()), key=lambda p: p.name):
        if not (d / "main.py").exists():
            continue
        row = {"commit": d.name, "version": _ver_of(d), "path": str(d)}
        if with_size:
            row["mb"] = _size_mb(d)
        out.append(row)
    return out


def resolve_ref(cfg: dict, dirs: dict, ref: str) -> dict:
    """把用户给的东西（tag 名 / commit / 短 sha）解析成 {tag?, sha, commit12}。"""
    ref = (ref or "").strip()
    if not ref:
        raise ValueError("没给版本")
    for t in tags(cfg, dirs).get("tags") or []:
        if t["tag"] == ref or t["sha"] == ref:
            return {"ref": ref, "tag": t["tag"], "sha": t["sha"], "commit12": t["sha"][:12]}
    if re.fullmatch(r"[0-9a-f]{7,40}", ref):
        sha = ref
        if len(sha) < 40 and _mirror(cfg, dirs).exists():
            r = _git([f"--git-dir={_mirror(cfg, dirs)}", "rev-parse", "--verify", f"{ref}^{{commit}}"], cfg, timeout=60)
            if r.returncode == 0 and (r.stdout or "").strip():
                sha = r.stdout.strip()
        return {"ref": ref, "tag": "", "sha": sha, "commit12": sha[:12]}
    raise ValueError(f"认不出这个版本：{ref}")


# ---------------- bare 镜像 ----------------

def _mirror(cfg: dict, dirs: dict) -> Path:
    return dirs["sources"] / "git" / "ComfyUI.git"


def ensure_mirror(cfg: dict, dirs: dict, progress=None) -> Path:
    """本地养一份 bare 镜像；有就 fetch 更新。partial clone，历史 blob 用时才取。"""
    m = _mirror(cfg, dirs)
    if (m / "HEAD").exists():
        r = _git([f"--git-dir={m}", "fetch", "--tags", "--prune", "origin"], cfg, timeout=1800)
        if r.returncode != 0:
            # fetch 失败不该让整个操作挂掉：本地已有的 commit 还能用
            if progress:
                progress(f"镜像更新失败，用本地已有内容：{(r.stderr or '').strip()[:200]}")
        return m
    m.parent.mkdir(parents=True, exist_ok=True)
    if progress:
        progress("首次要建本地镜像（只取历史结构，不取全部文件内容）…")
    r = _git(["clone", "--bare", "--filter=blob:none", REMOTE, str(m)], cfg, timeout=3600)
    if r.returncode != 0 or not (m / "HEAD").exists():
        raise RuntimeError(f"建镜像失败：{(r.stderr or r.stdout or '').strip()[:400]}")
    return m


def _stamp(wt: Path, info: dict, version: str = "") -> None:
    r"""给快照留一份身份标记，让「这份源码是哪个版本」不依赖目录名去猜。

    为什么必须留：快照是 `git archive` 摊出来的，**不带 .git**（省 170 MB/版）。
    不带标记的话，下游 `scan.git_info()` 只能判出「不是仓库」——于是
    `profile` 写成 `comfyui = ""`，`materialize.ensure_source()` 取 head 取空、
    退化成 `<DATA>\sources\wt\unknown`，把同一份源码又复制一遍（白占 51 MB），
    多个「空版本」环境还会共用一个 unknown 目录。v0.11.30 在 D 盘冷启动实测抓到。

    只写事实，不猜：sha / commit12 / tag 来自 resolve_ref，version 来自源码里的
    `comfyui_version.py`（`_ver_of`），读不到就留空。
    """
    doc = {
        "sha": info.get("sha") or "",
        "commit12": info.get("commit12") or "",
        "tag": info.get("tag") or "",
        "version": version or "",
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        (wt / STAMP).write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass  # 标记只影响版本识别，写不进去不该让拉源码失败


def snapshot(cfg: dict, dirs: dict, ref: str, progress=None) -> dict:
    """把 ref 落成 sources\\wt\\<commit12>。已存在就直接返回（幂等）。"""
    info = resolve_ref(cfg, dirs, ref)
    wt = dirs["sources"] / "wt" / info["commit12"]
    if (wt / "main.py").exists():
        ver = _ver_of(wt)
        if not (wt / STAMP).exists():
            _stamp(wt, info, ver)  # v0.11.29 及以前摊下的老快照，补一份标记
        return {**info, "path": str(wt), "created": False, "version": ver}
    m = ensure_mirror(cfg, dirs, progress=progress)
    if progress:
        progress(f"从镜像取 {info['tag'] or info['commit12']} 的源码…")
    wt.parent.mkdir(parents=True, exist_ok=True)
    # 用镜像 + 指向空目录的 work-tree 直接摊出文件：不生成 .git，省 170 MB/版
    if wt.exists():
        for p in sorted(wt.rglob("*"), key=lambda x: len(x.parts), reverse=True):
            try:
                p.rmdir() if p.is_dir() else p.unlink()
            except OSError:
                pass
    # bare 库不能直接 checkout（"must be run in a work tree"），用 archive 摊出来：
    # 少一步临时工作区，也不会在源码里留 .git
    tmp = wt.parent / f".{info['commit12']}.tar"
    r = _git([f"--git-dir={m}", "archive", "--format=tar", "-o", str(tmp), info["sha"]], cfg, timeout=1800)
    if r.returncode != 0 or not tmp.exists():
        raise RuntimeError(f"打包源码失败：{(r.stderr or r.stdout or '').strip()[:400]}")
    try:
        wt.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tmp) as tf:
            tf.extractall(wt, filter="data")
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    if not (wt / "main.py").exists():
        raise RuntimeError("摊出来的源码里没有 main.py，这个 ref 不对？")
    ver = _ver_of(wt)
    _stamp(wt, info, ver)
    return {**info, "path": str(wt), "created": True, "version": ver}


# ---------------- 换指针 ----------------

def apply(cfg: dict, dirs: dict, name: str, ref: str, progress=None) -> dict:
    """换一个环境的 ComfyUI 版本：先确保快照在，再改 profile.toml 与账本。

    只改指针，不装依赖、不重启——ComfyUI 换版本后 requirements 会变，
    这一步之后必须走一次「依赖预览」，由人来决定要不要装。
    """
    pdir = dirs["profiles"] / name
    toml = pdir / "profile.toml"
    if not toml.exists():
        raise FileNotFoundError(f"环境不存在：{name}")
    snap = snapshot(cfg, dirs, ref, progress=progress)
    text = toml.read_text(encoding="utf-8")
    new_text, n = re.subn(r'(?m)^comfyui\s*=\s*"[^"]*"', f'comfyui = "{snap["sha"]}"', text, count=1)
    if not n:
        raise RuntimeError("profile.toml 里找不到 comfyui 字段")
    if new_text != text:
        toml.write_text(new_text, encoding="utf-8")
    man_f = pdir / "state" / "materialize.json"
    man_note = ""
    if man_f.exists():
        try:
            doc = json.loads(man_f.read_text(encoding="utf-8"))
            doc["source_worktree"] = str(snap["path"])
            man_f.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        except (json.JSONDecodeError, OSError) as e:
            man_note = f"账本没同步（{e}），下次物化会自己纠正"
    return {
        "ok": True, "env": name, "was": (re.search(r'(?m)^comfyui\s*=\s*"([^"]*)"', text) or [None, ""])[1],
        "now": snap["sha"], "commit12": snap["commit12"], "version": snap["version"],
        "tag": snap["tag"], "worktree": str(snap["path"]), "created": snap["created"],
        "note": man_note or "换完了：先点「依赖预览」看新版本要不要补装依赖，再启动",
    }


# ---------------- 回收空间 ----------------

def _pwsh() -> str:
    return shutil.which("pwsh") or "powershell"


def _recycle_dir(p: Path) -> tuple[bool, str]:
    """送回收站，不强删（用户的规矩：清理走回收站，清空由人自己决定）。

    Microsoft.VisualBasic 的 DeleteDirectory 能把只读/隐藏的 .git 一起送进去；
    `.NET Directory.Delete` 删掉就找不回来了，所以这里不用它。
    """
    cmd = (
        "Add-Type -AssemblyName Microsoft.VisualBasic; "
        f"[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory('{p}',"
        "'OnlyErrorDialogs','SendToRecycleBin')"
    )
    try:
        r = subprocess.run([_pwsh(), "-NoProfile", "-NonInteractive", "-Command", cmd],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=600)
    except subprocess.TimeoutExpired:
        return False, "超时"
    if p.exists():
        return False, (r.stdout or r.stderr or "").strip()[:200]
    return True, ""


def gc_plan(dirs: dict, envs: list[dict]) -> dict:
    """能清什么，先算清楚：整份快照只在「没人引用」时才敢删；.git 谁在用的都能删。

    `.git` 删掉不影响启动（入口是 main.py），源码本身在 bare 镜像里另有一份，
    所以这堆历史文件对 Farm 的运行毫无用处。
    """
    used = {(e.get("comfyui") or "").strip() for e in envs}
    used = {u for u in used if u}
    snaps = local(dirs, with_size=True)
    orphan, gitdirs = [], []
    for s in snaps:
        p = Path(s["path"])
        g = p / ".git"
        gmb = _size_mb(g) if g.is_dir() else 0.0
        mine = [u for u in used if s["commit"].startswith(u)]
        if not mine:
            orphan.append({"commit": s["commit"], "version": s["version"],
                           "mb": s["mb"], "path": str(p)})
        elif gmb:
            gitdirs.append({"commit": s["commit"], "version": s["version"],
                            "mb": gmb, "path": str(g), "envs": mine})
    return {
        "orphan": orphan,
        "gitdir": gitdirs,
        "orphan_mb": round(sum(x["mb"] for x in orphan), 1),
        "gitdir_mb": round(sum(x["mb"] for x in gitdirs), 1),
    }


def gc_one(dirs: dict, envs: list[dict], commit: str) -> dict:
    """删指定的一份快照。只接受「没人引用」的，且重新算一遍 plan 再动手。

    源码快照页每行一个「送回收站」，比原来只能整批清 orphan 更可控：
    用户看得见哪一份有环境在指它，就不会误删在用的。
    """
    # 先按环境指针判「还有人在用」：不能只看 plan 里的 gitdir 清单——
    # 被引用但恰好没有 .git 的快照不进 gitdir，照那个清单判会误放行。
    holders = [str(e.get("name") or "?") for e in envs
               if (e.get("comfyui") or "").strip() and commit.startswith(str(e.get("comfyui")).strip())]
    if holders:
        return {"ok": False, "msg": f"还有环境在用这份快照（{'、'.join(holders)}），不能删",
                "done": [], "failed": [], "freed_mb": 0}
    plan = gc_plan(dirs, envs)
    hit = next((x for x in plan["orphan"] if x["commit"] == commit), None)
    if not hit:
        return {"ok": False, "msg": "没找到这份快照，可能已经删掉了",
                "done": [], "failed": [], "freed_mb": 0}
    ok, err = _recycle_dir(Path(hit["path"]))
    if ok:
        return {"ok": True, "done": [{"kind": "orphan", "commit": hit["commit"], "mb": hit["mb"]}],
                "failed": [], "freed_mb": hit["mb"],
                "note": f"已把 {hit['commit']} 送进回收站；回收站清空由你自己决定"}
    return {"ok": False, "msg": f"送回收站失败：{err}", "done": [], "failed": [],
            "freed_mb": 0}


def gc_apply(dirs: dict, envs: list[dict], what: str = "all") -> dict:
    """真删。what: orphan（整份空快照）/ gitdir（只删 .git）/ all。

    每次都重新算一遍清单再删——不信任前端传来的路径，免得删到别人在用的。
    """
    plan = gc_plan(dirs, envs)
    done, failed, freed = [], [], 0.0
    if what in ("orphan", "all"):
        for x in plan["orphan"]:
            ok, err = _recycle_dir(Path(x["path"]))
            if ok:
                done.append({"kind": "orphan", "commit": x["commit"], "mb": x["mb"]})
                freed += x["mb"]
            else:
                failed.append({"kind": "orphan", "commit": x["commit"], "err": err})
    if what in ("gitdir", "all"):
        for x in plan["gitdir"]:
            ok, err = _recycle_dir(Path(x["path"]))
            if ok:
                done.append({"kind": "git", "commit": x["commit"], "mb": x["mb"]})
                freed += x["mb"]
            else:
                failed.append({"kind": "git", "commit": x["commit"], "err": err})
    return {"ok": not failed, "done": done, "failed": failed,
            "freed_mb": round(freed, 1),
            "note": "已送进回收站；回收站清空由你自己决定" if done else "没有可删的"}