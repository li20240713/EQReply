# -*- coding: utf-8 -*-
"""Offline regression suite for Issue #10: latency baseline, Windows stability, and stale-request isolation."""
from __future__ import annotations

import io
import json
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import main as app_main
from core import fast, runtime, timing
from core.jev_client import JevError
from tools import latency_baseline as lb


class LatencyDatasetTests(unittest.TestCase):
    def test_three_categories_and_hygiene(self):
        data = lb.load_cases()
        cases = data["cases"]
        self.assertEqual(len(cases), 30)
        counts = {cat: sum(1 for c in cases if c["category"] == cat) for cat in lb.CATEGORY_ORDER}
        self.assertEqual(counts, {"casual": 10, "invite_change": 10, "emotional_vent": 10})
        raw_text = lb.CASES_PATH.read_text(encoding="utf-8")
        for forbidden in ("sk-", "ghp_", "AIza", "Bearer "):
            self.assertNotIn(forbidden, raw_text)

    def test_clean_profile_all_cases_produce_full_three_tier(self):
        report = lb.run_latency_baseline(profile="clean")
        meta = report["metadata"]
        self.assertEqual(meta["mode"], "offline_simulated")
        self.assertEqual(meta["clock_mode"], "accelerated_virtual_clock")
        self.assertEqual(meta["sample_count"], 30)
        self.assertIsNotNone(meta["simulated_span_s"])
        self.assertGreater(meta["simulated_span_s"], 0)
        self.assertIn("os", meta["environment"])
        self.assertIn("python", meta["environment"])
        self.assertIn("cpu_count", meta["environment"])
        self.assertTrue(meta["tested_at_utc"])

        overall = report["summary"]["overall"]
        self.assertEqual(overall["sample_count"], 30)
        self.assertEqual(overall["full_three_tier_ms"]["count"], 30)
        self.assertEqual(overall["anomalies"]["timeouts"], 0)
        self.assertEqual(overall["anomalies"]["retry_cases"], 0)
        self.assertEqual(overall["anomalies"]["local_fallback_cases"], 0)
        self.assertEqual(overall["anomalies"]["missing_preview_cases"], 0)

        casual = report["summary"]["by_category"]["casual"]
        self.assertTrue(casual["target_check"]["preview_p50_le_2s"])
        self.assertTrue(casual["target_check"]["preview_p95_le_2s"])
        self.assertTrue(casual["target_check"]["full_p50_le_5s"])
        self.assertTrue(casual["target_check"]["full_p95_le_5s"])


class LatencyBaselineMetricsTests(unittest.TestCase):
    def test_nearest_rank_percentile_matches_spec(self):
        vals = [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000]
        self.assertEqual(lb.nearest_rank_percentile(vals, 0.50), 500.0)
        self.assertEqual(lb.nearest_rank_percentile(vals, 0.95), 1000.0)
        self.assertIsNone(lb.nearest_rank_percentile([], 0.95))

    def test_mixed_profile_tracks_all_four_anomalies_separately(self):
        report = lb.run_latency_baseline(profile="mixed")
        overall = report["summary"]["overall"]
        anomalies = overall["anomalies"]
        self.assertEqual(anomalies["timeouts"], 1)
        # INV04 (transient 503) and EMO09 (12s TimeoutError < 20s budget) both trigger 1 retry in runtime.request
        self.assertEqual(anomalies["retry_cases"], 2)
        self.assertEqual(anomalies["total_retries"], 2)
        self.assertEqual(anomalies["local_fallback_cases"], 1)
        self.assertGreaterEqual(anomalies["local_fallback_slots"], 1)
        # missing_preview includes both the non-preview completion (CAS09) and timeout (EMO09)
        self.assertEqual(anomalies["missing_preview_cases"], 2)
        # Timeout and local-fallback cases must NOT be counted as full_three_tier
        self.assertEqual(overall["full_three_tier_ms"]["count"], 28)

        # Verify category breakdown exists for all 3 required categories
        by_cat = report["summary"]["by_category"]
        self.assertEqual(set(by_cat.keys()), {"casual", "invite_change", "emotional_vent"})
        self.assertEqual(by_cat["casual"]["anomalies"]["missing_preview_cases"], 1)
        self.assertEqual(by_cat["invite_change"]["anomalies"]["retry_cases"], 1)
        self.assertEqual(by_cat["invite_change"]["anomalies"]["local_fallback_cases"], 1)
        self.assertEqual(by_cat["emotional_vent"]["anomalies"]["timeouts"], 1)

        md = lb.format_markdown_report(report)
        for token in ("闲聊", "邀约变更", "情绪倾诉", "本地备选", "缺失预览", "1～2", "3～5"):
            self.assertIn(token, md)

    def test_cli_offline_outputs_json_and_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "baseline.json"
            md_path = Path(tmp) / "baseline.md"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = lb.main(
                    [
                        "--suite",
                        "latency",
                        "--limit",
                        "6",
                        "--json-out",
                        str(json_path),
                        "--md-out",
                        str(md_path),
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertIn("offline_simulated", buf.getvalue())
            payload = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["latency"]["metadata"]["mode"], "offline_simulated")
            self.assertEqual(payload["latency"]["metadata"]["sample_count"], 6)
            self.assertIn("延迟基线元信息", md_path.read_text(encoding="utf-8"))


class OnlineGateTests(unittest.TestCase):
    def test_online_requires_explicit_https_model_and_key(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LLM_API_KEY", None)
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                lb.main(["--suite", "latency", "--online", "--base", "https://example.invalid/v1", "--model", "demo"])
            with self.assertRaises(ValueError):
                lb.run_latency_baseline(online=True, base_url="http://insecure.invalid/v1", model="demo")

    def test_online_opt_in_runs_with_real_wall_clock_metadata(self):
        def fake_generate(*args, **kwargs):
            if kwargs.get("on_preview"):
                kwargs["on_preview"]({"best_reply": "好的"})
            trace = timing.current.get()
            if trace:
                trace.attempts = 1
                trace.api = trace.started
                trace.first = trace.started + 0.01
                trace.chars = 123
            return {"candidates": ["好的", "行", "嗯"], "local": []}

        with (
            patch.dict(os.environ, {"LLM_API_KEY": "fake-online-key"}, clear=False),
            patch.object(fast, "generate", side_effect=fake_generate) as gen,
        ):
            report = lb.run_latency_baseline(
                online=True,
                base_url="https://example.invalid/v1",
                model="mock-live-model",
                limit=2,
            )
        self.assertEqual(gen.call_count, 2)
        self.assertEqual(report["metadata"]["mode"], "online_live")
        self.assertEqual(report["metadata"]["clock_mode"], "real_wall_clock")
        self.assertIsNone(report["metadata"]["simulated_span_s"])
        self.assertEqual(report["metadata"]["model"], "mock-live-model")


class StaleRequestProtectionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline only")))
        self.pool = runtime.Scheduler()
        self.enterContext(patch.object(runtime, "pool", self.pool))
        self.enterContext(patch.object(timing, "latest", {}))

    def test_fast_generate_propagates_cancelled_for_non_openai_and_non_preview(self):
        """Regression test for core/fast.py bug where cancelled was dropped for non-OpenAI or non-preview calls."""
        with patch.object(fast.draft, "_api_key", return_value="offline-key"):
            for provider, on_preview in (
                ("anthropic", lambda _v: None),
                ("gemini", lambda _v: None),
                ("custom_openai", None),
            ):
                with self.subTest(provider=provider, has_preview=bool(on_preview)):
                    chat_mock = Mock(return_value='{"high":"旧","medium":"旧","low":"旧"}')
                    with patch.object(fast.draft, "chat", chat_mock):
                        with self.assertRaises(InterruptedError):
                            fast.generate(
                                [("her", "你好", None, 1)],
                                "",
                                provider=provider,
                                model="demo-model",
                                base_url="https://example.invalid/v1",
                                keep=8,
                                note="",
                                target=None,
                                memory=None,
                                timeout=10,
                                on_preview=on_preview,
                                cancelled=lambda: True,
                            )
                    chat_mock.assert_not_called()

    def test_cancelled_chunk_never_emits_preview_or_first_text(self):
        preview_cb = Mock()
        cancelled_flag = {"value": True}

        def stream_after_cancel(*_a, **kw):
            kw["on_chunk"]('{"high":"不该展示的过期预览",')
            return '{"high":"不该展示的过期预览","medium":"中","low":"低"}'

        trace = timing.Trace(time.monotonic())
        token = timing.current.set(trace)
        self.addCleanup(timing.current.reset, token)
        with (
            patch.object(fast.draft, "_api_key", return_value="offline-key"),
            patch.object(fast.draft, "chat", side_effect=stream_after_cancel),
        ):
            # Let runtime enter call once, then cancel before chunk fires
            call_count = {"n": 0}

            def cancel_after_enter():
                call_count["n"] += 1
                return call_count["n"] >= 2 and cancelled_flag["value"]

            with self.assertRaises(InterruptedError):
                fast.generate(
                    [("her", "周末吃饭吗", None, 1)],
                    "",
                    provider="custom_openai",
                    model="demo",
                    base_url="https://example.invalid/v1",
                    keep=8,
                    note="",
                    target=None,
                    memory=None,
                    timeout=10,
                    on_preview=preview_cb,
                    cancelled=cancel_after_enter,
                )
        preview_cb.assert_not_called()
        self.assertIsNone(trace.first)

    def test_multithreaded_stale_job_cannot_overwrite_newer_suggestion(self):
        """Real two-thread race: old job finishes AFTER new job already updated UI and cache."""
        ui = lb._HeadlessOverlay()
        ui.set_chat("私聊甲")
        worker_q: queue.Queue = queue.Queue()
        res_q: queue.Queue = queue.Queue()
        chats = {
            "私聊甲": {"history": [("her", "第一条消息")], "result": None, "rev": 1, "target": None, "senders": []},
        }
        state = {"chat": "私聊甲", "area": (0, 0, 400, 500), "job": None, "backfill": False, "app": "wechat"}
        fake_settings = Mock()
        fake_settings.memory_enabled.return_value = False
        fake_settings.has_llm_key.return_value = True
        fake_settings.has_jev_key.return_value = False
        fake_settings.context.return_value = 8
        fake_settings.auto_learn.return_value = False
        fake_settings.draft_provider.return_value = "custom_openai"
        fake_settings.draft_model.return_value = "offline-mock"
        fake_settings.draft_base_url.return_value = "https://offline.invalid/v1"
        fake_settings.draft_effort.return_value = ""
        fake_settings.persona.return_value = ""
        fake_settings.context_note.return_value = ""

        old_entered = threading.Event()
        release_old = threading.Event()

        def slow_then_fast(*_a, **kw):
            user_prompt = _a[5][0]
            if "第一条消息" in user_prompt and "第二条消息" not in user_prompt:
                old_entered.set()
                release_old.wait(3.0)
                return '{"high":"过期旧建议","medium":"旧中","low":"旧低"}'
            if kw.get("on_chunk"):
                kw["on_chunk"]('{"high":"最新有效建议",')
            return '{"high":"最新有效建议","medium":"新中","low":"新低"}'

        with (
            patch.multiple(
                app_main,
                ov=ui,
                q=worker_q,
                results=res_q,
                chats=chats,
                state=state,
                settings=fake_settings,
                preferences=None,
                create=True,
            ),
            patch.object(fast.draft, "chat", side_effect=slow_then_fast),
            patch.object(fast.draft, "_api_key", return_value="offline-key"),
        ):
            app_main.start_analyze("私聊甲", [("her", "第一条消息")])
            old_job = state["job"]
            t_old = threading.Thread(target=app_main.analyze_bg, args=(old_job,), daemon=True)
            t_old.start()
            self.assertTrue(old_entered.wait(2.0))

            # 新消息到达，版本递增并启动新任务
            chats["私聊甲"]["rev"] += 1
            chats["私聊甲"]["history"].append(("her", "第二条消息"))
            app_main.start_analyze("私聊甲", list(chats["私聊甲"]["history"]))
            new_job = state["job"]
            t_new = threading.Thread(target=app_main.analyze_bg, args=(new_job,), daemon=True)
            t_new.start()
            t_new.join(timeout=3.0)

            app_main.process_replies()
            self.assertEqual(ui.shown_map["私聊甲"]["best_reply"], "最新有效建议")
            self.assertEqual(chats["私聊甲"]["result"]["best_reply"], "最新有效建议")

            # 此时放行滞后的旧请求线程
            release_old.set()
            t_old.join(timeout=3.0)
            app_main.process_replies()

            self.assertEqual(ui.shown_map["私聊甲"]["best_reply"], "最新有效建议")
            self.assertEqual(chats["私聊甲"]["result"]["best_reply"], "最新有效建议")
            self.assertEqual(ui.late_offers, 0)
            self.assertTrue(res_q.empty())

    def test_stale_reply_after_chat_switch_and_return_and_epoch_invalidate(self):
        ui = lb._HeadlessOverlay()
        ui.set_chat("会话A")
        worker_q: queue.Queue = queue.Queue()
        res_q: queue.Queue = queue.Queue()
        chats = {
            "会话A": {"history": [("her", "在吗")], "result": None, "rev": 1, "target": None, "senders": []},
            "会话B": {"history": [("her", "晚上吃啥")], "result": None, "rev": 1, "target": None, "senders": []},
        }
        state = {"chat": "会话A", "area": (0, 0, 400, 500), "job": None, "backfill": False, "app": "wechat"}
        fake_settings = Mock()
        fake_settings.memory_enabled.return_value = False
        fake_settings.has_llm_key.return_value = True
        fake_settings.has_jev_key.return_value = False
        fake_settings.context.return_value = 8
        fake_settings.auto_learn.return_value = False

        with patch.multiple(
            app_main,
            ov=ui,
            q=worker_q,
            results=res_q,
            chats=chats,
            state=state,
            settings=fake_settings,
            preferences=None,
            create=True,
        ):
            app_main.start_analyze("会话A", [("her", "在吗")])
            job_a = state["job"]
            # A -> B -> A 切换
            worker_q.put(("chat", "会话B"))
            worker_q.put(("chat", "会话A"))
            app_main.drain()
            res_q.put((job_a, "reply", {"candidates": ["过期A", "中", "低"], "best_reply": "过期A", "local": []}))
            app_main.process_replies()
            self.assertNotIn("会话A", ui.shown_map)
            self.assertIsNone(chats["会话A"]["result"])

            # epoch 失效后旧请求丢弃
            app_main.start_analyze("会话A", [("her", "还在吗")])
            job_a2 = state["job"]
            self.pool.invalidate()
            res_q.put((job_a2, "reply", {"candidates": ["失效epoch", "中", "低"], "best_reply": "失效epoch", "local": []}))
            app_main.process_replies()
            self.assertNotIn("会话A", ui.shown_map)
            self.assertIsNone(state["job"])


class WindowsStabilityBaselineTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows-specific stability baseline")
    def test_six_windows_stability_checks_and_clock_separation(self):
        report = lb.run_stability_suite(
            cold_start_runs=1,
            switch_cycles=24,
            ocr_repeats=4,
            soak_hours=1,
            real_soak_seconds=1.5,
        )
        self.assertTrue(report["metadata"]["all_passed"], json.dumps(report, ensure_ascii=False, indent=2))
        by_name = {c["name"]: c for c in report["checks"]}
        self.assertEqual(
            set(by_name.keys()),
            {
                "cold_start",
                "single_instance_wake",
                "rapid_switch",
                "network_recovery",
                "repeated_ocr",
                "long_run_accelerated",
                "long_run_wall_clock",
            },
        )
        # 严格验证加速模拟与真实墙钟区分
        for name in ("cold_start", "single_instance_wake", "rapid_switch", "repeated_ocr", "long_run_wall_clock"):
            self.assertEqual(by_name[name]["execution_type"], "real_wall_clock", name)
            self.assertIsNone(by_name[name]["simulated_duration_s"], name)
            self.assertGreater(by_name[name]["wall_clock_s"], 0.0, name)
        for name in ("network_recovery", "long_run_accelerated"):
            self.assertEqual(by_name[name]["execution_type"], "accelerated_simulation", name)
            self.assertIsNotNone(by_name[name]["simulated_duration_s"], name)
            self.assertGreater(by_name[name]["simulated_duration_s"], 0.0, name)

        # 验证内存与队列深度字段完整且收敛为 0
        for chk in report["checks"]:
            self.assertIsNotNone(chk["memory"]["end_rss_kib"])
            self.assertGreater(chk["memory"]["end_rss_kib"], 0)
            self.assertEqual(chk["queue_depth"]["end_worker_queue"], 0)
            self.assertEqual(chk["queue_depth"]["end_results_queue"], 0)
            self.assertEqual(chk["queue_depth"]["end_active_requests"], 0)

        # 验证重复 OCR 无重复上报
        self.assertEqual(by_name["repeated_ocr"]["details"]["duplicate_emissions_on_repeat"], 0)
        self.assertGreaterEqual(by_name["repeated_ocr"]["details"]["appended_frame_new_emitted"], 1)

        md = lb.format_markdown_report(stability_report=report)
        for token in ("真实墙钟", "加速模拟", "冷启动", "重复启动唤醒", "快速切换", "断网", "重复 OCR"):
            self.assertIn(token, md)


if __name__ == "__main__":
    unittest.main()
