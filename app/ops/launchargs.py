"""启动参数：解析「这个 ComfyUI 版本认识哪些开关」，读写清单里的 [launch]。

为什么用 AST 静态解析 `comfy/cli_args.py`，而不是跑 `main.py --help`：
- `--help` 要拉起解释器并导入 comfy 包，慢，而且环境缺包时会直接失败——恰恰是新建环境最需要看参数的时候；
- 我们只要「这个版本认得哪些参数、默认值是什么、可选值有哪些」，读源码就够，且不执行别人的代码。

原则：参数名 / 默认值 / choices 一律从源码里解析出来，不在这里硬编码。
本文件只补「中文分组、中文标签、哪些由 Farm 接管」这类属于我们自己的知识。
"""
from __future__ import annotations

import ast
import json
import tomllib
from pathlib import Path

# Farm 自己写的启动参数（路径、端口、数据库）不允许用户盖掉，否则环境会跑错地方。
RESERVED = {
    "--base-directory",
    "--extra-model-paths-config",
    "--database-url",
    "--port",
    "--listen",
    "--input-directory",
    "--output-directory",
    "--temp-directory",
    "--user-directory",
}

# 分组顺序 + 每组一句人话。未列出的参数一律进「其它」，照样能开。
GROUP_ORDER = ["显存与性能", "加速与精度", "预览", "网络", "日志与调试", "其它"]

GROUP_OF = {
    "--normalvram": "显存与性能",
    "--lowvram": "显存与性能",
    "--highvram": "显存与性能",
    "--novram": "显存与性能",
    "--gpu-only": "显存与性能",
    "--reserve-vram": "显存与性能",
    "--disable-smart-memory": "显存与性能",
    "--disable-pinned-memory": "显存与性能",
    "--disable-mmap": "显存与性能",
    "--cache-none": "显存与性能",
    "--cache-lru": "显存与性能",
    "--async-offload": "显存与性能",
    "--cuda-malloc": "显存与性能",
    "--disable-cuda-malloc": "显存与性能",
    "--cuda-device": "显存与性能",
    "--use-sage-attention": "加速与精度",
    "--use-flash-attention": "加速与精度",
    "--use-pytorch-cross-attention": "加速与精度",
    "--fast": "加速与精度",
    "--fp16-unet": "加速与精度",
    "--bf16-unet": "加速与精度",
    "--fp8_e4m3fn-unet": "加速与精度",
    "--fp8_e5m2-unet": "加速与精度",
    "--fp16-vae": "加速与精度",
    "--bf16-vae": "加速与精度",
    "--fp32-vae": "加速与精度",
    "--fp16-text-enc": "加速与精度",
    "--bf16-text-enc": "加速与精度",
    "--preview-method": "预览",
    "--preview-size": "预览",
    "--preview-interval": "预览",
    "--listen": "网络",
    "--port": "网络",
    "--enable-cors-header": "网络",
    "--verbose": "日志与调试",
    "--log-stdout": "日志与调试",
    "--dont-print-server": "日志与调试",
    "--disable-all-custom-nodes": "日志与调试",
    "--quick-test-for-ci": "日志与调试",
}

# 中文标签：只覆盖最常改的，其余直接显示源码里的英文 help。
LABEL_OF = {
    "--normalvram": "普通显存模式",
    "--lowvram": "低显存模式（很慢）",
    "--highvram": "高显存模式（常驻不卸载）",
    "--novram": "不用显存（极慢，仅排障）",
    "--gpu-only": "全部放显存",
    "--reserve-vram": "预留显存（GB）",
    "--disable-smart-memory": "关智能内存（用完就卸载）",
    "--disable-pinned-memory": "关锁页内存",
    "--disable-mmap": "关 mmap 加载",
    "--cache-none": "不缓存（省显存）",
    "--cache-lru": "LRU 缓存条数",
    "--async-offload": "异步卸载",
    "--cuda-malloc": "启用 cudaMallocAsync",
    "--disable-cuda-malloc": "关 cudaMallocAsync",
    "--use-sage-attention": "SageAttention 加速",
    "--use-flash-attention": "FlashAttention 加速",
    "--use-pytorch-cross-attention": "PyTorch 原生注意力",
    "--fast": "fp8 快速模式（画质略降）",
    "--fp16-vae": "VAE 用 fp16",
    "--bf16-vae": "VAE 用 bf16",
    "--fp32-vae": "VAE 用 fp32（最稳最慢）",
    "--fp8_e4m3fn-unet": "UNet 用 fp8（e4m3fn）",
    "--fp8_e5m2-unet": "UNet 用 fp8（e5m2）",
    "--preview-method": "采样预览方式",
    "--preview-size": "预览图尺寸",
    "--listen": "监听地址",
    "--port": "端口",
    "--enable-cors-header": "允许跨域",
    "--verbose": "详细日志",
    "--log-stdout": "日志同时打到控制台",
    "--dont-print-server": "不打印服务器信息",
}

# 预设档：只做「明确、可撤销、不猜硬件」的三档。值随版本存在与否自动裁剪。
PRESETS = [
    {"id": "default", "name": "默认（全关）", "args": []},
    {"id": "vram", "name": "保显存（跑大视频）", "args": ["--reserve-vram", "1.5", "--cache-none"]},
    {"id": "fast", "name": "提速度（4080S 可开）", "args": ["--use-sage-attention", "--fast"]},
    {"id": "debug", "name": "排查模式", "args": ["--verbose", "--log-stdout"]},
]


def source_dir(dirs: dict, name: str) -> Path | None:
    """该环境实际在用的 ComfyUI 源码目录（物化时记的 source_worktree）。"""
    man = dirs["profiles"] / name / "state" / "materialize.json"
    if not man.exists():
        return None
    try:
        data = json.loads(man.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    p = Path(str(data.get("source_worktree", "")))
    return p if p.is_dir() else None


def _lit(node: ast.AST | None, default=None):
    if node is None:
        return default
    try:
        return ast.literal_eval(node)
    except (ValueError, SyntaxError):
        if isinstance(node, ast.Name):
            return node.id
        return default


def _enum_choices(tree: ast.AST) -> dict[str, list[str]]:
    """把源码里的枚举类挖出来当可选值。

    ComfyUI 有些参数写成 `type=LatentPreviewMethod` 而不是 `choices=[...]`，
    只认 choices 的话这些开关会退化成自由文本。枚举值同样从源码读，不硬编码。
    """
    out: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        vals: list[str] = []
        for stmt in node.body:
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(stmt, ast.Assign):
                targets = stmt.targets
                value = stmt.value
            elif isinstance(stmt, ast.AnnAssign):
                targets = [stmt.target]
                value = stmt.value
            v = _lit(value, None)
            if isinstance(v, str) and targets and isinstance(targets[0], ast.Name):
                vals.append(v)
        if vals:
            out[node.name] = vals
    return out


def parse_flags(comfy_dir: Path) -> list[dict]:
    """静态扫 comfy/cli_args.py 里的 add_argument，拿到这个版本真正认的开关。"""
    src = comfy_dir / "comfy" / "cli_args.py"
    if not src.exists():
        return []
    tree = ast.parse(src.read_text(encoding="utf-8", errors="replace"))
    enums = _enum_choices(tree)
    out: list[dict] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "add_argument":
            continue
        flags = [
            a.value
            for a in node.args
            if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.startswith("-")
        ]
        if not flags:
            continue
        kw = {k.arg: k.value for k in node.keywords if k.arg}
        flag = next((f for f in flags if f.startswith("--")), flags[0])
        action = _lit(kw.get("action"), "store")
        kind = "switch" if action in ("store_true", "store_false") else "value"
        choices = _lit(kw.get("choices"), None)
        if not isinstance(choices, (list, tuple)):
            choices = None
        else:
            choices = [str(c) for c in choices]
        type_name = _lit(kw.get("type"), None)
        if not isinstance(type_name, str):
            type_name = ""
        group = GROUP_OF.get(flag, "其它")
        if not choices and type_name in enums:
            choices = enums[type_name]
        out.append(
            {
                "flag": flag,
                "aliases": [f for f in flags if f != flag],
                "kind": kind,
                "type": type_name,
                "default": _lit(kw.get("default"), None),
                "choices": choices,
                "help": str(_lit(kw.get("help"), "") or ""),
                "group": group,
                "label": LABEL_OF.get(flag, ""),
                "reserved": flag in RESERVED,
            }
        )
    seen = set()
    uniq = []
    for item in out:
        if item["flag"] in seen:
            continue
        seen.add(item["flag"])
        uniq.append(item)
    uniq.sort(key=lambda d: (GROUP_ORDER.index(d["group"]), d["flag"]))
    return uniq


def read_launch(toml_path: Path) -> dict:
    try:
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"args": [], "env": {}}
    sec = data.get("launch") or {}
    args = [str(x) for x in (sec.get("args") or [])]
    env = {str(k): str(v) for k, v in (sec.get("env") or {}).items()}
    return {"args": args, "env": env}


def write_launch(toml_path: Path, args: list[str], env: dict[str, str]) -> None:
    """只重写 [launch] 这一段，其余段落与注释一字不动。"""
    text = toml_path.read_text(encoding="utf-8")
    block = ["[launch]"]
    block.append(
        "args = [" + ", ".join(json.dumps(a, ensure_ascii=False) for a in args) + "]" if args else "args = []"
    )
    if env:
        inner = ", ".join(
            f"{json.dumps(k, ensure_ascii=False)} = {json.dumps(v, ensure_ascii=False)}" for k, v in env.items()
        )
        block.append("env = { " + inner + " }")
    else:
        block.append("env = {}")
    lines = text.splitlines()
    start = next((i for i, l in enumerate(lines) if l.strip() == "[launch]"), None)
    if start is None:
        new = text.rstrip() + "\n\n" + "\n".join(block) + "\n"
    else:
        end = len(lines)
        for j in range(start + 1, len(lines)):
            if lines[j].strip().startswith("["):
                end = j
                break
        tail = lines[end:]
        new = "\n".join(lines[:start] + block + ([""] if tail else []) + tail).rstrip() + "\n"
    toml_path.write_text(new, encoding="utf-8")


def describe(dirs: dict, name: str) -> dict:
    """给界面用：这个版本的开关清单 + 当前清单里存的参数。"""
    pdir = dirs["profiles"] / name
    toml_path = pdir / "profile.toml"
    src = source_dir(dirs, name)
    flags = parse_flags(src) if src else []
    return {
        "ok": True,
        "name": name,
        "source": str(src) if src else "",
        "has_cli_args": bool(flags),
        "flags": flags,
        "groups": GROUP_ORDER,
        "presets": PRESETS,
        "reserved": sorted(RESERVED),
        "current": read_launch(toml_path) if toml_path.exists() else {"args": [], "env": {}},
    }