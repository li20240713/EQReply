"""主进程内串行化本地读改写（支持 #18 静态加密与防降级校验）。网络请求不持锁。"""
from functools import wraps
import json
import os
from pathlib import Path
import tempfile

if __package__:
    from . import archive_crypto
else:
    import archive_crypto


def serialized(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.write_lock:
            return method(self, *args, **kwargs)
    return locked


def read_json(path, *, encoding="utf-8-sig"):
    """读取本地 JSON；处于加密库或检测到密文信封时强制走加密校验，绝不降级当明文。"""
    target = Path(path)
    vault = archive_crypto.resolve_vault_for_path(target)
    if vault is not None:
        return vault.read_encrypted_json(target)
    raw = target.read_bytes()
    if archive_crypto.is_encrypted_envelope(raw):
        raise archive_crypto.VaultLockedError(
            "检测到已加密的存档文件，但本地密钥库缺失或未解锁，已拒绝读取或覆盖。"
        )
    try:
        return json.loads(raw.decode(encoding))
    except RecursionError as exc:
        raise ValueError("文件嵌套过深") from exc


def write_json(path, data):
    """在目标目录写完、落盘同步并关闭后替换，失败时只清理本次临时文件。

    若目标目录处于加密模式，先在内存中序列化并加密，仅将密文写入临时文件；
    绝不在锁库或已有密文文件上静默降级写明文。
    """
    target = Path(path)
    vault = archive_crypto.resolve_vault_for_path(target)
    if vault is not None:
        vault.write_encrypted_json(target, data)
        return
    if target.is_file():
        try:
            existing = target.read_bytes()
        except OSError:
            existing = b""
        if archive_crypto.is_encrypted_envelope(existing):
            raise archive_crypto.PlaintextDowngradeError(
                "目标文件已是加密密文，在未解锁加密库的情况下禁止以明文覆盖。"
            )
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile("w", encoding="utf8", dir=target.parent, delete=False)
    try:
        with tmp:
            json.dump(data, tmp, ensure_ascii=False)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, target)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
