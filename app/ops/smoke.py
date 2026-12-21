"""环境体检：这个 profile 的 custom node 到底有没有全 import 起来。

判据来自 ComfyUI 自己的启动日志（app/ops/comfylog.py），不另起子进程模拟。
原先那套「子进程把 34 个包逐个 exec_module」实测不可用：同一个解释器顺序加载
与 ComfyUI 真实启动不等价（PromptServer.instance 未建、sys.path[0] 把 Farm 的
app\\ops 带进去撞 profile.py、节点间 sys.modules 互相污染），34 个报 26~31 个失败，
而真实启动只 6 个。误报比不报更坏，所以只认日志。

代价是「必须先启动过一次」——这正好符合用法：环境启动过才需要体检。
"""
from __future__ import annotations

import json

from . import comfylog, paths


def state_file(dirs: dict, name: str):
    return comfylog.state_file(dirs, name)


def check(cfg: dict, dirs: dict, name: str) -> dict:
    """读该环境最近一次启动日志、解析、落盘。失败不抛，返回 ok=None + msg。"""
    prof = dirs["profiles"] / name
    if name and not prof.is_dir():
        return {"ok": None, "msg": f"没有这个环境：{name}"}
    doc = comfylog.check(dirs, name)
    if doc.get("ok") is None:
        return doc
    try:
        comfylog.write_state(dirs, name, doc)
    except OSError as exc:
        paths.log(cfg, f"importcheck {name}: 落盘失败 {exc}")
    paths.log(cfg, f"importcheck {name}: {comfylog.summary(doc)}")
    return doc


def last(dirs: dict, name: str) -> dict | None:
    p = state_file(dirs, name)
    if not p.is_file():
        return None
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # 老版本的坏档：partial（日志里没有导入总结）却存成了 ok=True + total=None，
    # 界面上就是「None 个节点全部 import 成功」。这种档当它不存在，让调用方按日志重算。
    if doc.get("ok") is True and doc.get("total") is None:
        return None
    # 缓存里的 msg 是按当时逻辑写的，逻辑一改就过时；读出来时按当前规则重拼
    doc["msg"] = comfylog.message(doc)
    return doc


def summary(doc: dict | None) -> str:
    return comfylog.summary(doc)


def main(argv: list[str] | None = None) -> int:
    import sys

    argv = argv or sys.argv[1:]
    if not argv:
        print("用法: python -m app.ops.smoke <环境名>")
        return 2
    cfg = paths.load_config()
    dirs = paths.data_dirs(cfg)
    doc = check(cfg, dirs, argv[0])
    print(json.dumps({k: doc.get(k) for k in
                      ("ok", "total", "failed_count", "msg", "at", "log")},
                     ensure_ascii=False))
    for f in doc.get("failed") or []:
        print(f"  ✗ {f['node']}  [{f.get('kind')}]  {f.get('reason') or '(日志未记原因)'}")
    return 0 if doc.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())