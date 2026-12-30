"""Offline regression for V1.5.2. No keys, network, or user conversations."""
import threading
import unittest
from unittest.mock import Mock, patch
from core import runtime, fast
from core.jev_client import JevError


class Stability(unittest.TestCase):
    key = ("https://example.invalid","fiction")

    def setUp(self):
        self.pool = runtime.Scheduler()
        self.enterContext(patch.object(runtime, "pool", self.pool))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline only")))

    def send(self, call, live=True, **kwargs):
        return runtime.request(call, "openai", self.key[0], "fake-key", self.key[1],
                               "fake-system", ["fake-text"], fast=live, timeout=30, **kwargs)

    def test_1000(self):
        for i in range(1000):
            self.assertEqual(self.send(lambda *a, **k: "ok"), "ok")
        self.assertEqual(self.pool.stats[self.key]["ok"],1000)
        self.assertNotIn("fake",repr(self.pool.stats))

    def test_burst_and_switch(self):
        f = Mock(return_value="ok")
        for i in range(100):
            if i % 10 == 9:
                self.send(f)
            else:
                with self.assertRaises(InterruptedError):
                    self.send(f,cancelled=lambda: True)
        self.assertEqual(f.call_count,10)
        def changed(*a, **kw):
            self.pool.invalidate()
            return "old"
        with self.assertRaises(InterruptedError):
            self.send(changed)

    def test_invalid_key_and_balance(self):
        for code in (401,402,403,404):
            f = Mock(side_effect=JevError("secret",code))
            with self.assertRaises(JevError) as err:
                self.send(f,on_chunk=Mock())
            self.assertNotIn("secret",runtime.message(err.exception))
            f.assert_called_once()

    def test_limit_and_recovery(self):
        f = Mock(side_effect=[JevError("",429),"ok"])
        with patch.object(runtime.time,"monotonic",return_value=5) as now:
            with self.assertRaises(JevError):
                self.send(f)
            with self.assertRaises(runtime.Cooling):
                self.send(f)
            self.assertEqual(f.call_count,1)
            now.return_value = 36
            self.assertEqual(self.send(f),"ok")

    def test_retries_and_circuit(self):
        with patch.object(runtime.time,"sleep"):
            f = Mock(side_effect=TimeoutError())
            for _ in range(3):
                with self.assertRaises(TimeoutError):
                    self.send(f)
            with self.assertRaises(runtime.Cooling):
                self.send(f)
            self.assertEqual(f.call_count,6)
            self.assertEqual(self.pool.stats[self.key]["timeouts"],3)

    def test_reconnect(self):
        with patch.object(runtime.time,"sleep"):
            f = Mock(side_effect=[ConnectionError(),"ok"])
            self.assertEqual(self.send(f),"ok")
            self.assertEqual(f.call_count,2)

    def test_partial_stream_never_retries(self):
        def fail(*a,**kw):
            kw["on_chunk"]("partial")
            raise JevError("",503)
        f = Mock(side_effect=fail)
        with self.assertRaises(JevError):
            self.send(f,on_chunk=Mock())
        f.assert_called_once()

    def test_unsupported_stream(self):
        f = Mock(side_effect=[JevError("",400),"ok","ok"])
        self.assertEqual(self.send(f,on_chunk=Mock()),"ok")
        self.send(f,on_chunk=Mock())
        self.assertEqual([bool(k.kwargs.get("on_chunk")) for k in f.call_args_list],[True,False,False])

    def test_invalid_format(self):
        self.assertEqual(len(fast.finish([("her","你好")],None,"not-json")["local"]),3)

    def test_custom_preview(self):
        preview = Mock()
        def stream(*a,**kw):
            body = '{"high":"有空呀，几点？","medium":"几点呀","low":"几点"}'
            kw["on_chunk"](body)
            return body
        with patch.object(fast.draft,"chat",side_effect=stream),patch.object(fast.draft,"_api_key",return_value="mock"):
            fast.generate([("her","周末有空一起吃饭吗",None,1)],"",provider="custom_openai",
                          base_url=self.key[0],model=self.key[1],keep=20,note="",target=None,
                          memory=None,timeout=30,on_preview=preview)
        preview.assert_called_once()

    def test_live_priority_and_exit(self):
        began = threading.Event()
        stopped = threading.Event()
        f = Mock()
        def bg():
            began.set()
            try:
                self.send(f,False)
            except InterruptedError:
                stopped.set()
        with self.pool.admit(self.key,True,self.pool.epoch):
            worker = threading.Thread(target=bg,daemon=True)
            worker.start()
            self.assertTrue(began.wait(1))
            self.pool.invalidate(close=True)
            worker.join(2)
        self.assertTrue(stopped.is_set())
        f.assert_not_called()

    def test_live_not_blocked_by_summary(self):
        with self.pool.admit(self.key,False,self.pool.epoch):
            self.assertEqual(self.send(Mock(return_value="ok")),"ok")
