"""serve 进程的生死记录：启动一条、心跳一个文件、退出一条。

为什么需要这个文件：Farm 的界面全是内存态，进程被谁带走就什么都不留。真实遇到过
一次——`farm.log` 停在最后一次操作、Windows 事件日志没有崩溃项、端口直接不通，
完全符合「被正常终止」的样子，但没人知道是谁。查了两小时只能猜。

这里补三样东西：

1. **boot**：谁拉起来的（父进程 pid + exe）、命令行、cwd，以及**本进程在不在
   Windows 作业对象里**。作业对象正是「父进程一退出，子进程被一起带走」的机制
   （没有 JobObject 的 TerminateProcess 是 Task Scheduler、某些 CI/沙箱、部分
   启动器回收子进程的默认做法），这一项能直接把「是不是被启动它的那个宿主收走的」
   从猜测变成一列事实。
2. **心跳**：每 30 s 重写 `services/serve.json` 的 `last_beat`。进程真死掉后能看出
   死在哪个时间窗，而不是只有「最后一次操作」这一个点。心跳写文件而不是写日志，
   是为了不让 farm.log 一天多出一千多行。
3. **对账**：下次启动时读上一条记录，没有 `clean` 标记就在 farm.log 明写一行
   「上次没有退出来」，把「不知道怎么就没了」变成一条可查的记录。

**边界**：`taskkill /F`、任务管理器结束进程、作业对象回收都是 TerminateProcess，
不会给进程任何执行机会——atexit 与信号处理都不会跑。所以这套东西不承诺「一定
能记到退出」，它承诺的是「下一次启动时一定知道上一次没好好退」。
Windows 特有的调用全用 ctypes，拿不到就退回空值：记录失败绝不能把服务拖死。
"""
from __future__ import annotations

import atexit
import json
import os
import signal
import sys
import threading
from datetime import datetime

INTERVAL = 30.0  # 心跳间隔（秒）。比这更密，除了让文件变更通知变吵没有别的好处

_SIG_NAMES = {
    getattr(signal, "SIGINT", None): "SIGINT",
    getattr(signal, "SIGTERM", None): "SIGTERM",
    getattr(signal, "SIGBREAK", None): "SIGBREAK",
    getattr(signal, "SIGHUP", None): "SIGHUP",
}


def _now() -> str:
    return f"{datetime.now():%Y-%m-%d %H:%M:%S}"


def _win_api():
    """kernel32 句柄；非 Windows 或加载失败返回 None。"""
    if os.name != "nt":
        return None
    try:
        import ctypes

        return ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception:  # noqa: BLE001 — 拿不到就当没有，别为了记录把服务搞挂
        return None


def _proc_exe(pid: int) -> str:
    """另一个进程的完整 exe 路径；没权限/已退出返回空串。"""
    if not pid:
        return ""
    k32 = _win_api()
    if k32 is None:
        try:
            return os.readlink(f"/proc/{pid}/exe")  # Linux：顺手支持，方便远程排查
        except Exception:  # noqa: BLE001
            return ""
    try:
        import ctypes
        from ctypes import wintypes

        k32.OpenProcess.restype = wintypes.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        ]
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return buf.value
            return ""
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return ""


def _proc_alive(pid: int) -> bool:
    if not pid:
        return False
    if os.name != "nt":
        try:
            os.kill(int(pid), 0)
            return True
        except Exception:  # noqa: BLE001
            return False
    k32 = _win_api()
    if k32 is None:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        k32.OpenProcess.restype = wintypes.HANDLE
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        h = k32.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
        if not h:
            return False
        try:
            return k32.WaitForSingleObject(h, 0) == 258  # WAIT_TIMEOUT
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return False


def _in_job() -> bool | None:
    """本进程是否在某个 Windows 作业对象里；判定不了返回 None。

    在作业里就意味着「这个作业被关闭时，本进程会被一起 TerminateProcess」——
    这是「父进程退出后子进程凭空消失」最常见的机制。
    """
    k32 = _win_api()
    if k32 is None:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.IsProcessInJob.argtypes = [
            wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL),
        ]
        flag = wintypes.BOOL()
        ok = k32.IsProcessInJob(k32.GetCurrentProcess(), None, ctypes.byref(flag))
        return bool(flag.value) if ok else None
    except Exception:  # noqa: BLE001
        return None


def _yn(v: bool | None) -> str:
    return "?" if v is None else ("Y" if v else "N")


class Watchdog:
    """一个进程一条记录 + 一个心跳线程。同进程内 start() 只该调一次。"""

    def __init__(self, cfg: dict, dirs: dict) -> None:
        self.cfg = cfg
        self.path = dirs["services"] / "serve.json"
        self.doc: dict = {}
        self._stop = threading.Event()
        self._done = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    # ---- 落盘 -------------------------------------------------------------
    def _write(self) -> None:
        """先写临时文件再替换：读的人永远看不到写了一半的 JSON。"""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.doc, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception:  # noqa: BLE001
            pass

    def _log(self, msg: str) -> None:
        try:
            from . import paths as _paths

            _paths.log(self.cfg, msg)
        except Exception:  # noqa: BLE001
            pass

    # ---- 对账 -------------------------------------------------------------
    def _reconcile(self) -> None:
        """上一条记录没写 clean → 上一次是被强杀的，把已知信息全摆出来。"""
        try:
            prev = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — 没有/坏了都算「没记录」
            return
        if not isinstance(prev, dict) or prev.get("clean"):
            return
        pid = int(prev.get("pid") or 0)
        alive = _proc_alive(pid)
        self._log(
            "serve 上次没有退出来：pid=%s 启动 %s 最后心跳 %s 父进程 %s(%s) 作业=%s%s"
            % (
                pid or "?",
                prev.get("started") or "?",
                prev.get("last_beat") or "?",
                prev.get("parent_exe") or "?",
                prev.get("ppid") or "?",
                _yn(prev.get("in_job")),
                "（它还活着，可能是另一个实例在跑）" if alive else "（进程已不在）",
            )
        )

    # ---- 生命周期 ---------------------------------------------------------
    def start(self, version: str = "") -> None:
        try:
            self._reconcile()
            ppid = os.getppid()
            now = _now()
            self.doc = {
                "pid": os.getpid(),
                "exe": sys.executable,
                "ppid": ppid,
                "parent_exe": _proc_exe(ppid),
                "argv": list(sys.argv),
                "cwd": os.getcwd(),
                "version": version,
                "started": now,
                "last_beat": now,
                "beats": 0,
                "in_job": _in_job(),
                "clean": False,
            }
            self._write()
            self._log(
                "serve boot pid=%d ppid=%d parent=%s job=%s version=%s"
                % (os.getpid(), ppid, (self.doc["parent_exe"] or "?"), _yn(self.doc["in_job"]), version or "?")
            )
            self._thread = threading.Thread(target=self._loop, name="serve-heartbeat", daemon=True)
            self._thread.start()
            atexit.register(self.bye, "进程退出")
        except Exception:  # noqa: BLE001
            pass

    def _loop(self) -> None:
        while not self._stop.wait(INTERVAL):
            self.beat()

    def beat(self) -> None:
        with self._lock:
            if self._done or not self.doc:
                return
            self.doc["last_beat"] = _now()
            self.doc["beats"] = int(self.doc.get("beats") or 0) + 1
            self._write()

    def bye(self, reason: str) -> None:
        with self._lock:
            if self._done or not self.doc:
                return
            self._done = True
        self._stop.set()
        try:
            self.doc["clean"] = True
            self.doc["stopped"] = _now()
            self.doc["reason"] = reason
            self._write()
            started = self.doc.get("started") or ""
            self._log("serve bye pid=%d reason=%s 启动 %s" % (os.getpid(), reason, started))
        except Exception:  # noqa: BLE001
            pass


def install(cfg: dict, dirs: dict, version: str = "") -> Watchdog:
    """起记录 + 挂信号处理。返回 Watchdog，调用方退出时该走 wd.bye(...)。"""
    wd = Watchdog(cfg, dirs)
    wd.start(version=version)

    def _on_signal(signum, _frame):
        wd.bye("信号 %s" % (_SIG_NAMES.get(signum) or signum))
        # 交给主线程把 serve_forever 收干净；这里只负责留痕，不直接 os._exit
        raise SystemExit(0)

    for name in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError, RuntimeError):
            pass
    return wd


def _main(argv: list[str]) -> int:
    """`python app/ops/watchdog.py --injob` → 打 Y / N / ?。

    给启动脚本问「我这个 shell 在不在作业对象里」用。放在这里而不是在 .ps1 里
    内联一段 ctypes，是为了只有一处判定逻辑：内联版曾因为没设 argtypes，把
    GetCurrentProcess() 的伪句柄按 32 位传，直接 OverflowError。
    """
    if "--injob" in argv:
        print(_yn(_in_job()))
        return 0
    print("用法：watchdog.py --injob", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))