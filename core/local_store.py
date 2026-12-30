"""主进程内串行化本地读改写。网络请求不持锁。"""
from functools import wraps
import json
import os
from pathlib import Path
import tempfile


def serialized(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.write_lock:
            return method(self, *args, **kwargs)
    return locked


def write_json(path, data):
    """在目标目录写完并关闭后替换，失败时只清理本次临时文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile("w", encoding="utf8", dir=path.parent, delete=False)
    try:
        with tmp:
            json.dump(data, tmp, ensure_ascii=False)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
