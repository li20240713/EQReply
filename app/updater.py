# -*- coding: utf-8 -*-
"""Windows 安装、覆盖升级、更新包校验、断网中断清理与旧版回退引擎。

设计约束：
1. 严格保护用户数据边界：config.json、config.json.bak* 与整个 data/ 目录
   （含聊天存档 data/archive、向量缓存 data/embeddings、联系人画像、风格统计及 #18 加密备份）
   在安装、覆盖升级、异常中断与回退过程中绝不被删除或覆盖。
2. 严格先验后换（fail-closed）：下载与解压全部在临时 staging 目录完成；
   校验 SHA-256、ZIP 结构完整性、Zip Slip 路径穿越、可执行文件与 LICENSE/NOTICE 完整后
   才生成回退快照并执行原子切换。
3. 断网中断/写入失败自动清理与回退：下载失败清理 .part 与 staging；
   切换阶段任意异常自动恢复上一版本全部运行文件，不留半截安装。
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import uuid
import zipfile

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.local_store import write_json

EXECUTABLE_NAME = "jev-chat-windows.exe"
REQUIRED_LEGAL_FILES = ("LICENSE", "NOTICE")
RECOMMENDED_DOCS = ("PRIVACY.md", "CHANGELOG.md")
INSTALL_META_FILE = "install_meta.json"
ROLLBACK_DIR = ".eqreply_rollback"
STAGING_PREFIX = ".eqreply_staging_"
CHUNK_SIZE = 1024 * 256
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")

# 绝不纳入运行时替换/回退清除范围的用户数据与内部状态
USER_PRESERVED_NAMES = frozenset({
    "config.json",
    "data",
    ROLLBACK_DIR,
})


class UpdaterError(RuntimeError):
    """更新包校验、下载、安装、升级或回退错误。"""


class PackageVerificationError(UpdaterError):
    """更新包完整性、哈希、结构或安全边界校验失败。"""


class DownloadInterruptedError(UpdaterError):
    """更新包下载因断网、超时、截断或取消而中断（临时文件已清理）。"""


class UpgradeRollbackError(UpdaterError):
    """升级切换失败（若已触发自动回退，会在异常信息中标明）。"""


@dataclass(frozen=True)
class PackageVerification:
    path: str
    sha256: str
    size: int
    top_prefix: str
    file_count: int
    executable: str
    legal_files: list[str]
    recommended_docs: list[str]


def is_user_preserved(name: str) -> bool:
    """判断安装目录顶层条目是否属于必须保留的用户数据/备份/状态。"""
    low = name.lower()
    if name in USER_PRESERVED_NAMES or low in ("config.json", "data", ROLLBACK_DIR.lower()):
        return True
    if low.startswith("config.json.bak"):
        return True
    if name.startswith(STAGING_PREFIX):
        return True
    return False


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _validate_zip_member_name(name: str) -> PurePosixPath:
    """阻止 Zip Slip、绝对路径、驱动器盘符、UNC 路径与空文件名。"""
    if not name or "\x00" in name:
        raise PackageVerificationError("更新包包含非法空路径条目。")
    norm = name.replace("\\", "/")
    if norm.startswith("/") or norm.startswith("//") or re.match(r"^[A-Za-z]:", norm):
        raise PackageVerificationError(f"更新包包含非法绝对路径：{name}")
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise PackageVerificationError(f"更新包包含路径穿越条目（Zip Slip）：{name}")
    return PurePosixPath(*parts)


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == stat.S_IFLNK


def verify_package(
    package_path: str | Path,
    *,
    expected_sha256: str | None,
    require_sha256: bool = True,
    require_executable: bool = True,
) -> PackageVerification:
    """严格校验 Windows 更新包 ZIP 的 SHA-256、归档完整性、安全路径与必备文件。"""
    pkg = Path(package_path)
    if not pkg.is_file():
        raise PackageVerificationError(f"更新包不存在：{pkg}")

    actual_sha = sha256_file(pkg)
    if require_sha256:
        if not expected_sha256 or not _HEX64.fullmatch(expected_sha256.strip()):
            raise PackageVerificationError("缺少有效的 64 位 SHA-256 校验值，已拒绝安装。")
        if actual_sha.lower() != expected_sha256.strip().lower():
            raise PackageVerificationError(
                f"更新包 SHA-256 校验不匹配（期望 {expected_sha256[:12]}…，实际 {actual_sha[:12]}…）。"
            )
    elif expected_sha256:
        if not _HEX64.fullmatch(expected_sha256.strip()):
            raise PackageVerificationError("提供的 SHA-256 格式无效。")
        if actual_sha.lower() != expected_sha256.strip().lower():
            raise PackageVerificationError("更新包 SHA-256 校验不匹配。")

    if not zipfile.is_zipfile(pkg):
        raise PackageVerificationError("更新包不是有效的 ZIP 文件（可能损坏或被截断）。")

    try:
        with zipfile.ZipFile(pkg, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise PackageVerificationError(f"更新包 CRC 校验失败，损坏条目：{bad}")
            entries: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
            for info in zf.infolist():
                if _is_zip_symlink(info):
                    raise PackageVerificationError(f"更新包包含不允许的符号链接：{info.filename}")
                rel = _validate_zip_member_name(info.filename)
                if info.is_dir() or not rel.parts:
                    continue
                entries.append((info, rel))
    except PackageVerificationError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, RuntimeError) as exc:
        raise PackageVerificationError(f"无法读取更新包：{exc}") from exc

    if not entries:
        raise PackageVerificationError("更新包为空。")

    # 判断所有文件是否统一包在一层顶级目录里（例如 jev-chat-windows/）
    first_segments = {rel.parts[0] for _, rel in entries}
    if len(first_segments) == 1 and all(len(rel.parts) >= 2 for _, rel in entries):
        top_prefix = next(iter(first_segments))
        rel_paths = [PurePosixPath(*rel.parts[1:]) for _, rel in entries]
    else:
        top_prefix = ""
        rel_paths = [rel for _, rel in entries]

    # 禁止更新包夹带用户配置文件或存档覆盖用户目录
    for rel in rel_paths:
        top = rel.parts[0]
        if is_user_preserved(top):
            raise PackageVerificationError(f"更新包包含禁止覆盖的用户数据路径：{rel.as_posix()}")

    lower_map = {rel.as_posix().lower(): rel.as_posix() for rel in rel_paths}
    exe_rel = lower_map.get(EXECUTABLE_NAME.lower(), "")
    if require_executable and not exe_rel:
        raise PackageVerificationError(f"更新包缺少主程序：{EXECUTABLE_NAME}")

    missing_legal = [name for name in REQUIRED_LEGAL_FILES if name.lower() not in lower_map]
    if missing_legal:
        raise PackageVerificationError(f"更新包缺少必需的许可说明文件：{', '.join(missing_legal)}")

    legal_found = [lower_map[name.lower()] for name in REQUIRED_LEGAL_FILES]
    docs_found = [lower_map[name.lower()] for name in RECOMMENDED_DOCS if name.lower() in lower_map]

    return PackageVerification(
        path=str(pkg),
        sha256=actual_sha,
        size=pkg.stat().st_size,
        top_prefix=top_prefix,
        file_count=len(rel_paths),
        executable=exe_rel,
        legal_files=legal_found,
        recommended_docs=docs_found,
    )


def download_package(
    url: str,
    dest_dir: str | Path,
    *,
    filename: str = "update-package.zip",
    expected_sha256: str | None = None,
    expected_size: int | None = None,
    timeout: float = 15.0,
    cancel_event: threading.Event | None = None,
    on_progress=None,
    opener=None,
) -> Path:
    """下载更新包到临时 .part，完整校验后才落盘；任何断网/截断/取消均自动清理临时文件。"""
    dest_root = Path(dest_dir)
    dest_root.mkdir(parents=True, exist_ok=True)
    safe_name = Path(filename).name
    if not safe_name or safe_name in (".", ".."):
        raise UpdaterError("无效的下载文件名。")
    final_path = dest_root / safe_name
    part_path = dest_root / f".{safe_name}.{uuid.uuid4().hex[:8]}.part"

    req = urllib.request.Request(url, headers={"User-Agent": "EQReply-Updater/1.0"})
    open_fn = opener or urllib.request.urlopen
    hasher = hashlib.sha256()
    downloaded = 0

    try:
        with open_fn(req, timeout=timeout) as resp:
            declared_len = None
            headers = getattr(resp, "headers", None)
            if headers is not None:
                raw_cl = headers.get("Content-Length")
                if raw_cl is not None:
                    try:
                        declared_len = int(raw_cl)
                    except (TypeError, ValueError):
                        declared_len = None
            total = expected_size if expected_size and expected_size > 0 else declared_len

            with open(part_path, "wb") as out:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadInterruptedError("下载已取消，已清理未完成文件。")
                    chunk = resp.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    out.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    if on_progress:
                        on_progress(downloaded, total)
                out.flush()

        if downloaded <= 0:
            raise DownloadInterruptedError("下载内容为空，已清理未完成文件。")
        if declared_len is not None and downloaded != declared_len:
            raise DownloadInterruptedError(
                f"下载不完整（预期 {declared_len} 字节，实际 {downloaded} 字节），已清理未完成文件。"
            )
        if expected_size is not None and expected_size > 0 and downloaded != expected_size:
            raise DownloadInterruptedError(
                f"文件大小与声明不符（预期 {expected_size} 字节，实际 {downloaded} 字节），已清理未完成文件。"
            )
        actual_sha = hasher.hexdigest()
        if expected_sha256:
            if not _HEX64.fullmatch(expected_sha256.strip()):
                raise PackageVerificationError("期望 SHA-256 格式无效。")
            if actual_sha.lower() != expected_sha256.strip().lower():
                raise PackageVerificationError(
                    f"下载文件 SHA-256 校验失败（实际 {actual_sha[:12]}…），已清理损坏文件。"
                )

        os.replace(part_path, final_path)
        return final_path
    except (DownloadInterruptedError, PackageVerificationError):
        part_path.unlink(missing_ok=True)
        raise
    except (
        urllib.error.URLError,
        http.client.IncompleteRead,
        http.client.HTTPException,
        TimeoutError,
        ConnectionError,
        OSError,
    ) as exc:
        part_path.unlink(missing_ok=True)
        raise DownloadInterruptedError(f"下载中断（{type(exc).__name__}），已清理未完成文件。") from exc
    except Exception:
        part_path.unlink(missing_ok=True)
        raise


def _extract_verified_to_staging(pkg: Path, verification: PackageVerification, staging_dir: Path) -> list[str]:
    """将已校验的更新包解压到隔离的 staging 目录，返回提取出的顶层条目名列表。"""
    staging_dir.mkdir(parents=True, exist_ok=True)
    resolved_staging = staging_dir.resolve()
    top_items: set[str] = set()
    with zipfile.ZipFile(pkg, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = _validate_zip_member_name(info.filename)
            if not rel.parts:
                continue
            if verification.top_prefix:
                if rel.parts[0] != verification.top_prefix or len(rel.parts) < 2:
                    continue
                rel = PurePosixPath(*rel.parts[1:])
            dest = (staging_dir / Path(*rel.parts)).resolve()
            try:
                dest.relative_to(resolved_staging)
            except ValueError as exc:
                raise PackageVerificationError(f"解压路径越界：{info.filename}") from exc
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out, length=CHUNK_SIZE)
            top_items.add(rel.parts[0])
    return sorted(top_items)


def _runtime_names(target: Path) -> set[str]:
    names = {EXECUTABLE_NAME, INSTALL_META_FILE, "_internal", *REQUIRED_LEGAL_FILES, *RECOMMENDED_DOCS}
    names.update(_read_install_meta(target).get("managed_items") or [])
    return {name.casefold() for name in names if isinstance(name, str)}


def _check_conflicts(target: Path, incoming, managed):
    owned = {name.casefold() for name in managed}
    for name in incoming:
        if is_user_preserved(name) or ((target / name).exists() and name.casefold() not in owned):
            raise UpdaterError(f"更新与本地文件冲突，已停止：{name}")


def _managed_top_items(install_dir: Path) -> list[str]:
    if not install_dir.exists():
        return []
    names = _runtime_names(install_dir)
    return sorted(
        entry.name
        for entry in install_dir.iterdir()
        if entry.name.casefold() in names and not is_user_preserved(entry.name)
    )


def _collect_file_hashes(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    if not root.exists():
        return hashes
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            hashes[rel] = sha256_file(p)
    return hashes


def _read_install_meta(install_dir: Path) -> dict:
    meta_path = install_dir / INSTALL_META_FILE
    if not meta_path.is_file():
        return {}
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _move_entry(src: Path, dst: Path) -> None:
    """同卷优先原子 os.replace/shutil.move，目标若已存在则先清理。"""
    if dst.exists():
        if dst.is_dir():
            shutil.rmtree(dst)
        else:
            dst.unlink()
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src, dst)
    except OSError:
        shutil.move(str(src), str(dst))


def _remove_entry(path: Path) -> None:
    if not path.exists():
        return
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def install_package(
    package_path: str | Path,
    install_dir: str | Path,
    *,
    expected_sha256: str,
    version: str = "",
) -> dict:
    """在全新目录安装校验通过的更新包（若目标目录已存在旧安装，自动走安全覆盖升级）。"""
    target = Path(install_dir)
    if target.exists() and _managed_top_items(target):
        if not (target / EXECUTABLE_NAME).is_file():
            raise UpdaterError("目标目录存在同名文件，请选择独立安装目录。")
        return upgrade_installation(
            package_path,
            target,
            expected_sha256=expected_sha256,
            target_version=version,
        )

    verification = verify_package(package_path, expected_sha256=expected_sha256, require_sha256=True)
    target.mkdir(parents=True, exist_ok=True)
    staging = target / f"{STAGING_PREFIX}{uuid.uuid4().hex[:8]}"
    installed_items: list[str] = []
    try:
        top_items = _extract_verified_to_staging(Path(package_path), verification, staging)
        _check_conflicts(target, top_items, [])
        for name in top_items:
            _move_entry(staging / name, target / name)
            installed_items.append(name)
        meta = {
            "version": version or "unknown",
            "package_sha256": verification.sha256,
            "installed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": "fresh_install",
            "managed_items": sorted(set(installed_items) | {INSTALL_META_FILE}),
            "legal_files": verification.legal_files,
        }
        write_json(target / INSTALL_META_FILE, meta)
        return {
            "mode": "fresh_install",
            "install_dir": str(target),
            "version": meta["version"],
            "package_sha256": verification.sha256,
            "installed_items": installed_items,
            "legal_files": verification.legal_files,
            "rollback_id": None,
        }
    except Exception as exc:
        for name in installed_items:
            try:
                _remove_entry(target / name)
            except OSError:
                pass
        raise UpgradeRollbackError(f"全新安装失败，已清理残留文件：{exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def upgrade_installation(
    package_path: str | Path,
    install_dir: str | Path,
    *,
    expected_sha256: str,
    target_version: str = "",
) -> dict:
    """对现有安装执行事务性覆盖升级：
    1. 先完整校验更新包（失败不碰现有安装）；
    2. 解压到 staging 目录；
    3. 把当前运行时文件移入 .eqreply_rollback/<backup_id>/payload/ 并记录 manifest 哈希，
       同时对 config.json 留一份只读参考备份（绝不改动原 config.json 和 data/）；
    4. 将 staging 中新版本文件移入安装目录并写入新 install_meta.json；
    5. 任意步骤失败均自动回滚所有运行时文件并清理 staging，保持旧版可运行且用户数据完好。
    """
    target = Path(install_dir)
    if not target.is_dir():
        raise UpdaterError(f"安装目录不存在：{target}")

    # Step 1: 严格校验更新包
    verification = verify_package(package_path, expected_sha256=expected_sha256, require_sha256=True)

    prev_meta = _read_install_meta(target)
    prev_version = str(prev_meta.get("version") or "unknown")
    if not (target / EXECUTABLE_NAME).is_file():
        raise UpdaterError("未找到旧版程序，请核对安装目录。")
    managed_old = _managed_top_items(target)

    tx_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    staging = target / f"{STAGING_PREFIX}{tx_id}"
    rb_root = target / ROLLBACK_DIR
    rb_dir = rb_root / tx_id
    rb_payload = rb_dir / "payload"

    moved_old: list[str] = []
    moved_new: list[str] = []

    try:
        # Step 2: 在隔离 staging 中解压并二次核对关键文件
        new_items = _extract_verified_to_staging(Path(package_path), verification, staging)
        for req in (EXECUTABLE_NAME, *REQUIRED_LEGAL_FILES):
            if not (staging / req).is_file():
                raise PackageVerificationError(f"解压后缺少必需文件：{req}")

        _check_conflicts(target, new_items, managed_old)
        # Step 3: 准备回退快照目录（在动任何旧文件前先留一份 config.json 副本，不触碰 data/）
        rb_payload.mkdir(parents=True, exist_ok=True)
        cfg_file = target / "config.json"
        if cfg_file.is_file():
            shutil.copy2(cfg_file, rb_dir / "config.json.snapshot")

        manifest = {
            "backup_id": tx_id,
            "state": "in_progress",
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "previous_version": prev_version,
            "target_version": target_version or "unknown",
            "previous_items": managed_old,
            "package_sha256": verification.sha256,
            "payload_hashes": {},
        }
        write_json(rb_dir / "manifest.json", manifest)

        # 把当前运行时条目移入回退快照（用户配置与 data/ 留在原地不动）
        for name in managed_old:
            _move_entry(target / name, rb_payload / name)
            moved_old.append(name)

        manifest["payload_hashes"] = _collect_file_hashes(rb_payload)
        write_json(rb_dir / "manifest.json", manifest)

        # Step 4: 将新版本运行时文件移入安装目录
        for name in new_items:
            _move_entry(staging / name, target / name)
            moved_new.append(name)

        new_meta = {
            "version": target_version or "unknown",
            "previous_version": prev_version,
            "package_sha256": verification.sha256,
            "installed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": "overwrite_upgrade",
            "rollback_id": tx_id,
            "managed_items": sorted(set(new_items) | {INSTALL_META_FILE}),
            "legal_files": verification.legal_files,
        }
        write_json(target / INSTALL_META_FILE, new_meta)

        manifest["state"] = "committed"
        manifest["new_items"] = new_items
        write_json(rb_dir / "manifest.json", manifest)
        write_json(rb_root / "latest.json", {"backup_id": tx_id, "previous_version": prev_version})

        return {
            "mode": "overwrite_upgrade",
            "install_dir": str(target),
            "previous_version": prev_version,
            "version": new_meta["version"],
            "package_sha256": verification.sha256,
            "rollback_id": tx_id,
            "legal_files": verification.legal_files,
            "user_data_preserved": True,
        }
    except PackageVerificationError:
        raise
    except Exception as exc:
        # 自动回滚：清理已经移入的新文件，再把旧文件从 rb_payload 放回安装目录
        rollback_errors: list[str] = []
        for name in reversed(moved_new):
            try:
                _remove_entry(target / name)
            except OSError as rb_exc:
                rollback_errors.append(f"remove {name}: {rb_exc}")
        try:
            if (target / INSTALL_META_FILE).exists() and INSTALL_META_FILE in moved_old:
                _remove_entry(target / INSTALL_META_FILE)
        except OSError:
            pass
        for name in reversed(moved_old):
            src = rb_payload / name
            if src.exists():
                try:
                    _move_entry(src, target / name)
                except OSError as rb_exc:
                    rollback_errors.append(f"restore {name}: {rb_exc}")
        if rollback_errors:
            raise UpgradeRollbackError(
                f"覆盖升级失败且自动回滚存在异常：{exc}；回滚异常={'; '.join(rollback_errors)}"
            ) from exc
        shutil.rmtree(rb_dir, ignore_errors=True)
        raise UpgradeRollbackError(
            f"覆盖升级中断（{type(exc).__name__}: {exc}），已自动回退到旧版 {prev_version}，用户配置与数据完好。"
        ) from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def list_rollbacks(install_dir: str | Path) -> list[dict]:
    """列出安装目录下所有可用的已提交回退快照（新到旧）。"""
    rb_root = Path(install_dir) / ROLLBACK_DIR
    if not rb_root.is_dir():
        return []
    out = []
    for entry in sorted(rb_root.iterdir(), reverse=True):
        if not entry.is_dir():
            continue
        m_path = entry / "manifest.json"
        if not m_path.is_file():
            continue
        try:
            data = json.loads(m_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("state") == "committed":
            out.append(data)
    return out


def latest_rollback(install_dir: str | Path) -> dict | None:
    rb_root = Path(install_dir) / ROLLBACK_DIR
    ptr = rb_root / "latest.json"
    if ptr.is_file():
        try:
            bid = json.loads(ptr.read_text(encoding="utf-8")).get("backup_id")
            if bid:
                m = rb_root / str(bid) / "manifest.json"
                if m.is_file():
                    data = json.loads(m.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("state") == "committed":
                        return data
        except (OSError, ValueError):
            pass
    items = list_rollbacks(install_dir)
    return items[0] if items else None


def rollback_installation(
    install_dir: str | Path,
    *,
    backup_id: str | None = None,
    restore_config_snapshot: bool = False,
) -> dict:
    """将当前安装回退到指定（或最近一次）历史版本快照。

    - 严格先校验回退快照内所有文件的 SHA-256 哈希；
    - 默认保留当前 config.json 和整个 data/ 目录（升级后新产生的聊天存档不会被抹掉）；
    - 仅当调用方显式指定 restore_config_snapshot=True 时才同时恢复快照时的 config.json。
    """
    target = Path(install_dir)
    rb_root = target / ROLLBACK_DIR
    manifest = None
    if backup_id:
        m_path = rb_root / backup_id / "manifest.json"
        if m_path.is_file():
            manifest = json.loads(m_path.read_text(encoding="utf-8"))
    else:
        manifest = latest_rollback(target)

    if not manifest or manifest.get("state") != "committed":
        raise UpdaterError("没有可用的历史版本回退快照。")

    bid = str(manifest["backup_id"])
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}", bid):
        raise UpdaterError("回退快照编号错误。")
    rb_dir = rb_root / bid
    rb_payload = rb_dir / "payload"
    if not rb_payload.is_dir():
        raise UpdaterError(f"回退快照目录缺失：{bid}")

    expected_hashes = manifest.get("payload_hashes") or {}
    if not isinstance(expected_hashes, dict) or not expected_hashes:
        raise UpdaterError("回退快照缺少文件完整性清单，已拒绝回退。")

    if _collect_file_hashes(rb_payload) != expected_hashes:
        raise UpdaterError("回退快照文件损坏或文件清单不匹配。")
    prev_items = sorted(p.name for p in rb_payload.iterdir())
    if prev_items != sorted(manifest.get("previous_items", [])):
        raise UpdaterError("回退快照目录清单不匹配。")

    # 先把当前版本运行时文件暂存到临时目录，以便万一回退中途出错还能恢复现状
    current_items = _managed_top_items(target)
    _check_conflicts(target, prev_items, current_items)
    stash = target / f"{STAGING_PREFIX}rb_{uuid.uuid4().hex[:8]}"
    stash.mkdir(parents=True, exist_ok=True)
    stashed: list[str] = []
    restored: list[str] = []
    preserve_stash = False
    cfg = target / "config.json"
    cfg_changed = False
    had_config = cfg.is_file()
    try:
        for name in current_items:
            _move_entry(target / name, stash / name)
            stashed.append(name)

        for name in prev_items:
            restored.append(name)
            src = rb_payload / name
            dst = target / name
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)

        if restore_config_snapshot:
            snap_cfg = rb_dir / "config.json.snapshot"
            if snap_cfg.is_file():
                if had_config:
                    shutil.copy2(cfg, stash / "config.json")
                cfg_changed = True
                shutil.copy2(snap_cfg, cfg)

        prev_meta = _read_install_meta(target)
        restored_ver = str(manifest.get("previous_version") or prev_meta.get("version") or "unknown")
        if not (target / INSTALL_META_FILE).is_file():
            write_json(target / INSTALL_META_FILE, {
                "version": restored_ver,
                "restored_from_rollback": bid,
                "restored_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "mode": "rollback",
            })

        manifest["state"] = "rolled_back"
        manifest["rolled_back_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        write_json(rb_dir / "manifest.json", manifest)
        ptr = rb_root / "latest.json"
        if ptr.is_file():
            remaining = list_rollbacks(target)
            if remaining:
                write_json(ptr, {
                    "backup_id": remaining[0]["backup_id"],
                    "previous_version": remaining[0].get("previous_version", "unknown"),
                })
            else:
                ptr.unlink(missing_ok=True)

        return {
            "mode": "rollback",
            "install_dir": str(target),
            "backup_id": bid,
            "restored_version": restored_ver,
            "restored_items": restored,
            "user_data_preserved": True,
            "config_snapshot_restored": bool(restore_config_snapshot),
        }
    except Exception as exc:
        try:
            if cfg_changed:
                if had_config:
                    os.replace(stash / "config.json", cfg)
                else:
                    cfg.unlink(missing_ok=True)
            for name in reversed(restored):
                _remove_entry(target / name)
            for name in reversed(stashed):
                _move_entry(stash / name, target / name)
            manifest["state"] = "committed"
            manifest.pop("rolled_back_at", None)
            write_json(rb_dir / "manifest.json", manifest)
        except Exception as recovery:
            preserve_stash = True
            raise UpgradeRollbackError(f"回退未完成，已保留恢复目录 {stash}：{recovery}") from exc
        raise UpgradeRollbackError(f"回退失败，已恢复回退前状态：{exc}") from exc
    finally:
        if not preserve_stash:
            shutil.rmtree(stash, ignore_errors=True)


def write_update_handoff_script(
    script_path: str | Path,
    *,
    python_exe: str | Path,
    package_path: str | Path,
    install_dir: str | Path,
    expected_sha256: str,
    target_version: str,
    wait_pid: int | None = None,
    relaunch_exe: str | Path | None = None,
) -> Path:
    """生成离线自更新交接脚本（PowerShell）：等待主进程退出 → 校验并覆盖升级 → 失败保留旧版 → 可选重启。"""
    def _ps_quote(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    lines = [
        "$ErrorActionPreference = 'Stop'",
        f"$PythonExe = {_ps_quote(str(python_exe))}",
        f"$PackagePath = {_ps_quote(str(package_path))}",
        f"$InstallDir = {_ps_quote(str(install_dir))}",
        f"$ExpectedSha = {_ps_quote(expected_sha256)}",
        f"$TargetVersion = {_ps_quote(target_version)}",
    ]
    if wait_pid is not None and int(wait_pid) > 0:
        lines.extend([
            f"$WaitPid = {int(wait_pid)}",
            "for ($i = 0; $i -lt 60; $i++) {",
            "  if (-not (Get-Process -Id $WaitPid -ErrorAction SilentlyContinue)) { break }",
            "  Start-Sleep -Milliseconds 250",
            "}",
        ])
    lines.extend([
        "& $PythonExe -X utf8 -m app.updater upgrade $PackagePath $InstallDir --sha256 $ExpectedSha --version $TargetVersion",
        "$rc = $LASTEXITCODE",
        "if ($rc -ne 0) { exit $rc }",
    ])
    if relaunch_exe:
        lines.append(f"Start-Process -FilePath {_ps_quote(str(relaunch_exe))} -WorkingDirectory $InstallDir")

    dest = Path(script_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return dest


def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="EQReply Windows 更新包校验、安装、覆盖升级与回退工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ver = sub.add_parser("verify", help="校验更新包 SHA-256 与结构")
    p_ver.add_argument("package")
    p_ver.add_argument("--sha256", required=True)

    p_inst = sub.add_parser("install", help="全新安装到目标目录")
    p_inst.add_argument("package")
    p_inst.add_argument("install_dir")
    p_inst.add_argument("--sha256", required=True)
    p_inst.add_argument("--version", default="")

    p_upg = sub.add_parser("upgrade", help="安全覆盖升级并创建回退快照")
    p_upg.add_argument("package")
    p_upg.add_argument("install_dir")
    p_upg.add_argument("--sha256", required=True)
    p_upg.add_argument("--version", default="")

    p_rb = sub.add_parser("rollback", help="回退到上一个已安装版本")
    p_rb.add_argument("install_dir")
    p_rb.add_argument("--backup-id", default=None)
    p_rb.add_argument("--restore-config", action="store_true")

    p_st = sub.add_parser("status", help="查看当前安装元数据与可用回退快照")
    p_st.add_argument("install_dir")

    args = parser.parse_args(argv)
    if args.cmd == "verify":
        res = asdict(verify_package(args.package, expected_sha256=args.sha256))
    elif args.cmd == "install":
        res = install_package(args.package, args.install_dir, expected_sha256=args.sha256, version=args.version)
    elif args.cmd == "upgrade":
        res = upgrade_installation(args.package, args.install_dir, expected_sha256=args.sha256, target_version=args.version)
    elif args.cmd == "rollback":
        res = rollback_installation(
            args.install_dir,
            backup_id=args.backup_id,
            restore_config_snapshot=args.restore_config,
        )
    else:
        target = Path(args.install_dir)
        res = {
            "install_meta": _read_install_meta(target),
            "rollbacks": list_rollbacks(target),
        }
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
