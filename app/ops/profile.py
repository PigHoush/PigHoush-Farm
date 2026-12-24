"""把扫描结果写成 profile.toml（清单），并按清单做只读预检。

清单即环境：目录里只有这一份 toml 与 state/，没有模型副本、没有 venv。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

# 权重/占位/配置三分法只在 scan 里定义一次，预检这边复用，别写两份判据
from .scan import _model_kind

# 与 CUDA / torch 绑死、必须随引擎走的包（出现冲突时派生引擎，不是装进 overlay）
ENGINE_BOUND = (
    "torch",
    "torchvision",
    "torchaudio",
    "xformers",
    "sageattention",
    "flash_attn",
    "triton",
    "triton_windows",
    "onnxruntime_gpu",
    "numpy",
)


def _pick(dists: dict, *names: str) -> str:
    for n in names:
        if n in dists:
            return dists[n]
    return ""


def engine_id(scan: dict) -> str:
    py = (scan.get("python") or {}).get("version") or ""
    m = re.match(r"(\d+)\.(\d+)", py)
    py_tag = f"py{m.group(1)}{m.group(2)}" if m else "py?"
    torch = _pick(scan["dists"], "torch")
    tm = re.match(r"(\d+\.\d+)", torch)
    torch_tag = f"torch{tm.group(1)}" if tm else "torch?"
    cu = ""
    cm = re.search(r"\+cu(\d+)", torch)
    if cm:
        cu = f"-cu{cm.group(1)}"
    return f"{py_tag}-{torch_tag}{cu}"


def classify_nodes(nodes: list[dict]) -> dict:
    shared, private, compiled = [], [], []
    for n in nodes:
        if n["collected_compiled"]:
            compiled.append(n["name"])
        if n["is_repo"]:
            shared.append(n["name"])
        else:
            private.append(n["name"])
    return {"shared": shared, "private": private, "compiled": compiled}


def preflight(scan: dict, cfg: dict) -> list[dict]:
    """只读预检：只判断，不动盘。返回 [{level, item, detail}]。"""
    out: list[dict] = []
    py = scan.get("python") or {}
    if py.get("version"):
        out.append({"level": "ok", "item": "python", "detail": py["version"]})
    else:
        out.append({"level": "block", "item": "python", "detail": "未找到 python.exe 或无法执行"})

    dists = scan["dists"]
    torch = _pick(dists, "torch")
    if torch:
        lvl = "ok" if "+cu" in torch else "warn"
        out.append({"level": lvl, "item": "torch", "detail": torch or "缺失"})
    else:
        out.append({"level": "block", "item": "torch", "detail": "site-packages 里没有 torch"})

    for name in ("torchvision", "torchaudio", "sageattention", "xformers", "triton_windows", "onnxruntime_gpu"):
        v = _pick(dists, name)
        if v:
            out.append({"level": "ok", "item": name, "detail": v})

    comfy = scan["comfyui"]
    if comfy.get("is_repo"):
        out.append(
            {
                "level": "ok",
                "item": "ComfyUI 源码",
                "detail": f"{comfy.get('short')} {'(有未提交改动)' if comfy.get('dirty') else '(干净)'}",
            }
        )
        if comfy.get("dirty"):
            out.append({"level": "warn", "item": "ComfyUI 工作区", "detail": "有未提交改动，快照不可复现"})
    elif comfy.get("pinned") and comfy.get("assumed"):
        # 只有目录名可依（`sources\wt\<commit>` 那条约定）：不冒充真 commit，也不拦启动。
        # 老快照没带 .farm-comfyver.json，除了目录名没有任何东西能二次核对，所以是 warn。
        sha = str(comfy.get("head") or comfy.get("short") or "")
        out.append(
            {
                "level": "warn",
                "item": "ComfyUI 源码",
                "detail": f"{sha[:12]}（按快照目录名推定：这份快照没有 .git，也没有 .farm-comfyver.json）",
            }
        )
    elif comfy.get("pinned"):
        # 快照（comfyver.snapshot 摊出来的）按设计不带 .git，版本在 .farm-comfyver.json。
        # 这不是「不可复现」，恰恰相反：sha 钉死了，裸镜像还在就能原样取回。
        # v0.11.30 之前这条会误报 block —— 体检说不能还原，启动却照样放行，名不副实。
        tag = (comfy.get("tag") or "").strip()
        label = f"{tag} · {comfy.get('short')}" if tag else str(comfy.get("short"))
        out.append(
            {
                "level": "ok",
                "item": "ComfyUI 源码",
                "detail": f"{label}（快照·无 .git，版本记在 .farm-comfyver.json，可用裸镜像按 sha 取回）",
            }
        )
    else:
        out.append({"level": "block", "item": "ComfyUI 源码", "detail": "不是 git 仓库，无法按 commit 还原"})

    cls = classify_nodes(scan["nodes"])
    if cls["private"]:
        out.append(
            {
                "level": "warn",
                "item": "节点无独立仓",
                "detail": f"{len(cls['private'])} 个：{', '.join(cls['private'][:4])}… 只能记目录名，无法锁定版本",
            }
        )
    if cls["compiled"]:
        out.append(
            {
                "level": "warn",
                "item": "编译型节点",
                "detail": f"{', '.join(cls['compiled'])} 含 .pyd/.so，跨引擎需分别安装",
            }
        )

    models = scan["models"]
    # 源码快照的 models\ 里只有 put_xxx_here 占位说明和 configs\*.yaml，一个权重都没有。
    # 直接报「36 个文件」会让人以为模型齐了，所以把真权重单独拎出来说。
    #
    # 注意：预检读的是建环境时冻结的 state\scan.json，老清单里的 files 没有 kind 字段，
    # 所以这里按文件名和体积现算一遍，不依赖扫描时打好的标记——否则已经建好的环境
    # 会一直显示旧口径，改代码等于没改。
    files = models.get("files") or []
    wt = wtb = ph = aux = 0
    for f in files:
        k = f.get("kind") or _model_kind(Path(str(f.get("path") or "")).name, int(f.get("bytes") or 0))
        if k == "weight":
            wt += 1
            wtb += int(f.get("bytes") or 0)
        elif k == "placeholder":
            ph += 1
        else:
            aux += 1
    if not files:  # 没有明细（老清单 / 空目录）：退回原口径，别凭空说 0 个权重
        wt, wtb = models.get("count", 0), models.get("bytes", 0)
    if not wt and (ph or aux):
        why = []
        if ph:
            why.append(f"{ph} 个 put_*_here 占位说明")
        if aux:
            why.append(f"{aux} 个配置/示例文件")
        detail = f"0 个权重（models\\ 里只有 {'、'.join(why)}，都不是模型）"
    elif ph or aux:
        detail = (f"{wt} 个权重 / {wtb / 1073741824:.1f} GB，{len(models['totals'])} 类"
                  f"（另有 {ph + aux} 个占位/配置文件未计）")
    else:
        detail = f"{wt} 个文件 / {models['bytes'] / 1073741824:.1f} GB，{len(models['totals'])} 类"
    out.append({"level": "ok", "item": "模型", "detail": detail})

    data_root = Path(cfg["_data"])
    if data_root.drive:
        import shutil

        try:
            free = shutil.disk_usage(data_root.drive + "\\").free
            out.append(
                {
                    "level": "ok" if free > models["bytes"] else "warn",
                    "item": "数据盘余量",
                    "detail": f"{data_root.drive} 剩 {free / 1073741824:.0f} GB，模型需 {models['bytes'] / 1073741824:.0f} GB",
                }
            )
        except OSError as exc:
            out.append({"level": "warn", "item": "数据盘余量", "detail": str(exc)})
    return out


def _toml_str(v: str) -> str:
    return '"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_profile(scan: dict, name: str, port: int, engine: str | None = None, origin: str | None = None) -> str:
    """渲染清单。

    engine 由外部点名时（空白新建：来源包没有 dists，猜不出 py/torch），优先用它；
    否则按来源包的事实推一个 id（整包导入）。
    """
    d = scan["dists"]
    eng = engine or engine_id(scan)
    cls = classify_nodes(scan["nodes"])
    comfy = scan["comfyui"]
    models = scan["models"]

    lines: list[str] = [
        "# PigHoush Farm · profile",
        "# 由 ops/propose 生成；materialized=false 表示目录尚未物化。",
        "# 这份清单就是环境本身：改版本改这里，不要改物化出来的 base。",
        "",
        f"name = {_toml_str(name)}",
    ]
    if origin:
        lines.append(f"origin = {_toml_str(origin)}")
    lines += [
        f"frozen = false",
        f"materialized = false",
        f"source_package = {_toml_str(scan['package']['path'])}",
        f"engine = {_toml_str(eng)}",
        f"comfyui = {_toml_str(comfy.get('head') or '')}",
        f"port = {port}",
        "",
        "[legacy]",
    ]
    if origin == "blank":
        lines.append("# 空白新建：来源只有源码，以下 python / torch 来自所选引擎")
    lines += [
        f"python = {_toml_str(scan['python'].get('version') or '')}",
        f"torch = {_toml_str(_pick(d, 'torch'))}",
        f"torchvision = {_toml_str(_pick(d, 'torchvision'))}",
        f"torchaudio = {_toml_str(_pick(d, 'torchaudio'))}",
        f"sageattention = {_toml_str(_pick(d, 'sageattention'))}",
        f"triton = {_toml_str(_pick(d, 'triton_windows', 'triton'))}",
        f"onnxruntime_gpu = {_toml_str(_pick(d, 'onnxruntime_gpu'))}",
        f"launcher = {_toml_str(scan['legacy'].get('launcher') or '')}",
        "",
        "[nodes]",
    ]
    for n in scan["nodes"]:
        ver = n["short"] if n["is_repo"] else ""
        lines.append(f"{_toml_str(n['name'])} = {_toml_str(ver)}")

    lines += ["", "[node_sources]"]
    for n in scan["nodes"]:
        if n["url"]:
            lines.append(f"{_toml_str(n['name'])} = {_toml_str(n['url'])}")

    lines += [
        "",
        "[sharing]",
        f"# 源码可共享（有独立仓、可锁 commit）：{len(cls['shared'])} 个",
        f"shared_sources = [{', '.join(_toml_str(x) for x in cls['shared'])}]",
        f"# 无独立仓，只能私有副本或按目录名记账：{len(cls['private'])} 个",
        f"private_copies = [{', '.join(_toml_str(x) for x in cls['private'])}]",
        f"# 含编译产物，跨引擎需各装各的：{len(cls['compiled'])} 个",
        f"compiled = [{', '.join(_toml_str(x) for x in cls['compiled'])}]",
        "",
        "[assets]",
        f"# 模型不复制，按内容指纹引用；此处只记归属与体量",
        f"total_gb = {round(models['bytes'] / 1073741824, 2)}",
        f"files = {models['count']}",
    ]
    for cat, size in sorted(models["totals"].items(), key=lambda kv: -kv[1]):
        if size >= 1048576:
            lines.append(f"{_toml_str(cat)} = {round(size / 1073741824, 2)}")

    lines += [
        "",
        "[launch]",
        "args = []",
        "env = {}",
        "",
    ]
    return "\n".join(lines)


def used_ports(profiles_dir: Path) -> set[int]:
    used: set[int] = set()
    if not profiles_dir.is_dir():
        return used
    for toml in profiles_dir.glob("*/profile.toml"):
        for line in toml.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"\s*port\s*=\s*(\d+)", line)
            if m:
                used.add(int(m.group(1)))
    return used


def next_port(cfg: dict, profiles_dir: Path) -> int:
    lo, hi = cfg["ports"]["profile_range"]
    used = used_ports(profiles_dir)
    for port in range(lo, hi + 1):
        if port not in used:
            return port
    raise RuntimeError("profile 端口段已满")


def write_profile(
    profiles_dir: Path,
    name: str,
    scan: dict,
    port: int,
    cfg: dict,
    engine: str | None = None,
    origin: str | None = None,
) -> Path:
    pdir = profiles_dir / name
    (pdir / "state").mkdir(parents=True, exist_ok=True)
    toml_path = pdir / "profile.toml"
    toml_path.write_text(render_profile(scan, name, port, engine=engine, origin=origin), encoding="utf-8")
    (pdir / "state" / "scan.json").write_text(
        json.dumps({"cfg_data_root": cfg["_data"], "scan": scan}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return toml_path