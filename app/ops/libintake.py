"""入库规划（只读）：把散在各来源包 `ComfyUI\\models` 里的模型收进中央库，代价是多少。

为什么先做「只读规划」而不是直接入库：这一步会碰几百 GB，而且**跨卷复制会让占用先翻倍**，
收益要等到来源包退役才兑现。所以先把账摊开——库里已有什么、多少能硬链接（同卷 0 字节）、
多少必须复制（跨卷）、大概要跑多久——让用户自己决定，不替他按下这个按钮。

判「库里有同一份」的规则：**体积相同才去算指纹**（首尾各 8 MB + 体积），
否则 494 GB 全读一遍要几分钟。体积不同的绝不可能是同一份，不必读。
"""
from __future__ import annotations

import os
import shutil
from collections import defaultdict
from pathlib import Path

from . import assets as _assets
from . import paths

MIN_BYTES = 1024 * 1024  # 小于 1 MB 的不当模型算（config.json / tokenizer 这类跟着权重走，不单独入库）
ASSUME_MBPS = 150  # 机械盘顺序读的粗估，只用来给个量级


def _vol(p: Path | str) -> str:
    return (os.path.splitdrive(str(p))[0] or "").upper()


def _walk_models(root: Path) -> list[dict]:
    rows: list[dict] = []
    if not root.is_dir():
        return rows
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith("_")]
        for name in filenames:
            p = Path(dirpath) / name
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size < MIN_BYTES:
                continue
            rel = Path(os.path.relpath(str(p), str(root))).as_posix()
            rows.append({
                "path": str(p),
                "rel": rel,
                "kind": rel.split("/")[0] if "/" in rel else "",
                "bytes": st.st_size,
            })
    return rows


def sources(dirs: dict) -> list[dict]:
    """各环境的来源包 models。同一个包被多个环境引用时合并成一条。"""
    found: dict[str, dict] = {}
    for p in sorted(dirs["profiles"].iterdir()):
        toml = p / "profile.toml"
        if not toml.exists():
            continue
        try:
            pkg = _assets.source_package(toml)
        except SystemExit:
            continue
        models = pkg / "ComfyUI" / "models"
        if not models.is_dir():
            continue
        key = str(models).lower()
        row = found.get(key)
        if row is None:
            found[key] = {"models": str(models), "package": str(pkg),
                          "volume": _vol(models), "profiles": [p.name]}
        elif p.name not in found[key]["profiles"]:
            found[key]["profiles"].append(p.name)
    return list(found.values())


# 规划结果缓存：这一遍要读 495 GB 级来源的体积、同体积再读首尾指纹，实测 6~8 秒。
# 用户点一次、看一遍、再点一次是常事；headless 截图也会因为它卡住（virtual-time 等不到
# network idle）。所以按「库根 + 来源目录列表」做键缓存 30 秒，入库动作会主动失效。
_CACHE: dict = {"key": None, "at": 0.0, "val": None}
CACHE_TTL = 30.0


def invalidate() -> None:
    """入库/搬动之后必须调一次，否则表里还写着「要复制」。"""
    _CACHE["key"] = None
    _CACHE["at"] = 0.0
    _CACHE["val"] = None


def plan(cfg: dict, dirs: dict, fresh: bool = False) -> dict:
    """只读：算出「把这些模型的字节收进库」的四种去处。

    `present` / `relink` / `link` / `copy` 四类的区别很要紧：

    - `present`：库里同路径、同内容，什么都不用做
    - `relink`：库里已有这份字节但路径不同（比如来源把它塞在 `diffusion_models/vae/` 下），
      库内补一个硬链接到正确的分类路径 —— **0 字节**
    - `link`：来源与库同卷，直接硬链接 —— **0 字节**
    - `copy`：跨卷，只能真复制 —— 这才是要花时间和空间的那一批

    同一份字节在来源里出现多次（H3 包的 `vae/x` 与 `diffusion_models/vae/MiniMax-H3/x` 就是
    同一份）只入库一次，落点选「分类对、层数浅」的那个，其余记在 `extra` 里。
    `fresh=True` 跳过缓存（界面上「重扫」按这个走）。
    """
    import time
    from . import fetch

    lib, fell = paths.lib_root(cfg)
    src_rows = sources(dirs)
    key = (str(lib), tuple(sorted(s["models"] for s in src_rows)))
    if not fresh and _CACHE["key"] == key and time.time() - _CACHE["at"] < CACHE_TTL:
        out = dict(_CACHE["val"])
        out["cached"] = True
        out["age_sec"] = int(time.time() - _CACHE["at"])
        return out

    lib_vol = _vol(lib)
    lib_rows = _walk_models(lib) if lib.is_dir() else []

    by_size: dict[int, list[dict]] = defaultdict(list)
    for r in lib_rows:
        by_size[r["bytes"]].append(r)

    fp_cache: dict[str, str] = {}

    def fp(path: str) -> str:
        if path not in fp_cache:
            try:
                fp_cache[path] = _assets._probe_hash(Path(path))
            except OSError:
                fp_cache[path] = ""
        return fp_cache[path]

    src_all: list[dict] = []
    for src in src_rows:
        rows = _walk_models(Path(src["models"]))
        for r in rows:
            r["models"] = src["models"]
            r["profiles"] = src["profiles"]
            src_all.append(r)
        src.update({"files": len(rows), "bytes": sum(r["bytes"] for r in rows),
                    "in_lib": 0, "link_bytes": 0, "copy_bytes": 0, "relink_bytes": 0})

    # 按体积分桶，同体积才读指纹；每个指纹组只入库一次
    by_size_src: dict[int, list[dict]] = defaultdict(list)
    for r in src_all:
        by_size_src[r["bytes"]].append(r)
    groups: list[list[dict]] = []
    for size, cand in by_size_src.items():
        same: dict[str, list[dict]] = defaultdict(list)
        for r in cand:
            same[fp(r["path"])].append(r)
        for h, rows in same.items():
            each = dict(rows[0])
            groups.append(rows)

    present: list[dict] = []
    relink: list[dict] = []
    to_link: list[dict] = []
    to_copy: list[dict] = []

    for rows in groups:
        # 代表落点：分类与文件名猜得一致、层数最浅的那条
        def score(r: dict) -> int:
            guess = fetch.guess_kind(Path(r["rel"]).name)
            s = 10 if guess and guess == r["kind"] else 0
            return s - r["rel"].count("/")

        rows.sort(key=score, reverse=True)
        rep = rows[0]
        item = {"models": rep["models"], "profiles": rep["profiles"], "kind": rep["kind"],
                "rel": rep["rel"], "path": rep["path"], "bytes": rep["bytes"],
                "fingerprint": fp(rep["path"]),
                "extra": [{"rel": r["rel"], "models": r["models"], "bytes": r["bytes"]}
                          for r in rows[1:]]}
        src = next((s for s in src_rows if s["models"] == rep["models"]), None)

        lib_hits = [c for c in by_size.get(rep["bytes"], []) if fp(c["path"]) == item["fingerprint"]]
        same_path = [c for c in lib_hits if c["rel"].lower() == rep["rel"].lower()]
        if same_path:
            item["action"] = "present"
            item["lib_rel"] = same_path[0]["rel"]
            present.append(item)
            if src:
                src["in_lib"] += 1
        elif lib_hits:
            item["action"] = "relink"
            item["lib_rel"] = lib_hits[0]["rel"]
            relink.append(item)
            if src:
                src["relink_bytes"] += rep["bytes"]
        elif _vol(rep["path"]) == lib_vol:
            item["action"] = "link"
            to_link.append(item)
            if src:
                src["link_bytes"] += rep["bytes"]
        else:
            item["action"] = "copy"
            to_copy.append(item)
            if src:
                src["copy_bytes"] += rep["bytes"]

    def mb(n: int) -> str:
        return f"{n / 1073741824:.1f} GB"

    copy_bytes = sum(x["bytes"] for x in to_copy)
    link_bytes = sum(x["bytes"] for x in to_link)
    relink_bytes = sum(x["bytes"] for x in relink)
    present_bytes = sum(x["bytes"] for x in present)
    total_src = sum(r["bytes"] for r in src_all)
    dup_saved = sum(sum(e["bytes"] for e in x["extra"]) for x in (present + relink + to_link + to_copy))
    base = lib if lib.is_dir() else dirs["assets"]
    free = shutil.disk_usage(str(base)).free if base.is_dir() else 0
    eta = int(copy_bytes / (ASSUME_MBPS * 1024 * 1024)) if copy_bytes else 0

    out = {
        "ok": True,
        "lib": str(lib),
        "lib_volume": lib_vol,
        "lib_fallback": fell,
        "lib_free": free,
        "lib_files": len(lib_rows),
        "lib_bytes": sum(r["bytes"] for r in lib_rows),
        "sources": src_rows,
        "source_bytes": total_src,
        "source_files": len(src_all),
        "dup_bytes": dup_saved,
        "present": {"count": len(present), "bytes": present_bytes},
        "relink": {"count": len(relink), "bytes": relink_bytes},
        "link": {"count": len(to_link), "bytes": link_bytes},
        "copy": {"count": len(to_copy), "bytes": copy_bytes, "eta_sec": eta},
        "detail": present + relink + to_link + to_copy,
        "msg": (f"来源 {len(src_all)} 个文件 {mb(total_src)}（其中同内容重复 {mb(dup_saved)} 只需入库一份）："
                f"已在库 {len(present)} 个 · 库内补路径 {len(relink)} 个 {mb(relink_bytes)}（0 字节）· "
                f"同卷可硬链接 {len(to_link)} 个 {mb(link_bytes)}（0 字节）· "
                f"跨卷要复制 {len(to_copy)} 个 {mb(copy_bytes)}"
                + (f"（约 {eta // 60} 分钟）" if eta else "")
                + f"；库在 {lib_vol or '?'} 剩 {mb(free)}"),
        "note": ("跨卷复制会让占用先翻倍，收益要等来源包退役才兑现。全量搬运只在真要把库"
                 "落到目标盘时做；本机想验一遍流程，挑几个小文件试就够（库里已有同内容的"
                 "会归到「已在库」，不会重复占空间）。工具最终形态是整包拷到目标盘、模型"
                 "直接放进库，不靠迁库根来省复制。"),
    }
    _CACHE.update(key=key, at=time.time(), val=out)
    return out


# 单次执行的上限：这是同步 HTTP 请求，几百 GB 不可能在一次请求里跑完。
# 想搬大批量就得先定好「分几次」，而不是让一个请求挂一小时。
MAX_BATCH_FILES = 20
MAX_BATCH_BYTES = 20 * 1024**3


def _copy_into(src: str, dest: Path, size: int) -> str:
    """复制到 `<dest>.part` 再改名。

    为什么不直接写 dest：ComfyUI 扫目录时会把半截 `.safetensors` 当模型列出来，
    用户点了就报错。`.part` 不在任何分类的扩展名白名单里，扫不到。
    """
    tmp = dest.with_name(dest.name + ".part")
    try:
        shutil.copy2(src, tmp)
        got = tmp.stat().st_size
        if got != size:
            tmp.unlink(missing_ok=True)
            raise ValueError(f"体积不符：{got} ≠ {size}")
        os.replace(tmp, dest)
        return "复制"
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _one(d: dict, lib: Path) -> dict:
    dest = lib / Path(d["rel"])
    if dest.exists():
        return {"rel": d["rel"], "ok": True, "skip": "库里已有同路径", "did": ""}
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        if d["action"] == "relink" and d.get("lib_rel"):
            src = str(lib / Path(d["lib_rel"]))
            if _vol(src) == _vol(dest):
                os.link(src, dest)
                return {"rel": d["rel"], "ok": True, "did": f"库内硬链接 ← {d['lib_rel']}"}
            did = _copy_into(src, dest, d["bytes"])
            return {"rel": d["rel"], "ok": True, "did": f"{did}（库内跨卷）← {d['lib_rel']}"}
        if d["action"] == "link" and _vol(d["path"]) == _vol(dest):
            os.link(d["path"], dest)
            return {"rel": d["rel"], "ok": True, "did": "硬链接"}
        did = _copy_into(d["path"], dest, d["bytes"])
        return {"rel": d["rel"], "ok": True, "did": did}
    except OSError as exc:
        return {"rel": d["rel"], "ok": False, "msg": f"{type(exc).__name__}: {exc}"}
    except ValueError as exc:
        return {"rel": d["rel"], "ok": False, "msg": str(exc)}


def _flatten(xs) -> list:
    """把 [[{...}], {...}, "rel"] 这种半平面拍成一维。"""
    out = []
    for x in xs or []:
        if isinstance(x, (list, tuple)):
            out.extend(_flatten(x))
        else:
            out.append(x)
    return out


def pick(cfg: dict, dirs: dict, smallest: int = 0, max_bytes: int = 0,
         picks: list | None = None) -> tuple[dict, list[dict], int]:
    """选出这一批要入库的条目。同步 apply 与异步队列共用同一套判据。

    要么给 `picks=[{models,rel}, …]` 精确点，要么给 `smallest=N` 挑体积最小的 N 个
    （可再加 `max_bytes` 卡总量）——后者是给「先验一遍流程」用的。
    `已在库` 不会被选；`库内补路径` / `可硬链接` / `要复制` 都会做。
    """
    plan_ = plan(cfg, dirs)
    doable = [d for d in plan_["detail"] if d["action"] in ("relink", "link", "copy")]

    if picks:
        # 宽容收口：允许 [{models, rel}]、["rel"]，也允许被多包一层的 [[...]]
        # （HTTP 那边合并 JSON 时把数组再包一层是常见手误，不能让它变成 500）
        rel_exact, rel_any = set(), set()
        for x in _flatten(picks):
            if isinstance(x, str) and x:
                rel_any.add(x)
            elif isinstance(x, dict) and x.get("rel"):
                if x.get("models"):
                    rel_exact.add((x["models"], x["rel"]))
                else:
                    rel_any.add(x["rel"])
        todo = [d for d in doable
                if (d["models"], d["rel"]) in rel_exact or d["rel"] in rel_any]
        miss = max(len(rel_exact) + len(rel_any) - len(todo), 0)
    elif smallest:
        cand = sorted(doable, key=lambda x: x["bytes"])
        todo, total = [], 0
        for d in cand:
            if len(todo) >= smallest:
                break
            if max_bytes and total + d["bytes"] > max_bytes:
                continue  # 跳过放不下的，继续找更小的
            todo.append(d)
            total += d["bytes"]
        miss = 0
    else:
        raise ValueError("要么给 picks（精确点），要么给 smallest（挑最小的几个）")
    return plan_, todo, miss


def enqueue(cfg: dict, dirs: dict, smallest: int = 0, max_bytes: int = 0,
            picks: list | None = None) -> dict:
    """把这一批丢进后台入库队列就返回——不当场算账，也不等复制。

    为什么要有这条路：同步 apply 一次最多 20 GB，真搬 462 GB 走不通，而且中途
    没法停。队列这边能看进度、能暂停、能取消，代价是要轮询。
    **算账也放后台了**：`pick()` 要把四个来源包全走一遍再比指纹，实测 6~8 秒，
    放在 HTTP 里同步做，用户点一下得干等七八秒才见到回话。
    """
    from . import librunner

    if not picks and not smallest:
        raise ValueError("要么给 picks（精确点），要么给 smallest（挑最小的几个）")
    res = librunner.enqueue(dirs, {"smallest": smallest, "max_bytes": max_bytes,
                                   "picks": picks or []})
    librunner.start(cfg, dirs)
    return res


def apply(cfg: dict, dirs: dict, smallest: int = 0, max_bytes: int = 0,
          picks: list | None = None) -> dict:
    """同步入库（脚本用）：小批量立刻拿结果。大批量走 `enqueue`。"""
    plan_, todo, miss = pick(cfg, dirs, smallest=smallest, max_bytes=max_bytes, picks=picks)
    lib = Path(plan_["lib"])

    if not todo:
        return {"ok": True, "done": [], "msg": "没有可入库的条目（都已 present，或 picks 对不上）"}

    total_bytes = sum(d["bytes"] for d in todo)
    if len(todo) > MAX_BATCH_FILES:
        raise ValueError(f"单次最多 {MAX_BATCH_FILES} 个文件，这次要 {len(todo)} 个，请分次")
    if total_bytes > MAX_BATCH_BYTES:
        raise ValueError(f"单次最多 {MAX_BATCH_BYTES // 1024**3} GB，这次要 "
                         f"{total_bytes / 1073741824:.1f} GB，请分次")

    lib.mkdir(parents=True, exist_ok=True)
    done = [_one(d, lib) for d in todo]
    okc = sum(1 for r in done if r["ok"])
    invalidate()
    return {
        "ok": okc == len(done),
        "lib": str(lib),
        "done": done,
        "bytes": total_bytes,
        "msg": (f"入库 {okc}/{len(done)} 个，共 {total_bytes / 1048576:.1f} MB"
                + (f"；{miss} 个 picks 没对上" if miss else "")
                + ("　——　新分类的目录还没进 yaml 的，点「重挂库到环境」再重启 ComfyUI" if okc else "")),
    }