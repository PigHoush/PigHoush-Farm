"""缺失节点包一键装：把体检报的「缺」变成「装上并接进这个环境」。

链路只有四步，每步都能单独看结果：
  1) 认来源：工作流里 `properties.cnr_id`（Comfy Registry id）或 `aux_id`（owner/repo）
     → 换成 GitHub 仓库地址。Registry 只用来问「这个 id 是哪个仓」，不下载它的包。
  2) 落池子：`nodepacks\\<仓名>\\<commit 前 12 位>\\`，与 materialize 物化出的池子同构。
     **池子里已经有这个仓就复用**——同一个包被两个工作流要，只该有一份源码。
  3) 接进环境：`base\\custom_nodes\\<仓名>` 建 junction 指回池子，并写进 `state\\materialize.json`
     （「谁在用」反查靠它，不写就等于隐形链接）。
  4) 装它自己的依赖：交给 nodedeps（带引擎 constraints 装进本环境 deps）。

三条不肯让步的规矩：
  - 环境在跑就不装：装到一半被 ComfyUI 读到，等于给运行中的进程换零件。
  - 不猜来源：认不出 cnr_id/aux_id 的包**不装**，只报「无来源线索」，让人自己决定。
  - 不搬别人的代码：只 clone 上游公开仓到池子，Farm 自己不复制任何第三方源码进代码根。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from . import comfyver
from . import materialize as _mat
from . import nodedeps as _nd
from . import paths as _paths

REGISTRY = "https://api.comfy.org"
TMP = ".tmp-clone"
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


def _net(cfg: dict) -> dict:
    return cfg.get("net") or {}


# 社区维护的「节点名 → 仓库」映射（ComfyUI-Manager 的 extension-node-map.json）。
# 只用来**列候选**，绝不当判据：实测这份表滞后（comfyui-various 的 76 个节点里就漏了
# JWInteger），拿它当「有没有」的证据会直接违反「宁可报缺，不许报有」。
NODE_MAP_URL = ("https://raw.githubusercontent.com/ltdrdata/ComfyUI-Manager/"
                "main/extension-node-map.json")
NODE_MAP_TTL_DAYS = 7


def node_map(cfg: dict, dirs: dict, force: bool = False) -> dict[str, list[str]]:
    """节点名 → [仓库地址…]。缓存到 <DATA>\\cache\\node-map.json，7 天有效。

    2.5 MB / 1.2 秒（走代理实测）；只在有「认不出来源」的缺项时才会问它，
    所以正常情况下体检不会因为这张表变慢。
    """
    cache = dirs["cache"]
    f = cache / "node-map.json"
    meta = cache / "node-map.meta.json"
    fresh = False
    if f.is_file() and meta.is_file() and not force:
        try:
            age = (datetime.now() - datetime.fromisoformat(
                json.loads(meta.read_text(encoding="utf-8"))["fetched_at"])).days
            fresh = age < NODE_MAP_TTL_DAYS
        except (ValueError, KeyError, OSError):
            fresh = False
    if not fresh:
        url = str(_net(cfg).get("node_map_url") or NODE_MAP_URL)
        try:
            raw = _fetch(url, cfg, timeout=120)
            data = json.loads(raw)
            cache.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            meta.write_text(json.dumps({"fetched_at": datetime.now().isoformat(timespec="seconds"),
                                        "url": url, "packs": len(data)}), encoding="utf-8")
        except Exception:  # noqa: BLE001 — 网络不通就用旧缓存；没有旧缓存就返回空（不报错）
            if not f.is_file():
                return {}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    out: dict[str, list[str]] = {}
    for repo, val in data.items():
        names = val[0] if isinstance(val, list) and val and isinstance(val[0], list) else []
        for n in names:
            out.setdefault(str(n), [])
            if repo not in out[str(n)]:
                out[str(n)].append(str(repo))
    return out


def _proxy(cfg: dict) -> str:
    return str(_net(cfg).get("proxy") or "")


def _opener(cfg: dict):
    proxy = _proxy(cfg)
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    return urllib.request.build_opener()


def registry_node(cfg: dict, caid: str) -> dict:
    """问 Registry：这个 cnr_id 是哪个仓、最新版多少。只读，不下包。"""
    base = str(_net(cfg).get("registry") or REGISTRY).rstrip("/")
    req = urllib.request.Request(
        f"{base}/nodes/{caid}",
        headers={"Accept": "application/json", "User-Agent": "PigHoushFarm"},
    )
    with _opener(cfg).open(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def _fetch(url: str, cfg: dict, timeout: int = 120) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "PigHoushFarm"})
    with _opener(cfg).open(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def repo_name(url: str) -> str:
    """https://github.com/a/b.git → b。也认 a/b 这种简写。"""
    s = url.strip().rstrip("/")
    if s.endswith(".git"):
        s = s[: -len(".git")]
    return s.split("/")[-1]


def _owner_repo(url: str) -> str:
    """https://github.com/a/b.git → a/b。装包要的是这个形状（resolve 认 owner/repo）。"""
    s = url.strip().rstrip("/")
    if s.endswith(".git"):
        s = s[: -len(".git")]
    parts = [p for p in s.split("/") if p]
    return "/".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else "")


def _github(url: str) -> str:
    s = url.strip()
    if s.startswith("http://") or s.startswith("https://"):
        return s
    if re.fullmatch(r"[\w.\-]+/[\w.\-]+", s):
        return f"https://github.com/{s}"
    return ""


def resolve(cfg: dict, key: str, kind: str = "") -> dict:
    """包线索 → {kind, repo_url, repo, version, note}。认不出就 kind=unknown，不硬试。"""
    out = {"key": key, "kind": "unknown", "repo_url": "", "repo": "", "version": "", "note": ""}
    if not key:
        out["note"] = "工作流没记包来源"
        return out
    # aux_id 形如 owner/repo，最直接
    if "/" in key:
        url = _github(key)
        if url:
            out.update({"kind": "github", "repo_url": url, "repo": repo_name(url), "note": "aux_id（owner/repo）"})
        return out
    # 否则当 Registry id 查一次
    try:
        info = registry_node(cfg, key)
    except urllib.error.HTTPError as exc:
        out["note"] = f"Registry 没有这个 id（HTTP {exc.code}）"
        return out
    except Exception as exc:  # noqa: BLE001 — 网络问题不能变成「装了一个来路不明的包」
        out["note"] = f"问 Registry 失败：{type(exc).__name__}: {exc}"
        return out
    url = _github(str(info.get("repository") or ""))
    if not url:
        out["note"] = "Registry 记录里没有 repository"
        return out
    ver = str((info.get("latest_version") or {}).get("version") or "")
    out.update({
        "kind": "registry",
        "repo_url": url,
        "repo": repo_name(url),
        "version": ver,
        "note": f"Registry {key}" + (f" · 最新 {ver}" if ver else ""),
    })
    return out


def _versions(dirs: dict, repo: str) -> list[Path]:
    """池内这个仓已有的版本目录（大小写不敏感匹配，Windows 上仓名常被改写大小写）。"""
    root = dirs["nodepacks"]
    if not root.is_dir():
        return []
    for d in os.scandir(root):
        if d.is_dir() and d.name.lower() == repo.lower():
            return sorted(
                [Path(v.path) for v in os.scandir(d.path) if v.is_dir() and not v.name.startswith(TMP)],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
    return []


def _linked(dirs: dict, name: str, repo: str) -> bool:
    dst = dirs["profiles"] / name / "base" / "custom_nodes" / repo
    return os.path.lexists(dst)


def _link_state(p: Path) -> tuple[str, str]:
    """这个 custom_nodes 位置现在是啥：('none'|'link'|'real', 真实目标)。

    junction 在 Windows 上被不少判断当成「普通目录」（`os.path.islink` 早期版本返回 False），
    所以认它一律看 **reparse point 属性**，取目标一律走 resolve。
    """
    if not os.path.lexists(p):
        return "none", ""
    try:
        st = os.lstat(p)
        real = str(Path(p).resolve())
    except OSError:
        return "none", ""
    is_reparse = bool(getattr(st, "st_file_attributes", 0) & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    return ("link" if is_reparse else "real"), real


def _git(cfg: dict, args: list[str], log: Path, cwd: Path | None = None, timeout: int = 900):
    """git 调用统一走 comfyver（代理规则与「没装 git」的处理都在那边），这里只多一件事：落盘。

    v0.11.35 之前这是第二份实现，且代理只认 `net.proxy`；切过去之后跟着 comfyver 走
    `net.git_proxy → net.proxy`，git 与 HTTP 下载从此可以分开配（`_opener` 仍只认 net.proxy，
    因为它是给 Registry / GitHub API 的请求用的，不是给 git 用的）。

    日志里不再回显 `-c http.proxy=...`：命令本身没变，但代理地址不必落到日志文件里。
    """
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        p = comfyver._git(args, cfg, cwd=cwd, timeout=timeout)
    except comfyver.NoGit as exc:
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"$ git {' '.join(args)}\n{exc}\nrc=no-git\n\n")
        raise
    with log.open("a", encoding="utf-8") as fh:
        fh.write(f"$ git {' '.join(args)}\n")
        if p.stdout:
            fh.write(p.stdout[-4000:] + "\n")
        if p.stderr:
            fh.write(p.stderr[-4000:] + "\n")
        fh.write(f"rc={p.returncode}\n\n")
    return p


def _dir_size(path: Path) -> int:
    total = 0
    for root, _d, files in os.walk(path):
        for n in files:
            try:
                total += os.path.getsize(os.path.join(root, n))
            except OSError:
                pass
    return total


def _lacking(pack: Path, need: list[str]) -> list[str]:
    """池子里这一版注册不出哪些要的节点名。

    v0.11.1 实测暴露的坑：KJNodes 池内只有 `e8e88f7`，而工作流要 `GetNode` / `SetNode`
    ——这个 commit 里根本没有。旧逻辑「池内已有同名仓就复用」，接上去一个缺节点的版本，
    体检结果一个字都没变，用户会以为装失败了。**同名不等于够用，得看这一版注册得出什么。**
    """
    if not need:
        return []
    from . import workflow as _wf

    have = _wf.names_in_dir(pack)
    return [n for n in need if n not in have]


def _decide(dirs: dict, name: str, repo: str, need: list[str]) -> dict:
    """环境里现在这一份够不够用、该做什么 —— 预演与真装共用同一套判定。

    2026-12-23 实测出来的 bug（H3-视频 / goohai），两层错缝在一起：
      环境的 `custom_nodes\\Goohaitools-comfyui` 是**私有真目录**（不是链池子的 junction），
      只扫得出 570 个节点名；池内 `nodepacks\\...\\0adde09` 有 724 个，含工作流要的 `忽略多组孤海`。
      · 旧预演只看池子版本 → `action=reuse / lack=[]`，看着「一切就绪」；
      · 真装走到 `state == "real"` → 「本环境是私有副本，未改动」，状态照样 ok。
      两句话各说一套，用户点了安装环境一行没变、体检照旧缺，还以为装失败了。

    所以判定必须落在**环境实际在用的那一份**上，池子只是「可选来源」。返回：
      keep   —— 环境这份够用，什么都不用动
      reuse  —— 环境里没这个包，池内有够用版本，接上即可
      swap   —— 环境已链着某个版本但它缺节点，池内有别的够用版本，换指向
      relink —— 环境里是私有真目录且缺节点，池内有够用版本（原副本要存档，不能覆盖）
      stale  —— 池内没有够用版本（调用方去上游取新版）
      clone  —— 池里根本没这个仓
    """
    dst = dirs["profiles"] / name / "base" / "custom_nodes" / repo
    state, cur = _link_state(dst)
    vers = _versions(dirs, repo)
    out = {"state": state, "dir": str(dst), "cur": cur or "", "env_lack": None,
           "pick": None, "action": "", "reason": ""}

    if state != "none":
        here = Path(cur or dst)
        out["env_lack"] = _lacking(here, need)
        if not out["env_lack"]:
            out["action"] = "keep"
            out["reason"] = ("共享链接指向的版本够用" if state == "link"
                             else "本环境私有副本够用")
            return out

    # 池内「够用」的版本（已装的那份不能算候选：换指向到自己没意义）
    here_real = str(Path(out["cur"] or out["dir"]).resolve()) if state != "none" else ""
    pool = next((c for c in vers if c.is_dir()
                 and os.path.normcase(str(c.resolve())) != os.path.normcase(here_real)
                 and not _lacking(c, need)), None)

    if state == "none":
        if pool:
            out.update(pick=pool, action="reuse", reason=f"池内 {pool.name} 注册得出全部所需节点")
            return out
        out["action"] = "stale" if vers else "clone"
        out["reason"] = ("池内没有注册得出这些节点的版本" if vers
                         else "池里没有这个仓，要去上游取")
        return out

    if pool:
        out.update(pick=pool,
                   action=("relink" if state == "real" else "swap"),
                   reason=(f"环境里是私有副本，注册不出 {'、'.join(out['env_lack'])}；"
                           f"池内 {pool.name} 够用" if state == "real"
                           else f"当前链接的版本注册不出 {'、'.join(out['env_lack'])}；"
                                f"池内 {pool.name} 够用"))
        return out

    out["action"] = "stale" if vers else "clone"
    out["reason"] = (f"环境这份注册不出 {'、'.join(out['env_lack'] or [])}，池内也没有够用的版本"
                     if vers else "池里没有这个仓，要去上游取")
    return out


def plan(cfg: dict, dirs: dict, name: str, keys: list[str],
         missing: dict[str, list[str]] | None = None,
         unknown_nodes: list[str] | None = None) -> dict:
    """只读预演：每个包会走「复用池子 / 池内版本不够要取新版 / clone / 认不出」。

    认不出来源的缺项（工作流没记 cnr_id/aux_id）不算完事：拿社区节点映射表列**候选包**，
    由人点一下决定装不装。表会滞后，所以候选只当线索，绝不自动装。
    """
    miss = missing or {}
    rows: list[dict] = []
    for key in keys:
        r = resolve(cfg, key)
        row = {**r, "action": "", "pool_ver": "", "pool_size_mb": 0, "linked": False,
               "link_state": "", "env_dir": "", "env_lack": [], "reason": "",
               "lack": [], "need": list(miss.get(key) or []), "candidates": []}
        if r["kind"] == "unknown":
            row["action"] = "skip"
            rows.append(row)
            continue
        d = _decide(dirs, name, r["repo"], row["need"])
        row["link_state"] = d["state"]
        row["env_dir"] = d["dir"]
        row["env_lack"] = list(d["env_lack"] or [])
        row["reason"] = d["reason"]
        row["action"] = d["action"]
        row["linked"] = d["state"] != "none"
        if d["pick"] is not None:
            row["pool_ver"] = d["pick"].name
            row["pool_size_mb"] = round(_dir_size(d["pick"]) / 1048576, 3)
        else:
            vers = _versions(dirs, r["repo"])
            if vers:
                row["pool_ver"] = vers[0].name
                row["pool_size_mb"] = round(_dir_size(vers[0]) / 1048576, 3)
                row["lack"] = _lacking(vers[0], row["need"])
        rows.append(row)
    # 认不出「包」的节点：给候选。这一步是可选的——表拿不到就什么都不加，不阻塞体检
    unknown = [n for n in (unknown_nodes or []) if n]
    if unknown:
        try:
            nmap = node_map(cfg, dirs)
        except Exception:  # noqa: BLE001 — 候选拿不到不影响「缺」这个结论
            nmap = {}
        for node in unknown:
            repos = nmap.get(node) or []
            rows.append({
                "key": f"节点 {node}", "kind": "unknown", "repo": "", "repo_url": "",
                "version": "", "note": "工作流没记包来源",
                "action": "guess" if repos else "skip",
                "pool_ver": "", "pool_size_mb": 0, "linked": False, "lack": [],
                "need": [node],
                "candidates": [{"repo": repo_name(u), "url": u, "key": _owner_repo(u)}
                               for u in repos[:4]],
            })
    return {
        "env": name,
        "rows": rows,
        "keep": sum(1 for r in rows if r["action"] == "keep"),
        "reuse": sum(1 for r in rows if r["action"] == "reuse"),
        "swap": sum(1 for r in rows if r["action"] == "swap"),
        "relink": sum(1 for r in rows if r["action"] == "relink"),
        "stale": sum(1 for r in rows if r["action"] == "stale"),
        "clone": sum(1 for r in rows if r["action"] == "clone"),
        "skip": sum(1 for r in rows if r["action"] == "skip"),
        "guess": sum(1 for r in rows if r["action"] == "guess"),
        "need": {r["key"]: r["need"] for r in rows if r["need"] and r["kind"] != "unknown"},
    }


def _write_source(dirs: dict, repo: str, info: dict) -> None:
    """池子里留一张来源卡：日后要更新/换版本，能说清这个目录是从哪来的。"""
    pack_root = dirs["nodepacks"] / repo
    pack_root.mkdir(parents=True, exist_ok=True)
    f = pack_root / "source.json"
    doc = {}
    if f.exists():
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            doc = {}
    doc.update({
        "repo": repo,
        "url": info.get("repo_url") or doc.get("url", ""),
        "cnr_id": info.get("key") if info.get("kind") == "registry" else doc.get("cnr_id", ""),
        "registry_version": info.get("version") or doc.get("registry_version", ""),
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "fetched_by": "farm.wfpacks",
    })
    f.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


# 失败要不要重试：取决于重试有没有意义。仓库不存在 / 没权限，重试三次只是白等 23 秒。
FATAL_HINTS = (
    "repository not found", "does not exist", "could not read username",
    "permission denied", "access denied", "authentication failed",
    "invalid username or password", "does not appear to be a git repository",
    "returned error: 404", "returned error: 403",
)
RETRY_MAX = 3
RETRY_BACKOFF = (2, 6, 15)


class CloneError(RuntimeError):
    """克隆失败，但带上是第几次试的——界面要显示「重试 3 次」，不能只剩一句字符串。"""

    def __init__(self, msg: str, attempts: int):
        super().__init__(msg)
        self.attempts = attempts


def _fatal(text: str) -> bool:
    t = (text or "").lower()
    return any(h in t for h in FATAL_HINTS)


def _clone(cfg: dict, dirs: dict, info: dict, log: Path) -> dict:
    """clone 到池子；失败**保留半截**，下一次改成 fetch 续传。

    目录名用 commit 前 12 位，与物化时 `short` 的命名一致，一个 commit 一份。

    续传之所以成立，是因为 git 的对象库已经落盘：`.tmp-clone/.git` 里存着上次真实下到的
    对象，第二次走 `git fetch --depth 1` 只会补缺的那部分，再 checkout 出工作区——这是对象级
    复用，不是「从头再下一遍」。老做法失败即 rmtree，等于把已经下到的东西全扔了。
    """
    repo = info["repo"]
    pack_root = dirs["nodepacks"] / repo
    pack_root.mkdir(parents=True, exist_ok=True)
    tmp = pack_root / TMP
    resumed = (tmp / ".git").exists()
    attempts = 0
    last = ""
    for n in range(1, RETRY_MAX + 1):
        attempts = n
        if resumed:
            p = _git(cfg, ["-C", str(tmp), "fetch", "--depth", "1", "--no-tags",
                           "origin", "HEAD"], log)
            if p.returncode == 0:
                p2 = _git(cfg, ["-C", str(tmp), "checkout", "--detach", "FETCH_HEAD"], log)
                if p2.returncode == 0:
                    last = ""
                    break
                last = (p2.stderr or p2.stdout or "").strip()[-300:]
            else:
                last = (p.stderr or p.stdout or "").strip()[-300:]
            # 续不上了（对象库坏了、远端换了一棵树）→ 丢掉重来，别在坏库上反复试
            shutil.rmtree(tmp, ignore_errors=True)
            resumed = False
        p = _git(cfg, ["clone", "--depth", "1", "--single-branch", "--no-tags",
                       info["repo_url"], str(tmp)], log)
        if p.returncode == 0 and (tmp / ".git").exists():
            last = ""
            break
        last = (p.stderr or p.stdout or "").strip()[-300:]
        if _fatal(last):
            # 仓库不存在 / 没权限：留着这半截库也永远续不上，白占盘，清掉
            shutil.rmtree(tmp, ignore_errors=True)
            break
        if n < RETRY_MAX:
            time.sleep(RETRY_BACKOFF[min(n - 1, len(RETRY_BACKOFF) - 1)])
            resumed = (tmp / ".git").exists()  # 半截库留着，下一轮走 fetch
    if last:
        raise CloneError(f"clone 失败（第 {attempts} 次）：{last}", attempts)
    sha = _git(cfg, ["-C", str(tmp), "rev-parse", "HEAD"], log).stdout.strip()
    if not SHA_RE.match(sha or ""):
        raise CloneError(f"读不到 commit：{sha!r}", attempts)
    short = sha[:12]
    dest = pack_root / short
    if dest.exists():
        shutil.rmtree(tmp, ignore_errors=True)  # 另一个进程刚好先落地了，复用它的
    else:
        os.replace(tmp, dest)
    return {"pack_dir": dest, "commit": short, "reused": False, "cloned": True, "attempts": attempts}


# ---------- 装包队列：跨进程续装 ----------
QFILE = "packqueue.json"


def _qpath(dirs: dict, name: str) -> Path:
    return dirs["profiles"] / name / "state" / QFILE


def queue_read(dirs: dict, name: str) -> dict:
    f = _qpath(dirs, name)
    if not f.is_file():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _queue_save(dirs: dict, name: str, doc: dict) -> None:
    f = _qpath(dirs, name)
    f.parent.mkdir(parents=True, exist_ok=True)
    doc["updated"] = datetime.now().isoformat(timespec="seconds")
    tmpf = f.with_suffix(".json.tmp")
    tmpf.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmpf, f)  # 半截 JSON 会让「续装」读不出队列，一律原子换


def pending(dirs: dict, name: str) -> list[dict]:
    """上次没装成的，按队列顺序列出来（界面「继续装」就靠它）。"""
    q = queue_read(dirs, name)
    out = []
    for k in q.get("keys") or []:
        r = (q.get("rows") or {}).get(k) or {}
        if r.get("status") != "ok":
            out.append({
                "key": k,
                "status": r.get("status") or "没开始",
                "msg": r.get("msg") or "",
                "attempts": r.get("attempts") or 0,
            })
    return out


def _append_manifest(dirs: dict, name: str, node: str, target: Path) -> None:
    """把这条 junction 写进 materialize.json：节点包池的「谁在用」就靠它反查。"""
    f = dirs["profiles"] / name / "state" / "materialize.json"
    doc: dict = {}
    if f.exists():
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            doc = {}
    doc.setdefault("profile", name)
    rows = [r for r in doc.get("custom_nodes") or [] if r.get("node") != node]
    rows.append({"node": node, "kind": "junction", "target": str(target)})
    doc["custom_nodes"] = rows
    doc["materialized_at"] = datetime.now().isoformat(timespec="seconds")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


def install(cfg: dict, dirs: dict, name: str, keys: list[str], with_deps: bool = True,
            progress=None, missing: dict[str, list[str]] | None = None,
            resume: bool = False) -> dict:
    """真装：认来源 → 池子复用/取新版/clone → junction → 装依赖。逐包记账，一个失败不拖累其它。"""
    pid = _nd.env_running(dirs, name)
    if pid:
        raise SystemExit(f"环境正在运行（pid {pid}），请先停止再安装：装到一半被读到就是半残状态")

    miss = missing or {}
    pdir = dirs["profiles"] / name
    log = pdir / "state" / "wfpacks.log"
    cn = pdir / "base" / "custom_nodes"
    cn.mkdir(parents=True, exist_ok=True)

    q = queue_read(dirs, name)
    if resume:
        keys = [k for k in (q.get("keys") or [])
                if ((q.get("rows") or {}).get(k) or {}).get("status") != "ok"]
        _paths.log(cfg, f"wfpacks {name}: 续装上次没成的 {len(keys)} 个")
    q = {
        "env": name,
        "keys": list(keys),
        "rows": {k: ((q.get("rows") or {}).get(k) or {}) for k in keys},
        "done": False,
    }
    _queue_save(dirs, name, q)

    rows: list[dict] = []

    def _qdone(row: dict) -> None:
        """一条走完就落库。

        必须在这里统一收口：keep / unknown 这些「不需要装」的分支也一样要走。
        以前它们在循环里直接 continue，跳过了落库，队列里那条就永远停在 running ——
        界面一直显示在装、resume 续装又把它当没成重跑一遍，看着像「点了没反应」。
        """
        q["rows"][row["key"]] = {
            "status": row["status"], "msg": (row["msg"] or "")[:300],
            "commit": row["commit"], "attempts": row.get("attempts") or 0,
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        _queue_save(dirs, name, q)

    for i, key in enumerate(keys, 1):
        info = resolve(cfg, key)
        row = {
            "key": key, "kind": info["kind"], "repo": info["repo"], "repo_url": info["repo_url"],
            "registry_version": info["version"], "note": info["note"],
            "status": "error", "reused": False, "refreshed": False, "commit": "", "pack_dir": "",
            "link": "", "size_mb": 0, "deps": {}, "msg": "", "lack": [], "attempts": 0,
            "action": "",
        }
        if progress:
            progress(i, len(keys), key)
        q["rows"].setdefault(key, {})["status"] = "running"
        _queue_save(dirs, name, q)
        need = list(miss.get(key) or [])
        try:
            if info["kind"] == "unknown":
                row["msg"] = info["note"] or "认不出来源，未装"
                rows.append(row)
                _qdone(row)          # 也要落库，否则停在 running
                continue
            _write_source(dirs, info["repo"], info)
            dst = cn / info["repo"]
            # 预演与真装共用 _decide：预演说什么，这里就做什么，不许各说一套
            d = _decide(dirs, name, info["repo"], need)
            state, cur_real = d["state"], d["cur"]
            row["env_lack"] = list(d["env_lack"] or [])
            row["action"] = d["action"]   # 让结果页和预演用同一套说法，不然「成功 3 个」看不出一个都没动

            if d["action"] == "keep":
                here = Path(cur_real or dst)
                row.update({
                    "status": "ok",
                    # 私有副本没有 commit 可言，填目录名会让队列里那一栏看着像版本号
                    "commit": (here.name if state == "link" else ""),
                    "pack_dir": str(here), "link": str(dst),
                    "size_mb": round(_dir_size(here) / 1048576, 3), "lack": [],
                    "msg": d["reason"] + ("（共享链接，池子换版本会跟着变）" if state == "link"
                                          else "（私有副本，池子更新不影响它）") + "，未改动",
                })
                rows.append(row)
                # keep 且是共享链接的，账本里要留这条：删环境时「池里哪份会变孤儿」靠它反查，
                # 漏记等于白白多出一个没人认领的池内版本。
                if state == "link":
                    _append_manifest(dirs, name, info["repo"], here)
                _qdone(row)          # keep 也要落库，否则停在 running、续装重跑
                continue

            vers = _versions(dirs, info["repo"])
            pick: Path | None = d["pick"]
            row["reused"] = pick is not None
            if pick is None:
                # 池内一版都不够（或池里根本没有这个仓）→ 去上游取最新，扫过再定
                newest = vers[0] if vers else None
                try:
                    got = _clone(cfg, dirs, info, log)
                    row["attempts"] = got.get("attempts") or 0
                    cpack = got["pack_dir"]
                    lack_new = _lacking(cpack, need)
                    if newest is None or len(lack_new) < len(_lacking(newest, need)):
                        pick = cpack
                        row["reused"] = False
                        row["refreshed"], row["msg"] = True, ("已 clone 并接入" if newest is None
                            else f"池内 {newest.name} 注册不出 {'、'.join(_lacking(newest, need))}，已取新版 {cpack.name}")
                    else:
                        pick = newest
                        row["reused"] = True    # 退回池内旧版，也是复用，不然统计里算成「新下了一份」
                        row["msg"] = f"上游最新 {cpack.name} 也注册不出：{'、'.join(lack_new)}"
                except Exception as exc:  # noqa: BLE001 — 取不到新版不算失败，池内旧版照常接
                    if newest is None:
                        raise
                    pick = newest
                    row["msg"] = f"取新版失败（仍用池内 {newest.name}）：{type(exc).__name__}: {exc}"
            assert pick is not None
            pack = pick
            row["commit"] = pack.name
            row["lack"] = _lacking(pack, need)
            row["pack_dir"] = str(pack)
            row["size_mb"] = round(_dir_size(pack) / 1048576, 3)

            wired = False
            if state == "real":
                # 私有真目录绝不覆盖：原地改名存档，再挂链接。用户自己那份随时能找回。
                # rename 是破坏性的，所以挂链接失败必须把原名改回去——否则环境里这份包就没了。
                arch = dst.with_name(f"{dst.name}.cp-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
                os.rename(dst, arch)
                try:
                    _mat.junction(dst, pack)
                except Exception:
                    os.rename(arch, dst)
                    raise
                state, wired = "none", True
                why = "、".join(d["env_lack"] or []) or "（原因未知）"
                note = f"原私有副本注册不出 {why}，已存档为 {arch.name}，接上 {pack.name}"
                row["msg"] = f"{note}；" + row["msg"] if row["msg"] else note
                _paths.log(cfg, f"wfpacks {name}: {info['repo']} 私有副本存档 -> {arch.name}")
            elif state == "link" and os.path.normcase(os.path.normpath(cur_real)) != os.path.normcase(str(pack.resolve())):
                # 换指向必须摘了重挂：junction() 见到路径已存在会直接返回，不会改指向
                _mat.remove_link(dst)
                _mat.junction(dst, pack)
                state, wired = "none", True
                moved = f"版本换了：{Path(cur_real).name} → {pack.name}"
                row["refreshed"] = True
                row["msg"] = f"{moved}；" + row["msg"] if row["msg"] else moved
            if not wired and state == "none":
                _mat.junction(dst, pack)
            row["link"] = str(dst)
            _append_manifest(dirs, name, info["repo"], pack)

            if with_deps and (pack / "requirements.txt").is_file():
                try:
                    rec = _nd.install(cfg, dirs, name, info["repo"])
                    row["deps"] = {
                        "installed": len(rec["installed"]),
                        "failed": rec["failed"],
                        "shadow": rec.get("shadow") or [],
                        "escaped": rec.get("escaped") or [],
                    }
                except SystemExit as exc:  # 依赖装不动不该把「包已经接上了」说成失败
                    row["deps"] = {"installed": 0, "failed": [], "shadow": [], "error": str(exc)}
            row["status"] = "ok"
            if not row["msg"]:
                row["msg"] = "复用池内版本" if row["reused"] else "已 clone 并接入"
            if row["lack"]:
                row["msg"] += f"（仍缺：{'、'.join(row['lack'])}）"
        except Exception as exc:  # noqa: BLE001 — 逐包记账，一个包炸不影响别的包
            row["msg"] = f"{type(exc).__name__}: {exc}"
            row["attempts"] = getattr(exc, "attempts", 0) or 0
        rows.append(row)
        _qdone(row)

    ok = [r for r in rows if r["status"] == "ok"]
    _paths.log(
        cfg,
        f"wfpacks {name}: ok={len(ok)} fail={len(rows) - len(ok)}"
        + f" reused={sum(1 for r in ok if r['reused'])}"
        + f" refreshed={sum(1 for r in ok if r['refreshed'])}",
    )
    failed_keys = [r["key"] for r in rows if r["status"] != "ok"]
    q["done"] = True
    q["failed_keys"] = failed_keys
    _queue_save(dirs, name, q)

    return {
        "env": name,
        "rows": rows,
        "ok": len(ok),
        "failed_keys": failed_keys,
        "queue": str(_qpath(dirs, name)),
        "failed": len(rows) - len(ok),
        "reused": sum(1 for r in ok if r["reused"]),
        "refreshed": sum(1 for r in ok if r["refreshed"]),
        # 有多少是「本来就够用、一点没动」的 —— 不单独说，用户会以为全都装了一遍
        "kept": sum(1 for r in ok if r.get("action") == "keep"),
        "linked": [r["repo"] for r in ok],
        "log": str(log),
    }