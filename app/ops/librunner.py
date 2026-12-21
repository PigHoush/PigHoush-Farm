r"""入库队列：把 `libintake` 的执行搬进后台，带进度、可暂停、可取消。

为什么必须后台：同步 HTTP 里复制 400+ GB 会把请求挂一小时，服务看着像死了，
中途也没法停。这里沿用装包队列那套骨架（`services\<x>.json` + 跨进程 pid 锁 +
内存里的 LIVE 进度），但**复制自己分 8 MB 块写**——只有自己掌着读写循环，才能
在块与块之间看进度、看取消标志。

状态机：`queued → running → done | error | canceled`；`paused` 是队列级开关，
暂停只挡「下一条开始」，不打断正在写的那一条（打断会留半截文件，虽然也是 .part，
但没必要让用户看见半成品）。
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

from . import launch, paths

_LOCK = threading.Lock()
_RUNNING = False
_CANCEL = threading.Event()
_LIVE: dict[str, dict] = {}  # {item_id: {"got", "total", "t0", "rel"}}
_CHUNK = 8 * 1024 * 1024


class _Canceled(Exception):
    pass


def _qpath(dirs: dict) -> Path:
    p = dirs["services"] / "libqueue.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _lpath(dirs: dict) -> Path:
    return dirs["services"] / "libqueue.lock"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def read_state(dirs: dict, live: bool = True) -> dict:
    p = _qpath(dirs)
    if not p.exists():
        return {"paused": False, "cancel": False, "items": [], "jobs": [],
                "planning": "", "lastplan": "", "at": ""}
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"paused": False, "cancel": False, "items": [], "jobs": [],
                "planning": "", "lastplan": "", "at": ""}
    doc.setdefault("paused", False)
    doc.setdefault("cancel", False)
    doc.setdefault("items", [])
    doc.setdefault("jobs", [])
    doc.setdefault("planning", "")
    doc.setdefault("lastplan", "")
    if live:
        for it in doc["items"]:
            L = _LIVE.get(it.get("id", ""))
            if L:
                got, total = L.get("got", 0), L.get("total", 0) or it.get("bytes", 0)
                el = max(time.time() - L.get("t0", time.time()), 0.001)
                it["got"] = got
                it["speed"] = got / el
                it["eta_sec"] = int((total - got) / (got / el)) if got else 0
    return doc


def _save(dirs: dict, doc: dict) -> None:
    doc["at"] = _now()
    q = _qpath(dirs)
    tmp = q.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, q)


def _find(doc: dict, item_id: str) -> dict | None:
    return next((x for x in doc["items"] if x.get("id") == item_id), None)


def enqueue(dirs: dict, job: dict) -> dict:
    """把一次入库请求排进队列，**这里不算账**。

    算账（`libintake.pick`）要把四个来源包全走一遍、比指纹，实测 6~8 秒；
    放在 HTTP 里同步做，用户点一下得干等七八秒才见到「已入队」。所以这里只
    记下参数就走人，算账交给 `run()` 的第一件事——界面显示「正在算账…」。
    """
    with _LOCK:
        doc = read_state(dirs, live=False)
        n = len(doc["jobs"])
        doc["jobs"].append({
            "id": f"{datetime.now().strftime('%H%M%S')}-job{n}",
            "smallest": int(job.get("smallest") or 0),
            "max_bytes": int(job.get("max_bytes") or 0),
            "picks": job.get("picks") or [],
            "at": _now(),
        })
        doc["cancel"] = False
        _CANCEL.clear()
        _save(dirs, doc)
    return {"ok": True, "msg": "已加入队列，正在统计…"}


def _add_entries(dirs: dict, entries: list[dict]) -> int:
    """算完账把条目落到 items。同 rel 已在队里的跳过。调用方负责持锁。"""
    with _LOCK:
        doc = read_state(dirs, live=False)
        have = {x["rel"] for x in doc["items"] if x.get("status") in ("queued", "running")}
        added = 0
        for e in entries:
            if e["rel"] in have:
                continue
            doc["items"].append({
                "id": f"{datetime.now().strftime('%H%M%S')}-{added}-{len(doc['items'])}",
                "rel": e["rel"], "models": e.get("models", ""), "path": e.get("path", ""),
                "bytes": int(e.get("bytes") or 0), "action": e.get("action", "copy"),
                "lib_rel": e.get("lib_rel", ""),
                "status": "queued", "got": 0, "msg": "", "at": _now(),
            })
            have.add(e["rel"])
            added += 1
        _save(dirs, doc)
    return added


def ctl(cfg: dict, dirs: dict, action: str) -> dict:
    """pause / resume / cancel / clear。cancel 会打断正在写的那一条。"""
    global _CANCEL
    with _LOCK:
        doc = read_state(dirs, live=False)
        if action == "pause":
            doc["paused"] = True
        elif action == "resume":
            doc["paused"] = False
            doc["cancel"] = False
            _CANCEL.clear()
        elif action == "cancel":
            _CANCEL.set()
            doc["cancel"] = True
            # 没开始的一律标掉，别让它们等一个已经取消的队列；还没算账的请求也一起丢
            for x in doc["items"]:
                if x["status"] == "queued":
                    x.update(status="canceled", msg="队列已取消")
            if doc["jobs"]:
                doc["lastplan"] = f"取消，{len(doc['jobs'])} 个未算账的请求已丢弃"
            doc["jobs"] = []
            doc["planning"] = ""
        elif action == "clear":
            doc["items"] = [x for x in doc["items"]
                            if x["status"] in ("queued", "running")]
        else:
            raise ValueError(f"不认识的动作：{action}")
        _save(dirs, doc)
    if action == "resume" and not is_running():
        # 线程还在收尾时不另起（起也会被 _RUNNING 拦掉）：它每轮都重读 paused，
        # 清了就能自己接着跑。
        start(cfg, dirs)
    return read_state(dirs)


def _acquire(dirs: dict) -> bool:
    p = _lpath(dirs)
    if p.exists():
        try:
            old = int(json.loads(p.read_text(encoding="utf-8")).get("pid") or 0)
        except (json.JSONDecodeError, OSError, ValueError):
            old = 0
        if old and old != os.getpid() and launch.pid_alive(old):
            return False
    p.write_text(json.dumps({"pid": os.getpid(), "at": _now()}), encoding="utf-8")
    return True


def _release(dirs: dict) -> None:
    try:
        _lpath(dirs).unlink()
    except OSError:
        pass


def is_running() -> bool:
    return _RUNNING


def _copy_blocks(src: str, dest: Path, size: int, item_id: str) -> str:
    """分块复制到 `<dest>.part`，块与块之间检查取消。返回做了什么。"""
    tmp = dest.with_name(dest.name + ".part")
    got = 0
    _LIVE[item_id] = {"got": 0, "total": size, "t0": time.time(), "rel": dest.name}
    try:
        with open(src, "rb") as fsrc, open(tmp, "wb") as fdst:
            while True:
                if _CANCEL.is_set():
                    raise _Canceled()
                buf = fsrc.read(_CHUNK)
                if not buf:
                    break
                fdst.write(buf)
                got += len(buf)
                _LIVE[item_id]["got"] = got
        if got != size:
            raise ValueError(f"体积不符：{got} ≠ {size}")
        shutil.copystat(src, tmp, follow_symlinks=False)
        os.replace(tmp, dest)
        return "复制"
    except _Canceled:
        tmp.unlink(missing_ok=True)
        raise
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        _LIVE.pop(item_id, None)


def _do(cfg: dict, lib: Path, it: dict) -> str:
    from .libintake import _vol

    dest = lib / Path(it["rel"])
    if dest.exists():
        return "库里已有同路径"
    dest.parent.mkdir(parents=True, exist_ok=True)

    if it["action"] == "link" and it.get("path") and _vol(it["path"]) == _vol(dest):
        os.link(it["path"], dest)
        return "硬链接"
    if it["action"] == "relink" and it.get("lib_rel"):
        src = str(lib / Path(it["lib_rel"]))
        if _vol(src) == _vol(dest):
            os.link(src, dest)
            return f"库内硬链接 ← {it['lib_rel']}"
        return _copy_blocks(src, dest, it["bytes"], it["id"]) + f"（库内跨卷）← {it['lib_rel']}"
    return _copy_blocks(it["path"], dest, it["bytes"], it["id"])


def run(cfg: dict, dirs: dict) -> dict:
    """串行消费入库队列。同进程重复调用被 flag 拦住。"""
    global _RUNNING
    with _LOCK:
        if _RUNNING:
            return {"already": True}
        if not _acquire(dirs):
            return {"already": True, "msg": "另一个 Farm 进程正在执行入库队列"}
        _RUNNING = True
    from . import libintake

    stats = {"done": 0, "error": 0, "canceled": 0}
    try:
        # 库根走 paths.lib_root，不要调 libintake.plan()——那要把四个来源包全走一遍
        # 再算指纹，6 秒起步；只是拿个库路径，不值这个价（原实现就栽在这儿）。
        lib = paths.lib_root(cfg)[0]
        while True:
            job = None
            with _LOCK:
                doc = read_state(dirs, live=False)
                if doc.get("paused") or doc.get("cancel"):
                    break
                it = next((x for x in doc["items"] if x["status"] == "queued"), None)
                if not it and doc["jobs"]:
                    job = doc["jobs"].pop(0)
                    doc["planning"] = job["id"]
                    _save(dirs, doc)
                elif not it:
                    break
            if job:
                # 算账在锁外做：它要 6~8 秒，占着锁的话前端拉进度会一起卡住
                try:
                    from . import libintake
                    _, todo, miss = libintake.pick(cfg, dirs, job["smallest"],
                                                   job["max_bytes"], job["picks"])
                    entries = [{"rel": d["rel"], "models": d["models"], "path": d["path"],
                                "bytes": d["bytes"], "action": d["action"],
                                "lib_rel": d.get("lib_rel", "")} for d in todo]
                    added = _add_entries(dirs, entries)
                    note = f"选出 {len(entries)} 条，新入队 {added} 条"
                    if miss:
                        note += f"，{miss} 条不在可入库列表里（已入过库或来源不在了）"
                    with _LOCK:
                        d2 = read_state(dirs, live=False)
                        d2["planning"] = ""
                        d2["lastplan"] = note
                        _save(dirs, d2)
                    paths.log(cfg, f"libqueue 算账：{note}")
                except Exception as exc:  # noqa: BLE001
                    import traceback
                    tb = traceback.format_exc()
                    paths.log(cfg, "libqueue 算账炸了：\n" + tb)
                    with _LOCK:
                        d2 = read_state(dirs, live=False)
                        d2["planning"] = ""
                        d2["lastplan"] = f"算账失败：{type(exc).__name__}: {exc}"
                        _save(dirs, d2)
                continue
            with _LOCK:
                doc = read_state(dirs, live=False)
                it = next((x for x in doc["items"] if x["status"] == "queued"), None)
                if not it:
                    break
                it.update(status="running", at=_now(), msg="开始")
                _save(dirs, doc)
                snap = dict(it)
            try:
                did = _do(cfg, lib, snap)
                with _LOCK:
                    doc = read_state(dirs, live=False)
                    cur = _find(doc, snap["id"])
                    if cur:
                        # copy 那类在 pick() 里本就没有 lib_rel；落点其实就是库内 rel，
                        # 不给它回填，队列里「落点」一列会空着，看不出搬去了哪。
                        cur.update(status="done", got=cur["bytes"], msg=did,
                                   lib_rel=cur.get("lib_rel") or snap["rel"],
                                   to=str(lib / Path(snap["rel"])))
                    _save(dirs, doc)
                stats["done"] += 1
                paths.log(cfg, f"libqueue {snap['rel']} → {did}")
                # 库里多了一份，规划缓存必须作废，否则表里还写着「要复制」
                try:
                    from . import libintake as _li
                    _li.invalidate()
                except Exception:  # noqa: BLE001
                    pass
            except _Canceled:
                with _LOCK:
                    doc = read_state(dirs, live=False)
                    cur = _find(doc, snap["id"])
                    if cur:
                        cur.update(status="canceled", msg="取消（半截 .part 已删）")
                    for x in doc["items"]:
                        if x["status"] == "queued":
                            x.update(status="canceled", msg="队列已取消")
                    _save(dirs, doc)
                stats["canceled"] += 1
                break
            except Exception as exc:  # noqa: BLE001
                with _LOCK:
                    doc = read_state(dirs, live=False)
                    cur = _find(doc, snap["id"])
                    if cur:
                        cur.update(status="error", msg=f"{type(exc).__name__}: {exc}")
                    _save(dirs, doc)
                stats["error"] += 1
    finally:
        with _LOCK:
            _RUNNING = False
        _CANCEL.clear()
        _LIVE.clear()
        _release(dirs)
    return stats


def start(cfg: dict, dirs: dict) -> threading.Thread:
    t = threading.Thread(target=run, args=(cfg, dirs), daemon=True)
    t.start()
    return t