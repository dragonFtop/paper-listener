"""统一日志：print 输出同时写入日志文件，带时间戳与级别标签。

不引入额外依赖：进程内既有的 print（含各数据源的失败信息）都会落盘，
含「失败/错误/异常/Traceback」的行标为 ERROR，其余为 INFO。
超过 5MB 时在下次启动时轮转为 app.log.1。
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

_MAX_BYTES = 5 * 1024 * 1024
_ERROR_WORDS = ("失败", "错误", "异常", "Traceback", "[ERROR]")


class _Tee:
    """把写向控制台的文本按行同时追加到日志文件。"""

    def __init__(self, stream, path: Path):
        self._stream = stream
        self._path = path
        self._buf = ""

    def write(self, text: str) -> int:
        try:
            self._stream.write(text)
        except Exception:  # noqa: BLE001 - 控制台编码异常不应影响主流程
            pass
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._emit(line)
        return len(text)

    def flush(self) -> None:
        try:
            self._stream.flush()
        except Exception:  # noqa: BLE001
            pass

    def _emit(self, line: str) -> None:
        level = "ERROR" if any(w in line for w in _ERROR_WORDS) else "INFO"
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            with self._path.open("a", encoding="utf-8") as f:
                f.write(f"{stamp} [{level}] {line}\n")
        except OSError:
            pass

    # 兼容 sys.stdout 的常见属性/方法
    @property
    def encoding(self):
        return getattr(self._stream, "encoding", "utf-8")

    def reconfigure(self, **kwargs) -> None:
        if hasattr(self._stream, "reconfigure"):
            self._stream.reconfigure(**kwargs)

    def isatty(self) -> bool:
        return False


def setup(path: str = "logs/app.log") -> None:
    """安装日志分流；重复调用无副作用。"""
    if getattr(sys.stdout, "_paper_logger", False):
        return
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and p.stat().st_size > _MAX_BYTES:
            p.replace(p.with_name(p.name + ".1"))
    except OSError:
        return

    out = _Tee(sys.stdout, p)
    err = _Tee(sys.stderr, p)
    out._paper_logger = True  # type: ignore[attr-defined]
    err._paper_logger = True  # type: ignore[attr-defined]
    sys.stdout = out
    sys.stderr = err


def log_error(message: str, exc: BaseException | None = None) -> None:
    """记录一条错误（同时输出到控制台与日志文件）。"""
    detail = f"：{exc}" if exc else ""
    print(f"[ERROR] {message}{detail}", file=sys.stderr)