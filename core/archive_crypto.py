# -*- coding: utf-8 -*-
"""本地存档静态加密、Windows DPAPI 密钥信封保护与敏感信息脱敏（V1.8 / #18）。

设计原则：
1. 只使用成熟密码学库（cryptography: AES-256-GCM / HKDF-SHA256 / Scrypt）与系统原生
   Windows DPAPI（CryptProtectData / CryptUnprotectData, CurrentUser），不手写加密算法。
2. 强安全不变量（Fail-Closed）：
   - 任何加密状态下的写入都在内存中先序列化并加密，仅将密文落临时文件并 fsync + os.replace；
   - 密钥缺失、错误密钥、密文篡改、跨文件替换或迁移未完成时一律抛 ArchiveCryptoError，
     绝不静默覆盖或降级写明文；
   - 所有异常消息与审计日志强制脱敏，严禁包含 DEK、KEK、口令、恢复密钥、API Key 与聊天正文。
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterable, Protocol

try:
    from .providers import ENV_VARS as _PROVIDER_ENV_VARS
except Exception:
    _PROVIDER_ENV_VARS = (
        "JEV_API_KEY",
        "LLM_API_KEY",
        "OPENROUTER_API_KEY",
        "DEEPSEEK_API_KEY",
        "TYPESAFE_API_KEY",
    )

ENVELOPE_FORMAT = "eqreply.encrypted.v1"
VAULT_FORMAT = "eqreply.vault.v1"
BACKUP_FORMAT = "eqreply.backup.v1"
VAULT_FILENAME = ".vault.json"
JOURNAL_FILENAME = ".migration_journal.json"

AEAD_ALG = "AES-256-GCM"
FILE_KDF = "HKDF-SHA256"
PASSWORD_KDF = "scrypt"

DEK_LEN = 32
KEY_ID_LEN = 8
SALT_LEN = 16
NONCE_LEN = 12

DEFAULT_SCRYPT_N = 2 ** 15  # 32768 (~32 MiB RAM, ~30-50 ms on desktop CPU)
MIN_SCRYPT_N = 2 ** 14      # 16384 floor to block KDF downgrade tampering
SCRYPT_R = 8
SCRYPT_P = 1

_DPAPI_ENTROPY_PREFIX = b"EQReply.ArchiveVault.v1:"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01

_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:sk-[a-z0-9_\-]{8,}|ghp_[a-z0-9]{10,}|AIza[0-9A-Za-z_\-]{12,})"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{8,}"),
    re.compile(r"\b(?:[A-Z2-7]{4}-){5,}[A-Z2-7]{2,4}\b"),
)

_AUDIT_ALLOWED_FIELDS = frozenset({
    "ts",
    "event",
    "status",
    "code",
    "vault_id",
    "migration_id",
    "backup_id",
    "stage",
    "rel_path",
    "count",
    "detail",
})


class ArchiveCryptoError(ValueError):
    """本地存档加密与密钥保护基类异常（继承 ValueError，使上层只读/写前检查天然 fail-closed）。"""

    def __init__(self, message: str, *, code: str = "CRYPTO_ERROR") -> None:
        self.code = code
        super().__init__(redact_sensitive(message))


class CryptoBackendUnavailableError(ArchiveCryptoError):
    def __init__(self, message: str = "缺少成熟加密依赖 cryptography，已拒绝降级为明文。") -> None:
        super().__init__(message, code="CRYPTO_BACKEND_UNAVAILABLE")


class KeyProtectionError(ArchiveCryptoError):
    def __init__(self, message: str, *, code: str = "KEY_PROTECTION_ERROR") -> None:
        super().__init__(message, code=code)


class VaultLockedError(ArchiveCryptoError):
    def __init__(self, message: str = "本地加密存档尚未解锁，已拒绝读写并禁止降级明文。") -> None:
        super().__init__(message, code="VAULT_LOCKED")


class WrongKeyError(ArchiveCryptoError):
    def __init__(self, message: str = "密钥或口令不匹配，已拒绝解密。") -> None:
        super().__init__(message, code="WRONG_KEY")


class TamperedDataError(ArchiveCryptoError):
    def __init__(self, message: str = "密文完整性校验失败或文件被篡改/替换，已拒绝加载。") -> None:
        super().__init__(message, code="TAMPERED_DATA")


class PlaintextDowngradeError(ArchiveCryptoError):
    def __init__(self, message: str = "存档已启用加密模式，严禁降级写明文。") -> None:
        super().__init__(message, code="PLAINTEXT_DOWNGRADE_BLOCKED")


def _require_cryptography():
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    except Exception as exc:
        raise CryptoBackendUnavailableError() from None
    return AESGCM, HKDF, Scrypt, hashes, InvalidTag


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def redact_sensitive(text: Any, *, secrets_to_strip: Iterable[str] = ()) -> str:
    """强制脱敏：剥离环境变量密钥、显式传入敏感串及常见密钥/恢复码格式。"""
    s = text if isinstance(text, str) else str(text)
    for env_name in _PROVIDER_ENV_VARS:
        val = (os.environ.get(env_name) or "").strip()
        if len(val) >= 4:
            s = s.replace(val, "[REDACTED]")
    for secret in secrets_to_strip or ():
        if isinstance(secret, str) and len(secret) >= 3:
            s = s.replace(secret, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        s = pattern.sub("[REDACTED]", s)
    return s


class SanitizedAuditLogger:
    """仅记录白名单元数据的审计日志器；严禁写入密钥、口令、恢复码与聊天正文。"""

    def __init__(self, logger: logging.Logger | None = None) -> None:
        self._logger = logger or logging.getLogger("eqreply.archive_crypto")
        self._events: list[dict[str, Any]] = []
        self._lock = threading.RLock()

    @property
    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._events]

    def record(
        self,
        event: str,
        *,
        status: str = "ok",
        code: str = "",
        vault_id: str = "",
        migration_id: str = "",
        backup_id: str = "",
        stage: str = "",
        rel_path: str = "",
        count: int | None = None,
        detail: str = "",
        level: int = logging.INFO,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ts": utc_now_iso(),
            "event": str(event),
            "status": str(status),
        }
        if code:
            payload["code"] = str(code)
        if vault_id:
            payload["vault_id"] = str(vault_id)[:32]
        if migration_id:
            payload["migration_id"] = str(migration_id)[:32]
        if backup_id:
            payload["backup_id"] = str(backup_id)[:32]
        if stage:
            payload["stage"] = str(stage)[:32]
        if rel_path:
            payload["rel_path"] = normalize_rel_path(rel_path)
        if count is not None:
            payload["count"] = int(count)
        if detail:
            payload["detail"] = redact_sensitive(detail)[:240]
        # 防御性白名单过滤
        clean = {k: v for k, v in payload.items() if k in _AUDIT_ALLOWED_FIELDS}
        with self._lock:
            self._events.append(clean)
        self._logger.log(level, json.dumps(clean, ensure_ascii=False, sort_keys=True))
        return clean


def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64d(text: str, *, expected_len: int | None = None) -> bytes:
    if not isinstance(text, str) or not text:
        raise TamperedDataError("密文字段缺失或格式异常。")
    try:
        raw = base64.b64decode(text.encode("ascii"), validate=True)
    except Exception:
        raise TamperedDataError("密文 Base64 编码损坏。") from None
    if expected_len is not None and len(raw) != expected_len:
        raise TamperedDataError("密文字段长度异常。")
    return raw


def normalize_rel_path(rel_path: str | Path) -> str:
    """规范化逻辑相对路径并拦截路径穿越/绝对路径。"""
    raw = str(rel_path or "").replace("\\", "/").strip()
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw or raw.startswith("/") or ":" in raw:
        raise TamperedDataError("非法存档相对路径。")
    parts = raw.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise TamperedDataError("存档相对路径包含禁止段。")
    return "/".join(parts)


def _zero_bytearray(buf: bytearray | None) -> None:
    if buf is None:
        return
    for i in range(len(buf)):
        buf[i] = 0


def _derive_key_id(dek: bytes) -> str:
    return hashlib.sha256(b"eqreply-key-id-v1:" + dek).digest()[:KEY_ID_LEN].hex()


def generate_recovery_key() -> str:
    """生成 256-bit 高熵恢复密钥（带 24-bit 校验和，共 35 字节 = 精确 56 位 Base32，零填充位）。"""
    raw = secrets.token_bytes(32)
    checksum = hashlib.sha256(b"eqreply-recovery-v1:" + raw).digest()[:3]
    encoded = base64.b32encode(raw + checksum).decode("ascii")
    return "-".join(encoded[i:i + 4] for i in range(0, len(encoded), 4))


def normalize_recovery_key(key_text: str) -> str:
    """规范化用户输入的恢复密钥（忽略大小写、连字符与空白）并严格校验格式与 24-bit 校验和。"""
    if not isinstance(key_text, str):
        raise WrongKeyError("恢复密钥格式无效。")
    compact = re.sub(r"[\s\-_]+", "", key_text.strip()).upper()
    if len(compact) != 56:
        raise WrongKeyError("恢复密钥长度异常。")
    try:
        raw = base64.b32decode(compact, casefold=False)
    except Exception:
        raise WrongKeyError("恢复密钥编码无效。") from None
    if len(raw) != 35 or base64.b32encode(raw).decode("ascii") != compact:
        raise WrongKeyError("恢复密钥格式异常。")
    body, checksum = raw[:32], raw[32:]
    expected = hashlib.sha256(b"eqreply-recovery-v1:" + body).digest()[:3]
    if not hmac.compare_digest(checksum, expected):
        raise WrongKeyError("恢复密钥校验和错误，请核对抄写内容。")
    return compact


def validate_kdf_params(params: dict[str, Any]) -> tuple[int, int, int, int]:
    if not isinstance(params, dict):
        raise TamperedDataError("KDF 参数缺失。")
    try:
        n = int(params["n"])
        r = int(params["r"])
        p = int(params["p"])
        dklen = int(params.get("dklen", DEK_LEN))
    except (KeyError, TypeError, ValueError):
        raise TamperedDataError("KDF 参数格式无效。") from None
    # n 必须是 2 的幂且不得低于安全下限
    if n < MIN_SCRYPT_N or (n & (n - 1)) != 0 or n > 2 ** 20:
        raise TamperedDataError("KDF 参数 n 超出允许安全范围。")
    if r < SCRYPT_R or r > 32 or p < SCRYPT_P or p > 8 or dklen != DEK_LEN:
        raise TamperedDataError("KDF 参数 r/p/dklen 超出允许安全范围。")
    return n, r, p, dklen


def derive_scrypt_key(
    secret_text: str,
    salt: bytes,
    *,
    n: int = DEFAULT_SCRYPT_N,
    r: int = SCRYPT_R,
    p: int = SCRYPT_P,
    dklen: int = DEK_LEN,
) -> bytes:
    if not isinstance(secret_text, str) or not secret_text:
        raise WrongKeyError("口令或恢复密钥不能为空。")
    n, r, p, dklen = validate_kdf_params({"n": n, "r": r, "p": p, "dklen": dklen})
    _, _, Scrypt, _, _ = _require_cryptography()
    kdf = Scrypt(salt=salt, length=dklen, n=n, r=r, p=p)
    return kdf.derive(secret_text.encode("utf-8"))


def hkdf_subkey(ikm: bytes, *, salt: bytes, info: bytes, length: int = DEK_LEN) -> bytes:
    _, HKDF, _, hashes, _ = _require_cryptography()
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def wrap_dek_with_secret(
    dek: bytes,
    secret_text: str,
    *,
    vault_id: str,
    kdf_n: int = DEFAULT_SCRYPT_N,
) -> dict[str, Any]:
    """用口令或恢复密钥（Scrypt + HKDF 密钥分离 + AES-256-GCM）封装 DEK。"""
    AESGCM, _, _, _, _ = _require_cryptography()
    n, r, p, dklen = validate_kdf_params({"n": kdf_n, "r": SCRYPT_R, "p": SCRYPT_P, "dklen": DEK_LEN})
    salt = os.urandom(SALT_LEN)
    nonce = os.urandom(NONCE_LEN)
    master = derive_scrypt_key(secret_text, salt, n=n, r=r, p=p, dklen=dklen)
    enc_key = hkdf_subkey(master, salt=salt, info=b"eqreply-recovery-enc-v1:" + vault_id.encode("ascii"))
    check_key = hkdf_subkey(master, salt=salt, info=b"eqreply-recovery-check-v1:" + vault_id.encode("ascii"))
    key_check = hmac.new(check_key, b"eqreply-recovery-slot:" + vault_id.encode("ascii"), hashlib.sha256).digest()[:16]
    aad = f"{VAULT_FORMAT}|recovery|{vault_id}|{n}|{r}|{p}".encode("ascii")
    ct = AESGCM(enc_key).encrypt(nonce, dek, aad)
    return {
        "kdf": PASSWORD_KDF,
        "kdf_params": {"n": n, "r": r, "p": p, "dklen": dklen},
        "salt": _b64e(salt),
        "nonce": _b64e(nonce),
        "key_check": _b64e(key_check),
        "wrapped_dek": _b64e(ct),
    }


def unwrap_dek_with_secret(slot: dict[str, Any], secret_text: str, *, vault_id: str) -> bytes:
    """用恢复密钥/口令解封 DEK；明确区分口令错误（WrongKeyError）与密文篡改（TamperedDataError）。"""
    AESGCM, _, _, _, InvalidTag = _require_cryptography()
    if not isinstance(slot, dict) or slot.get("kdf") != PASSWORD_KDF:
        raise TamperedDataError("恢复密钥槽位格式异常。")
    n, r, p, dklen = validate_kdf_params(slot.get("kdf_params"))
    salt = _b64d(slot.get("salt", ""), expected_len=SALT_LEN)
    nonce = _b64d(slot.get("nonce", ""), expected_len=NONCE_LEN)
    expected_check = _b64d(slot.get("key_check", ""), expected_len=16)
    ct = _b64d(slot.get("wrapped_dek", ""))
    master = derive_scrypt_key(secret_text, salt, n=n, r=r, p=p, dklen=dklen)
    check_key = hkdf_subkey(master, salt=salt, info=b"eqreply-recovery-check-v1:" + vault_id.encode("ascii"))
    actual_check = hmac.new(check_key, b"eqreply-recovery-slot:" + vault_id.encode("ascii"), hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(actual_check, expected_check):
        raise WrongKeyError("恢复密钥或口令错误，已拒绝解封。")
    enc_key = hkdf_subkey(master, salt=salt, info=b"eqreply-recovery-enc-v1:" + vault_id.encode("ascii"))
    aad = f"{VAULT_FORMAT}|recovery|{vault_id}|{n}|{r}|{p}".encode("ascii")
    try:
        dek = AESGCM(enc_key).decrypt(nonce, ct, aad)
    except InvalidTag:
        raise TamperedDataError("恢复密钥槽位密文已被篡改。") from None
    if len(dek) != DEK_LEN:
        raise TamperedDataError("解封后的密钥长度异常。")
    return dek


class KeyProtector(Protocol):
    """本地系统凭据保护抽象（Windows 生产环境使用 WindowsDpapiProtector）。"""

    scheme: str

    def protect(self, plaintext: bytes, *, entropy: bytes) -> bytes:
        ...

    def unprotect(self, protected: bytes, *, entropy: bytes) -> bytes:
        ...


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


class WindowsDpapiProtector:
    """Windows 原生 DPAPI（CurrentUser）密钥保护器，不向磁盘或注册表写明文密钥。"""

    scheme = "windows-dpapi-current-user"

    @staticmethod
    def is_available() -> bool:
        windll = getattr(ctypes, "windll", None)
        return sys.platform == "win32" and isinstance(windll, ctypes.LibraryLoader)

    def protect(self, plaintext: bytes, *, entropy: bytes) -> bytes:
        if not self.is_available():
            raise KeyProtectionError("Windows DPAPI 仅在 Windows 系统可用。", code="DPAPI_UNAVAILABLE")
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32

        crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB),
            ctypes.c_wchar_p,
            ctypes.POINTER(_DATA_BLOB),
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(_DATA_BLOB),
        ]
        crypt32.CryptProtectData.restype = ctypes.c_int
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p

        in_buf = ctypes.create_string_buffer(plaintext, len(plaintext))
        ent_buf = ctypes.create_string_buffer(entropy, len(entropy))
        in_blob = _DATA_BLOB(len(plaintext), in_buf)
        ent_blob = _DATA_BLOB(len(entropy), ent_buf)
        out_blob = _DATA_BLOB()

        try:
            ok = crypt32.CryptProtectData(
                ctypes.byref(in_blob),
                "EQReply Archive Vault",
                ctypes.byref(ent_blob),
                None,
                None,
                _CRYPTPROTECT_UI_FORBIDDEN,
                ctypes.byref(out_blob),
            )
            if not ok or not out_blob.pbData or out_blob.cbData == 0:
                err = ctypes.GetLastError()
                raise KeyProtectionError(f"Windows DPAPI 封装失败 (WinError={err})。", code="DPAPI_PROTECT_FAILED")
            try:
                return ctypes.string_at(out_blob.pbData, out_blob.cbData)
            finally:
                if out_blob.pbData:
                    kernel32.LocalFree(out_blob.pbData)
        finally:
            ctypes.memset(in_buf, 0, len(plaintext))

    def unprotect(self, protected: bytes, *, entropy: bytes) -> bytes:
        if not self.is_available():
            raise KeyProtectionError("Windows DPAPI 仅在 Windows 系统可用。", code="DPAPI_UNAVAILABLE")
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32

        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB),
            ctypes.c_void_p,
            ctypes.POINTER(_DATA_BLOB),
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(_DATA_BLOB),
        ]
        crypt32.CryptUnprotectData.restype = ctypes.c_int
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p

        in_buf = ctypes.create_string_buffer(protected, len(protected))
        ent_buf = ctypes.create_string_buffer(entropy, len(entropy))
        in_blob = _DATA_BLOB(len(protected), in_buf)
        ent_blob = _DATA_BLOB(len(entropy), ent_buf)
        out_blob = _DATA_BLOB()

        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(ent_blob),
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok or not out_blob.pbData or out_blob.cbData == 0:
            err = ctypes.GetLastError()
            raise WrongKeyError(f"Windows DPAPI 解封失败 (WinError={err})：可能已换机、更换账户或凭据已失效。")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            if out_blob.pbData:
                ctypes.memset(out_blob.pbData, 0, out_blob.cbData)
                kernel32.LocalFree(out_blob.pbData)


class SimulatedMachineProtector:
    """仅用于离线测试与跨机演练的虚拟设备凭据保护器（模拟不同 Windows 机器/用户 DPAPI 隔离）。"""

    scheme = "simulated-machine-protector"

    def __init__(self, machine_label: str, master_key: bytes | None = None) -> None:
        self.machine_label = str(machine_label)
        self._master_key = master_key or os.urandom(DEK_LEN)

    def protect(self, plaintext: bytes, *, entropy: bytes) -> bytes:
        AESGCM, _, _, _, _ = _require_cryptography()
        nonce = os.urandom(NONCE_LEN)
        aad = b"sim-dpapi:" + self.machine_label.encode("utf-8") + b":" + entropy
        ct = AESGCM(self._master_key).encrypt(nonce, plaintext, aad)
        return nonce + ct

    def unprotect(self, protected: bytes, *, entropy: bytes) -> bytes:
        AESGCM, _, _, _, InvalidTag = _require_cryptography()
        if len(protected) <= NONCE_LEN + 16:
            raise WrongKeyError("本地设备凭据密文损坏或来源不匹配。")
        nonce, ct = protected[:NONCE_LEN], protected[NONCE_LEN:]
        aad = b"sim-dpapi:" + self.machine_label.encode("utf-8") + b":" + entropy
        try:
            return AESGCM(self._master_key).decrypt(nonce, ct, aad)
        except InvalidTag:
            raise WrongKeyError("本地设备凭据无法解封：模拟换机或用户账户已变更。") from None


def default_key_protector() -> KeyProtector:
    if WindowsDpapiProtector.is_available():
        return WindowsDpapiProtector()
    raise KeyProtectionError("当前非 Windows 环境且未显式提供密钥保护器。", code="NO_KEY_PROTECTOR")


def atomic_write_bytes(path: str | Path, data: bytes) -> None:
    """原子落盘：同目录临时文件 -> flush + fsync -> os.replace；任何失败都清理临时文件，不截断原文件。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def atomic_write_json(path: str | Path, obj: Any) -> None:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    atomic_write_bytes(path, raw)


def secure_delete(path: str | Path) -> None:
    """尽力覆写零字节后删除文件（SSD 磨损均衡/NTFS 日志限制已在威胁模型文档中明确说明）。"""
    p = Path(path)
    try:
        if not p.is_file():
            return
        size = p.stat().st_size
        if size > 0:
            with open(p, "r+b") as f:
                remaining = size
                zero_chunk = b"\x00" * min(remaining, 65536)
                while remaining > 0:
                    n = min(remaining, len(zero_chunk))
                    f.write(zero_chunk[:n])
                    remaining -= n
                f.flush()
                os.fsync(f.fileno())
    except OSError:
        pass
    finally:
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def is_encrypted_envelope(obj_or_bytes: Any) -> bool:
    """快速判断内存对象或磁盘字节是否为 eqreply.encrypted.v1 密文信封。"""
    if isinstance(obj_or_bytes, dict):
        return obj_or_bytes.get("format") == ENVELOPE_FORMAT
    if isinstance(obj_or_bytes, (bytes, bytearray)):
        if b'"eqreply.encrypted.v1"' not in obj_or_bytes[:512]:
            return False
        try:
            parsed = json.loads(bytes(obj_or_bytes).decode("utf-8-sig"))
        except Exception:
            return False
        return isinstance(parsed, dict) and parsed.get("format") == ENVELOPE_FORMAT
    return False


def _file_aad(vault_id: str, key_id: str, rel_path: str) -> bytes:
    return f"{ENVELOPE_FORMAT}|{vault_id}|{key_id}|{rel_path}|{AEAD_ALG}|{FILE_KDF}".encode("utf-8")


def encrypt_payload_bytes(
    dek: bytes,
    *,
    vault_id: str,
    key_id: str,
    rel_path: str,
    plaintext: bytes,
) -> dict[str, Any]:
    AESGCM, _, _, _, _ = _require_cryptography()
    norm_rel = normalize_rel_path(rel_path)
    file_salt = os.urandom(SALT_LEN)
    nonce = os.urandom(NONCE_LEN)
    file_key = hkdf_subkey(dek, salt=file_salt, info=b"eqreply-file-v1:" + norm_rel.encode("utf-8"))
    aad = _file_aad(vault_id, key_id, norm_rel)
    ciphertext = AESGCM(file_key).encrypt(nonce, plaintext, aad)
    return {
        "format": ENVELOPE_FORMAT,
        "alg": AEAD_ALG,
        "kdf": FILE_KDF,
        "vault_id": vault_id,
        "key_id": key_id,
        "rel_path": norm_rel,
        "salt": _b64e(file_salt),
        "nonce": _b64e(nonce),
        "ciphertext": _b64e(ciphertext),
    }


def decrypt_payload_bytes(
    dek: bytes,
    *,
    vault_id: str,
    key_id: str,
    expected_rel_path: str,
    envelope: dict[str, Any],
) -> bytes:
    AESGCM, _, _, _, InvalidTag = _require_cryptography()
    if not isinstance(envelope, dict) or envelope.get("format") != ENVELOPE_FORMAT:
        raise TamperedDataError("密文信封格式异常。")
    if envelope.get("alg") != AEAD_ALG or envelope.get("kdf") != FILE_KDF:
        raise TamperedDataError("密文算法标识不受支持或被篡改。")
    norm_expected = normalize_rel_path(expected_rel_path)
    env_vault_id = envelope.get("vault_id")
    env_key_id = envelope.get("key_id")
    env_rel = envelope.get("rel_path")
    if env_vault_id != vault_id or env_key_id != key_id:
        raise WrongKeyError("密文所属密钥库或密钥 ID 与当前密钥不匹配。")
    if env_rel != norm_expected:
        raise TamperedDataError("密文路径绑定不匹配，疑似发生文件替换。")
    file_salt = _b64d(envelope.get("salt", ""), expected_len=SALT_LEN)
    nonce = _b64d(envelope.get("nonce", ""), expected_len=NONCE_LEN)
    ciphertext = _b64d(envelope.get("ciphertext", ""))
    file_key = hkdf_subkey(dek, salt=file_salt, info=b"eqreply-file-v1:" + norm_expected.encode("utf-8"))
    aad = _file_aad(vault_id, key_id, norm_expected)
    try:
        return AESGCM(file_key).decrypt(nonce, ciphertext, aad)
    except InvalidTag:
        raise TamperedDataError("密文认证标签校验失败，文件可能已损坏或被篡改。") from None


def read_vault_metadata(data_root: str | Path) -> dict[str, Any] | None:
    path = Path(data_root) / VAULT_FILENAME
    if not path.exists():
        return None
    try:
        meta = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        raise TamperedDataError("本地密钥库元信息损坏，已拒绝降级或覆盖。") from None
    if not isinstance(meta, dict) or meta.get("format") != VAULT_FORMAT:
        raise TamperedDataError("本地密钥库元信息版本不受支持。")
    return meta


class ArchiveVault:
    """已解锁的本地存档加密库实例（DEK 仅驻留内存，可 lock 清零）。"""

    def __init__(
        self,
        data_root: str | Path,
        *,
        vault_id: str,
        key_id: str,
        dek: bytes,
        protector: KeyProtector | None = None,
        audit: SanitizedAuditLogger | None = None,
    ) -> None:
        if len(dek) != DEK_LEN:
            raise ArchiveCryptoError("DEK 长度非法。")
        self.data_root = Path(data_root).resolve()
        self.vault_id = str(vault_id)
        self.key_id = str(key_id)
        self._dek = bytearray(dek)
        self._protector = protector
        self.audit = audit or SanitizedAuditLogger()
        self._locked = False
        self._lock = threading.RLock()

    @property
    def metadata_path(self) -> Path:
        return self.data_root / VAULT_FILENAME

    @property
    def is_locked(self) -> bool:
        with self._lock:
            return self._locked

    def _require_dek(self) -> bytes:
        with self._lock:
            if self._locked:
                raise VaultLockedError()
            return bytes(self._dek)

    def lock(self) -> None:
        """清零内存中的 DEK 并从进程注册表注销。"""
        with self._lock:
            _zero_bytearray(self._dek)
            self._locked = True
        unregister_vault(self.data_root)
        self.audit.record("vault_locked", vault_id=self.vault_id)

    def rel_path_for(self, path: str | Path) -> str:
        resolved = Path(path).resolve()
        try:
            rel = resolved.relative_to(self.data_root)
        except ValueError:
            raise TamperedDataError("目标文件不在当前存档加密库根目录内。") from None
        return normalize_rel_path(rel.as_posix())

    @classmethod
    def build_metadata(
        cls,
        *,
        vault_id: str,
        dek: bytes,
        protector: KeyProtector,
        state: str = "encrypted",
        recovery_secret: str | None = None,
        kdf_n: int = DEFAULT_SCRYPT_N,
    ) -> dict[str, Any]:
        key_id = _derive_key_id(dek)
        entropy = _DPAPI_ENTROPY_PREFIX + vault_id.encode("ascii")
        wrapped_local = protector.protect(dek, entropy=entropy)
        meta: dict[str, Any] = {
            "format": VAULT_FORMAT,
            "vault_id": vault_id,
            "key_id": key_id,
            "state": state,
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "local_slot": {
                "scheme": protector.scheme,
                "wrapped_dek": _b64e(wrapped_local),
            },
            "recovery_slot": None,
        }
        if recovery_secret:
            meta["recovery_slot"] = wrap_dek_with_secret(
                dek,
                recovery_secret,
                vault_id=vault_id,
                kdf_n=kdf_n,
            )
        return meta

    @classmethod
    def create(
        cls,
        data_root: str | Path,
        *,
        protector: KeyProtector | None = None,
        recovery_secret: str | None = None,
        state: str = "encrypted",
        kdf_n: int = DEFAULT_SCRYPT_N,
        audit: SanitizedAuditLogger | None = None,
    ) -> "ArchiveVault":
        _require_cryptography()
        root = Path(data_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        prot = protector or default_key_protector()
        vault_id = secrets.token_hex(16)
        dek = os.urandom(DEK_LEN)
        meta = cls.build_metadata(
            vault_id=vault_id,
            dek=dek,
            protector=prot,
            state=state,
            recovery_secret=recovery_secret,
            kdf_n=kdf_n,
        )
        atomic_write_json(root / VAULT_FILENAME, meta)
        vault = cls(
            root,
            vault_id=vault_id,
            key_id=meta["key_id"],
            dek=dek,
            protector=prot,
            audit=audit,
        )
        vault.audit.record("vault_created", vault_id=vault_id, stage=state)
        return vault

    @classmethod
    def unlock(
        cls,
        data_root: str | Path,
        *,
        protector: KeyProtector | None = None,
        recovery_secret: str | None = None,
        allow_migrating: bool = False,
        audit: SanitizedAuditLogger | None = None,
    ) -> "ArchiveVault":
        _require_cryptography()
        root = Path(data_root).resolve()
        meta = read_vault_metadata(root)
        if meta is None:
            raise VaultLockedError("未找到本地加密库元信息。")
        state = meta.get("state")
        if state == "migrating" and not allow_migrating:
            raise VaultLockedError("检测到未完成或曾中断的存档迁移，请先执行中断恢复。")
        if state not in ("encrypted", "migrating"):
            raise TamperedDataError("本地密钥库状态无效。")
        vault_id = str(meta.get("vault_id") or "")
        key_id = str(meta.get("key_id") or "")
        if not re.fullmatch(r"[0-9a-f]{32}", vault_id) or not re.fullmatch(r"[0-9a-f]{16}", key_id):
            raise TamperedDataError("本地密钥库标识格式异常。")

        if recovery_secret is not None:
            slot = meta.get("recovery_slot")
            if not slot:
                raise WrongKeyError("当前密钥库未配置恢复密钥槽位，无法通过恢复密钥解封。")
            dek = unwrap_dek_with_secret(slot, recovery_secret, vault_id=vault_id)
            prot = protector
        else:
            local_slot = meta.get("local_slot")
            if not isinstance(local_slot, dict) or not local_slot.get("wrapped_dek"):
                raise TamperedDataError("本地凭据密钥槽位缺失。")
            prot = protector or default_key_protector()
            entropy = _DPAPI_ENTROPY_PREFIX + vault_id.encode("ascii")
            wrapped = _b64d(local_slot["wrapped_dek"])
            dek = prot.unprotect(wrapped, entropy=entropy)
            if len(dek) != DEK_LEN:
                raise TamperedDataError("解封后的本地密钥长度异常。")

        if _derive_key_id(dek) != key_id:
            raise WrongKeyError("解封所得密钥与密钥库标识不匹配。")

        vault = cls(root, vault_id=vault_id, key_id=key_id, dek=dek, protector=prot, audit=audit)
        vault.audit.record("vault_unlocked", vault_id=vault_id, stage=state)
        return vault

    def rewrap_local_protector(self, new_protector: KeyProtector) -> None:
        """换机/重装后用恢复密钥解封，再用新设备的 Windows DPAPI 重封本地槽位。"""
        dek = self._require_dek()
        meta = read_vault_metadata(self.data_root)
        if meta is None:
            raise VaultLockedError("密钥库元信息不存在。")
        entropy = _DPAPI_ENTROPY_PREFIX + self.vault_id.encode("ascii")
        wrapped = new_protector.protect(dek, entropy=entropy)
        meta["local_slot"] = {
            "scheme": new_protector.scheme,
            "wrapped_dek": _b64e(wrapped),
        }
        meta["updated_at"] = utc_now_iso()
        atomic_write_json(self.metadata_path, meta)
        self._protector = new_protector
        self.audit.record("vault_rewrapped", vault_id=self.vault_id)

    def enroll_recovery_secret(self, recovery_secret: str, *, kdf_n: int = DEFAULT_SCRYPT_N) -> None:
        dek = self._require_dek()
        meta = read_vault_metadata(self.data_root)
        if meta is None:
            raise VaultLockedError("密钥库元信息不存在。")
        meta["recovery_slot"] = wrap_dek_with_secret(
            dek,
            recovery_secret,
            vault_id=self.vault_id,
            kdf_n=kdf_n,
        )
        meta["updated_at"] = utc_now_iso()
        atomic_write_json(self.metadata_path, meta)
        self.audit.record("recovery_slot_enrolled", vault_id=self.vault_id)

    def encrypt_bytes_for(self, rel_path: str, plaintext: bytes) -> bytes:
        dek = self._require_dek()
        envelope = encrypt_payload_bytes(
            dek,
            vault_id=self.vault_id,
            key_id=self.key_id,
            rel_path=rel_path,
            plaintext=plaintext,
        )
        return json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def decrypt_bytes_for(self, rel_path: str, raw_bytes: bytes) -> bytes:
        dek = self._require_dek()
        try:
            envelope = json.loads(raw_bytes.decode("utf-8-sig"))
        except Exception:
            raise TamperedDataError("密文文件不是有效的 JSON 信封。") from None
        return decrypt_payload_bytes(
            dek,
            vault_id=self.vault_id,
            key_id=self.key_id,
            expected_rel_path=rel_path,
            envelope=envelope,
        )

    def write_encrypted_json(self, path: str | Path, data: Any) -> None:
        """在内存中序列化并加密，再原子落盘；绝不在磁盘留下明文临时文件。"""
        rel = self.rel_path_for(path)
        plaintext = json.dumps(data, ensure_ascii=False).encode("utf-8")
        enc_bytes = self.encrypt_bytes_for(rel, plaintext)
        atomic_write_bytes(path, enc_bytes)

    def read_encrypted_json(self, path: str | Path) -> Any:
        rel = self.rel_path_for(path)
        raw = Path(path).read_bytes()
        if not is_encrypted_envelope(raw):
            raise PlaintextDowngradeError("加密库中检测到未加密明文文件，已拒绝隐式读取。")
        plaintext = self.decrypt_bytes_for(rel, raw)
        try:
            return json.loads(plaintext.decode("utf-8"))
        except RecursionError as exc:
            raise ValueError("存档嵌套过深") from exc
        except Exception:
            raise TamperedDataError("解密后的 JSON 结构损坏。") from None


# ---------------------------------------------------------------------------
# 进程内已解锁加密库注册表（供 core/local_store.py 无侵入接入）
# ---------------------------------------------------------------------------
_REGISTRY_LOCK = threading.RLock()
_ACTIVE_VAULTS: dict[Path, ArchiveVault] = {}


def register_vault(vault: ArchiveVault) -> None:
    with _REGISTRY_LOCK:
        _ACTIVE_VAULTS[vault.data_root.resolve()] = vault


def unregister_vault(data_root: str | Path) -> None:
    with _REGISTRY_LOCK:
        _ACTIVE_VAULTS.pop(Path(data_root).resolve(), None)


def get_registered_vault(data_root: str | Path) -> ArchiveVault | None:
    with _REGISTRY_LOCK:
        vault = _ACTIVE_VAULTS.get(Path(data_root).resolve())
        if vault is not None and vault.is_locked:
            _ACTIVE_VAULTS.pop(Path(data_root).resolve(), None)
            return None
        return vault


@contextmanager
def unlocked_vault(vault: ArchiveVault):
    register_vault(vault)
    try:
        yield vault
    finally:
        unregister_vault(vault.data_root)


def find_vault_root(path: str | Path) -> Path | None:
    """向上最多查找 3 层目录（覆盖 data/、data/archive/、data/samples/<sub>/）定位 .vault.json。"""
    p = Path(path).resolve()
    cur = p if p.is_dir() else p.parent
    for _ in range(4):
        if (cur / VAULT_FILENAME).exists():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def resolve_vault_for_path(path: str | Path, *, auto_unlock: bool = True) -> ArchiveVault | None:
    """定位路径所属的加密库；若目录处于加密态但无法解锁，严禁返回 None（防止降级写明文）。"""
    root = find_vault_root(path)
    if root is None:
        return None
    meta = read_vault_metadata(root)
    if meta is None:
        return None
    if meta.get("state") == "migrating":
        raise VaultLockedError("存档迁移未完成或曾中断，已锁定读写以保护旧数据。")
    if meta.get("state") != "encrypted":
        raise TamperedDataError("本地加密库状态异常。")
    vault = get_registered_vault(root)
    if vault is not None:
        return vault
    if not auto_unlock:
        raise VaultLockedError()
    local_scheme = (meta.get("local_slot") or {}).get("scheme")
    if local_scheme == WindowsDpapiProtector.scheme and WindowsDpapiProtector.is_available():
        vault = ArchiveVault.unlock(root, protector=WindowsDpapiProtector())
        register_vault(vault)
        return vault
    raise VaultLockedError("本地加密库未解锁，无法自动解密，已拒绝降级。")
