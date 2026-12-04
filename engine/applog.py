"""把 print 输出同时写入 logs/app.log

无 GUI 的 NAS / 服务器上也能事后查看执行记录。
按 10MB 轮转，保留 5 份；不改变原有控制台输出。
"""

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
LOG_FILE = LOG_DIR / "app.log"

_installed = False


class _Tee:
    """把写入同时转给原控制台和日志文件（按行缓存）"""

    def __init__(self, stream, logger):
        self._stream = stream
        self._logger = logger
        self._buf = ""

    def write(self, data):
        if not isinstance(data, str):
            data = str(data)
        if self._stream is not None:
            try:
                self._stream.write(data)
                self._stream.flush()
            except Exception:
                pass
        self._buf += data
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                self._logger.info(line.rstrip())
        return len(data)

    def flush(self):
        if self._stream is not None:
            try:
                self._stream.flush()
            except Exception:
                pass
        if self._buf.strip():
            self._logger.info(self._buf.rstrip())
            self._buf = ""

    def isatty(self):
        return False

    @property
    def encoding(self):
        return "utf-8"

    def fileno(self):
        if self._stream is not None:
            return self._stream.fileno()
        raise OSError("no fileno")


def install() -> None:
    """启用日志落盘；重复调用只生效一次"""
    global _installed
    if _installed or isinstance(sys.stdout, _Tee):
        _installed = True
        return

    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        return

    logger = logging.getLogger("workingagent.applog")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = RotatingFileHandler(
            LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=5,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(handler)

    sys.stdout = _Tee(sys.__stdout__, logger)
    sys.stderr = _Tee(sys.__stderr__, logger)
    _installed = True


def tail(lines: int = 200, keyword: str = "") -> str:
    """读取日志最后若干行，可按关键词过滤"""
    try:
        text = LOG_FILE.read_text(encoding="utf-8", errors="ignore")
    except FileNotFoundError:
        return ""
    except Exception as e:
        return f"[读取日志失败] {e}"

    rows = text.splitlines()
    if keyword:
        k = keyword.lower()
        rows = [r for r in rows if k in r.lower()]
    try:
        n = max(1, min(int(lines), 1000))
    except Exception:
        n = 200
    if not rows:
        return ""
    return "\n".join(rows[-n:])
