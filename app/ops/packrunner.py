"""装包队列：把「哪个环境还缺几个包」排成一条线，一个 worker 串行跑。

为什么要有这一层：
`wfpacks.install()` 已经能对**一个环境**一次装多个包、逐包记账；缺的是跨环境——
四个环境各缺三个包时，以前要逐个环境点、盯完前一个才敢点下一个。这里只做调度，
装包本身一行不动，全部交给 `wfpacks.install()`。

队列粒度是「环境批」而不是「单个包」：`install()` 内部会写该环境自己的
`state/packqueue.json`（上次没装成的清单，界面上「继续装这 N 个」就靠它）。
按单包调用会把那份记录反复覆盖成只剩一个 key，续装就废了。

单实例：同一个 serve 进程里只允许一个 worker 线程（模块级 flag），跨进程用
`services/packqueue.lock` 记 pid——serve 重启后旧锁的 pid 已经不在了，会被接管。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path

from . import launch, nodedeps, paths, wfpacks

_LOCK = threading.Lock()
_RUNNING = False


def _qpath(dirs: dict) -> Path:
    p = dirs["services"] / "packqueue.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _lpath(dirs: dict) -> Path:
    return dirs["services"] / "packqueue.lock"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def read_state(dirs: dict) -> dict:
    p = _qpath(dirs)
    if not p.exists():
        return {"paused": False, "items": [], "at": ""}
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"paused": False, "items": [], "at": ""}
    doc.setdefault("paused", False)
    doc.setdefault("items", [])
    return doc


def _save(dirs: dict, doc: dict) -> None:
    doc["at"] = _now()
    tmp = _qpath(dirs).with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, _qpath(dirs))


def _blank(env: str, keys: list[str], need: dict, deps: bool, resume: bool) -> dict:
    return {
        "id": f"{datetime.now().strftime('%H%M%S')}-{env}",
        "env": env, "keys": list(keys), "need": need or {},
        "deps": bool(deps), "resume": bool(resume),
        "status": "queued", "at": _now(), "msg": "",
        "ok": None, "failed": None,
    }


def enqueue(dirs: dict, env: str, keys: list[str], need: dict | None = None,
            deps: bool = True, resume: bool = False) -> dict:
    """排一条环境批。同环境同 keys 已在队里就不重复排（回同一条）。"""
    keys = [str(k) for k in keys if str(k).strip()]
    if not keys:
        raise ValueError("无待安装的包")
    with _LOCK:
        doc = read_state(dirs)
        for it in doc["items"]:
            if it["env"] == env and it["status"] in ("queued", "running") and it["keys"] == keys:
                return {"item": it, "dup": True}
        it = _blank(env, keys, need or {}, deps, resume)
        # id 撞了（同一秒同一环境排两次）加序号
        used = {x["id"] for x in doc["items"]}
        n = 2
        base = it["id"]
        while it["id"] in used:
            it["id"] = f"{base}#{n}"
            n += 1
        doc["items"].append(it)
        _save(dirs, doc)
        return {"item": it, "dup": False}


def enqueue_all(cfg: dict, dirs: dict, plan_rows: list[dict]) -> dict:
    """总览用：把「这些环境各缺几个」一次性全排进去。plan_rows = [{env, keys, need}]。"""
    added, dup = 0, 0
    for r in plan_rows:
        if not r.get("keys"):
            continue
        res = enqueue(dirs, r["env"], r["keys"], r.get("need") or {},
                      deps=r.get("deps", True), resume=bool(r.get("resume")))
        if res["dup"]:
            dup += 1
        else:
            added += 1
    return {"added": added, "dup": dup}


def ctl(dirs: dict, action: str) -> dict:
    with _LOCK:
        doc = read_state(dirs)
        if action == "pause":
            doc["paused"] = True
            _save(dirs, doc)
            return {"paused": True, "msg": "已暂停：当前任务将执行完毕，后续任务暂不处理"}
        if action == "resume":
            doc["paused"] = False
            _save(dirs, doc)
            return {"paused": False, "msg": "已继续"}
        if action == "clear":
            keep = [x for x in doc["items"] if x["status"] in ("queued", "running")]
            gone = len(doc["items"]) - len(keep)
            doc["items"] = keep
            _save(dirs, doc)
            return {"removed": gone, "msg": f"已清理 {gone} 条已完成/失败记录"}
        if action == "retry":
            n = 0
            for x in doc["items"]:
                if x["status"] in ("error", "skipped"):
                    x.update(status="queued", msg="", ok=None, failed=None)
                    n += 1
            _save(dirs, doc)
            return {"requeued": n, "msg": f"已将 {n} 条重新加入队列"}
        raise ValueError(f"不认识的队列动作：{action}")


def _acquire(dirs: dict) -> bool:
    """跨进程单实例：锁文件里的 pid 还活着就不抢。"""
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


def run(cfg: dict, dirs: dict) -> dict:
    """串行消费队列。同一个进程里重复调用会被 flag 拦住，直接返回 already。"""
    global _RUNNING
    with _LOCK:
        if _RUNNING:
            return {"already": True}
        if not _acquire(dirs):
            return {"already": True, "msg": "另一个 Farm 进程正在执行队列"}
        _RUNNING = True
    stats = {"done": 0, "error": 0, "skipped": 0}
    try:
        while True:
            with _LOCK:
                doc = read_state(dirs)
                if doc.get("paused"):
                    break
                item = next((x for x in doc["items"] if x["status"] == "queued"), None)
                if not item:
                    break
                item.update(status="running", at=_now(), msg="开始")
                _save(dirs, doc)
                snap = dict(item)

            env = snap["env"]
            pid = nodedeps.env_running(dirs, env)
            if pid:
                with _LOCK:
                    doc = read_state(dirs)
                    for x in doc["items"]:
                        if x["id"] == snap["id"]:
                            x.update(status="skipped", msg=f"环境在跑（pid {pid}）：装到一半被读到就是半残，跳过；停掉后点「重试失败」")
                    _save(dirs, doc)
                stats["skipped"] += 1
                continue

            def prog(i: int, n: int, key: str, _id: str = snap["id"], _env: str = env) -> None:
                with _LOCK:
                    d = read_state(dirs)
                    for x in d["items"]:
                        if x["id"] == _id:
                            x["msg"] = f"{i}/{n} {key}"
                            x["ok"] = i - 1
                    _save(dirs, d)
                paths.log(cfg, f"packqueue {_env}: {i}/{n} {key}")

            try:
                res = wfpacks.install(cfg, dirs, env, snap["keys"], with_deps=snap["deps"],
                                      progress=prog, missing=snap["need"],
                                      resume=snap["resume"])
                with _LOCK:
                    doc = read_state(dirs)
                    for x in doc["items"]:
                        if x["id"] == snap["id"]:
                            x.update(status="done", ok=res.get("ok"), failed=res.get("failed"),
                                     kept=res.get("kept") or 0,
                                     msg=f"成 {res.get('ok')} / 败 {res.get('failed')}"
                                         + (f"（其中 {res['kept']} 个本来就够用、没动）"
                                            if res.get("kept") else ""))
                    _save(dirs, doc)
                stats["done"] += 1
            except SystemExit as exc:
                with _LOCK:
                    doc = read_state(dirs)
                    for x in doc["items"]:
                        if x["id"] == snap["id"]:
                            x.update(status="error", msg=str(exc))
                    _save(dirs, doc)
                stats["error"] += 1
            except Exception as exc:  # noqa: BLE001
                with _LOCK:
                    doc = read_state(dirs)
                    for x in doc["items"]:
                        if x["id"] == snap["id"]:
                            x.update(status="error", msg=f"{type(exc).__name__}: {exc}")
                    _save(dirs, doc)
                stats["error"] += 1
    finally:
        with _LOCK:
            _RUNNING = False
        _release(dirs)
    return stats


def start(cfg: dict, dirs: dict) -> threading.Thread:
    t = threading.Thread(target=run, args=(cfg, dirs), daemon=True)
    t.start()
    return t