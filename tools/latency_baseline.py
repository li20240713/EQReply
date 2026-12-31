# -*- coding: utf-8 -*-
"""EQReply 回复延迟与 Windows 稳定性回归基线工具（Issue #10）。

默认严格离线运行：屏蔽 socket.connect，使用虚构私聊用例与可控模拟流，不消耗任何外部额度、
不读取真实聊天存档、不修改注册表或桌面快捷方式。
在线评测必须显式传入 --online、HTTPS --base、--model 以及环境变量 LLM_API_KEY。
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import gc
import json
import math
import os
from pathlib import Path
import platform
import queue
import subprocess
import sys
import threading
import time
import tracemalloc
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from core import fast, runtime, timing
from core.jev_client import JevError

CASES_PATH = ROOT / "benchmark" / "latency_cases.json"
DEFAULT_PERSONA = "我平时用简短自然的中文，熟人可以轻松聊天，不编造事实，不讲大道理。"
CATEGORY_ORDER = ("casual", "invite_change", "emotional_vent")
CATEGORY_LABELS = {
    "casual": "闲聊",
    "invite_change": "邀约变更",
    "emotional_vent": "情绪倾诉",
}


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def read_process_memory_kib() -> dict[str, int | None]:
    """读取当前进程内存占用（Windows 走 Win32 GetProcessMemoryInfo，无额外依赖）。"""
    traced_cur, traced_peak = (0, 0)
    if tracemalloc.is_tracing():
        traced_cur, traced_peak = tracemalloc.get_traced_memory()
    rss_kib = peak_rss_kib = private_kib = None
    if sys.platform == "win32":
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            fn = getattr(k32, "K32GetProcessMemoryInfo", None)
            if fn is None:
                psapi = ctypes.WinDLL("psapi", use_last_error=True)
                fn = psapi.GetProcessMemoryInfo
            fn.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ProcessMemoryCounters), wintypes.DWORD)
            fn.restype = wintypes.BOOL
            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
            if fn(k32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
                rss_kib = int(counters.WorkingSetSize // 1024)
                peak_rss_kib = int(counters.PeakWorkingSetSize // 1024)
                private_kib = int(counters.PagefileUsage // 1024)
        except Exception:
            pass
    return {
        "rss_kib": rss_kib,
        "peak_rss_kib": peak_rss_kib,
        "private_kib": private_kib,
        "traced_current_kib": int(traced_cur // 1024),
        "traced_peak_kib": int(traced_peak // 1024),
    }


def collect_environment() -> dict[str, Any]:
    """采集脱敏运行环境元信息（不含用户名、主机名、路径密钥）。"""
    return {
        "os": platform.platform(),
        "platform": sys.platform,
        "python": platform.python_version(),
        "machine": platform.machine(),
        "processor": platform.processor() or "unknown",
        "cpu_count": os.cpu_count() or 0,
    }


def load_cases(path: Path = CASES_PATH) -> dict[str, Any]:
    """加载并校验三类虚构私聊用例集。"""
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    cases = data.get("cases") or []
    if not cases:
        raise ValueError("latency_cases.json contains no cases")
    seen_ids: set[str] = set()
    for item in cases:
        cid = item.get("id")
        cat = item.get("category")
        msgs = item.get("messages") or []
        if not cid or cid in seen_ids:
            raise ValueError(f"Duplicate or missing case id: {cid}")
        if cat not in CATEGORY_LABELS:
            raise ValueError(f"Unknown category {cat!r} in case {cid}")
        if not msgs or msgs[-1][0] != "her":
            raise ValueError(f"Case {cid} must end with a 'her' message")
        for turn in msgs:
            if len(turn) < 2 or turn[0] not in ("her", "me") or not str(turn[1]).strip():
                raise ValueError(f"Invalid message turn in case {cid}: {turn!r}")
            if len(turn) > 2 and turn[2]:
                raise ValueError(f"Case {cid} must be private chat only (no group speaker)")
        seen_ids.add(cid)
    return data


def nearest_rank_percentile(values: list[float], quantile: float) -> float | None:
    """最邻近上位秩分位数，与 benchmark/report.py 口径一致。"""
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * quantile) - 1))
    return round(float(ordered[idx]), 1)


def _metric_summary(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "p50": None, "p95": None, "min": None, "max": None}
    return {
        "count": len(values),
        "p50": nearest_rank_percentile(values, 0.50),
        "p95": nearest_rank_percentile(values, 0.95),
        "min": round(float(min(values)), 1),
        "max": round(float(max(values)), 1),
    }


def summarize_latency_rows(
    rows: list[dict[str, Any]],
    targets_ms: dict[str, int] | None = None,
) -> dict[str, Any]:
    """按全量与三类场景汇总首字、首条可用预览、完整三档的 P50/P95 及异常明细。"""
    targets = targets_ms or {
        "casual_preview_min": 1000,
        "casual_preview_max": 2000,
        "casual_full_min": 3000,
        "casual_full_max": 5000,
    }

    def aggregate(subset: list[dict[str, Any]], category_id: str) -> dict[str, Any]:
        n = len(subset)
        ttft_vals = [float(r["ttft_ms"]) for r in subset if r.get("ttft_ms") is not None]
        preview_vals = [float(r["preview_ms"]) for r in subset if r.get("preview_ms") is not None]
        full_vals = [
            float(r["full_ms"])
            for r in subset
            if r.get("full_three_tier") and r.get("full_ms") is not None
        ]
        overhead_vals = [
            float(r["local_overhead_ms"])
            for r in subset
            if r.get("local_overhead_ms") is not None
        ]

        timeouts = sum(1 for r in subset if r.get("timed_out"))
        retry_cases = sum(1 for r in subset if int(r.get("retries") or 0) > 0)
        total_retries = sum(int(r.get("retries") or 0) for r in subset)
        fallback_cases = sum(1 for r in subset if not r.get("error") and int(r.get("local_fallback_slots") or 0) > 0)
        fallback_slots = sum(int(r.get("local_fallback_slots") or 0) for r in subset if not r.get("error"))
        missing_preview = sum(1 for r in subset if r.get("missing_preview"))
        other_errors = sum(1 for r in subset if r.get("error") and not r.get("timed_out"))

        preview_stats = _metric_summary(preview_vals)
        full_stats = _metric_summary(full_vals)
        p_max = targets["casual_preview_max"]
        f_max = targets["casual_full_max"]
        preview_within = sum(1 for v in preview_vals if v <= p_max)
        full_within = sum(1 for v in full_vals if v <= f_max)

        return {
            "category": category_id,
            "label": CATEGORY_LABELS.get(category_id, "总计"),
            "sample_count": n,
            "ttft_ms": _metric_summary(ttft_vals),
            "preview_ms": preview_stats,
            "full_three_tier_ms": full_stats,
            "local_overhead_ms": _metric_summary(overhead_vals),
            "anomalies": {
                "timeouts": timeouts,
                "timeout_rate": round(timeouts / n, 4) if n else 0.0,
                "retry_cases": retry_cases,
                "total_retries": total_retries,
                "retry_rate": round(retry_cases / n, 4) if n else 0.0,
                "local_fallback_cases": fallback_cases,
                "local_fallback_slots": fallback_slots,
                "local_fallback_rate": round(fallback_cases / n, 4) if n else 0.0,
                "missing_preview_cases": missing_preview,
                "missing_preview_rate": round(missing_preview / n, 4) if n else 0.0,
                "other_errors": other_errors,
            },
            "target_check": {
                "reference_target": "普通聊天首条可用预览 1～2 秒、完整三档 3～5 秒",
                "preview_target_ms": [targets["casual_preview_min"], p_max],
                "full_target_ms": [targets["casual_full_min"], f_max],
                "preview_within_max_count": preview_within,
                "preview_within_max_rate": round(preview_within / n, 4) if n else 0.0,
                "full_within_max_count": full_within,
                "full_within_max_rate": round(full_within / n, 4) if n else 0.0,
                "preview_p50_le_2s": preview_stats["p50"] is not None and preview_stats["p50"] <= p_max,
                "preview_p95_le_2s": preview_stats["p95"] is not None and preview_stats["p95"] <= p_max,
                "full_p50_le_5s": full_stats["p50"] is not None and full_stats["p50"] <= f_max,
                "full_p95_le_5s": full_stats["p95"] is not None and full_stats["p95"] <= f_max,
            },
        }

    by_category = {}
    for cat in CATEGORY_ORDER:
        sub = [r for r in rows if r.get("category") == cat]
        if sub:
            by_category[cat] = aggregate(sub, cat)
    return {
        "percentile_method": "nearest_rank",
        "overall": aggregate(rows, "overall"),
        "by_category": by_category,
    }


class _VirtualClock:
    """可控虚拟时钟：仅用于离线延迟模拟与加速长跑，严格独立于真实墙钟。"""

    def __init__(self, start: float = 1000.0):
        self.now = float(start)

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)


def _offline_mock_stream_call(case: dict[str, Any], clock: _VirtualClock, profile: str):
    """构造可控离线模拟流式模型，经由真实 core.fast.generate + core.runtime.request 执行。"""
    timing_cfg = case["offline_profile"]
    ttft_s = timing_cfg["ttft_ms"] / 1000.0
    preview_s = timing_cfg["preview_ms"] / 1000.0
    full_s = timing_cfg["full_ms"] / 1000.0
    fault = case.get("mixed_fault") if profile == "mixed" else None
    reply_obj = dict(case["offline_reply"])
    calls = {"count": 0}

    def fake_chat(protocol, base_url, api_key, model, system, user_turns, **kwargs):
        calls["count"] += 1
        on_chunk = kwargs.get("on_chunk")
        cancelled = kwargs.get("cancelled")
        if cancelled and cancelled():
            return ""

        if fault == "timeout":
            clock.advance(min(float(kwargs.get("timeout") or 12.0), 12.0))
            raise TimeoutError("simulated upstream timeout")

        if fault == "retry_once" and calls["count"] == 1:
            clock.advance(0.45)
            raise JevError("simulated transient 503", 503)

        if fault == "local_fallback":
            # 刻意让 medium 触发套话拦截（tone.issue），保留 high 预览同时迫使 fast.finish 为该档位补本地备选。
            payload = {
                "high": reply_obj["high"],
                "medium": "作为AI，我完全理解你的感受，建议您可以尝试调整计划",
                "low": reply_obj["low"],
            }
        else:
            payload = reply_obj

        if fault == "missing_preview":
            # 字段顺序把 medium 放前面，使流式 preview 正则无法在收尾前提前识别 high 预览。
            raw = json.dumps(
                {"medium": payload["medium"], "low": payload["low"], "high": payload["high"]},
                ensure_ascii=False,
            )
            clock.advance(ttft_s)
            if on_chunk:
                on_chunk(raw[:12])
            clock.advance(max(0.0, full_s - ttft_s))
            if on_chunk:
                on_chunk(raw)
            return raw

        high_part = '{"high":' + json.dumps(payload["high"], ensure_ascii=False) + ","
        rest_part = (
            '"medium":'
            + json.dumps(payload["medium"], ensure_ascii=False)
            + ',"low":'
            + json.dumps(payload["low"], ensure_ascii=False)
            + "}"
        )
        raw = high_part + rest_part

        clock.advance(ttft_s)
        if on_chunk:
            on_chunk(high_part[:8])
        clock.advance(max(0.0, preview_s - ttft_s))
        if on_chunk:
            on_chunk(high_part)
        clock.advance(max(0.0, full_s - preview_s))
        if on_chunk:
            on_chunk(raw)
        return raw

    return fake_chat, fault


def run_latency_baseline(
    *,
    cases_path: Path = CASES_PATH,
    categories: list[str] | None = None,
    limit: int | None = None,
    profile: str = "mixed",
    online: bool = False,
    base_url: str = "",
    model: str = "",
    timeout: float = 15.0,
    online_retry: bool = False,
) -> dict[str, Any]:
    """执行三类虚构私聊延迟基线评测。默认严格离线，仅在 online=True 时允许外部请求。"""
    dataset = load_cases(cases_path)
    selected = list(dataset["cases"])
    if categories:
        allowed = set(categories)
        selected = [c for c in selected if c["category"] in allowed]
    if limit is not None:
        selected = selected[: max(1, int(limit))]
    if not selected:
        raise ValueError("No latency cases matched the requested filter")

    if online:
        parsed = urlsplit(base_url or "")
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("在线评测必须提供合法的 HTTPS --base 地址。")
        if not (model or "").strip():
            raise ValueError("在线评测必须显式指定 --model。")
        if not (os.environ.get("LLM_API_KEY") or "").strip():
            raise ValueError("在线评测需要先在环境变量中设置 LLM_API_KEY。")

    wall_start = time.perf_counter()
    tested_at_utc = datetime.now(timezone.utc).isoformat()
    tested_at_local = datetime.now().astimezone().isoformat()
    rows: list[dict[str, Any]] = []
    simulated_total_s = 0.0

    pool = runtime.Scheduler()
    saved_latest = timing.latest.copy()

    def execute_one(case: dict[str, Any]) -> dict[str, Any]:
        nonlocal simulated_total_s
        msgs = [(m[0], m[1], None, idx + 1) for idx, m in enumerate(case["messages"])]
        keep = int(case.get("keep") or 12)
        if online:
            t_wall0 = time.perf_counter()
            trace = timing.Trace(time.monotonic())
            token = timing.current.set(trace)

            def on_preview(_val):
                if trace.preview is None:
                    trace.preview = time.monotonic()

            error = None
            timed_out = False
            local_slots: list[int] = []
            try:
                res = fast.generate(
                    msgs,
                    DEFAULT_PERSONA,
                    provider="custom_openai",
                    model=model,
                    base_url=base_url,
                    keep=keep,
                    note=case.get("note", ""),
                    target=None,
                    memory=None,
                    timeout=timeout,
                    on_preview=on_preview,
                    retry=online_retry,
                )
                local_slots = list(res.get("local") or [])
            except Exception as exc:
                code = runtime.category(exc)
                timed_out = code == 408
                error = f"{type(exc).__name__}({code})" if code else type(exc).__name__
            finally:
                end_t = time.monotonic()
                timing.current.reset(token)
            start_t = trace.api or trace.started
            ttft_ms = round((trace.first - start_t) * 1000, 1) if trace.first is not None else None
            preview_ms = round((trace.preview - start_t) * 1000, 1) if trace.preview is not None else None
            full_ms = round((end_t - start_t) * 1000, 1) if error is None else None
            wall_ms = round((time.perf_counter() - t_wall0) * 1000, 2)
            attempts = int(trace.attempts)
            return {
                "id": case["id"],
                "category": case["category"],
                "category_label": CATEGORY_LABELS[case["category"]],
                "injected_fault": None,
                "attempts": attempts,
                "retries": max(0, attempts - 1),
                "timed_out": timed_out,
                "error": error,
                "ttft_ms": ttft_ms,
                "preview_ms": preview_ms,
                "full_ms": full_ms,
                "local_fallback_slots": len(local_slots),
                "full_three_tier": error is None and len(local_slots) == 0,
                "missing_preview": preview_ms is None,
                "prompt_chars": int(trace.chars),
                "local_overhead_ms": wall_ms,
            }

        # 离线可控虚拟时钟模式：真实走 fast.generate -> runtime.request -> timing.Trace -> preview/finish
        clock = _VirtualClock(1000.0)
        fake_chat, injected_fault = _offline_mock_stream_call(case, clock, profile)
        t_wall0 = time.perf_counter()
        trace = timing.Trace(clock.monotonic())
        token = timing.current.set(trace)

        def on_preview(_val):
            if trace.preview is None:
                trace.preview = clock.monotonic()

        error = None
        timed_out = False
        local_slots = []
        with (
            patch.object(timing, "monotonic", clock.monotonic),
            patch.object(runtime, "time", clock),
            patch.object(fast, "time", clock),
            patch.object(fast.draft, "chat", side_effect=fake_chat),
            patch.object(fast.draft, "_api_key", return_value="offline-mock-key"),
        ):
            try:
                res = fast.generate(
                    msgs,
                    DEFAULT_PERSONA,
                    provider="custom_openai",
                    model="offline-mock-stream-v1",
                    base_url="https://offline.invalid/v1",
                    keep=keep,
                    note=case.get("note", ""),
                    target=None,
                    memory=None,
                    timeout=12.0,
                    on_preview=on_preview,
                    retry=True,
                )
                local_slots = list(res.get("local") or [])
            except Exception as exc:
                code = runtime.category(exc)
                timed_out = code == 408
                error = f"{type(exc).__name__}({code})" if code else type(exc).__name__
            finally:
                end_t = clock.monotonic()
                timing.current.reset(token)

        wall_ms = round((time.perf_counter() - t_wall0) * 1000, 2)
        start_t = trace.api or trace.started
        simulated_total_s += max(0.0, end_t - start_t)
        ttft_ms = round((trace.first - start_t) * 1000, 1) if trace.first is not None else None
        preview_ms = round((trace.preview - start_t) * 1000, 1) if trace.preview is not None else None
        full_ms = round((end_t - start_t) * 1000, 1) if error is None else None
        attempts = int(trace.attempts)
        return {
            "id": case["id"],
            "category": case["category"],
            "category_label": CATEGORY_LABELS[case["category"]],
            "injected_fault": injected_fault,
            "attempts": attempts,
            "retries": max(0, attempts - 1),
            "timed_out": timed_out,
            "error": error,
            "ttft_ms": ttft_ms,
            "preview_ms": preview_ms,
            "full_ms": full_ms,
            "local_fallback_slots": len(local_slots),
            "full_three_tier": error is None and len(local_slots) == 0,
            "missing_preview": preview_ms is None,
            "prompt_chars": int(trace.chars),
            "local_overhead_ms": wall_ms,
        }

    try:
        if online:
            with patch.object(runtime, "pool", pool):
                for item in selected:
                    rows.append(execute_one(item))
        else:
            with (
                patch.object(runtime, "pool", pool),
                patch("socket.socket.connect", side_effect=AssertionError("offline baseline forbids network access")),
            ):
                for item in selected:
                    rows.append(execute_one(item))
    finally:
        timing.latest.clear()
        timing.latest.update(saved_latest)

    wall_s = round(time.perf_counter() - wall_start, 3)
    summary = summarize_latency_rows(rows, dataset.get("targets_ms"))
    return {
        "metadata": {
            "model": model if online else f"offline-mock-stream-v1 ({profile})",
            "mode": "online_live" if online else "offline_simulated",
            "clock_mode": "real_wall_clock" if online else "accelerated_virtual_clock",
            "profile": "live" if online else profile,
            "sample_count": len(rows),
            "category_counts": {
                cat: sum(1 for r in rows if r["category"] == cat)
                for cat in CATEGORY_ORDER
            },
            "tested_at_utc": tested_at_utc,
            "tested_at_local": tested_at_local,
            "real_wall_clock_s": wall_s,
            "simulated_span_s": None if online else round(simulated_total_s, 3),
            "environment": collect_environment(),
            "boundary_note": (
                "在线实测模式：所有延迟均为真实墙钟耗时。"
                if online
                else "离线模拟模式：TTFT/预览/完整三档耗时由可控虚拟时钟流式桩产生（accelerated_virtual_clock），"
                "提示词拼装/guard/tone/preview/finish 走真实本地代码路径（local_overhead_ms 为真实 CPU 墙钟耗时）；"
                "0 外部网络调用，未调用在线真模型。"
            ),
        },
        "summary": summary,
        "rows": rows,
    }


def _synth_chat_frame(messages: list[tuple[str, str]], width: int = 960, height: int = 720, font_size: int = 24):
    """在内存中绘制纯虚构聊天测试帧（不落盘、不含真实对话），用于重复 OCR 稳定性验证。"""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    bg = (237, 237, 237)
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)
    font_candidates = [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ]
    font_path = next((p for p in font_candidates if os.path.exists(p)), None)
    font = ImageFont.truetype(font_path, font_size) if font_path else ImageFont.load_default()
    y = 32
    for who, text in messages:
        tw = draw.textlength(text, font=font) if hasattr(draw, "textlength") else len(text) * font_size
        bw = int(tw) + 34
        bh = font_size + 26
        x = width - 72 - bw if who == "me" else 72
        bubble_color = (149, 236, 105) if who == "me" else (255, 255, 255)
        draw.rounded_rectangle([x, y, x + bw, y + bh], radius=8, fill=bubble_color)
        draw.text((x + 17, y + 11), text, font=font, fill=(15, 15, 15))
        y += bh + 22
    return np.asarray(img, dtype=np.uint8), np.array(bg, dtype=int)


def _check_cold_start(runs: int = 3) -> dict[str, Any]:
    """Windows 冷启动验证：真实子进程运行 main.py --startup-check 与 --preflight-check。"""
    mem_start = read_process_memory_kib()
    t0 = time.perf_counter()
    durations_ms: list[float] = []
    exit_codes: list[int] = []
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"

    for i in range(max(1, runs)):
        run_env = env.copy()
        run_env["EQREPLY_INSTANCE_NAME"] = rf"Local\EQReply.Baseline.Cold.{uuid4().hex}.{i}"
        s0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", str(ROOT / "main.py"), "--startup-check"],
            cwd=str(ROOT),
            env=run_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        durations_ms.append(round((time.perf_counter() - s0) * 1000, 1))
        exit_codes.append(int(proc.returncode))

    pre = subprocess.run(
        [sys.executable, "-X", "utf8", str(ROOT / "main.py"), "--preflight-check"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    preflight_ok = pre.returncode == 0
    preflight_backend = ""
    try:
        preflight_data = json.loads(pre.stdout)
        preflight_backend = str((preflight_data.get("ocr") or {}).get("backend") or "")
    except Exception:
        pass

    wall_s = round(time.perf_counter() - t0, 3)
    mem_end = read_process_memory_kib()
    passed = all(code == 0 for code in exit_codes) and preflight_ok
    return {
        "name": "cold_start",
        "label": "冷启动（真实子进程）",
        "passed": passed,
        "execution_type": "real_wall_clock",
        "wall_clock_s": wall_s,
        "simulated_duration_s": None,
        "memory": _memory_diff(mem_start, mem_end),
        "queue_depth": {
            "max_worker_queue": 0,
            "max_results_queue": 0,
            "end_worker_queue": 0,
            "end_results_queue": 0,
            "end_active_requests": 0,
        },
        "details": {
            "runs": len(durations_ms),
            "durations_ms": durations_ms,
            "latency_ms": _metric_summary(durations_ms),
            "exit_codes": exit_codes,
            "preflight_ok": preflight_ok,
            "ocr_backend": preflight_backend,
        },
    }


def _check_single_instance_wake() -> dict[str, Any]:
    """Windows 重复启动唤醒（单实例事件 + 最小化窗口恢复逻辑）实测。"""
    mem_start = read_process_memory_kib()
    t0 = time.perf_counter()
    if sys.platform != "win32":
        return {
            "name": "single_instance_wake",
            "label": "重复启动唤醒（单实例）",
            "passed": False,
            "execution_type": "real_wall_clock",
            "wall_clock_s": 0.0,
            "simulated_duration_s": None,
            "memory": _memory_diff(mem_start, read_process_memory_kib()),
            "queue_depth": {
                "max_worker_queue": 0,
                "max_results_queue": 0,
                "end_worker_queue": 0,
                "end_results_queue": 0,
                "end_active_requests": 0,
            },
            "details": {"skipped": True, "reason": "non-Windows platform"},
        }

    from app.instance import Instance
    from app.overlay import Overlay

    event_name = rf"Local\EQReply.Baseline.Wake.{uuid4().hex}"
    primary = Instance(event_name)
    wake_detected = False
    auto_reset_ok = False
    second_exit_code = -1
    wake_ms = None
    restart_primary = False
    minimized_restored = False

    try:
        assert primary.primary and not primary.requested()
        env = os.environ.copy()
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["EQREPLY_INSTANCE_NAME"] = event_name
        s0 = time.perf_counter()
        second = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(ROOT / "main.py"), "--startup-check"],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        wake_detected = primary.wait_requested(10000)
        wake_ms = round((time.perf_counter() - s0) * 1000, 1)
        second_exit_code = int(second.wait(timeout=15))
        auto_reset_ok = not primary.requested()
    finally:
        primary.close()

    restarted = Instance(event_name)
    try:
        restart_primary = bool(restarted.primary)
    finally:
        restarted.close()

    # 验证最小化后唤醒调用链（showNormal -> show -> raise_ -> activateWindow）
    fake_win = Mock()
    fake_win.isMinimized.return_value = True
    fake_ov = SimpleNamespace(win=fake_win)
    Overlay.wake(fake_ov)
    minimized_restored = (
        fake_win.showNormal.call_count == 1
        and fake_win.show.call_count == 1
        and fake_win.raise_.call_count == 1
        and fake_win.activateWindow.call_count == 1
    )

    wall_s = round(time.perf_counter() - t0, 3)
    mem_end = read_process_memory_kib()
    passed = wake_detected and auto_reset_ok and second_exit_code == 0 and restart_primary and minimized_restored
    return {
        "name": "single_instance_wake",
        "label": "重复启动唤醒（单实例）",
        "passed": passed,
        "execution_type": "real_wall_clock",
        "wall_clock_s": wall_s,
        "simulated_duration_s": None,
        "memory": _memory_diff(mem_start, mem_end),
        "queue_depth": {
            "max_worker_queue": 0,
            "max_results_queue": 0,
            "end_worker_queue": 0,
            "end_results_queue": 0,
            "end_active_requests": 0,
        },
        "details": {
            "wake_detected": wake_detected,
            "wake_signal_ms": wake_ms,
            "second_process_exit_code": second_exit_code,
            "event_auto_reset": auto_reset_ok,
            "clean_restart_primary": restart_primary,
            "minimized_restore_verified": minimized_restored,
        },
    }


class _HeadlessOverlay:
    """无界面轻量 UI 桩：用于验证快速切换、长跑和过期请求隔离。"""

    def __init__(self):
        self.chat = ""
        self.shown_map: dict[str, dict[str, Any]] = {}
        self.preview_map: dict[str, str] = {}
        self.busy = False
        self.show_count = 0
        self.preview_count = 0
        self.late_offers = 0
        self.scheduled: list[Any] = []

    def current_chat(self) -> str:
        return self.chat

    def set_chat(self, title: str) -> None:
        self.chat = title

    def leave_chat(self) -> None:
        self.chat = ""

    def set_busy(self, busy: bool) -> None:
        self.busy = bool(busy)

    def invalidate_replies(self) -> None:
        self.preview_map.pop(self.chat, None)

    def set_status(self, *_args, **_kwargs) -> None:
        pass

    def log(self, *_args, **_kwargs) -> None:
        pass

    def log_message(self, *_args, **_kwargs) -> None:
        pass

    def after(self, _ms: int, fn) -> None:
        self.scheduled.append(fn)

    def preview_reply(self, text: str) -> None:
        self.preview_count += 1
        self.preview_map[self.chat] = text

    def show(self, value: dict[str, Any]) -> None:
        self.show_count += 1
        self.shown_map[self.chat] = value

    def offer_late(self, _value: dict[str, Any]) -> None:
        self.late_offers += 1

    def update_insight(self, _value: dict[str, Any]) -> None:
        pass


def _check_rapid_switch(cycles: int = 120) -> dict[str, Any]:
    """快速切换会话与过期请求不覆盖新建议压力验证（真实墙钟）。"""
    import main

    mem_start = read_process_memory_kib()
    t0 = time.perf_counter()
    ui = _HeadlessOverlay()
    worker_q: queue.Queue = queue.Queue()
    res_q: queue.Queue = queue.Queue()
    chats: dict[str, Any] = {}
    state: dict[str, Any] = {"chat": "", "area": None, "job": None, "backfill": False, "app": "wechat"}
    pool = runtime.Scheduler()
    fake_settings = Mock()
    fake_settings.memory_enabled.return_value = False
    fake_settings.has_llm_key.return_value = True
    fake_settings.has_jev_key.return_value = False
    fake_settings.context.return_value = 12
    fake_settings.auto_learn.return_value = False

    max_wq = 0
    max_rq = 0
    stale_injected = 0
    stale_overwrites = 0
    cross_chat_leaks = 0
    prev_jobs: list[tuple[str, dict[str, Any]]] = []
    chat_names = [f"虚构好友{i:02d}" for i in range(8)]
    saved_latest = timing.latest.copy()

    try:
        with (
            patch.multiple(
                main,
                ov=ui,
                q=worker_q,
                results=res_q,
                chats=chats,
                state=state,
                settings=fake_settings,
                preferences=None,
                create=True,
            ),
            patch.object(runtime, "pool", pool),
            patch("socket.socket.connect", side_effect=AssertionError("offline only")),
        ):
            for i in range(max(10, cycles)):
                title = chat_names[i % len(chat_names)]
                worker_q.put(("chat", title))
                worker_q.put(
                    (
                        "lines",
                        title,
                        [("her", None, f"第{i}轮虚构消息", None)],
                        (0, 0, 400, 500),
                        None,
                        time.monotonic(),
                        time.monotonic(),
                        12.0,
                    )
                )
                max_wq = max(max_wq, worker_q.qsize())
                main.drain()
                current_job = state["job"]
                assert current_job is not None and current_job["title"] == title

                # 故意注入之前旧会话/旧版本的过期 preview 与 reply，确认绝不覆盖当前会话
                if prev_jobs:
                    old_title, old_job = prev_jobs[-1]
                    res_q.put((old_job, "preview", {"best_reply": f"STALE_PREVIEW_{old_title}"}))
                    res_q.put(
                        (
                            old_job,
                            "reply",
                            {
                                "candidates": [f"STALE_REPLY_{old_title}", "旧中", "旧低"],
                                "levels": ["high", "medium", "low"],
                                "best_index": 0,
                                "best_reply": f"STALE_REPLY_{old_title}",
                                "local": [],
                                "answers": {},
                            },
                        )
                    )
                    stale_injected += 2

                # 注入当前有效会话的正确结果
                fresh_tag = f"FRESH_{title}_{i}"
                res_q.put((current_job, "preview", {"best_reply": fresh_tag}))
                res_q.put(
                    (
                        current_job,
                        "reply",
                        {
                            "candidates": [fresh_tag, "平实回复", "简短回复"],
                            "levels": ["high", "medium", "low"],
                            "best_index": 0,
                            "best_reply": fresh_tag,
                            "local": [],
                            "answers": {},
                        },
                    )
                )
                max_rq = max(max_rq, res_q.qsize())
                main.process_replies()

                shown = ui.shown_map.get(title)
                if not shown or shown["best_reply"] != fresh_tag:
                    stale_overwrites += 1
                if any("STALE_" in str(v.get("best_reply", "")) for v in ui.shown_map.values()):
                    cross_chat_leaks += 1
                if chats[title]["result"] is None or chats[title]["result"]["best_reply"] != fresh_tag:
                    stale_overwrites += 1

                # 再次在已展示之后延迟注入旧 job 回复，验证不会覆盖新建议
                if prev_jobs:
                    old_title, old_job = prev_jobs[-1]
                    res_q.put(
                        (
                            old_job,
                            "reply",
                            {
                                "candidates": [f"LATE_STALE_{old_title}", "旧中", "旧低"],
                                "levels": ["high", "medium", "low"],
                                "best_index": 0,
                                "best_reply": f"LATE_STALE_{old_title}",
                                "local": [],
                                "answers": {},
                            },
                        )
                    )
                    stale_injected += 1
                    main.process_replies()
                    if ui.shown_map[title]["best_reply"] != fresh_tag:
                        stale_overwrites += 1

                prev_jobs.append((title, current_job))
                if len(prev_jobs) > 4:
                    prev_jobs.pop(0)
    finally:
        timing.latest.clear()
        timing.latest.update(saved_latest)

    wall_s = round(time.perf_counter() - t0, 3)
    mem_end = read_process_memory_kib()
    passed = (
        stale_overwrites == 0
        and cross_chat_leaks == 0
        and worker_q.qsize() == 0
        and res_q.qsize() == 0
        and pool.active == 0
    )
    return {
        "name": "rapid_switch",
        "label": "快速切换会话与过期拦截",
        "passed": passed,
        "execution_type": "real_wall_clock",
        "wall_clock_s": wall_s,
        "simulated_duration_s": None,
        "memory": _memory_diff(mem_start, mem_end),
        "queue_depth": {
            "max_worker_queue": max_wq,
            "max_results_queue": max_rq,
            "end_worker_queue": worker_q.qsize(),
            "end_results_queue": res_q.qsize(),
            "end_active_requests": pool.active,
        },
        "details": {
            "switch_cycles": max(10, cycles),
            "distinct_chats": len(chat_names),
            "stale_events_injected": stale_injected,
            "stale_overwrites": stale_overwrites,
            "cross_chat_leaks": cross_chat_leaks,
            "fresh_shows": ui.show_count,
        },
    }


def _check_network_recovery() -> dict[str, Any]:
    """断网、重试、熔断冷却与恢复验证（冷却窗口采用加速虚拟时钟并显式标注）。"""
    mem_start = read_process_memory_kib()
    t0 = time.perf_counter()
    clock = _VirtualClock(2000.0)
    pool = runtime.Scheduler()
    key = ("https://offline.invalid/v1", "offline-mock-stream-v1")
    upstream_calls = 0

    def send(side_effect_fn):
        return runtime.request(
            side_effect_fn,
            "openai",
            key[0],
            "offline-key",
            key[1],
            "system",
            ["user"],
            fast=True,
            timeout=10,
        )

    baseline_ok = False
    transient_recovered = False
    transient_attempts = 0
    outage_failures = 0
    blocked_during_cooldown = False
    calls_during_cooldown = 0
    recovered_after_cooldown = False

    with (
        patch.object(runtime, "pool", pool),
        patch.object(runtime, "time", clock),
        patch("socket.socket.connect", side_effect=AssertionError("offline only")),
    ):
        # 1. 正常基线
        baseline_ok = send(lambda *a, **k: "ok") == "ok"

        # 2. 单次瞬断自动重试恢复
        def flaky(*_a, **_k):
            nonlocal transient_attempts
            transient_attempts += 1
            if transient_attempts == 1:
                raise ConnectionError("simulated drop")
            return "recovered"

        transient_recovered = send(flaky) == "recovered" and transient_attempts == 2

        # 3. 持续断网 3 次触发 30 秒冷却熔断
        def always_down(*_a, **_k):
            nonlocal upstream_calls
            upstream_calls += 1
            raise ConnectionError("network unreachable")

        for _ in range(3):
            try:
                send(always_down)
            except ConnectionError:
                outage_failures += 1

        # 4. 冷却期内快速失败，不继续冲击上游
        before_cool = upstream_calls
        try:
            send(always_down)
        except runtime.Cooling:
            blocked_during_cooldown = True
        calls_during_cooldown = upstream_calls - before_cool

        # 5. 虚拟时钟推进 31 秒越过冷却窗口，网络恢复
        clock.advance(31.0)
        recovered_after_cooldown = send(lambda *a, **k: "online-again") == "online-again"

    simulated_span = round(clock.monotonic() - 2000.0, 2)
    wall_s = round(time.perf_counter() - t0, 3)
    mem_end = read_process_memory_kib()
    passed = (
        baseline_ok
        and transient_recovered
        and outage_failures == 3
        and blocked_during_cooldown
        and calls_during_cooldown == 0
        and recovered_after_cooldown
        and pool.active == 0
    )
    return {
        "name": "network_recovery",
        "label": "断网重试、熔断冷却与恢复",
        "passed": passed,
        "execution_type": "accelerated_simulation",
        "wall_clock_s": wall_s,
        "simulated_duration_s": simulated_span,
        "memory": _memory_diff(mem_start, mem_end),
        "queue_depth": {
            "max_worker_queue": 0,
            "max_results_queue": 0,
            "end_worker_queue": 0,
            "end_results_queue": 0,
            "end_active_requests": pool.active,
        },
        "details": {
            "baseline_ok": baseline_ok,
            "transient_disconnect_recovered": transient_recovered,
            "transient_attempts": transient_attempts,
            "sustained_outage_failures": outage_failures,
            "circuit_breaker_blocked": blocked_during_cooldown,
            "upstream_calls_during_cooldown": calls_during_cooldown,
            "recovered_after_31s_virtual_cooldown": recovered_after_cooldown,
        },
    }


def _check_repeated_ocr(repeats: int = 12) -> dict[str, Any]:
    """重复 OCR 真实推理与去重/内存稳定性验证（使用内存合成虚构聊天帧，不落盘）。"""
    from app.ocr import Reader

    mem_start = read_process_memory_kib()
    t0 = time.perf_counter()
    base_msgs = [
        ("her", "周末天气不错，要不要去公园走走"),
        ("me", "行啊，你大概几点方便"),
        ("her", "下午三点左右吧，顺路买杯咖啡"),
        ("me", "好，那我到时候在南门等你"),
        ("her", "嗯嗯，听说南门那边新开了家甜品店"),
    ]
    updated_msgs = base_msgs + [("her", "对了，记得带把伞，傍晚可能起风")]
    frame_v1, bg = _synth_chat_frame(base_msgs)
    frame_v2, _ = _synth_chat_frame(updated_msgs)

    reader = Reader()
    frame_times_ms: list[float] = []
    # 首次识别
    f0 = time.perf_counter()
    first_lines = reader.read(frame_v1, bg)
    frame_times_ms.append(round((time.perf_counter() - f0) * 1000, 1))
    first_new = reader.new_lines(first_lines)

    # 连续重复 OCR 同一帧，验证绝不重复上报旧消息
    dup_emissions = 0
    repeat_count = max(2, repeats - 2)
    for _ in range(repeat_count):
        fi = time.perf_counter()
        lines = reader.read(frame_v1, bg)
        frame_times_ms.append(round((time.perf_counter() - fi) * 1000, 1))
        extra = reader.new_lines(lines)
        dup_emissions += len(extra)

    # 底部追加一条新消息，验证只增量上报新行
    fl = time.perf_counter()
    last_lines = reader.read(frame_v2, bg)
    frame_times_ms.append(round((time.perf_counter() - fl) * 1000, 1))
    appended_new = reader.new_lines(last_lines)

    # 验证 seen 缓冲封顶 1200，长时间去重不会无限涨内存（预填 1195 条再追加 10 条低相似度消息触达截断）
    cap_reader = Reader.__new__(Reader)
    cap_reader.seen = [("her", None, f"seed-{i:04x}") for i in range(1195)]
    for idx in range(10):
        token = f"cap-{idx:02x}-{(idx * 2654435761) & 0xFFFFFFFF:08x}"
        cap_reader.new_lines([("her", None, token, 100 + idx, None)])
    seen_bounded = len(cap_reader.seen) == 1200

    wall_s = round(time.perf_counter() - t0, 3)
    mem_end = read_process_memory_kib()
    passed = (
        len(first_lines) >= 3
        and len(first_new) >= 3
        and dup_emissions == 0
        and len(appended_new) >= 1
        and seen_bounded
    )
    return {
        "name": "repeated_ocr",
        "label": "重复 OCR 推理与去重稳定性（真实 RapidOCR）",
        "passed": passed,
        "execution_type": "real_wall_clock",
        "wall_clock_s": wall_s,
        "simulated_duration_s": None,
        "memory": _memory_diff(mem_start, mem_end),
        "queue_depth": {
            "max_worker_queue": 0,
            "max_results_queue": 0,
            "end_worker_queue": 0,
            "end_results_queue": 0,
            "end_active_requests": 0,
        },
        "details": {
            "total_frames_ocred": len(frame_times_ms),
            "first_frame_lines": len(first_lines),
            "first_frame_new_emitted": len(first_new),
            "duplicate_emissions_on_repeat": dup_emissions,
            "appended_frame_new_emitted": len(appended_new),
            "seen_cap_after_1500_msgs": len(cap_reader.seen),
            "ocr_frame_latency_ms": _metric_summary(frame_times_ms),
        },
    }


def _check_long_run_accelerated(hours: int = 24, interval_s: int = 5) -> dict[str, Any]:
    """24 小时虚拟时钟加速长跑：验证调度、队列、结果过滤与内存趋势。"""
    import main

    gc.collect()
    mem_start = read_process_memory_kib()
    t0 = time.perf_counter()
    ui = _HeadlessOverlay()
    ui.set_chat("压测会话A")
    msgs = [("her", "最近在哪发财")]
    raw_ok = '{"high":"还在老实搬砖呢，等着沾你的光","medium":"最近挺平淡的","low":"就那样"}'
    state: dict[str, Any] = {"backfill": False, "chat": "压测会话A", "job": None}
    chats = {"压测会话A": {"rev": 0, "result": None}, "压测会话B": {"rev": 0, "result": None}}
    res_q: queue.Queue = queue.Queue()
    pool = runtime.Scheduler()
    saved_latest = timing.latest.copy()

    total_steps = max(1, (hours * 3600) // max(1, interval_s))
    sample_every = max(1, total_steps // 6)
    samples: list[dict[str, Any]] = []
    max_rq = 0
    max_active = 0
    stale_dropped = 0

    try:
        with (
            patch.multiple(main, ov=ui, state=state, chats=chats, results=res_q, create=True),
            patch.object(runtime, "pool", pool),
            patch("socket.socket.connect", side_effect=AssertionError("offline only")),
        ):
            now_box = {"t": 0.0}
            clock = SimpleNamespace(monotonic=lambda: now_box["t"], sleep=lambda s: None)
            with patch.object(runtime, "time", clock), patch.object(main, "time", clock):
                for step in range(total_steps):
                    instant = step * interval_s
                    now_box["t"] = float(instant)
                    title = "压测会话A" if (step % 2 == 0) else "压测会话B"
                    ui.set_chat(title)
                    state["chat"] = title
                    job = {
                        "title": title,
                        "rev": chats[title]["rev"],
                        "answers": {},
                        "running": True,
                        "deadline": instant + 30,
                        "trace": timing.Trace(instant),
                        "route": ("offline-demo", "offline-mock-stream-v1"),
                    }
                    state["job"] = job
                    # 注入一个过期副本（浅拷贝对象身份不同）确认主循环丢弃
                    res_q.put((job.copy(), "reply", {"candidates": ["过期", "过期", "过期"], "local": []}))
                    stale_dropped += 1
                    raw = runtime.request(
                        lambda *a, **kw: raw_ok,
                        "openai",
                        "offline-demo",
                        "offline-key",
                        "offline-mock-stream-v1",
                        "fiction",
                        [title],
                        fast=True,
                    )
                    res_q.put((job, "reply", fast.finish(msgs, None, raw, 8)))
                    max_rq = max(max_rq, res_q.qsize())
                    max_active = max(max_active, pool.active)
                    main.process_replies()
                    if step == 0 or (step + 1) % sample_every == 0 or step == total_steps - 1:
                        m = read_process_memory_kib()
                        samples.append(
                            {
                                "step": step + 1,
                                "simulated_hours": round((instant + interval_s) / 3600.0, 2),
                                "wall_elapsed_s": round(time.perf_counter() - t0, 3),
                                "rss_kib": m["rss_kib"],
                                "traced_current_kib": m["traced_current_kib"],
                                "traced_peak_kib": m["traced_peak_kib"],
                                "results_queue_depth": res_q.qsize(),
                                "active_requests": pool.active,
                            }
                        )
    finally:
        timing.latest.clear()
        timing.latest.update(saved_latest)

    wall_s = round(time.perf_counter() - t0, 3)
    mem_end = read_process_memory_kib()
    passed = (
        ui.show_count == total_steps
        and res_q.qsize() == 0
        and pool.active == 0
        and len(pool.stats) == 1
    )
    return {
        "name": "long_run_accelerated",
        "label": f"长时间运行（加速虚拟时钟 {hours}h）",
        "passed": passed,
        "execution_type": "accelerated_simulation",
        "wall_clock_s": wall_s,
        "simulated_duration_s": float(hours * 3600),
        "memory": _memory_diff(mem_start, mem_end),
        "queue_depth": {
            "max_worker_queue": 0,
            "max_results_queue": max_rq,
            "end_worker_queue": 0,
            "end_results_queue": res_q.qsize(),
            "end_active_requests": pool.active,
            "max_active_requests": max_active,
        },
        "details": {
            "simulated_hours": hours,
            "virtual_interval_s": interval_s,
            "total_jobs_completed": ui.show_count,
            "stale_jobs_dropped": stale_dropped,
            "route_stats_entries": len(pool.stats),
            "timeline_samples": samples,
        },
    }


def _check_long_run_wall_clock(duration_s: float = 15.0, tick_ms: int = 50) -> dict[str, Any]:
    """真实墙钟持续运行验证：按真实 50ms tick 节拍并发处理请求、采集 RSS/tracemalloc 与队列深度。"""
    import main

    gc.collect()
    mem_start = read_process_memory_kib()
    t0 = time.perf_counter()
    duration = max(1.0, float(duration_s))
    tick_s = max(0.01, tick_ms / 1000.0)

    ui = _HeadlessOverlay()
    worker_q: queue.Queue = queue.Queue()
    res_q: queue.Queue = queue.Queue()
    chats: dict[str, Any] = {}
    state: dict[str, Any] = {"chat": "", "area": None, "job": None, "backfill": False, "app": "wechat"}
    pool = runtime.Scheduler()
    fake_settings = Mock()
    fake_settings.memory_enabled.return_value = False
    fake_settings.has_llm_key.return_value = True
    fake_settings.has_jev_key.return_value = False
    fake_settings.context.return_value = 8
    fake_settings.auto_learn.return_value = False
    fake_settings.draft_provider.return_value = "custom_openai"
    fake_settings.draft_model.return_value = "offline-mock-stream-v1"
    fake_settings.draft_base_url.return_value = "https://offline.invalid/v1"
    fake_settings.draft_effort.return_value = ""
    fake_settings.persona.return_value = DEFAULT_PERSONA
    fake_settings.context_note.return_value = ""

    raw_ok = '{"high":"收到啦，一会儿聊","medium":"好的","low":"行"}'

    def fake_stream(*_a, **kw):
        on_chunk = kw.get("on_chunk")
        time.sleep(0.015)
        if on_chunk:
            on_chunk('{"high":"收到啦，一会儿聊",')
        time.sleep(0.015)
        if on_chunk:
            on_chunk(raw_ok)
        return raw_ok

    max_wq = 0
    max_rq = 0
    max_active = 0
    ticks = 0
    jobs_submitted = 0
    threads: list[threading.Thread] = []
    samples: list[dict[str, Any]] = []
    sample_interval = max(0.5, duration / 6.0)
    next_sample = 0.0
    next_msg = 0.0
    chat_names = ("墙钟会话甲", "墙钟会话乙", "墙钟会话丙")
    saved_latest = timing.latest.copy()

    try:
        with (
            patch.multiple(
                main,
                ov=ui,
                q=worker_q,
                results=res_q,
                chats=chats,
                state=state,
                settings=fake_settings,
                preferences=None,
                create=True,
            ),
            patch.object(runtime, "pool", pool),
            patch.object(fast.draft, "chat", side_effect=fake_stream),
            patch.object(fast.draft, "_api_key", return_value="offline-key"),
            patch("socket.socket.connect", side_effect=AssertionError("offline only")),
        ):
            while True:
                elapsed = time.perf_counter() - t0
                if elapsed >= duration:
                    break
                ticks += 1
                if elapsed >= next_msg:
                    title = chat_names[jobs_submitted % len(chat_names)]
                    worker_q.put(("chat", title))
                    worker_q.put(
                        (
                            "lines",
                            title,
                            [("her", None, f"真实墙钟第{jobs_submitted + 1}条虚构消息", None)],
                            (0, 0, 400, 500),
                            None,
                            time.monotonic(),
                            time.monotonic(),
                            10.0,
                        )
                    )
                    jobs_submitted += 1
                    next_msg = elapsed + 0.18

                max_wq = max(max_wq, worker_q.qsize())
                main.drain()
                while ui.scheduled:
                    fn = ui.scheduled.pop(0)
                    # 立即把延迟分析在后台线程执行，与真实主循环行为一致
                    job_ref = state.get("job")
                    if job_ref is not None:
                        th = threading.Thread(target=main.analyze_bg, args=(job_ref,), daemon=True)
                        th.start()
                        threads.append(th)
                max_rq = max(max_rq, res_q.qsize())
                max_active = max(max_active, pool.active)
                main.process_replies()

                if elapsed >= next_sample:
                    m = read_process_memory_kib()
                    samples.append(
                        {
                            "wall_elapsed_s": round(elapsed, 2),
                            "ticks": ticks,
                            "jobs_submitted": jobs_submitted,
                            "jobs_shown": ui.show_count,
                            "rss_kib": m["rss_kib"],
                            "traced_current_kib": m["traced_current_kib"],
                            "traced_peak_kib": m["traced_peak_kib"],
                            "worker_queue_depth": worker_q.qsize(),
                            "results_queue_depth": res_q.qsize(),
                            "active_requests": pool.active,
                        }
                    )
                    next_sample = elapsed + sample_interval
                threads = [th for th in threads if th.is_alive()]
                time.sleep(tick_s)

            # 收尾等待在途后台线程并排空队列
            for th in threads:
                th.join(timeout=5.0)
            main.drain()
            main.process_replies()
            m_final = read_process_memory_kib()
            samples.append(
                {
                    "wall_elapsed_s": round(time.perf_counter() - t0, 2),
                    "ticks": ticks,
                    "jobs_submitted": jobs_submitted,
                    "jobs_shown": ui.show_count,
                    "rss_kib": m_final["rss_kib"],
                    "traced_current_kib": m_final["traced_current_kib"],
                    "traced_peak_kib": m_final["traced_peak_kib"],
                    "worker_queue_depth": worker_q.qsize(),
                    "results_queue_depth": res_q.qsize(),
                    "active_requests": pool.active,
                }
            )
    finally:
        timing.latest.clear()
        timing.latest.update(saved_latest)

    wall_s = round(time.perf_counter() - t0, 3)
    mem_end = read_process_memory_kib()
    passed = (
        jobs_submitted >= 3
        and ui.show_count >= 1
        and worker_q.qsize() == 0
        and res_q.qsize() == 0
        and pool.active == 0
    )
    return {
        "name": "long_run_wall_clock",
        "label": f"长时间运行（真实墙钟 {duration:.0f}s）",
        "passed": passed,
        "execution_type": "real_wall_clock",
        "wall_clock_s": wall_s,
        "simulated_duration_s": None,
        "memory": _memory_diff(mem_start, mem_end),
        "queue_depth": {
            "max_worker_queue": max_wq,
            "max_results_queue": max_rq,
            "end_worker_queue": worker_q.qsize(),
            "end_results_queue": res_q.qsize(),
            "end_active_requests": pool.active,
            "max_active_requests": max_active,
        },
        "details": {
            "target_wall_s": duration,
            "tick_ms": tick_ms,
            "ticks": ticks,
            "jobs_submitted": jobs_submitted,
            "jobs_shown": ui.show_count,
            "previews_shown": ui.preview_count,
            "timeline_samples": samples,
        },
    }


def _memory_diff(start: dict[str, int | None], end: dict[str, int | None]) -> dict[str, int | None]:
    delta_rss = (
        end["rss_kib"] - start["rss_kib"]
        if start.get("rss_kib") is not None and end.get("rss_kib") is not None
        else None
    )
    return {
        "start_rss_kib": start.get("rss_kib"),
        "end_rss_kib": end.get("rss_kib"),
        "delta_rss_kib": delta_rss,
        "peak_rss_kib": end.get("peak_rss_kib"),
        "traced_start_kib": start.get("traced_current_kib"),
        "traced_end_kib": end.get("traced_current_kib"),
        "traced_peak_kib": end.get("traced_peak_kib"),
    }


def run_stability_suite(
    *,
    cold_start_runs: int = 3,
    switch_cycles: int = 120,
    ocr_repeats: int = 12,
    soak_hours: int = 24,
    real_soak_seconds: float = 15.0,
) -> dict[str, Any]:
    """运行 Windows 6 项稳定性与长跑验证（严格区分真实墙钟与加速模拟）。"""
    wall_start = time.perf_counter()
    started_tracemalloc = False
    if not tracemalloc.is_tracing():
        tracemalloc.start()
        started_tracemalloc = True
    try:
        checks = [
            _check_cold_start(runs=cold_start_runs),
            _check_single_instance_wake(),
            _check_rapid_switch(cycles=switch_cycles),
            _check_network_recovery(),
            _check_repeated_ocr(repeats=ocr_repeats),
            _check_long_run_accelerated(hours=soak_hours),
            _check_long_run_wall_clock(duration_s=real_soak_seconds),
        ]
    finally:
        if started_tracemalloc:
            tracemalloc.stop()

    wall_s = round(time.perf_counter() - wall_start, 3)
    all_passed = all(c["passed"] for c in checks)
    return {
        "metadata": {
            "tested_at_utc": datetime.now(timezone.utc).isoformat(),
            "tested_at_local": datetime.now().astimezone().isoformat(),
            "environment": collect_environment(),
            "total_wall_clock_s": wall_s,
            "all_passed": all_passed,
            "execution_type_legend": {
                "real_wall_clock": "真实墙钟执行（真实进程/Win32事件/真实RapidOCR/真实50ms主循环节拍）",
                "accelerated_simulation": "加速虚拟时钟模拟（用于跨 30s 冷却窗或 24h 长跑任务量验证，不等同于真实连续运行 24 小时）",
            },
        },
        "checks": checks,
    }


def _fmt_ms(value: float | None) -> str:
    return "—" if value is None else f"{value:.1f}ms"


def format_markdown_report(
    latency_report: dict[str, Any] | None = None,
    stability_report: dict[str, Any] | None = None,
) -> str:
    """将机器可读结果渲染为人类可读 Markdown 摘要。"""
    lines: list[str] = ["# EQReply 回复延迟与稳定性回归基线报告", ""]
    if latency_report:
        meta = latency_report["metadata"]
        env = meta["environment"]
        lines.extend(
            [
                "## 1. 延迟基线元信息",
                f"- **模型 / 配置**: `{meta['model']}`",
                f"- **评测模式**: `{meta['mode']}`（时钟口径：`{meta['clock_mode']}`）",
                f"- **样本量**: 总计 `{meta['sample_count']}` 条（闲聊 `{meta['category_counts'].get('casual', 0)}` / "
                f"邀约变更 `{meta['category_counts'].get('invite_change', 0)}` / "
                f"情绪倾诉 `{meta['category_counts'].get('emotional_vent', 0)}`）",
                f"- **环境**: `{env['os']}` · Python `{env['python']}` · CPU `{env['processor']}`（`{env['cpu_count']}` 核）",
                f"- **测试时间**: `{meta['tested_at_local']}`（UTC `{meta['tested_at_utc']}`）",
                f"- **时长区分**: 真实墙钟 `{meta['real_wall_clock_s']}s`"
                + (
                    f" · 虚拟模拟累计 `{meta['simulated_span_s']}s`"
                    if meta.get("simulated_span_s") is not None
                    else ""
                ),
                f"- **口径说明**: {meta['boundary_note']}",
                "",
                "## 2. 分段延迟 P50 / P95（对照目标：普通聊天首条预览 1～2s、完整三档 3～5s）",
                "",
                "| 类别 | 样本 | 首字 TTFT P50 / P95 | 首条预览 P50 / P95 | 完整三档 P50 / P95 | 本地流水线真实耗时 P95 | 预览≤2s | 完整≤5s |",
                "| --- | ---: | --- | --- | --- | ---: | ---: | ---: |",
            ]
        )
        groups = [latency_report["summary"]["overall"]] + [
            latency_report["summary"]["by_category"][c]
            for c in CATEGORY_ORDER
            if c in latency_report["summary"]["by_category"]
        ]
        for g in groups:
            tc = g["target_check"]
            lines.append(
                f"| {g['label']} | {g['sample_count']} | "
                f"{_fmt_ms(g['ttft_ms']['p50'])} / {_fmt_ms(g['ttft_ms']['p95'])} | "
                f"{_fmt_ms(g['preview_ms']['p50'])} / {_fmt_ms(g['preview_ms']['p95'])} | "
                f"{_fmt_ms(g['full_three_tier_ms']['p50'])} / {_fmt_ms(g['full_three_tier_ms']['p95'])} | "
                f"{_fmt_ms(g['local_overhead_ms']['p95'])} | "
                f"{tc['preview_within_max_count']}/{g['sample_count']} | "
                f"{tc['full_within_max_count']}/{g['sample_count']} |"
            )
        lines.extend(
            [
                "",
                "## 3. 异常明细单列统计（超时 / 重试 / 本地备选 / 缺失预览）",
                "",
                "| 类别 | 超时 | 重试样本（总重试次） | 本地备选样本（备选档位） | 缺失预览 | 其他错误 |",
                "| --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for g in groups:
            a = g["anomalies"]
            lines.append(
                f"| {g['label']} | {a['timeouts']} ({a['timeout_rate']:.0%}) | "
                f"{a['retry_cases']} ({a['total_retries']}) | "
                f"{a['local_fallback_cases']} ({a['local_fallback_slots']}) | "
                f"{a['missing_preview_cases']} ({a['missing_preview_rate']:.0%}) | "
                f"{a['other_errors']} |"
            )
        lines.append("")

    if stability_report:
        smeta = stability_report["metadata"]
        lines.extend(
            [
                "## 4. Windows 稳定性与长跑验证（严格区分真实墙钟与加速模拟）",
                f"- **总体结果**: `{'PASS' if smeta['all_passed'] else 'FAIL'}` · 总真实墙钟 `{smeta['total_wall_clock_s']}s`",
                "",
                "| 项目 | 口径 | 结果 | 真实墙钟 | 虚拟模拟时长 | RSS 变化 / 峰值 (KiB) | tracemalloc 峰值 (KiB) | 最大/结束队列深度 |",
                "| --- | --- | :---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for chk in stability_report["checks"]:
            mem = chk["memory"]
            qd = chk["queue_depth"]
            mode_cn = "真实墙钟" if chk["execution_type"] == "real_wall_clock" else "加速模拟"
            sim_str = "—" if chk["simulated_duration_s"] is None else f"{chk['simulated_duration_s']:.0f}s"
            rss_delta = "—" if mem["delta_rss_kib"] is None else f"{mem['delta_rss_kib']:+d}"
            rss_peak = "—" if mem["peak_rss_kib"] is None else f"{mem['peak_rss_kib']}"
            q_max = max(qd["max_worker_queue"], qd["max_results_queue"])
            q_end = qd["end_worker_queue"] + qd["end_results_queue"]
            lines.append(
                f"| {chk['label']} | {mode_cn} | {'PASS' if chk['passed'] else 'FAIL'} | "
                f"{chk['wall_clock_s']:.3f}s | {sim_str} | {rss_delta} / {rss_peak} | "
                f"{mem['traced_peak_kib']} | {q_max} / {q_end} |"
            )
        lines.append("")

    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--suite",
        choices=("all", "latency", "stability"),
        default="all",
        help="要运行的套件：all（默认）、latency 或 stability。",
    )
    parser.add_argument(
        "--profile",
        choices=("mixed", "clean"),
        default="mixed",
        help="离线延迟模拟配置：mixed（含可控重试/超时/本地备选/缺预览样本）或 clean（全正常流）。",
    )
    parser.add_argument(
        "--categories",
        nargs="+",
        choices=CATEGORY_ORDER,
        default=None,
        help="仅评测指定类别。",
    )
    parser.add_argument("--limit", type=int, default=None, help="限制延迟评测用例条数。")
    parser.add_argument("--cold-start-runs", type=int, default=3, help="冷启动真实子进程测试次数。")
    parser.add_argument("--switch-cycles", type=int, default=120, help="快速切换会话压测轮次。")
    parser.add_argument("--ocr-repeats", type=int, default=12, help="重复 OCR 真实推理帧数。")
    parser.add_argument("--soak-hours", type=int, default=24, help="加速长跑模拟小时数。")
    parser.add_argument("--real-soak-seconds", type=float, default=15.0, help="真实墙钟持续运行秒数。")
    parser.add_argument("--online", action="store_true", help="显式开启在线评测（默认严格离线）。")
    parser.add_argument("--base", default="", help="在线模式 HTTPS Base URL（仅 --online 时有效）。")
    parser.add_argument("--model", default="", help="在线模式模型名称（仅 --online 时有效）。")
    parser.add_argument("--timeout", type=float, default=15.0, help="在线模式单次请求超时秒数。")
    parser.add_argument("--online-retry", action="store_true", help="在线模式下允许自动重试一次。")
    parser.add_argument("--json-out", default="", help="可选：输出机器可读 JSON 报告文件路径。")
    parser.add_argument("--md-out", default="", help="可选：输出可读 Markdown 摘要文件路径。")
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="标准输出格式：markdown（默认）或 json。",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.online:
        parsed = urlsplit(args.base or "")
        if parsed.scheme != "https" or not parsed.netloc or not args.model.strip() or not os.environ.get("LLM_API_KEY"):
            parser.error("启用 --online 时必须提供 HTTPS --base、--model 以及环境变量 LLM_API_KEY。")

    latency_report = None
    stability_report = None

    if args.suite in ("all", "latency"):
        latency_report = run_latency_baseline(
            categories=args.categories,
            limit=args.limit,
            profile=args.profile,
            online=args.online,
            base_url=args.base,
            model=args.model,
            timeout=args.timeout,
            online_retry=args.online_retry,
        )
    if args.suite in ("all", "stability"):
        stability_report = run_stability_suite(
            cold_start_runs=args.cold_start_runs,
            switch_cycles=args.switch_cycles,
            ocr_repeats=args.ocr_repeats,
            soak_hours=args.soak_hours,
            real_soak_seconds=args.real_soak_seconds,
        )

    payload = {
        "schema_version": 1,
        "latency": latency_report,
        "stability": stability_report,
    }
    markdown = format_markdown_report(latency_report, stability_report)

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.md_out:
        md_path = Path(args.md_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(markdown, encoding="utf-8")

    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(markdown)

    if stability_report and not stability_report["metadata"]["all_passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
