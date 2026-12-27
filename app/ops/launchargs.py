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
import shutil
import tomllib
from datetime import datetime
from pathlib import Path

# 中文名与「勾上会怎样」的说明放在 flagdocs，改文案不碰解析逻辑
from .flagdocs import DESC_OF, NAME_OF
from .paths import ROOT
from . import launchpresets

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
    "--disable-dynamic-vram": "显存与性能",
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
    "--disable-dynamic-vram": "关动态显存（全量加载，占满显存）",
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

# 常改项：真会按「这台机器 + 这份工作流」变的那几个。其余一百多项全部收进「全部参数」折叠。
#
# 为什么要有这层：ComfyUI 一个版本能解析出 110+ 个开关，摊给人看等于没给。绘世启动器是手写
# 十来项固定清单（版本一换就过期），TE 启动器只露两个开关（其余靠手打）。Farm 保留源码解析，
# 但只把下面这几组抬到第一屏 —— 它们共同点是「选错了会明显跑不动或明显变慢」。
#
# kind: choice（互斥组，只能选一个）/ number（数值）/ switch（开关）
# exclusive: 该组互斥的全部 flag，切档前先整组清掉，避免 --lowvram 与 --highvram 同时存在。
QUICK = [
    {
        "key": "vram",
        "label": "性能模式",
        "hint": "决定模型放哪儿。显存够就别动；跑大视频、爆显存时再往下降。",
        "kind": "choice",
        "options": [
            {"name": "自动（推荐）", "args": [], "note": "ComfyUI 按剩余显存自己调度"},
            {"name": "保显存", "args": ["--lowvram"], "note": "分批加载，能跑但明显慢"},
            {"name": "极低显存", "args": ["--novram"], "note": "几乎全靠内存，仅用于排障"},
            {"name": "高显存常驻", "args": ["--highvram"], "note": "模型不卸载，换工作流更快"},
        ],
        "exclusive": ["--normalvram", "--lowvram", "--highvram", "--novram"],
    },
    {
        "key": "attn",
        "label": "注意力加速",
        "hint": "40 系以上优先 SageAttention；装不上就回原生，最稳。",
        "kind": "choice",
        "options": [
            {"name": "自动", "args": [], "note": ""},
            {"name": "SageAttention", "args": ["--use-sage-attention"], "note": "最快，需装好 sage"},
            {"name": "FlashAttention", "args": ["--use-flash-attention"], "note": "需装好 flash-attn"},
            {"name": "PyTorch 原生", "args": ["--use-pytorch-cross-attention"], "note": "不依赖额外包"},
        ],
        "exclusive": [
            "--use-sage-attention",
            "--use-flash-attention",
            "--use-pytorch-cross-attention",
            "--use-split-cross-attention",
            "--use-quad-cross-attention",
            "--use-ck-attention",
        ],
    },
    {
        "key": "unet",
        "label": "UNet 精度",
        "hint": "显存吃紧时降精度；画质敏感就别降。",
        "kind": "choice",
        "options": [
            {"name": "自动", "args": [], "note": ""},
            {"name": "fp8（省显存）", "args": ["--fp8_e4m3fn-unet"], "note": "画质略降，显存明显省"},
            {"name": "fp16", "args": ["--fp16-unet"], "note": ""},
            {"name": "bf16", "args": ["--bf16-unet"], "note": ""},
        ],
        "exclusive": ["--fp8_e4m3fn-unet", "--fp8_e5m2-unet", "--fp16-unet", "--bf16-unet", "--fp32-unet"],
    },
    {
        "key": "vae",
        "label": "VAE 精度",
        "hint": "暗部发灰、颜色爆掉时，换 fp32 试一次。",
        "kind": "choice",
        "options": [
            {"name": "自动", "args": [], "note": ""},
            {"name": "fp32（最稳）", "args": ["--fp32-vae"], "note": "慢一点，颜色最准"},
            {"name": "fp16", "args": ["--fp16-vae"], "note": ""},
            {"name": "bf16", "args": ["--bf16-vae"], "note": ""},
        ],
        "exclusive": ["--fp32-vae", "--fp16-vae", "--bf16-vae"],
    },
    {
        "key": "preview",
        "label": "采样预览",
        "hint": "出图过程中那张糊图。关掉能省显存和时间。",
        "kind": "choice",
        "options": [
            {"name": "默认", "args": [], "note": ""},
            {"name": "关掉", "args": ["--preview-method", "none"], "note": "最省"},
            {"name": "latent2rgb", "args": ["--preview-method", "latent2rgb"], "note": "快，不需额外模型"},
            {"name": "taesd", "args": ["--preview-method", "taesd"], "note": "更准，需装模型"},
        ],
        "exclusive": ["--preview-method"],
    },
    {
        "key": "reserve",
        "label": "预留显存（GB）",
        "hint": "留给系统的显存。跑视频建议 1.5 ~ 2，留空表示不设。",
        "kind": "number",
        "args": ["--reserve-vram"],
        "placeholder": "例如 1.5",
    },
    {
        "key": "fast",
        "label": "fp8 快速模式",
        "hint": "打开 fp8 快速矩阵运算，画质会有可见下降（逐帧抠细节别开）。"
                "勾上等于给裸 --fast，由 ComfyUI 自己挑策略；要指定策略到「全部参数」里选。",
        "kind": "switch",
        "args": ["--fast"],
    },
    {
        "key": "log",
        "label": "详细日志",
        "hint": "起不来、节点报错时打开，能看到具体堆栈。代价是日志刷得很快，"
                "平时开着会淹掉有用信息。",
        "kind": "switch",
        "args": ["--verbose", "--log-stdout"],
    },
    {
        "key": "dynvram",
        "label": "关动态显存（全量加载）",
        "hint": "打开后按估算一次性把模型全读进显存：显存占满，但跑起来不再反复读盘。"
                "二三十 GB 的模型连跑多段时开它更稳；还要同时开别的程序就别开。",
        "kind": "switch",
        "args": ["--disable-dynamic-vram"],
    },
    {
        "key": "smartmem",
        "label": "关智能内存（用完即卸）",
        "hint": "模型一用完立刻卸回内存，不占着显存。与「关动态显存」同开 = 每段跑完"
                "彻底清空，最不容易出现第二段读不回权重的问题；代价是每段都要重新加载。",
        "kind": "switch",
        "args": ["--disable-smart-memory"],
    },
    {
        "key": "cudamalloc",
        "label": "cudaMallocAsync 分配器",
        "hint": "改用 CUDA 异步分配器，长跑时显存碎片更少。torch 2.0 以上本来就默认开，"
                "这里显式勾上是为了和导演台那类启动配置对齐、让界面能看出来。",
        "kind": "switch",
        "args": ["--cuda-malloc"],
    },
]

# 内置预设：只在「参数该是什么」已经确定、不需要判断的场合保留。
#
# 这里曾经有四档（保显存 / 提速度 / 长片连跑 / 排查），全部按想象写的，实测全是坑：
# - 「长片连跑」带 `--disable-dynamic-vram`，注释还写着「对齐导演台那套配置」。
#   导演台的实际启动日志里是 `DynamicVRAM support detected and enabled`，压根没关动态显存；
#   勾上这条 = UNet 19.95G + TE 25.88G 整块驻留，32G 卡直接吃到 31.7G，跑别人东西就没余量了。
# - 「保显存」带 `--reserve-vram 1.5`，那个 1.5 是拍的，不是算出来的；该留多少取决于
#   你要同时开什么程序，只有使用者自己知道。
# - 「提速度（4080S 可开）」带 `--fast`，视频逐帧细节会掉，属于画质换速度的取舍。
#
# 结论：参数取值涉及「这张卡 + 这个工作流 + 我要不要同时干别的」，属于使用者的判断，
# 不该由工具预置。内置只留两条纯机械、不含任何技术取舍的档；其余全部交给
# 「我的预设」——使用者自己存、自己起名、自己写备注（见 ops/launchpresets.py）。
PRESETS = [
    {"id": "default", "name": "默认（全关）", "args": []},
    {"id": "debug", "name": "排查模式（详细日志）", "args": ["--verbose", "--log-stdout"]},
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
                "label": LABEL_OF.get(flag) or NAME_OF.get(flag, ""),
                "desc": DESC_OF.get(flag, ""),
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
        # 解析不了就说解析不了，别让界面以为「这个环境没参数」——
        # 上层据此提示，避免用户看着空白直接把坏文件覆盖掉
        return {"args": [], "env": {}, "broken": True}
    sec = data.get("launch") or {}
    args = [str(x) for x in (sec.get("args") or [])]
    env = {str(k): str(v) for k, v in (sec.get("env") or {}).items()}
    return {"args": args, "env": env, "broken": False}


def write_launch(toml_path: Path, args: list[str], env: dict[str, str]) -> None:
    """只重写 [launch] 这一段，其余段落与注释一字不动。"""
    if not toml_path.exists():
        # 环境刚建或文件被手动删过：造一个空文件让后面正常落盘，别让保存直接 500
        toml_path.parent.mkdir(parents=True, exist_ok=True)
        toml_path.write_text("", encoding="utf-8")
    text = toml_path.read_text(encoding="utf-8")
    try:
        tomllib.loads(text)
    except ValueError:
        # 原文已经坏了（多半是手改错的）。下面会把 [launch] 整段换掉，
        # 那就等于永久销毁原文 —— 先留一份副本，用户还有得救
        try:
            shutil.copy2(toml_path, toml_path.with_name(f"{toml_path.name}.broken-{datetime.now():%Y%m%d-%H%M%S}"))
        except OSError:
            pass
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


def _prune_args(args: list[str], known: set[str]) -> tuple[list[str], list[str]]:
    """按「这个版本认不认」裁一遍预设参数；值参数跟着它的 flag 一起进退。"""
    kept: list[str] = []
    dropped: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if not a.startswith("-"):
            i += 1  # 裸值不会单独出现（已在上轮随 flag 一起处理），跳过即可
            continue
        val = args[i + 1] if i + 1 < len(args) and not args[i + 1].startswith("-") else None
        if a in known:
            kept.append(a)
            if val is not None:
                kept.append(val)
        else:
            dropped.append(a)
        i += 2 if val is not None else 1
    return kept, dropped


def _presets(known: set[str]) -> list[dict]:
    """预设档列表。源码都读不到（known 为空）时原样返回，不做裁剪——
    判不了就别裁，否则界面上一排空档比不显示更让人困惑。"""
    if not known:
        return [dict(p) for p in PRESETS]
    out = []
    for p in PRESETS:
        kept, dropped = _prune_args(list(p["args"]), known)
        out.append({**p, "args": kept, "dropped": dropped})
    return out


def describe(dirs: dict, name: str) -> dict:
    """给界面用：这个版本的开关清单 + 当前清单里存的参数。"""
    pdir = dirs["profiles"] / name
    toml_path = pdir / "profile.toml"
    src = source_dir(dirs, name)
    flags = parse_flags(src) if src else []
    known = {f["flag"] for f in flags if not f["reserved"]}
    # 常改项里，该版本不认的档直接剔掉 —— 界面上不出现「点了没反应」的按钮
    quick = []
    for item in QUICK:
        if item["kind"] == "choice":
            opts = [
                o
                for o in item["options"]
                if not o["args"] or all(a.startswith("-") is False or a in known for a in o["args"])
            ]
            if len(opts) < 2:
                continue
            quick.append({**item, "options": opts})
        elif all(a in known for a in item["args"]):
            quick.append(item)
    return {
        "ok": True,
        "name": name,
        "source": str(src) if src else "",
        "has_cli_args": bool(flags),
        "flags": flags,
        "groups": GROUP_ORDER,
        "presets": [{**p, "mine": False} for p in _presets(known)],
        # 使用者自己存的那一套，跟内置分开返回：界面上两者永远分区显示，
        # 免得下次又分不清「这条是谁写的、能不能改」
        "my_presets": launchpresets.list_all(ROOT),
        "quick": quick,
        "reserved": sorted(RESERVED),
        "current": read_launch(toml_path) if toml_path.exists() else {"args": [], "env": {}, "broken": False},
    }