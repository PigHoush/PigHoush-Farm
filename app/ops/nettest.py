"""下载源连通性：六条路各探一次，回答「现在这台机器能不能装、能不能下」。

为什么要单独做这一层：Farm 的三件主要工作分别走不同的源——建引擎要 PyTorch 官方
索引（这一条**不**跟 pypi 镜像走），装节点包要 Comfy Registry 与 GitHub，下模型走
Hugging Face 或 ModelScope。国内网络下这几条路的表现经常互相矛盾：pypi 换成清华源
之后很快，但 GitHub 照样连不上；Hugging Face 打不开，ModelScope 却通。而用户在界面
上看到的只有结果——「装不上」「下不动」——不知道是哪条路堵的，只能一个个试。

这里每一路单独给毫秒数、状态码或失败原因，界面才能给一句人话。

两条不做的事：

1. **不测速**。只做一次带超时的轻量请求（`Range: bytes=0-0`，最多读 64 字节），
   拿到响应就算通。吞吐量要下几 MB 才测得准，而在向导/首页点一下按钮就等十几秒，
   比不给数据更糟。
2. **不自动改配置**。测出「HF 不通」也不去动 config.json —— 换源与配代理都会改变
   后续所有请求的走向，得用户点头。这里只给结论和该改哪一项。

4xx 与「连不上」必须分开报：403 / 451 说明网络到得了对方，是对面拒绝（常见于地区
限制或给机房 IP 的限流）；超时、连接重置、DNS 失败才是路不通。把这两种混成一句
「失败」，用户会去查路由器，而问题其实在地区。
"""
from __future__ import annotations

import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout

from . import paths

# 单项超时。6 秒是权衡：海外小请求正常在 200~2000 ms，被墙时通常 3~5 秒内 give up
# 或直接 reset；给到 6 秒能覆盖慢速但可用的线路，又不至于让六项串起来等太久。
TIMEOUT = 6.0

UA = "PigHoushFarm/1.3 (+nettest)"


def _sources(cfg: dict) -> list[dict]:
    """六条路的定义。顺序按「装一台环境会依次碰到」排：引擎 → 节点 → 模型。"""
    idx = paths.pypi_index(cfg)
    mirror = paths.is_mirror_index(cfg)
    # registry 允许在 config.net.registry 里改（wfpacks 就按这个取），这里跟着走，
    # 否则测的和真正用的不是同一个地址。
    registry = str((cfg.get("net") or {}).get("registry") or "https://api.comfy.org").rstrip("/")
    return [
        {
            "key": "pypi", "name": "PyPI", "url": idx + "/pip/",
            "purpose": "装 Python 包与节点依赖",
            "mirror": mirror,
            # 索引本身可能已经是镜像，界面上要标出来，否则用户会以为「PyPI 官方 290ms」
            "note": "当前配置的是镜像" if mirror else "",
        },
        {
            "key": "torch", "name": "PyTorch 官方索引",
            "url": "https://download.pytorch.org/whl/cpu/torch/",
            "purpose": "建引擎时装 torch 三件套（不跟 pypi 镜像走）",
            "mirror": False, "note": "",
        },
        {
            "key": "registry", "name": "Comfy Registry",
            "url": registry + "/nodes?limit=1",
            "purpose": "查节点包信息与版本",
            "mirror": False, "note": "",
        },
        {
            "key": "github", "name": "GitHub", "url": "https://github.com/",
            "purpose": "git clone 节点包与源码快照",
            "mirror": False, "note": "",
        },
        {
            "key": "hf", "name": "Hugging Face",
            "url": "https://huggingface.co/api/models?limit=1",
            "purpose": "模型下载（主源）",
            "mirror": False, "note": "",
        },
        {
            "key": "ms", "name": "ModelScope", "url": "https://www.modelscope.cn/",
            "purpose": "模型下载（国内替代源，repo 里可以直接粘 modelscope 链接）",
            "mirror": False, "note": "",
        },
    ]


def _probe(url: str, proxy: str) -> dict:
    """单条路探一次。返回 {state, ms, detail}。

    state 三档，含义固定，前端只按这三档上色：
      ok   —— 拿到 2xx/3xx 响应
      deny —— 拿到 4xx 响应：路通，但对面拒绝（地区限制 / 限流 / 需要登录）
      fail —— 没拿到 HTTP 响应：超时、连接重置、DNS 失败、证书错误
    """
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Range": "bytes=0-0"})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:  # noqa: S310 — 只请求本模块写死的已知站点
            try:
                r.read(64)
            except Exception:  # noqa: BLE001 — 读 64 字节失败不影响「通了」这个结论
                pass
            ms = int((time.perf_counter() - t0) * 1000)
            return {"state": "ok", "ms": ms, "detail": ""}
    except urllib.error.HTTPError as exc:
        ms = int((time.perf_counter() - t0) * 1000)
        return {"state": "deny", "ms": ms, "detail": f"HTTP {exc.code}"}
    except urllib.error.URLError as exc:
        ms = int((time.perf_counter() - t0) * 1000)
        return {"state": "fail", "ms": ms, "detail": _short(exc.reason)}
    except Exception as exc:  # noqa: BLE001 — 任何异常都要变成一行字，不能让整个检测 500
        ms = int((time.perf_counter() - t0) * 1000)
        return {"state": "fail", "ms": ms, "detail": _short(exc)}


def _short(reason) -> str:
    """把 urllib 的长串错误压成一句。用户在界面上看的是这一句，不是 traceback。"""
    s = str(reason)
    low = s.lower()
    if "timed out" in low or "timeout" in low:
        return "超时"
    if "reset" in low or "10054" in s:
        return "连接被重置"
    if "name or service not known" in low or "getaddrinfo" in low or "11001" in s:
        return "域名解析失败"
    if "certificate" in low or "ssl" in low:
        return "证书错误"
    if "refused" in low or "10061" in s:
        return "连接被拒绝"
    return s[:40]


def _verdict(items: list[dict]) -> tuple[str, str, list[str]]:
    """把六条路的实测拼成一句结论 + 该做什么。

    不做「越多越好」的罗列：只在真的堵了的时候给建议，全通就一句话收工。
    """
    bad = {i["key"]: i for i in items if i["state"] != "ok"}
    if not bad:
        return "ok", "六条路都通，装引擎、装节点、下模型都不必等", []

    tips: list[str] = []
    level = "warn"

    # 装引擎这条线：pypi 与 torch 任一不通，卡的是「建环境」，影响最大，判 stop。
    engine_keys = [k for k in ("pypi", "torch") if k in bad]
    if engine_keys:
        level = "stop"
        names = "、".join(bad[k]["name"] for k in engine_keys)
        tips.append(f"{names} 不通：建引擎会卡在这一步。PyPI 可在 config.json 的 net.pypi_index 换成国内镜像")
    if "torch" in bad:
        tips.append("torch 索引是写死的官方地址，换 pypi 镜像不影响它；它不通只能配 net.proxy")

    node_keys = [k for k in ("registry", "github") if k in bad]
    if node_keys:
        names = "、".join(bad[k]["name"] for k in node_keys)
        tips.append(f"{names} 不通：装缺失节点包会失败。可配 net.proxy，或先在别处下好节点包再用「选目录加库」的思路手工放进节点池")

    if "hf" in bad and "ms" not in bad:
        tips.append("Hugging Face 不通但 ModelScope 通：模型下载改用 ModelScope 链接，repo 里直接粘 modelscope 地址即可")
    elif "hf" in bad and "ms" in bad:
        tips.append("两个模型源都不通：先解决代理，再下模型")

    if not tips:
        tips.append("有源被对方拒绝（不是连不上），多为地区限制或限流，稍后重试或配 net.proxy")

    top = "装不了环境" if level == "stop" else "有源不通"
    return level, f"{top}：{'、'.join(bad[k]['name'] for k in bad)}", tips


def scan(cfg: dict) -> dict:
    """六条路并发探一遍，总耗时≈最慢的一项，不是六项之和。

    外层再加一道墙钟（TIMEOUT + 2 秒）：urllib 的 timeout 只管单次 socket 读，
    DNS 解析、多次重定向都不在它管辖内——实测 Hugging Face 被墙时那一条能拖到 12 秒
    才返回，用户点一下要等十几秒就废了。所以这里用完成数计时，到点没回来的直接判
    「未在时限内返回」，不再等它。
    """
    proxy = str((cfg.get("net") or {}).get("proxy") or "").strip()
    srcs = _sources(cfg)

    def one(s: dict) -> dict:
        r = _probe(s["url"], proxy)
        return {**s, **r}

    ex = ThreadPoolExecutor(max_workers=len(srcs))
    futs = {ex.submit(one, s): s for s in srcs}
    got: dict[str, dict] = {}
    try:
        for fut in as_completed(futs, timeout=TIMEOUT + 2.0):
            r = fut.result()
            got[r["key"]] = r
    except FuturesTimeout:
        pass
    # 卡住的那几条：线程留着不管（常驻服务，泄漏上限是每次点击几条），结论先给出去。
    ex.shutdown(wait=False)

    items = []
    for s in srcs:  # 按定义顺序输出，界面不跳行
        if s["key"] in got:
            items.append(got[s["key"]])
        else:
            items.append({**s, "state": "fail", "ms": int((TIMEOUT + 2.0) * 1000),
                          "detail": "超时（未在时限内返回）"})

    level, verdict, tips = _verdict(items)
    return {
        "ok": True,
        "items": items,
        "level": level,
        "verdict": verdict,
        "tips": tips,
        "proxy": bool(proxy),
        "at": time.strftime("%H:%M:%S"),
    }
