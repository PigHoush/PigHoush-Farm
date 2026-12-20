"""节点包换版本 / 查上游有没有新提交。

池子的组织是 `nodepacks\\<仓>\\<commit12>`：一个 commit 一份源码，环境里是 junction 指过去。
所以「换版本」跟 ComfyUI 换版本是同一类操作——**只改指针，不搬字节**：
把 junction 摘掉重挂到另一份、`materialize.json` 里那个 target 跟着改。

为什么不能像改 toml 那样直接开干：junction 摘了再挂的中间态，ComfyUI 一旦读进去就是半截包
（`nodepacks.remove_link` 那边也是这个顾虑），所以调用方必须先确认环境没在跑。

`updates()` 只回答「上游有没有比池里这份更新的提交」，不自动拉——拉哪一版、要不要跟，
是人的决定（节点包换版本经常与工作流绑定，自动跟会翻车）。
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from . import materialize, nodedeps, pool


def _git(args: list[str], cwd: Path, cfg: dict, timeout: int = 120) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    cmd = ["git"]
    net = cfg.get("net") or {}
    px = str(net.get("git_proxy") or net.get("proxy") or "").strip()
    if px:
        cmd += ["-c", f"http.proxy={px}", "-c", f"https.proxy={px}"]
    cmd += args
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, timeout=timeout)


def _commit_info(gitdir: Path, cfg: dict) -> dict:
    """一个池内版本目录的 commit 信息（没有 .git 就老实说不知道）。"""
    if not (gitdir / ".git").exists():
        return {"sha": "", "at": "", "subject": "", "branch": "", "remote": "", "has_git": False}
    r = _git(["log", "-1", "--format=%H%n%cI%n%s"], gitdir, cfg, timeout=30)
    parts = (r.stdout or "").strip().splitlines()
    sha = parts[0] if len(parts) > 0 else ""
    at = parts[1] if len(parts) > 1 else ""
    subj = parts[2] if len(parts) > 2 else ""
    br = _git(["rev-parse", "--abbrev-ref", "HEAD"], gitdir, cfg, timeout=30)
    rm = _git(["config", "--get", "remote.origin.url"], gitdir, cfg, timeout=30)
    return {"sha": sha, "at": at, "subject": subj,
            "branch": (br.stdout or "").strip(),
            "remote": (rm.stdout or "").strip(), "has_git": True}


def _manifest_of(pdir: Path) -> dict:
    f = pdir / "state" / "materialize.json"
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _who_uses(dirs: dict, repo: str, ver: str) -> list[str]:
    """哪些环境的这个包正指着 `repo/ver`。"""
    needle = f"\\{repo}\\{ver}".lower()
    out = []
    for man_f in (dirs["profiles"]).glob("*/state/materialize.json"):
        doc = _manifest_of(man_f.parent.parent)
        for e in doc.get("custom_nodes") or []:
            if str(e.get("target") or "").lower().endswith(needle):
                out.append(man_f.parent.parent.name)
                break
    return out


def versions(dirs: dict, cfg: dict, repo: str) -> dict:
    """池内这个仓的所有版本：commit 信息、体积、谁在用。新的（提交时间）排前面。"""
    root = dirs["nodepacks"] / repo
    if not root.is_dir():
        raise FileNotFoundError(f"池里没有这个仓：{repo}")
    rows = []
    for d in os.scandir(root):
        if not d.is_dir():
            continue
        info = _commit_info(Path(d.path), cfg)
        rows.append({
            "ver": d.name,
            "path": d.path,
            "size_mb": round(pool._dir_size(Path(d.path)) / 1048576, 1),
            "envs": _who_uses(dirs, repo, d.name),
            **info,
        })
    rows.sort(key=lambda r: (r["at"] or "", r["ver"]), reverse=True)
    return {"repo": repo, "versions": rows}


def pin(cfg: dict, dirs: dict, env: str, node: str, ver: str, force: bool = False) -> dict:
    """把某个环境的某个包换到池内指定版本。force 仅在「没有这个节点」时才该用。"""
    pdir = dirs["profiles"] / env
    man_f = pdir / "state" / "materialize.json"
    if not man_f.exists():
        raise FileNotFoundError(f"这个环境还没物化：{env}")
    target = dirs["nodepacks"] / node / ver
    if not (target / "__init__.py").exists() and not (target / "nodes.py").exists():
        raise FileNotFoundError(f"池里没有这份源码：nodepacks\\{node}\\{ver}")

    doc = _manifest_of(pdir)
    rows = doc.get("custom_nodes") or []
    entry = next((e for e in rows if e.get("node") == node), None)
    if not entry:
        raise ValueError(f"这个环境里没有节点 {node}；要新增请走「装缺失包」")
    if entry.get("kind") != "junction":
        raise ValueError(f"{node} 是私有副本（{entry.get('kind')}），不归池子管，不能这样换")

    pid = nodedeps.env_running(dirs, env)
    if pid and not force:
        raise RuntimeError(f"环境正在运行（pid {pid}），先停再换版本")

    live = pdir / "base" / "custom_nodes" / node
    old = str(entry.get("target") or "")
    if old.lower() == str(target).lower():
        return {"ok": True, "env": env, "node": node, "was": old, "now": str(target), "changed": False}

    # 摘链接 → 挂新的 → 账本同步：中间任何一步失败都不能留下「账本说 A、盘上是 B」
    materialize.remove_link(live)
    materialize.junction(live, target)
    entry["target"] = str(target)
    man_f.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "env": env, "node": node, "was": old, "now": str(target),
            "changed": True, "note": "换完了：这个包自己的依赖可能也跟着变，建议跑一次依赖预览"}


def updates(cfg: dict, dirs: dict, repo: str, ver: str) -> dict:
    """上游有没有比 `repo/ver` 更新的提交。只 fetch 看，不动盘上源码。"""
    root = dirs["nodepacks"] / repo / ver
    if not (root / ".git").exists():
        return {"ok": False, "msg": "这份源码没有 .git（当年是拷贝进来的），查不了上游",
                "has_git": False}
    cur = _commit_info(root, cfg)
    r = _git(["fetch", "--quiet", "origin"], root, cfg, timeout=180)
    if r.returncode != 0:
        return {"ok": False, "has_git": True, "msg": (r.stderr or r.stdout or "").strip()[:300],
                "cur": cur}
    br = cur.get("branch") or "main"
    # 上游同名分支领先多少
    ahead = _git(["rev-list", "--count", f"HEAD..origin/{br}"], root, cfg, timeout=60)
    n = int((ahead.stdout or "0").strip() or 0) if ahead.returncode == 0 else -1
    subj = ""
    if n > 0:
        s = _git(["log", "-1", "--format=%cI %s", f"origin/{br}"], root, cfg, timeout=30)
        subj = (s.stdout or "").strip()
    return {"ok": True, "has_git": True, "repo": repo, "ver": ver, "branch": br,
            "cur": cur, "behind": n, "latest": subj,
            "note": "只查不拉；要跟上游就对着新提交重新入池（clone 一份或手工 checkout）"}