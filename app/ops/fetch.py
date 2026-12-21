"""单文件下载：Range 续传、.part 落盘、进度回调、大小校验。

只做「把一个 URL 变成一个文件」这一件事。队列、暂停、并发、记账都在 dlq.py 里，
这里不认识队列，也不写任何全局状态——传进来的 `stop` 可调用对象一旦返回 True 就收尾退出，
把已下字节留在 `.part` 上，下次接 `Range: bytes=<已下>-` 接着走。

为什么不复用 packs/engine 那套：那两套是「起一个子进程跑安装器然后读日志」，
下载是「本进程读字节流」，控制面完全不同（需要每 0.3 秒回一次进度、需要中途取消）。

文件名的来源优先级：URL 末段（去查询串） > Content-Disposition > 报错。不做魔改
（比如把 `%20` 变空格）——下载器改名字会让「下完找不到」变成默认体验。
"""
from __future__ import annotations

import hashlib
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CHUNK = 1024 * 1024
# 官方分类目录名与 ComfyUI 的 models/ 子目录一一对应，落盘时直接用这个当目录名。
KINDS = (
    "checkpoints",
    "diffusion_models",
    "loras",
    "vae",
    "text_encoders",
    "clip",
    "controlnet",
    "upscale_models",
    "embeddings",
    "insightface",
    "other",
)


def guess_kind(name: str) -> str:
    """按文件名猜分类目录；猜不出就落 other，绝不猜成 checkpoints。

    只在用户没手选分类时用。判据都在文件名上，不看体积——体积看不了内容。
    """
    n = name.lower()
    # 扩展名先判：.ckpt 一律按大模型权重（整合包体系里这就是 checkpoint）
    if n.endswith((".ckpt", ".safetensors.ckpt")):
        return "checkpoints"
    rules = (
        ("lora", ("lora", "_lora", "locon", "lycoris")),
        ("vae", ("vae",)),
        ("text_encoder", ("clip_l", "clip_g", "t5xxl", "text_encoder", "_te.", "umt5", "gemma")),
        ("controlnet", ("controlnet", "control_", "cn_")),
        ("upscale", ("esrgan", "upscaler", "4x", "2x_", "swinir", "hat_")),
        ("diffusion", ("diffusion", "unet", "transformer", "dit_")),
        ("checkpoint", ("checkpoint", "sd15", "sdxl", "flux1", "wan2", "svd")),
    )
    for kind, keys in rules:
        if any(k in n for k in keys):
            return {"lora": "loras", "upscale": "upscale_models", "diffusion": "diffusion_models",
                    "checkpoint": "checkpoints", "text_encoder": "text_encoders"}.get(kind, kind)
    return "other"


def kind_from_url(url: str, name: str) -> str:
    """URL 路径里出现过官方分类目录名就采用（HF 的 resolve/main/<kind>/<file>、
    ModelScope 的 resolve/master/<kind>/<file> 都吃这套），否则退回按文件名猜。

    先看路径再看名字：`.../vae/config.json` 里的 config.json 猜不出分类，
    但路径已经说清楚了。
    """
    path = urllib.parse.urlparse(url).path
    segs = [s.lower() for s in path.split("/") if s]
    for seg in segs:
        if seg in KINDS:
            return seg
        if seg in ("text_encoder", "text_encoders"):
            return "text_encoders"
        if seg in ("diffusion_model", "unet"):
            return "diffusion_models"
        if seg in ("lora",):
            return "loras"
    return guess_kind(name)


def name_from_url(url: str, disposition: str = "") -> str:
    """URL 末段 → Content-Disposition → 空串。"""
    m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)\"?", disposition or "", re.I)
    if m:
        return urllib.parse.unquote(m.group(1)).strip()
    path = urllib.parse.urlparse(url).path
    last = urllib.parse.unquote(path.rstrip("/").split("/")[-1])
    return last if last and "." in last else ""


def _opener(proxy: str):
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def head(url: str, proxy: str = "", timeout: int = 20) -> dict:
    """拿体积与是否支持 Range。HEAD 被拒（403/405）就退化成 Range: bytes=0-0 的 GET。"""
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "PigHoushFarm/0.11"})
    opener = _opener(proxy)
    try:
        with opener.open(req, timeout=timeout) as r:
            headers = dict(r.headers)
            size = int(headers.get("Content-Length") or 0)
            final = r.geturl()
    except urllib.error.HTTPError as exc:
        if exc.code not in (403, 405, 501):
            raise
        req = urllib.request.Request(url, headers={"User-Agent": "PigHoushFarm/0.11", "Range": "bytes=0-0"})
        with opener.open(req, timeout=timeout) as r:
            headers = dict(r.headers)
            cr = headers.get("Content-Range") or ""
            m = re.search(r"/(\d+)$", cr)
            size = int(m.group(1)) if m else 0
            final = r.geturl()
    return {
        "size": size,
        "ranges": "bytes" in str(headers.get("Accept-Ranges") or "").lower() or "Content-Range" in headers,
        "final_url": final,
        "disposition": headers.get("Content-Disposition") or "",
    }


def sha256_file(path: Path | str, stop=None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if stop and stop():
                return ""
            b = f.read(CHUNK * 8)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def run(url: str, dest: Path, *, proxy: str = "", stop=None, on_step=None,
        total_hint: int = 0, expect_sha256: str = "") -> dict:
    """下载到 dest。返回 {ok, bytes, total, msg, sha256}。

    `.part` 与目标同目录（同卷才能 os.replace 原子改名）；dest 已存在时**不覆盖**，
    直接报「已存在」——要重下由队列层把旧文件送回收站后再入队。
    """
    dest = Path(dest)
    part = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        return {"ok": False, "msg": f"目标已存在：{dest.name}", "bytes": 0, "total": 0}

    total = int(total_hint or 0)
    got = part.stat().st_size if part.exists() else 0
    headers = {"User-Agent": "PigHoushFarm/0.11"}
    if got:
        headers["Range"] = f"bytes={got}-"
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = _opener(proxy).open(req, timeout=30)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and part.exists():  # 已经下满了但没改名
            os.replace(part, dest)
            return {"ok": True, "bytes": part.stat().st_size if part.exists() else 0,
                    "total": got, "msg": "续传已满，直接收尾"}
        return {"ok": False, "msg": f"HTTP {exc.code} {exc.reason}", "bytes": got, "total": total}
    except Exception as exc:  # noqa: BLE001 - 网络异常种类太多，全部转成人话
        return {"ok": False, "msg": f"连接失败：{type(exc).__name__} {exc}", "bytes": got, "total": total}

    with resp:
        if got and resp.status != 206:  # 服务端不认 Range，只能从头来
            got = 0
            part.unlink(missing_ok=True)
        cl = int(resp.headers.get("Content-Length") or 0)
        if not total:
            cr = resp.headers.get("Content-Range") or ""
            m = re.search(r"/(\d+)$", cr)
            total = int(m.group(1)) if m else (got + cl if cl else 0)

        mode = "ab" if got else "wb"
        last = time.time()
        base = got
        t0 = last
        try:
            with open(part, mode) as f:
                while True:
                    if stop and stop():
                        return {"ok": False, "msg": "已取消", "bytes": f.tell(), "total": total,
                                "canceled": True}
                    buf = resp.read(CHUNK)
                    if not buf:
                        break
                    f.write(buf)
                    got += len(buf)
                    now = time.time()
                    if on_step and now - last >= 0.3:
                        last = now
                        spent = max(now - t0, 0.001)
                        on_step(got, total, (got - base) / spent)
                f.flush()
                os.fsync(f.fileno())
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "msg": f"写入中断：{type(exc).__name__} {exc}", "bytes": got, "total": total}

    real = part.stat().st_size
    if total and real != total:
        return {"ok": False, "msg": f"体积不符：已下载 {real}，应为 {total}（保留 .part 可续传）",
                "bytes": real, "total": total}
    if expect_sha256:
        actual = sha256_file(part, stop=stop)
        if actual and actual.lower() != expect_sha256.lower():
            return {"ok": False, "msg": f"sha256 不符：{actual[:16]}… ≠ {expect_sha256[:16]}…",
                    "bytes": real, "total": total}
    os.replace(part, dest)
    return {"ok": True, "bytes": real, "total": total or real, "msg": f"{dest.name} 下载完成",
            "sha256": expect_sha256 or ""}