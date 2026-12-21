"""PigHoush Farm · 命令行入口（ops 层，不含 UI）。

用法：
  python app/cli.py scan        --package "G:\\..."
  python app/cli.py propose     --package "G:\\..." --name "音乐-ACE-Step"
  python app/cli.py materialize --name "音乐-ACE-Step" --package "G:\\..."
  python app/cli.py start       --name "音乐-ACE-Step"
  python app/cli.py status      --name "音乐-ACE-Step"
  python app/cli.py stop        --name "音乐-ACE-Step"
  python app/cli.py list
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ops import assets, engine, launch, linkpool, materialize, nodedeps, overlay, paths, profile, relink, scan  # noqa: E402


def cmd_relink(_args: argparse.Namespace) -> int:
    """整包搬到别的盘/别的机器后，把 junction 重新接到当前盘上的池子。"""
    cfg = paths.load_config()
    dirs = paths.data_dirs(cfg)
    for line in relink.relink_all(cfg, dirs):
        print(line)
    return 0


def _scan_guard(pkg: Path) -> None:
    if not pkg.is_dir():
        raise SystemExit(f"包路径不存在：{pkg}")
    if not (pkg / "ComfyUI").is_dir():
        raise SystemExit(f"不是整合包（缺 ComfyUI 目录）：{pkg}")


def _rescan(pkg: Path, fast: bool = False) -> dict:
    _scan_guard(pkg)
    return scan.scan_package(pkg, fast=fast)


def cmd_scan(args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    pkg = Path(args.package)
    data = _rescan(pkg)
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"扫描结果 -> {out}")
    else:
        print(text)
    paths.log(
        cfg,
        f"scan {pkg.name}: python={data['python'].get('version')} "
        f"torch={data['dists'].get('torch')} nodes={len(data['nodes'])} "
        f"models={data['models']['count']} ({data['models']['bytes'] / 1073741824:.1f} GB)",
    )
    return 0


def cmd_propose(args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    dirs = paths.ensure_dirs(cfg)
    data = _rescan(Path(args.package), fast=getattr(args, "fast", False))
    port = profile.next_port(cfg, dirs["profiles"])
    toml_path = profile.write_profile(dirs["profiles"], args.name, data, port, cfg)
    print(f"清单 -> {toml_path}")
    for row in profile.preflight(data, cfg):
        mark = {"ok": "  ", "warn": "! ", "block": "x "}[row["level"]]
        print(f"{mark}{row['item']:<14} {row['detail']}")
    paths.log(cfg, f"propose {args.name} -> {toml_path} (engine={profile.engine_id(data)}, port={port})")
    return 0


def cmd_materialize(args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    dirs = paths.ensure_dirs(cfg)
    data = _rescan(Path(args.package), fast=getattr(args, "fast", False))
    cfg["_engine_id"] = profile.engine_id(data)
    cfg["_sharing"] = profile.classify_nodes(data["nodes"])
    result = materialize.materialize(cfg, dirs, args.name, data)
    for line in result["report"]:
        print(line)
    paths.log(cfg, f"materialize {args.name}: engine={cfg['_engine_id']} worktree={result['worktree']}")
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    return launch.start(cfg, paths.ensure_dirs(cfg), args.name)


def cmd_stop(args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    grace = 0.0 if getattr(args, "now", False) else 3.0
    return launch.stop(cfg, paths.ensure_dirs(cfg), args.name, grace_sec=grace)


def cmd_status(args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    return launch.status(cfg, paths.ensure_dirs(cfg), args.name)


def cmd_nodedeps_rollback(args: argparse.Namespace) -> int:
    """回到上一次装依赖之前。只删那次新增的包，被顶过版本的还原不了。"""
    cfg = paths.load_config()
    dry = getattr(args, "dry_run", False)
    res = nodedeps.rollback(cfg, paths.ensure_dirs(cfg), args.name, dry_run=dry)
    head = f"{'将删' if dry else '已删'} {len(res['removed'])} 个包（节点：{res['node'] or '未知'}）"
    if res.get("msg"):
        print(res["msg"])
    else:
        print(head)
    for p in res["removed"]:
        print(f"  - {p}")
    for k in res["kept"]:
        print(f"  保留 {k}")
    if res["changed"]:
        print("  被顶过版本（还原不了，需要的话按原版本重装）：")
        for k, v in res["changed"].items():
            print(f"    {k}: {v[0]} -> {v[1]}")
    return 0


def cmd_dedupe(args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    dirs = paths.ensure_dirs(cfg)
    if args.package:
        pkg = Path(args.package)
    else:
        pkg = assets.source_package(dirs["profiles"] / args.name / "profile.toml")
    roots = assets.model_roots(pkg, dirs)
    if not roots:
        raise SystemExit(f"没有可扫的模型目录：{pkg}")
    min_bytes = int(args.min_mb * 1024 * 1024)
    for root in roots:
        rep = assets.find_duplicates(root, min_bytes=min_bytes)
        print(f"\n== {rep['models_root']}")
        print(
            f"   大文件 {rep['scanned_files']} 个，同内容重复 {rep['duplicate_groups']} 组，"
            f"可省 {rep['waste_bytes'] / 1073741824:.2f} GB"
        )
        for g in rep["groups"][:12]:
            print(f"   {g['bytes'] / 1073741824:6.2f} GB  x{len(g['paths'])}  fp={g['fingerprint']}")
            for rel in g["paths"]:
                print(f"        {rel}")
        if args.json:
            out = Path(args.json)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"   报告 -> {out}")
        paths.log(
            cfg,
            f"dedupe {root}: files={rep['scanned_files']} groups={rep['duplicate_groups']} "
            f"waste={rep['waste_bytes'] / 1073741824:.2f}GB",
        )
    return 0


def cmd_linkpool(args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    dirs = paths.ensure_dirs(cfg)
    lib = Path(dirs["assets"])
    profile_dir = dirs["profiles"] / args.name
    if not (profile_dir / "profile.toml").exists():
        raise SystemExit(f"没有这个环境的清单：{profile_dir / 'profile.toml'}")

    if args.undo:
        for line in linkpool.undo(profile_dir)["report"]:
            print(line)
        paths.log(cfg, f"linkpool undo {args.name}")
        return 0

    pkg = assets.source_package(profile_dir / "profile.toml")
    models_root = pkg / "ComfyUI" / "models"
    min_bytes = int(args.min_mb * 1024 * 1024)

    if not args.apply:
        p = linkpool.plan(models_root, lib, min_bytes)
        print(f"来源 {p['models_root']}")
        print(f"库   {p['lib_root']}")
        print(
            f"重复组 {len(p['groups'])} 个；需入库 {p['copy_bytes'] / 1073741824:.2f} GB；"
            f"逻辑体积 {p['logical_bytes'] / 1073741824:.2f} GB；"
            f"省 {p['saved_bytes'] / 1073741824:.2f} GB；可用 {p['free_bytes'] / 1073741824:.0f} GB"
        )
        for g in p["groups"]:
            print(f"   {g['bytes'] / 1073741824:6.2f} GB  fp={g['fingerprint']}  canonical={g['canonical']}")
            for rel in g["others"]:
                print(f"        链接 {rel}")
        print("\n这是预览。加 --apply 才真正复制/建链。")
        paths.log(cfg, f"linkpool plan {args.name}: groups={len(p['groups'])} copy={p['copy_bytes']}")
        return 0

    res = linkpool.adopt(models_root, lib, profile_dir, min_bytes)
    for line in res["report"]:
        print(line)
    v = linkpool.verify(lib)
    print(
        f"\n库内校验：{v['files']} 个文件，逻辑 {v['logical_bytes'] / 1073741824:.2f} GB，"
        f"实际 {v['physical_bytes'] / 1073741824:.2f} GB，其中带链接的 {v['linked_files']} 个"
    )
    paths.log(cfg, f"linkpool apply {args.name}: files={v['files']} phys={v['physical_bytes']}")
    return 0


def cmd_engines(_args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    dirs = paths.data_dirs(cfg)
    rows = engine.listing(dirs)
    if not rows:
        print("引擎池是空的")
        return 0
    print(f"{'引擎':<26}{'来源':<8}{'python':<10}{'torch':<18}{'cuda':<8}{'体积':>8}  exe")
    for r in rows:
        src = "借用" if r["borrowed"] else "自建"
        print(
            f"{r['id']:<26}{src:<8}{str(r['python']):<10}{str(r['torch']):<18}"
            f"{str(r['cuda']):<8}{r['size_gb']:>7.2f}G  {'OK' if r['exe_ok'] else '缺失'}"
        )
    return 0


def cmd_engine_build(args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    dirs = paths.ensure_dirs(cfg)
    req = Path(args.requirements) if args.requirements else None
    if req is None:
        snaps = sorted((dirs["sources"] / "wt").glob("*/requirements.txt"))
        if snaps:
            req = snaps[-1]
    t0 = __import__("time").time()
    staging = engine.build(
        cfg,
        dirs,
        eng_id=args.id,
        python_version=args.python,
        torch_version=args.torch,
        torchvision_version=args.torchvision,
        torchaudio_version=args.torchaudio,
        torch_index=args.index,
        requirements_from=req,
        extra=(args.extra.split(",") if args.extra else None),
        torch_wheels=(Path(args.torch_wheels) if getattr(args, "torch_wheels", None) else (Path(cfg["runtime"]["torch_wheels"]) if cfg.get("runtime", {}).get("torch_wheels") else None)),
    )
    print(f"\nstaging -> {staging}（{engine.size_gb(staging):.2f} GB，用时 {( __import__('time').time()-t0)/60:.1f} 分钟）")
    print("验收：python app/cli.py engine-verify --id " + args.id + " --staging")
    paths.log(cfg, f"engine build {args.id}: py={args.python} torch={args.torch} at {staging}")
    return 0


def cmd_engine_verify(args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    dirs = paths.data_dirs(cfg)
    root = (dirs["engines"] / f".build-{args.id}") if args.staging else (dirs["engines"] / args.id)
    pyexe = root / "python" / "python.exe"
    if not pyexe.exists():
        raise SystemExit(f"找不到解释器：{pyexe}")
    facts = engine.probe(pyexe)
    print(f"引擎 {args.id}（{'staging' if args.staging else '正式'}）{root}")
    for k in ("python", "torch", "torchvision", "torchaudio", "cuda", "packages"):
        print(f"   {k:<12} {facts.get(k)}")
    if args.cuda:
        # 只有显式加 --cuda 才碰显卡：会初始化 CUDA 上下文，占几百 MB
        code = "import torch;print('cuda_available=',torch.cuda.is_available(),'devices=',torch.cuda.device_count())"
        import subprocess

        out = subprocess.run([str(pyexe), "-c", code], capture_output=True, text=True, encoding="utf-8", errors="replace")
        print("   " + (out.stdout or out.stderr).strip())
    print(f"   体积        {engine.size_gb(root):.2f} GB")
    return 0


def cmd_engine_activate(args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    dirs = paths.ensure_dirs(cfg)
    meta = engine.activate(cfg, dirs, args.id)
    print(f"已切换：{meta['id']} -> {meta['exe']}")
    print(f"   python {meta.get('python')} / torch {meta.get('torch')} / cuda {meta.get('cuda')}")
    if meta.get("replaced"):
        print(f"   旧引擎留作回退：{meta['replaced']}")
    paths.log(cfg, f"engine activate {args.id} (replaced={meta.get('replaced')})")
    return 0


def _profile_runtime(dirs: dict, name: str, engine_py: str | None = None) -> tuple[Path, Path]:
    """从清单取「源包 python」和「引擎 python」两个解释器，overlay 要靠它们对比。

    engine_py 可显式指定：引擎池换过位之后，要能拿「准备切上去的那个引擎」来算差异，
    而不是拿当前占位的那一个（否则差异永远是 0，overlay 白算）。
    """
    toml = dirs["profiles"] / name / "profile.toml"
    if not toml.exists():
        raise SystemExit(f"环境不存在：{toml}")
    head = launch._read_toml_head(toml)
    src = Path(head.get("source_package") or head.get("package") or "")
    if not src or not (src / "python" / "python.exe").exists():
        raise SystemExit(f"清单里的来源包缺 python：{src}")
    if engine_py:
        eng = Path(engine_py)
    else:
        eng = dirs["engines"] / head.get("engine", "") / "python" / "python.exe"
    if not eng.exists():
        raise SystemExit(f"引擎里的 python 不存在：{eng}")
    return src / "python" / "python.exe", eng


def cmd_overlay_plan(args: argparse.Namespace) -> int:
    dirs = paths.data_dirs(paths.load_config())
    src_py, eng_py = _profile_runtime(dirs, args.name, args.engine_py)
    p = overlay.plan(src_py, eng_py)
    print(f"源包 {p['source_count']} 包（{src_py.parent}）")
    print(f"引擎 {p['engine_count']} 包（{eng_py.parent}）")
    print(f"环境要补 {len(p['missing'])} 个；版本漂移 {len(p['drift'])} 个")
    for row in p["missing"]:
        print(f"   + {row['name']:<30} {row['version']}")
    for row in p["drift"]:
        print(f"   ~ {row['name']:<30} 源 {row['source']} / 引擎 {row['engine']}")
    return 0


def cmd_overlay_build(args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    dirs = paths.ensure_dirs(cfg)
    src_py, eng_py = _profile_runtime(dirs, args.name, args.engine_py)
    overlay.build(cfg, dirs, args.name, src_py, eng_py, dry_run=args.dry_run)
    return 0


def cmd_overlay_verify(args: argparse.Namespace) -> int:
    dirs = paths.data_dirs(paths.load_config())
    _src_py, eng_py = _profile_runtime(dirs, args.name, args.engine_py)
    mods = [m.strip() for m in args.mods.split(",") if m.strip()]
    res = overlay.verify(dirs["profiles"] / args.name, eng_py, mods)
    for k, v in res.items():
        mark = "OK  " if str(v).startswith("OK") else "FAIL"
        print(f"{mark} {k:<16} {v}")
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    cfg = paths.load_config()
    dirs = paths.data_dirs(cfg)
    pdir = dirs["profiles"]
    if not pdir.is_dir():
        print("还没有任何 profile")
        return 0
    for toml in sorted(pdir.glob("*/profile.toml")):
        head = launch._read_toml_head(toml)
        run = toml.parent / "state" / "run.json"
        state = "运行中" if run.exists() else ("已物化" if head.get("materialized") == "true" else "仅清单")
        print(
            f"{head.get('name', toml.parent.name):<22} "
            f"engine={head.get('engine', ''):<24} "
            f"port={head.get('port', ''):<5} {state}"
        )
    return 0


def main() -> int:
    paths.console_safe()  # 非中文 locale 的控制台（英文 Windows 是 cp1252）打中文会抛 UnicodeEncodeError
    ap = argparse.ArgumentParser(prog="farm", description="PigHoush Farm ops")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("scan", help="只读扫描一个整合包")
    p1.add_argument("--package", required=True)
    p1.add_argument("--json", help="把完整扫描结果写到指定文件")
    p1.set_defaults(func=cmd_scan)

    p2 = sub.add_parser("propose", help="扫描并生成 profile.toml（不物化）")
    p2.add_argument("--package", required=True)
    p2.add_argument("--name", required=True, help="环境名，用作 profiles\\<name>")
    p2.add_argument("--fast", action="store_true", help="跳过体积统计（大包快出清单；判定字段一个不少）")
    p2.set_defaults(func=cmd_propose)

    p3 = sub.add_parser("materialize", help="按清单物化 base（junction + extra_model_paths）")
    p3.add_argument("--name", required=True)
    p3.add_argument("--package", required=True, help="源整合包，用于取源码快照与模型库位置")
    p3.add_argument("--fast", action="store_true", help="跳过体积统计（大包快物化；判据不受影响）")
    p3.set_defaults(func=cmd_materialize)

    p4 = sub.add_parser("start", help="按清单启动")
    p4.add_argument("--name", required=True)
    p4.set_defaults(func=cmd_start)

    p5 = sub.add_parser("stop", help="停止（默认先清队列再杀，--now 直接杀）")
    p5.add_argument("--name", required=True)
    p5.add_argument(
        "--now",
        action="store_true",
        help="跳过「清队列 + 中断」那 3 秒，直接 taskkill",
    )
    p5.set_defaults(func=cmd_stop)

    p6 = sub.add_parser("status", help="进程与端口状态")
    p6.add_argument("--name", required=True)
    p6.set_defaults(func=cmd_status)

    p6b = sub.add_parser("nodedeps-rollback", help="回到上一次装依赖之前（只删那次新增的包）")
    p6b.add_argument("--name", required=True)
    p6b.add_argument("--dry-run", action="store_true", help="只列会删什么，不动文件")
    p6b.set_defaults(func=cmd_nodedeps_rollback)

    p7 = sub.add_parser("dedupe", help="侦察模型库内同内容多路径（只读，不动文件）")
    p7.add_argument("--name", help="按已生成的清单取来源包")
    p7.add_argument("--package", help="直接指定整合包（免清单）")
    p7.add_argument("--min-mb", type=float, default=10.0, help="只统计大于该体积的文件")
    p7.add_argument("--json", help="把完整报告写到指定文件")
    p7.set_defaults(func=cmd_dedupe)

    p8 = sub.add_parser("linkpool", help="把同内容多路径收进资产库，库内 hardlink 摊平（可撤销）")
    p8.add_argument("--name", required=True, help="环境名，取它的清单与事务日志")
    p8.add_argument("--min-mb", type=float, default=10.0)
    p8.add_argument("--apply", action="store_true", help="真正执行；不加只预览")
    p8.add_argument("--undo", action="store_true", help="按事务日志撤销")
    p8.set_defaults(func=cmd_linkpool)

    p9 = sub.add_parser("list", help="列出已有环境")
    p9.set_defaults(func=cmd_list)

    e1 = sub.add_parser("engines", help="列出引擎池（自建 / 借用）")
    e1.set_defaults(func=cmd_engines)

    e2 = sub.add_parser("engine-build", help="用 uv 自建引擎（装到 .build-<id>，不动正式目录）")
    e2.add_argument("--id", required=True, help="引擎 id，如 py313-torch2.13-cu130")
    e2.add_argument("--python", default="3.13", help="CPython 版本，如 3.13 / 3.12.10")
    e2.add_argument("--torch", required=True, help="如 2.13.0+cu130")
    e2.add_argument("--torchvision", required=True)
    e2.add_argument("--torchaudio", required=True)
    e2.add_argument("--index", default="https://download.pytorch.org/whl/cu130", help="pytorch 专用索引")
    e2.add_argument("--requirements", help="ComfyUI requirements.txt；缺省取 sources\\wt 最新快照")
    e2.add_argument("--extra", help="额外依赖，逗号分隔")
    e2.add_argument("--torch-wheels", dest="torch_wheels", help="本地轮子目录：给了就 --no-index 离线装 torch 栈")
    e2.set_defaults(func=cmd_engine_build)

    e3 = sub.add_parser("engine-verify", help="问解释器要事实（版本/包数/体积），不占显存")
    e3.add_argument("--id", required=True)
    e3.add_argument("--staging", action="store_true", help="验 .build-<id> 而不是正式目录")
    e3.add_argument("--cuda", action="store_true", help="额外测 CUDA 可用性（会初始化上下文）")
    e3.set_defaults(func=cmd_engine_verify)

    e4 = sub.add_parser("engine-activate", help="把 staging 换到正式位置，旧引擎改名留作回退")
    e4.add_argument("--id", required=True)
    e4.set_defaults(func=cmd_engine_activate)

    o1 = sub.add_parser("overlay-plan", help="对比来源包与引擎的包差（只读）")
    o1.add_argument("--name", required=True)
    o1.add_argument("--engine-py", help="指定要对比的引擎解释器（缺省按清单里的 engine）")
    o1.set_defaults(func=cmd_overlay_plan)

    o2 = sub.add_parser("overlay-build", help="把环境专属依赖装进 profiles\\<名>\\deps")
    o2.add_argument("--name", required=True)
    o2.add_argument("--engine-py", help="指定要对比的引擎解释器")
    o2.add_argument("--dry-run", action="store_true", help="只列清单不装")
    o2.set_defaults(func=cmd_overlay_build)

    o3 = sub.add_parser("overlay-verify", help="用 overlay 的 PYTHONPATH 做 import 冒烟")
    o3.add_argument("--name", required=True)
    o3.add_argument("--engine-py", help="指定引擎解释器")
    o3.add_argument("--mods", default="torch,sageattention,triton,numpy", help="逗号分隔的模块名")
    o3.set_defaults(func=cmd_overlay_verify)

    rl = sub.add_parser("relink", help="整包搬到别的盘/机器后，重挂引擎与节点的 junction")
    rl.set_defaults(func=cmd_relink)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())