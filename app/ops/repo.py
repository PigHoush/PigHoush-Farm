"""仓库文件列表：HF 与 ModelScope 各一套接口，统一成同一种形状。

为什么要它：一条 URL 一个文件，装一个 20 GB 的视频模型要粘七八次；从网页上复制
的链接还经常带 `?download=true`。输 `owner/repo` 列出仓库，才是「装模型」的真实动作。

两个站的文件列表接口长得完全不像，这里只做归一化，不缓存、不落盘、不猜体积：

- HF：`GET /api/models/<repo>/tree/<rev>?recursive=true`
      → `[{type:"file", path:"vae/x.safetensors", size:123}]`
- MS：`GET /api/v1/models/<owner>/<repo>/repo/files?Revision=<rev>&Recursive=true`
      → `{Code:200, Data:{Files:[{Type:"blob", Path:"vae/x.safetensors", Size:123}]}}`
      MS 的目录项是 `Type:"tree"`，要剔掉。

MS 的体积字段有时是字符串、有时缺，统一转 int，缺的写 -1（界面显示「未知」，
不显示 0——0 会让人以为文件是空的）。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

SITES = ("hf", "ms")
DEFAULT_REV = {"hf": "main", "ms": "master"}
# 只认这两个域，避免被塞进任意地址当跳板
_HOSTS = {"hf": ("huggingface.co", "hf.co"), "ms": ("modelscope.cn", "www.modelscope.cn")}


def _opener(proxy: str):
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def parse(text: str, site: str = "", rev: str = "") -> dict:
    """把用户粘的东西变成 {site, repo, rev}。

    吃这几种写法（实测用户会粘的）：
      - `comfyanonymous/flux_text_encoders`
      - `https://huggingface.co/comfyanonymous/flux_text_encoders`
      - `https://huggingface.co/comfyanonymous/flux_text_encoders/tree/v0.9`
      - `https://www.modelscope.cn/models/AI-ModelScope/stable-diffusion-v1-5`
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("要填仓库，比如 comfyanonymous/flux_text_encoders")
    if "?" in raw:
        raw = raw.split("?", 1)[0]

    guess = (site or "").strip().lower()
    site_auto = not guess
    if raw.lower().startswith(("http://", "https://")):
        site_auto = False
        u = urllib.parse.urlparse(raw)
        host = (u.hostname or "").lower()
        if any(host.endswith(h) for h in _HOSTS["ms"]):
            guess = "ms"
        elif any(host.endswith(h) for h in _HOSTS["hf"]):
            guess = "hf"
        else:
            raise ValueError(f"只认 huggingface.co 与 modelscope.cn，这个是 {host}")
        segs = [s for s in u.path.split("/") if s]
        if guess == "ms" and segs and segs[0] == "models":
            segs = segs[1:]
        if guess == "hf" and segs and segs[0] == "models":
            segs = segs[1:]
        # 去掉 /tree/<rev>、/resolve/<rev>/...、/blob/<rev>/...
        cut = next((i for i, s in enumerate(segs) if s in ("tree", "resolve", "blob", "files")), -1)
        if cut >= 0:
            if cut + 1 < len(segs) and not rev:
                rev = segs[cut + 1]
            segs = segs[:cut]
        if len(segs) < 2:
            raise ValueError(f"这个地址里看不出 owner/repo：{text}")
        repo = "/".join(segs[:2])
    else:
        parts = [s for s in raw.replace("\\", "/").split("/") if s]
        if len(parts) < 2:
            raise ValueError(f"仓库要写成 owner/名字：{raw}")
        repo = "/".join(parts[:2])
    if not guess:
        guess = "hf"
    if guess not in SITES:
        raise ValueError(f"不认识的站：{guess}")
    return {"site": guess, "repo": repo, "rev": (rev or DEFAULT_REV[guess]).strip(),
            "site_auto": site_auto}


def _hf_files(opener, repo: str, rev: str, timeout: int) -> list[dict]:
    url = f"https://huggingface.co/api/models/{repo}/tree/{urllib.parse.quote(rev)}?recursive=true"
    req = urllib.request.Request(url, headers={"User-Agent": "PigHoushFarm/0.11"})
    with opener.open(req, timeout=timeout) as r:
        doc = json.loads(r.read().decode("utf-8"))
    if not isinstance(doc, list):
        raise ValueError("HF 返回的不是列表，可能仓库不存在或需要登录")
    out = []
    for it in doc:
        if str(it.get("type") or "") != "file":
            continue
        size = it.get("size")
        out.append({"path": str(it.get("path") or ""), "size": int(size) if isinstance(size, (int, float)) else -1})
    return out


def _ms_files(opener, repo: str, rev: str, timeout: int) -> list[dict]:
    url = ("https://www.modelscope.cn/api/v1/models/"
           f"{repo}/repo/files?Revision={urllib.parse.quote(rev)}&Recursive=true")
    req = urllib.request.Request(url, headers={"User-Agent": "PigHoushFarm/0.11"})
    with opener.open(req, timeout=timeout) as r:
        doc = json.loads(r.read().decode("utf-8"))
    if int(doc.get("Code") or 0) != 200:
        raise ValueError(f"ModelScope 说：Code={doc.get('Code')} {doc.get('Message') or ''}")
    files = ((doc.get("Data") or {}).get("Files") or [])
    out = []
    for it in files:
        if str(it.get("Type") or "") != "blob":
            continue
        raw = it.get("Size")
        try:
            size = int(raw)
        except (TypeError, ValueError):
            size = -1
        out.append({"path": str(it.get("Path") or ""), "size": size})
    return out


def list_files(cfg: dict, text: str, site: str = "", rev: str = "", timeout: int = 30) -> dict:
    """列仓库里的文件，按体积降序（大的通常才是要下的那个）。

    用户只写 `owner/repo` 时先按 HF 猜；HF 说没有（401/404）就自动换 MS 再试一次——
    国内两个站的同名仓库很常见，让人为了「这是哪个站」专门切一下太烦。原文带域名或
    显式指定 site 就不猜，错了直接报，免得把「仓库真不存在」拖成两次往返。
    """
    spec = parse(text, site=site, rev=rev)
    proxy = str((cfg.get("net") or {}).get("proxy") or "")
    opener = _opener(proxy)

    def fetch(s: str, r: str, rv: str) -> list[dict]:
        return (_hf_files if s == "hf" else _ms_files)(opener, r, rv, timeout)

    try:
        files = fetch(spec["site"], spec["repo"], spec["rev"])
    except (urllib.error.HTTPError, ValueError) as exc:
        code = getattr(exc, "code", None)
        other = "ms" if spec["site"] == "hf" else "hf"
        if not (spec["site_auto"] and code in (401, 404)):
            raise _human(exc, spec) from exc
        try:
            other_rev = rev or DEFAULT_REV[other]
            files = fetch(other, spec["repo"], other_rev)
            spec = {**spec, "site": other, "rev": other_rev, "switched": True}
        except Exception:  # noqa: BLE001 - 换站也失败就报原来那个错，别混两个错误
            raise _human(exc, spec) from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"连不上 {spec['site']}：{exc.reason}") from exc

    files = [f for f in files if f["path"]]
    files.sort(key=lambda f: (-(f["size"] if f["size"] > 0 else 0), f["path"]))
    known = [f["size"] for f in files if f["size"] > 0]
    return {
        **spec,
        "files": files,
        "count": len(files),
        "bytes": sum(known),
        "unknown": sum(1 for f in files if f["size"] <= 0),
    }


def _human(exc: Exception, spec: dict) -> ValueError:
    """把 HTTP 错误翻成能看懂的话（401 在这个场景里几乎都是「仓库不存在」）。"""
    code = getattr(exc, "code", None)
    if code == 401:
        return ValueError(f"仓库不存在或要登录（HTTP 401）：{spec['repo']}")
    if code == 404:
        return ValueError(f"仓库不存在：{spec['repo']}（revision={spec['rev']}）")
    if isinstance(exc, ValueError):
        return exc
    return ValueError(f"HTTP {code} {getattr(exc, 'reason', '')}".strip())


def file_url(site: str, repo: str, rev: str, path: str) -> str:
    """仓库内路径 → 直链（HF 与 MS 的 resolve 形状一样）。"""
    host = "https://huggingface.co" if site == "hf" else "https://www.modelscope.cn/models"
    if site == "hf":
        return f"{host}/{repo}/resolve/{urllib.parse.quote(rev)}/{urllib.parse.quote(path)}"
    return f"{host}/{repo}/resolve/{urllib.parse.quote(rev)}/{urllib.parse.quote(path)}"