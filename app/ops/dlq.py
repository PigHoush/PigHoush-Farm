"""模型下载队列：全局一条，一个 worker 串行下。

和 packrunner 的区别值得写清楚：装包是真的「起子进程 + 读日志 + 只认环境」，
下载是「本进程读字节流 + 认文件」，所以这里不要 pid 锁——serve 一停，字节流就断了，
跨进程抢同一条下载队列没有意义。取而代之的是：队列落盘、进度只在内存，
serve 重启后把残留的 running 标成 interrupted（`.part` 还在，点重试就接着下）。

进度写盘只在「状态变化」时发生。若每 0.3 秒写一次 json，边下 40 GB 边写盘会让
主界面读队列的请求跟着卡——所以 `_LIVE` 只存内存，读的时候合并进去。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from . import fetch, paths

_LIVE: dict[str, dict] = {}      # id -> {got,total,speed}
_STOP: set[str] = set()          # 用户点了取消的 id
_RUNNING = False
_LOCK = threading.Lock()
DEFAULT_KIND = "other"


def _qpath(dirs: dict) -> Path:
    return dirs["services"] / "downloads.json"


def _lib_root(cfg: dict) -> tuple[Path, bool]:
    """中央库实体目录 + 是否回落。

    config.json 里 assets.library 指向的是「库根」，但盘符会变、目录会被搬。
    不在代码里改配置，只在读的时候判存在：不存在就回落到 <DATA>/assets/models，
    并把「回落了」这件事一路显示到界面上——静默换落盘位置比报错更坑。
    """
    raw = str((cfg.get("assets") or {}).get("library") or "")
    if raw:
        p = Path(paths.expand(raw, cfg))
        if p.is_dir():
            return p, False
    fallback = paths.data_dirs(cfg)["assets"] / "models"
    return fallback, bool(raw)


def lib_info(cfg: dict) -> dict:
    root, fell = _lib_root(cfg)
    raw = str((cfg.get("assets") or {}).get("library") or "")
    return {
        "root": str(root),
        "raw": raw,
        "fallback": fell,
        "exists": root.is_dir(),
        "kinds": list(fetch.KINDS),
        "proxy": str((cfg.get("net") or {}).get("proxy") or ""),
    }


def read_state(dirs: dict) -> dict:
    p = _qpath(dirs)
    if p.exists():
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = {}
    else:
        doc = {}
    doc.setdefault("paused", False)
    doc.setdefault("items", [])
    doc.setdefault("at", "")
    for it in doc["items"]:
        live = _LIVE.get(it.get("id", ""))
        if live:  # 内存里的实时进度盖过落盘的旧值
            it["got"], it["total"], it["speed"] = live.get("got", 0), live.get("total", 0), live.get("speed", 0)
    return doc


def _save(dirs: dict, doc: dict) -> None:
    doc["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _qpath(dirs).write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


def _now() -> str:
    return time.strftime("%H%M%S")


def safe_rel(name: str) -> str:
    """把名字规范成库内的相对路径：允许子目录，禁止跳出库根。

    仓库里的 `vae/config.json` 要保留子目录（否则不同目录的同名 config.json 会撞），
    但 `..` 一律**报错而不是静默去掉**——落盘路径来自网络内容，静默改名会让人
    以为文件下到了他要的位置，实际却不是。
    """
    rel = str(name or "").replace("\\", "/").strip().lstrip("/")
    segs = []
    for seg in rel.split("/"):
        seg = seg.strip()
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise ValueError(f"路径里不能有 ..：{name}")
        if ":" in seg:  # 盘符 / ADS
            raise ValueError(f"文件名里不能带冒号：{seg}")
        segs.append(seg)
    if not segs:
        raise ValueError("文件名是空的")
    return "/".join(segs)


def _find(doc: dict, iid: str) -> dict | None:
    return next((x for x in doc["items"] if x.get("id") == iid), None)


def enqueue(cfg: dict, dirs: dict, body: dict, *, size_hint: int = 0, probe: bool = True) -> dict:
    """入队。同 dest 已在队列且没结束 → 返回那条并标 dup。

    `probe=False` 用于仓库批量入队：体积由列表接口给，不必再为每个文件发一次 HEAD。
    """
    url = str(body.get("url") or "").strip()
    if not url:
        raise ValueError("缺 url")
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError(f"只认 http(s) 直链：{url[:40]}")
    kind = str(body.get("kind") or "").strip()
    name = str(body.get("name") or "").strip()
    proxy = str((cfg.get("net") or {}).get("proxy") or "")

    info = {}
    if probe:
        try:
            info = fetch.head(url, proxy=proxy, timeout=20)
        except Exception as exc:  # noqa: BLE001
            # 探不到头不代表下不了（有的站禁 HEAD），只记一笔，别拦
            info = {"size": 0, "msg": f"探不到体积：{type(exc).__name__}"}

    if not name:
        name = fetch.name_from_url(url, info.get("disposition") or "")
    if not name:
        raise ValueError("URL 里看不出文件名，请手填一个")
    name = safe_rel(name)
    if not kind:
        kind = fetch.kind_from_url(url, name)
    if kind not in fetch.KINDS:
        raise ValueError(f"不认识的分类：{kind}")

    root, _fell = _lib_root(cfg)
    dest = root / kind / name

    doc = read_state(dirs)
    iid = f"{_now()}-{name[-24:]}"
    for it in doc["items"]:
        if it.get("dest") == str(dest) and it.get("status") in ("queued", "running"):
            return {"item": it, "dup": True, "msg": "同一个落盘位置已经在队里了"}
        if it.get("dest") == str(dest) and it.get("status") == "done":
            return {"item": it, "dup": True, "msg": "这个位置已经下过一份了（要重下先把旧文件移走）"}

    item = {
        "id": iid,
        "url": url,
        "kind": kind,
        "name": name,
        "dest": str(dest),
        "status": "queued",
        "got": 0,
        "total": int(info.get("size") or 0) or int(size_hint or 0),
        "speed": 0,
        "msg": str(info.get("msg") or ""),
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    doc["items"].append(item)
    _save(dirs, doc)
    return {"item": item, "dup": False, "msg": f"已入队：{kind}\\{name.replace('/', chr(92))}"}


def plan_dest(cfg: dict, path: str) -> tuple[str, str, Path]:
    """仓库内路径 → (分类, 库内相对路径, 绝对落盘路径)。

    仓库里 `vae/config.json` 的目录名本身就是分类，落盘时别再套一层 `vae/vae/`：
    把第一段认作分类并剥掉，剩下的才是库内相对路径。批量入队与界面上的「已存在」
    标记共用这一条规则，否则两处算出来的位置会对不上。
    """
    rel = safe_rel(path)
    kind = fetch.kind_from_url("https://h/" + rel, rel.split("/")[-1])
    parts = rel.split("/")
    # 第一段如果本身就是分类（含 ComfyUI 习惯的别名：text_encoder/unet/lora），剥掉别再套一层
    alias = {"text_encoder": "text_encoders", "text_encoders": "text_encoders",
             "diffusion_model": "diffusion_models", "unet": "diffusion_models",
             "lora": "loras"}.get(parts[0].lower(), "")
    if len(parts) > 1 and (parts[0] in fetch.KINDS or alias):
        kind = alias or parts[0]
        rel = "/".join(parts[1:])
    root, _fell = _lib_root(cfg)
    # 仓库根目录下的权重文件猜不出分类时按 checkpoints 算：HF 上根目录的
    # .safetensors/.ckpt 基本都是主模型（`v1-5-pruned.safetensors` 这种）。
    # 子目录里的不算——那里放的多半是 vae/text_encoder 这些组件。
    if kind == "other" and len(parts) <= 1 and rel.lower().endswith((".safetensors", ".ckpt")):
        kind = "checkpoints"
    return kind, rel, root / kind / rel


def enqueue_many(cfg: dict, dirs: dict, site: str, repo: str, rev: str, paths: list[str],
                 sizes: dict | None = None) -> dict:
    """仓库批量入队：一次写盘，**不逐条探 HEAD**。

    20 个文件逐条 HEAD 就是 20 次往返，批量入队会等到天荒地老；体积从仓库列表里来，
    没有就写 0（开始下之后会自动补上）。
    """
    from . import repo as repo_mod

    if not paths:
        raise ValueError("没勾任何文件")
    sizes = sizes or {}
    doc = read_state(dirs)
    have = {it.get("dest") for it in doc["items"] if it.get("status") in ("queued", "running", "done")}
    added, dup, skipped = [], [], []
    for p in paths:
        p = str(p or "").strip()
        try:
            kind, rel, dest = plan_dest(cfg, p)
        except ValueError:
            skipped.append(p)
            continue
        if str(dest) in have:
            dup.append(p)
            continue
        have.add(str(dest))
        item = {
            "id": f"{_now()}-{rel[-20:]}",
            "url": repo_mod.file_url(site, repo, rev, safe_rel(p)),
            "kind": kind,
            "name": rel,
            "dest": str(dest),
            "status": "queued",
            "got": 0,
            "total": int(sizes.get(p) or 0),
            "speed": 0,
            "msg": "",
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        doc["items"].append(item)
        added.append(item)
    if added:
        _save(dirs, doc)
    return {"added": added, "dup": dup, "skipped": skipped,
            "msg": f"入队 {len(added)} 条" + (f"，{len(dup)} 条已在队里" if dup else "")
                   + (f"，{len(skipped)} 条路径非法被跳过" if skipped else "")}


def ctl(cfg: dict, dirs: dict, action: str, iid: str = "") -> dict:
    doc = read_state(dirs)
    if action == "pause":
        doc["paused"] = True
        _save(dirs, doc)
        return {"paused": True, "msg": "正在下的那条会下完，后面的先不动"}
    if action == "resume":
        doc["paused"] = False
        _save(dirs, doc)
        return {"paused": False, "msg": "队列已继续"}
    if action == "cancel":
        it = _find(doc, iid)
        if not it:
            raise ValueError(f"队列里没有这条：{iid}")
        if it["status"] in ("done", "error", "canceled"):
            raise ValueError(f"这条已经结束了：{it['status']}")
        _STOP.add(iid)
        if it["status"] == "queued":
            it["status"] = "canceled"
            it["msg"] = "排队时被取消"
        _save(dirs, doc)
        return {"id": iid, "msg": "已取消" if it["status"] == "canceled" else "已请求取消，正在收尾"}
    if action == "retry":
        n = 0
        for it in doc["items"]:
            if it["status"] in ("error", "canceled", "interrupted"):
                it["status"] = "queued"
                it["msg"] = ""
                it["speed"] = 0
                _STOP.discard(it["id"])
                n += 1
        _save(dirs, doc)
        return {"requeued": n, "msg": f"{n} 条重新排队（有 .part 的接着下）"}
    if action == "clear":
        keep = [x for x in doc["items"] if x["status"] in ("queued", "running")]
        removed = len(doc["items"]) - len(keep)
        doc["items"] = keep
        _save(dirs, doc)
        return {"removed": removed, "msg": f"清掉 {removed} 条已结束的"}
    raise ValueError(f"不认识的队列动作：{action}")


def is_running() -> bool:
    return _RUNNING


def start(cfg: dict, dirs: dict) -> bool:
    global _RUNNING
    with _LOCK:
        if _RUNNING:
            return False
        _RUNNING = True
    threading.Thread(target=run, args=(cfg, dirs), daemon=True).start()
    return True


def run(cfg: dict, dirs: dict) -> None:
    """串行下完整个队列。每条都是「读字节流 → 写 .part → 改名」。"""
    global _RUNNING
    proxy = str((cfg.get("net") or {}).get("proxy") or "")
    try:
        doc = read_state(dirs)
        # serve 上次是被关掉的话，running 那条的字节流已经断了
        for it in doc["items"]:
            if it["status"] == "running":
                it["status"] = "interrupted"
                it["msg"] = "启动器关过，字节流断了（点重试接着下）"
        _save(dirs, doc)

        while True:
            doc = read_state(dirs)
            if doc["paused"]:
                break
            nxt = next((x for x in doc["items"] if x["status"] == "queued"), None)
            if not nxt:
                break
            iid = nxt["id"]
            if iid in _STOP:
                _STOP.discard(iid)
                continue

            nxt["status"] = "running"
            nxt["speed"] = 0
            _LIVE[iid] = {"got": nxt.get("got", 0), "total": nxt.get("total", 0), "speed": 0}
            _save(dirs, doc)

            def on_step(got: int, total: int, speed: float, _i=iid) -> None:
                _LIVE[_i] = {"got": got, "total": total, "speed": speed}

            res = fetch.run(
                nxt["url"],
                Path(nxt["dest"]),
                proxy=proxy,
                stop=(lambda _i=iid: _i in _STOP),
                on_step=on_step,
                total_hint=nxt.get("total") or 0,
            )
            _LIVE.pop(iid, None)
            _STOP.discard(iid)

            doc = read_state(dirs)
            it = _find(doc, iid)
            if it is None:
                continue
            if res.get("canceled"):
                it["status"] = "canceled"
                it["msg"] = f"取消，已下 {round(res.get('bytes', 0) / 1048576, 1)} MB 留在 .part"
            elif res.get("ok"):
                it["status"] = "done"
                it["got"] = int(res.get("bytes") or 0)
                it["total"] = int(res.get("total") or it["got"])
                it["msg"] = res.get("msg") or ""
            else:
                it["status"] = "error"
                it["got"] = int(res.get("bytes") or it.get("got") or 0)
                it["msg"] = res.get("msg") or "失败"
            it["speed"] = 0
            _save(dirs, doc)
            paths.log(cfg, f"[下载] {it['name']} -> {it['status']} {it.get('msg', '')}")
    finally:
        _LIVE.clear()
        with _LOCK:
            _RUNNING = False