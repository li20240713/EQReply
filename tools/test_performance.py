"""Offline tests for the release build, Windows startup and timing boundaries."""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch, Mock
from uuid import uuid4

from core import fast, timing, runtime, llm
from benchmark import latency


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("no network")))
        self.enterContext(patch.object(runtime, "pool", runtime.Scheduler()))
        self.enterContext(patch.object(timing, "latest", {}))
        self.enterContext(patch.object(fast.draft, "_api_key", return_value="mock"))

    @unittest.skipUnless(sys.platform == "win32", "Windows session event")
    def test_wake_and_restart(self):
        from app.instance import Instance
        name = "Local\\EQReply.Test." + uuid4().hex
        first = Instance(name)
        self.addCleanup(first.close)
        self.assertTrue(first.primary)
        self.assertFalse(first.requested())
        second = Instance(name)
        self.assertFalse(second.primary)
        self.assertTrue(first.requested())
        self.assertFalse(first.requested())
        first.close()
        restarted = Instance(name)
        self.addCleanup(restarted.close)
        self.assertTrue(restarted.primary)

    def test_timeline(self):
        trace = timing.Trace(1,250,1.3,1.4)
        handle = timing.current.set(trace)
        self.addCleanup(timing.current.reset,handle)
        with patch.object(timing,"monotonic",side_effect=[2,3,3.6]):
            timing.begin_request()
            timing.first_text()
            timing.first_text()
            trace.preview = 3.3
            trace.finish(("demo","model"))
        llm._capture_usage(SimpleNamespace(usage=SimpleNamespace(
            prompt_tokens=12,completion_tokens=4,completion_tokens_details=None)))
        for val in ("250ms","0.10s","1.00s","2.30s","2.60s","12 / 4 / —"):
            self.assertIn(val,trace.report())
        self.assertEqual(trace.attempts,1)

    def test_benchmark_never_retries(self):
        with patch.object(fast.draft,"chat",side_effect=TimeoutError("private text")) as call:
            result=latency.measure("https://example.invalid","dummy")
        call.assert_called_once()
        self.assertEqual(result["attempts"],1)
        self.assertNotIn("private text",str(result))
        self.assertIsNone(timing.current.get())

    def test_compact_and_reasoning(self):
        rows = [("her","吃饭了吗"),("me","在吃面呢"),("her","最近在哪发财")]
        def run(keep,effort):
            with patch.object(fast.draft,"chat",return_value="{}") as call:
                fast.generate(rows,"",provider="custom_openai",base_url="https://example.invalid",
                              model="test", keep=keep,note="",target=None, memory={"summary":"模拟背景"},
                              timeout=5,effort=effort)
                return call.call_args
        a,b = run(8,"low"),run(20,"")
        self.assertLess(len(a.args[5][0]),len(b.args[5][0]))
        for item in (a,b):
            self.assertIn("模拟背景",item.args[5][0])
            self.assertIn("最近在哪发财",item.args[5][0])
            self.assertIn("在吃面呢",item.args[5][0])
        self.assertEqual(a.kwargs["extra_body"]["reasoning_effort"],"low")
        self.assertNotIn("reasoning_effort",b.kwargs["extra_body"] or {})

    def test_stream_timing(self):
        def send(*args,**kwargs):
            raw='{"high":"等你带我","medium":"打工","low":"没"}'
            kwargs["on_chunk"](raw)
            return raw
        with patch.object(fast.draft,"chat",side_effect=send):
            result=latency.measure("https://example.invalid","demo")
        self.assertIsNotNone(result["first_ms"])
        self.assertLessEqual(result["first_ms"],result["preview_ms"])
        self.assertLessEqual(result["preview_ms"],result["total_ms"])
