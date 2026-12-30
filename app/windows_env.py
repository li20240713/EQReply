# -*- coding: utf-8 -*-
"""干净 Windows 环境自检、OCR 依赖检测、快捷方式管理与安装完整性验证。

所有快捷方式读写均显式接收调用方传入的 .lnk 路径，不会在未授权时修改宿主系统的桌面、
开始菜单或真实用户配置目录。
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import importlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import settings
from app.updater import EXECUTABLE_NAME, INSTALL_META_FILE, REQUIRED_LEGAL_FILES


@dataclass
class OcrCheckResult:
    ok: bool
    backend: str = ""
    models_found: list[str] = field(default_factory=list)
    windows_ocr_available: bool = False
    capture_available: bool = False
    missing: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    guidance: list[str] = field(default_factory=list)
    engine_probed: bool = False


def _find_onnx_models(install_dir: Path | None) -> list[str]:
    candidates: list[Path] = []
    if install_dir is not None:
        candidates.append(install_dir / "_internal" / "rapidocr")
        candidates.append(install_dir / "rapidocr")
    for mod_name in ("rapidocr", "rapidocr_onnxruntime"):
        spec = importlib.util.find_spec(mod_name)
        if spec and spec.submodule_search_locations:
            for loc in spec.submodule_search_locations:
                candidates.append(Path(loc))
    seen: set[str] = set()
    models: list[str] = []
    for base in candidates:
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.onnx")):
            key = str(p.resolve()).lower()
            if key not in seen:
                seen.add(key)
                models.append(p.name)
    return models


def check_ocr_environment(
    install_dir: str | Path | None = None,
    *,
    probe_engine: bool = False,
) -> OcrCheckResult:
    """检测离线 OCR 运行依赖（RapidOCR / ONNX Runtime / .onnx 模型 / 可选 Windows OCR）。"""
    root = Path(install_dir) if install_dir is not None else Path(settings.root_dir())
    missing: list[str] = []
    warnings: list[str] = []
    guidance: list[str] = []
    backend = ""

    if importlib.util.find_spec("numpy") is None:
        missing.append("numpy")
    if importlib.util.find_spec("onnxruntime") is None:
        missing.append("onnxruntime")
        guidance.append("请安装 onnxruntime，并确认系统已安装 Microsoft Visual C++ 2015-2022 Redistributable (x64)。")

    has_v3 = importlib.util.find_spec("rapidocr") is not None
    has_v2 = importlib.util.find_spec("rapidocr_onnxruntime") is not None
    if has_v3:
        backend = "rapidocr"
    elif has_v2:
        backend = "rapidocr_onnxruntime"
        warnings.append("正在使用旧版 rapidocr_onnxruntime 回退引擎，建议升级至 rapidocr>=3.10。")
    else:
        missing.append("rapidocr")
        guidance.append("请运行 pip install -r requirements.txt 安装 rapidocr，或使用完整解压的 Windows 发布包。")

    models_found = _find_onnx_models(root)
    if backend and len(models_found) < 2:
        missing.append("rapidocr-onnx-models")
        guidance.append("未找到完整的 RapidOCR 检测/识别 .onnx 模型，请确认 _internal/rapidocr 目录完整。")

    capture_available = importlib.util.find_spec("windows_capture") is not None
    if not capture_available:
        warnings.append("未检测到 windows_capture，聊天窗口实时采集不可用（离线预览与配置管理仍可使用）。")

    windows_ocr_available = False
    try:
        ocr_win = importlib.import_module("app.ocr_windows")
        windows_ocr_available = bool(ocr_win.available())
    except Exception:
        windows_ocr_available = False
    if not windows_ocr_available:
        warnings.append("Windows.Media.Ocr 不可用（韩/日文界面将回退 RapidOCR，中文/英文微信不受影响）。")

    engine_probed = False
    if probe_engine and not missing:
        try:
            from app.ocr import _RapidOcrEngine

            _RapidOcrEngine()
            engine_probed = True
        except Exception as exc:
            missing.append(f"rapidocr-init:{type(exc).__name__}")
            guidance.append(
                f"RapidOCR 初始化失败（{type(exc).__name__}: {exc}）；"
                "请检查 onnxruntime DLL 与 VC++ 运行库是否完整。"
            )

    ok = len(missing) == 0
    return OcrCheckResult(
        ok=ok,
        backend=backend,
        models_found=models_found,
        windows_ocr_available=windows_ocr_available,
        capture_available=capture_available,
        missing=missing,
        warnings=warnings,
        guidance=guidance,
        engine_probed=engine_probed,
    )


def _norm_win_path(value: str) -> str:
    if not value:
        return ""
    return os.path.normcase(os.path.normpath(str(value).strip()))


def _run_powershell_shortcut(script: str, env_vars: dict[str, str]) -> str:
    env = os.environ.copy()
    env.update(env_vars)
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=20,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise OSError(f"Windows 快捷方式操作失败（exit={completed.returncode}）：{detail[:200]}")
    return completed.stdout


def create_shortcut(
    shortcut_path: str | Path,
    target_path: str | Path,
    *,
    working_dir: str | Path | None = None,
    icon_path: str | Path | None = None,
    arguments: str = "",
    description: str = "EQReply 高情商回复",
) -> dict:
    """在指定路径创建 Windows .lnk 快捷方式（优先 COM/PowerShell，无额外三方依赖）。"""
    if sys.platform != "win32":
        raise OSError("仅 Windows 支持创建 .lnk 快捷方式。")
    lnk = Path(shortcut_path).resolve()
    if lnk.suffix.lower() != ".lnk":
        raise ValueError("快捷方式文件名必须以 .lnk 结尾。")
    tgt = Path(target_path).resolve()
    if not tgt.exists():
        raise FileNotFoundError(f"快捷方式目标不存在：{tgt}")
    wd = Path(working_dir).resolve() if working_dir is not None else tgt.parent
    icon = str(Path(icon_path).resolve()) if icon_path is not None else ""
    lnk.parent.mkdir(parents=True, exist_ok=True)

    # 通过环境变量传参给 WScript.Shell，避免路径中含空格/中文/引号造成脚本注入
    ps = (
        "$shell = New-Object -ComObject WScript.Shell; "
        "$sc = $shell.CreateShortcut($env:EQ_LNK_PATH); "
        "$sc.TargetPath = $env:EQ_LNK_TARGET; "
        "$sc.WorkingDirectory = $env:EQ_LNK_WORKDIR; "
        "$sc.Arguments = $env:EQ_LNK_ARGS; "
        "$sc.Description = $env:EQ_LNK_DESC; "
        "if ($env:EQ_LNK_ICON) { $sc.IconLocation = $env:EQ_LNK_ICON }; "
        "$sc.Save()"
    )
    _run_powershell_shortcut(ps, {
        "EQ_LNK_PATH": str(lnk),
        "EQ_LNK_TARGET": str(tgt),
        "EQ_LNK_WORKDIR": str(wd),
        "EQ_LNK_ARGS": str(arguments or ""),
        "EQ_LNK_DESC": str(description or ""),
        "EQ_LNK_ICON": icon,
    })
    return inspect_shortcut(lnk)


def inspect_shortcut(shortcut_path: str | Path) -> dict:
    """读取 Windows .lnk 快捷方式属性并校验目标与工作目录是否存在。"""
    lnk = Path(shortcut_path).resolve()
    if not lnk.is_file():
        return {
            "path": str(lnk),
            "exists": False,
            "target_path": "",
            "working_dir": "",
            "arguments": "",
            "icon_location": "",
            "description": "",
            "target_exists": False,
            "workdir_exists": False,
        }
    if sys.platform != "win32":
        raise OSError("仅 Windows 支持读取 .lnk 快捷方式。")
    ps = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$shell = New-Object -ComObject WScript.Shell; "
        "$sc = $shell.CreateShortcut($env:EQ_LNK_PATH); "
        "@{target_path=$sc.TargetPath; working_dir=$sc.WorkingDirectory; "
        "arguments=$sc.Arguments; icon_location=$sc.IconLocation; description=$sc.Description} "
        "| ConvertTo-Json -Compress"
    )
    out = _run_powershell_shortcut(ps, {"EQ_LNK_PATH": str(lnk)}).strip()
    data = json.loads(out) if out else {}
    target_path = str(data.get("target_path") or "")
    working_dir = str(data.get("working_dir") or "")
    return {
        "path": str(lnk),
        "exists": True,
        "target_path": target_path,
        "working_dir": working_dir,
        "arguments": str(data.get("arguments") or ""),
        "icon_location": str(data.get("icon_location") or ""),
        "description": str(data.get("description") or ""),
        "target_exists": bool(target_path and Path(target_path).exists()),
        "workdir_exists": bool(working_dir and Path(working_dir).is_dir()),
    }


def verify_or_repair_shortcut(
    shortcut_path: str | Path,
    target_path: str | Path,
    *,
    working_dir: str | Path | None = None,
    icon_path: str | Path | None = None,
    arguments: str = "",
    description: str = "EQReply 高情商回复",
    repair: bool = True,
) -> dict:
    """校验快捷方式是否指向期望的可执行文件与工作目录；损坏或陈旧时自动修复。"""
    expected_target = Path(target_path).resolve()
    expected_wd = Path(working_dir).resolve() if working_dir is not None else expected_target.parent
    info = inspect_shortcut(shortcut_path)
    valid = (
        info["exists"]
        and info["target_exists"]
        and info["workdir_exists"]
        and _norm_win_path(info["target_path"]) == _norm_win_path(str(expected_target))
        and _norm_win_path(info["working_dir"]) == _norm_win_path(str(expected_wd))
        and info["arguments"] == str(arguments or "")
    )
    if valid:
        return {"status": "valid", "repaired": False, "shortcut": info}
    if not repair:
        return {"status": "broken", "repaired": False, "shortcut": info}
    repaired_info = create_shortcut(
        shortcut_path,
        expected_target,
        working_dir=expected_wd,
        icon_path=icon_path,
        arguments=arguments,
        description=description,
    )
    return {"status": "repaired", "repaired": True, "shortcut": repaired_info}


def _check_dir_writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".eqreply_write_probe_{os.getpid()}.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def verify_installation(
    install_dir: str | Path,
    *,
    require_exe: bool = True,
    check_ocr_models: bool = False,
) -> dict:
    """校验安装目录的许可说明、可执行文件、可写性与用户配置/数据留存情况。"""
    root = Path(install_dir).resolve()
    errors: list[str] = []
    warnings: list[str] = []

    if not root.is_dir():
        return {
            "ok": False,
            "install_dir": str(root),
            "errors": [f"安装目录不存在：{root}"],
            "warnings": [],
            "legal_files": {},
            "user_data": {},
        }

    exe_path = root / EXECUTABLE_NAME
    exe_exists = exe_path.is_file()
    if require_exe and not exe_exists:
        errors.append(f"缺少主程序：{EXECUTABLE_NAME}")

    legal_status = {}
    for fname in REQUIRED_LEGAL_FILES:
        p = root / fname
        present = p.is_file() and p.stat().st_size > 0
        legal_status[fname] = present
        if not present:
            errors.append(f"缺少或为空的许可说明文件：{fname}")

    privacy_present = (root / "PRIVACY.md").is_file() and (root / "PRIVACY.md").stat().st_size > 0
    if not privacy_present:
        warnings.append("未找到 PRIVACY.md 隐私说明文件。")

    writable = _check_dir_writable(root)
    if not writable:
        errors.append("安装目录不可写，无法保存 config.json 与 data/。")

    ocr_models = _find_onnx_models(root) if check_ocr_models else []
    if check_ocr_models and len(ocr_models) < 2:
        errors.append("打包目录缺少完整的 RapidOCR .onnx 模型文件。")

    cfg_path = root / "config.json"
    data_path = root / "data"
    meta_path = root / INSTALL_META_FILE
    install_meta = {}
    if meta_path.is_file():
        try:
            install_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            warnings.append("install_meta.json 无法解析。")

    return {
        "ok": len(errors) == 0,
        "install_dir": str(root),
        "executable_exists": exe_exists,
        "writable": writable,
        "legal_files": legal_status,
        "privacy_present": privacy_present,
        "install_meta": install_meta,
        "user_data": {
            "config_exists": cfg_path.is_file(),
            "data_dir_exists": data_path.is_dir(),
            "archive_count": len(list((data_path / "archive").glob("*.json")))
            if (data_path / "archive").is_dir() else 0,
        },
        "ocr_models": ocr_models,
        "errors": errors,
        "warnings": warnings,
    }


def run_preflight(
    install_dir: str | Path | None = None,
    *,
    require_exe: bool = False,
    probe_ocr: bool = False,
) -> dict:
    """运行离线环境预检（安装目录、许可说明、OCR 依赖、配置可读性）。不包含任何密钥或聊天正文。"""
    root = Path(install_dir).resolve() if install_dir is not None else Path(settings.root_dir()).resolve()
    layout = verify_installation(root, require_exe=require_exe, check_ocr_models=False)
    ocr = check_ocr_environment(root, probe_engine=probe_ocr)
    return {
        "ok": bool(layout["ok"] and ocr.ok),
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "install": layout,
        "ocr": asdict(ocr),
    }


def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="EQReply Windows 环境自检与快捷方式工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("preflight", help="执行离线启动前环境与 OCR 依赖自检")
    p_pre.add_argument("--install-dir", default=None)
    p_pre.add_argument("--require-exe", action="store_true")
    p_pre.add_argument("--probe-ocr", action="store_true")

    p_sc = sub.add_parser("shortcut", help="在指定路径创建或修复 Windows 快捷方式")
    p_sc.add_argument("shortcut_path")
    p_sc.add_argument("target_path")
    p_sc.add_argument("--working-dir", default=None)
    p_sc.add_argument("--icon", default=None)
    p_sc.add_argument("--check-only", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "preflight":
        res = run_preflight(args.install_dir, require_exe=args.require_exe, probe_ocr=args.probe_ocr)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    res = verify_or_repair_shortcut(
        args.shortcut_path,
        args.target_path,
        working_dir=args.working_dir,
        icon_path=args.icon,
        repair=not args.check_only,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["status"] in ("valid", "repaired") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
