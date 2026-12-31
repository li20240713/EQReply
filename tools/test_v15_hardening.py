"""离线回归。python -B -m tools.test_v15_hardening --all 用控件替身跑全套原测试。"""
import ast
import ctypes
import importlib
import inspect
import json
import queue
import string
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from app import i18n
from core import fast, memory, semantic
from core.contact_profiles import Contact, Profiles
from core.reply_preferences import Preferences, SKIP, scenario


class Signal:
    def __init__(self, *_):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self, *args):
        for slot in self.slots:
            slot(*args[:len(inspect.signature(slot).parameters)])


class Widget:
    """只模拟测试用到的输入、选择、按钮和信号，不模拟绘制和 Qt 事件循环。"""
    SizeAdjustPolicy = LineWrapMode = Icon = ButtonRole = Mock()
    Yes, Cancel = 1, 2
    modal = timer = None

    def __init__(self, text="", *_):
        self.value = text if isinstance(text, str) else ""
        self.items, self.index = [], -1
        self.enabled, self.blocked = True, False
        self.timeout, self.finished = Signal(), Signal()
        self.textChanged, self.clicked, self.currentIndexChanged = Signal(), Signal(), Signal()

    def __getattr__(self, name):
        if name.startswith(("set", "add")) or name in ("close", "accept", "reject", "resize"):
            return Mock()
        raise AttributeError(name)

    @staticmethod
    def instance():
        return None

    def setText(self, value):
        if self.value != value:
            self.value = value
            if not self.blocked:
                self.textChanged.emit()

    setPlainText = setText

    def text(self):
        return self.value

    toPlainText = text

    def clear(self):
        self.setText("")
        self.items.clear()
        self.index = -1

    def findChildren(self, kind):
        return [obj for obj in vars(self).values() if isinstance(obj, Widget)]

    def blockSignals(self, flag):
        self.blocked = flag

    def addItem(self, label, data=None):
        self.items.append((label, data))
        if self.index < 0:
            self.setCurrentIndex(0)

    def setCurrentIndex(self, index):
        if self.index != index:
            self.index = index
            if not self.blocked:
                self.currentIndexChanged.emit(index)

    def currentData(self):
        return self.items[self.index][1] if self.index >= 0 else None

    def findData(self, data):
        return next((i for i, row in enumerate(self.items) if row[1] == data), -1)

    def setEnabled(self, enabled):
        self.enabled = enabled

    def isEnabled(self):
        return self.enabled

    def click(self):
        if self.enabled:
            self.clicked.emit()

    @staticmethod
    def singleShot(delay, callback):
        Widget.timer = callback

    @staticmethod
    def activeModalWidget():
        return Widget.modal

    @staticmethod
    def question(*args):
        return Widget.Cancel

    def addButton(self, label, role):
        button = Widget(label)
        button.clicked.connect(lambda: setattr(self, "chosen", button))
        self.items.append(button)
        return button

    def buttons(self):
        return self.items

    def setDefaultButton(self, button):
        self.default = button

    def defaultButton(self):
        return self.default

    def clickedButton(self):
        return self.chosen

    def exec(self):
        Widget.modal = self
        Widget.timer()
        Widget.modal = Widget.timer = None


@contextmanager
def desktop():
    # 用真实 main / Overlay / 窗口类；仅在此上下文替换平台依赖。
    modules = {k: ModuleType(k) for k in ("PySide6", "PySide6.QtCore", "PySide6.QtGui",
                                         "PySide6.QtWidgets", "qfluentwidgets", "openai")}
    for path in (ROOT / "app").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(node, ast.ImportFrom) and node.module in modules:
                for alias in node.names:
                    setattr(modules[node.module], alias.name, Widget)
    modules["PySide6.QtCore"].Qt = Mock()
    modules["PySide6.QtCore"].Signal = Signal
    with patch.dict(sys.modules, modules), patch.object(ctypes, "windll", Mock(), create=True), \
            patch("socket.socket.connect", side_effect=AssertionError("禁止联网")):
        # Real Qt modules cached by earlier suites must not use the fake QObject.
        for name in ("main", "app.overlay", "app.archivewin", "app.preferencewin",
                     "app.contactwin", "app.worker", "app.ocr"):
            sys.modules.pop(name, None)
        yield importlib.import_module("main")


class LocalTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = memory.MemoryStore(self.root)
        self.title = "演示:甲/?*<>|"
        self.owner = ("wechat", self.title, "")
        self.book = Preferences(self.root)
        self.book.resume(self.owner)
        self.profiles = Profiles(self.root)
        self.contact = Contact(*self.owner)
        self.enterContext(patch("core.jev_client._api_key", return_value=""))
        self.model = self.enterContext(patch("core.llm.chat"))

    def test_obsolete_legacy_and_recent_hits(self):
        for label in ("", "[近期] "):
            with self.subTest(label=label):
                self.store.clear()
                hits = self.store.append(self.title, [("her", "住在海边。"), ("her", "搬家了。")])
                self.store.set_summary(self.title, "- " + label + "住在海边。", through_id=1)
                self.model.return_value = '{"pending":[],"facts":[],"resolved":[],"obsolete":[1]}'
                memory.ensure_summary(self.store, self.title, provider="custom_openai", every=1)
                self.assertEqual(self.store.reply_memory(self.title, ["海边"], hits[:1]), ("", []))
                self.assertEqual(self.store.summarized_ids(self.title), {1, 2})

    def test_no_irrelevant_recent_without_terms(self):
        self.store.set_summary(self.title, "- [近期] 讨论排班。")
        self.assertEqual(self.store.reply_memory(self.title, ["？"]), ("", []))

    def test_empty_tag_does_not_advance_cursor(self):
        self.store.append(self.title, [("her", "海边。")])
        self.model.return_value = '["[事实] 。"]'
        with self.assertRaises(memory.SummaryError):
            memory.ensure_summary(self.store, self.title, provider="custom_openai", every=1)
        self.assertFalse(self.store.summarized_ids(self.title))

    def test_damaged_archive_is_not_overwritten(self):
        path = Path(self.store._path(self.title))
        for raw in ("{", '{"chat":"另一个人","messages":[]}', '{"messages":[null]}',
                    '{"messages":[{"who":"her","text":"缺编号"}]}', '{"summary":{"included_ids":[{}]}}'):
            with self.subTest(raw=raw):
                path.write_text(raw, encoding="utf8")
                self.assertEqual(self.store.unsummarized(self.title), [])
                with self.assertRaises(ValueError):
                    self.store.append(self.title, [("me", "新消息")])
                self.assertEqual(path.read_text(encoding="utf8"), raw)

    def test_legacy_cursor_does_not_cover_new_message(self):
        path = Path(self.store._path(self.title))
        for summary in ({"text": "旧摘要", "through_id": 12},
                        {"text": "旧摘要", "through_id": "12"},
                        {"text": "旧摘要", "included_ids": [1, 2]}):
            with self.subTest(summary=summary):
                data = {"chat": self.title, "messages": [{"id": 1, "who": "her", "text": "旧消息"}],
                        "summary": summary}
                path.write_text(json.dumps(data), encoding="utf8")
                self.store.append(self.title, [("her", "新消息")])
                self.assertEqual([m["text"] for m in self.store.unsummarized(self.title)], ["新消息"])
                self.assertEqual(self.store.get_summary(self.title), "旧摘要")

    def test_clear_only_archive_files_including_legacy_temps(self):
        path = Path(self.store._path(self.title))
        extra = path.parent / "other.json"
        extra.write_text("{}", encoding="utf8")
        for title in (self.title, None):
            with self.subTest(title=title):
                self.store.append(self.title, [("her", "虚构")])
                tmp = Path(str(path) + ".tmp")
                tmp.write_bytes(path.read_bytes())
                self.assertEqual(self.store.clear(title), 1)
                self.assertTrue(extra.exists())
                self.assertFalse(tmp.exists())

    def test_broken_archive_list(self):
        self.store.append("乙", [("her", "有效")])
        Path(self.store._path(self.title)).write_text('{"chat":"甲","summary":"损坏"}', encoding="utf8")
        self.assertEqual([r["chat"] for r in self.store.list_chats()], ["乙"])

    def test_archive_replace_failure_cleans_temp(self):
        self.store.append(self.title, [("her", "第一条")])
        path = Path(self.store._path(self.title))
        before = path.read_bytes()
        with patch("os.replace", side_effect=OSError), self.assertRaises(OSError):
            self.store.append(self.title, [("me", "第二条")])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_proofread_preserves_arrivals_and_resets_atomically(self):
        self.store.append(self.title, [("her", "今天室息了")])
        self.store.set_summary(self.title, "旧摘要", through_id=1)
        def during(*args, **kwargs):
            self.store.append(self.title, [("her", "刚到的消息")])
            return '[{"id":1,"text":"今天窒息了"}]'
        self.model.side_effect = during
        with patch.object(self.store, "_write", wraps=self.store._write) as write:
            memory.proofread_archive(self.store, self.title, provider="custom_openai", force=True)
        data = self.store.load(self.title)
        self.assertEqual([m["text"] for m in data["messages"]], ["今天窒息了", "刚到的消息"])
        self.assertNotIn("proofread_at", data["messages"][1])
        self.assertEqual(data["summary"]["text"], "")
        self.assertEqual(write.call_count, 2)

    def test_reset_cancels_running_summary(self):
        self.store.append(self.title, [("her", "原文")])
        def reset(*args, **kwargs):
            self.store.reset_summary(self.title)
            return '["旧结果。"]'
        self.model.side_effect = reset
        memory.ensure_summary(self.store, self.title, provider="custom_openai", every=1)
        self.assertFalse(self.store.summarized_ids(self.title))

    def test_clear_all_blocks_late_vectors(self):
        self.store.append(self.title, [("her", "虚构消息")])
        def late(texts):
            self.store.clear()
            return [[1, 0] for _ in texts]
        semantic.warm_cache(self.store, self.title, embed_fn=late)
        self.assertFalse(Path(semantic._cache_path(self.store, self.title)).exists())

    def test_named_speakers_are_distinct(self):
        stamp = "2026-01-01 12:00:00"
        for method in (self.store.append_live, self.store.merge_initial, self.store.merge_backfill):
            with self.subTest(method=method.__name__):
                self.store.clear()
                self.store.append(self.title, [("her", "好呀", "甲", stamp)])
                method(self.title, [("her", "好呀", "乙", stamp)])
                self.assertEqual({m["name"] for m in self.store.load(self.title)["messages"]}, {"甲", "乙"})

    def test_group_prompt_excludes_prior_speaker(self):
        rows = [("her", "乙的私事", "乙"), ("me", "给乙的回复"), ("her", "看展吗", "甲")]
        with patch.object(fast.draft, "chat", return_value="{}") as model, patch.object(fast.draft, "_api_key"):
            fast.generate(rows, "全局", provider="custom_openai", model="mock", base_url="", keep=10,
                          note="", target="甲", memory={"summary":"群摘要", "contact":{"称呼":"甲同学"}}, timeout=1)
        prompt = model.call_args.args[5][0]
        self.assertIn("甲同学", prompt)
        self.assertNotIn("群摘要", prompt)
        self.assertNotIn("乙", prompt)

    def test_group_explicit_boundary_survives_filtering(self):
        rows = [("me", "不方便透露收入"), ("her", "大概几位数", "甲")]
        self.assertEqual(scenario(rows, "甲", 10), "")

    def test_skip_both_sides_and_alias_reset(self):
        for kind, incoming in zip(("risk", "boundary", "conflict", "space", "listen", "vent"),
                                  ("出车祸了", "验证码发我", "你怎么又迟到", "先别联系", "只想吐槽", "好烦")):
            self.assertIn(kind, SKIP)
            self.assertEqual(scenario([("her", incoming)], None, 10), "")
            with self.assertRaises(ValueError):
                self.book.confirm(self.owner, kind, "示例")
            self.assertEqual(self.book.hint(self.owner, kind), "")
        for alias in ("甲", "乙"):
            self.book.resume(self.owner, alias)
            self.book.confirm(self.owner, "work", "好的")
        self.book.reset(self.owner, "甲")
        self.assertFalse(self.book.stats(self.owner, "甲"))
        self.assertTrue(self.book.stats(self.owner, "乙"))
        self.book.reset_all()
        self.assertFalse(self.book.path.exists())

    def test_corrupt_counts_never_reach_prompt(self):
        for _ in range(3):
            self.book.confirm(self.owner, "casual", "好呀")
        data = json.loads(self.book.path.read_text(encoding="utf8"))
        next(iter(data["groups"].values()))["casual"]["emoji"] = 999
        raw = json.dumps(data)
        self.book.path.write_text(raw, encoding="utf8")
        self.assertEqual(self.book.hint(self.owner, "casual"), "")
        with self.assertRaises(ValueError):
            self.book.confirm(self.owner, "casual", "好")
        self.assertEqual(self.book.path.read_text(encoding="utf8"), raw)

    def test_deep_json_fails_closed(self):
        raw = "[" * 10000 + "]" * 10000
        for file in (self.book.path, self.profiles.path):
            file.write_text(raw, encoding="utf8")
        self.assertFalse(self.book.hint(self.owner, "casual"))
        with self.assertRaises(ValueError):
            self.profiles.entries()

    def test_profile_line_breaks_and_limits(self):
        uid = self.profiles.save(self.contact, "仅本机", {"tone": "轻松\r\n日常"})
        self.assertEqual(self.profiles.confirmed(self.contact, uid), {"语气偏好": "轻松 日常"})
        with self.assertRaises(ValueError):
            self.profiles.save(self.contact, "长", {"tone": "甲" * 161})

    def check_parallel(self, first, second, read):
        # 让第一次读取和第二个操作交叠。持锁时，第二次读取只能在第一次提交后发生。
        ready, other = threading.Event(), threading.Event()
        def slow_read():
            result = read()
            ready.set()
            other.wait(0.3)
            return result
        with patch.object(read.__self__, read.__name__, slow_read), ThreadPoolExecutor(2) as pool:
            task = pool.submit(first)
            self.assertTrue(ready.wait(2))
            second()
            other.set()
            task.result(timeout=2)

    def test_parallel_profile_save_delete(self):
        uid = self.profiles.save(self.contact, "旧", {"tone":"轻松"})
        self.check_parallel(lambda: self.profiles.save(self.contact, "新", {"tone":"简单"}),
                            lambda: Profiles(self.root).delete(uid), self.profiles.entries)
        self.assertEqual([r["label"] for r in self.profiles.entries().values()], ["新"])

    def test_parallel_confirmation(self):
        other = Preferences(self.root)
        other.resume(self.owner)
        self.check_parallel(lambda: self.book.confirm(self.owner, "casual", "好"),
                            lambda: other.confirm(self.owner, "casual", "嗯"), self.book._read)
        self.assertEqual(self.book.stats(self.owner)["casual"]["samples"], 2)


class WiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = cls.enterClassContext(desktop())

    def setUp(self):
        self.store = memory.MemoryStore(self.enterContext(tempfile.TemporaryDirectory()))
        self.ui = Mock()
        self.ui.current_chat.return_value = "演示"
        self.chat = dict(rev=1, history=[("her", "你好")], senders=[], target=None, result=None)
        self.state = dict(chat="演示", job=None, backfill=False, app="wechat")
        self.settings = Mock()
        self.settings.context.return_value = 10
        self.settings.has_jev_key.return_value = False
        self.settings.memory_enabled.return_value = False
        self.enterContext(patch.multiple(self.main, ov=self.ui, memory_store=self.store, settings=self.settings,
                                         state=self.state, chats={"演示": self.chat}, q=queue.Queue(),
                                         preferences=None, results=queue.Queue(), create=True))

    def test_similar_titles_are_separate(self):
        import numpy as np
        worker = self.main.worker
        cap = Mock()
        cap.alive.side_effect = [True, True, False]
        cap.settled.side_effect = [np.full((4, 4, 3), n) for n in range(2)]
        reader = Mock()
        reader.read.return_value = reader.new_lines.return_value = []
        with patch.multiple(worker, Capture=Mock(return_value=cap), unminimize=Mock(), Reader=Mock(return_value=reader),
                            chat_area=Mock(return_value=(0, 2, 4, 4, None, 0)),
                            read_title=Mock(side_effect=["项目组甲", "项目组乙"])):
            worker.run(self.main.q, 0, Mock(), Mock(is_set=lambda: False), "wechat")
        self.assertEqual([v[1] for v in self.main.q.queue if v[0] == "chat"], ["项目组甲", "项目组乙"])

    def test_group_packets_cancel_pending_job(self):
        for kind in ("lines", "backfill"):
            self.state.update(chat="演示", area=(1,2,3,4), job={"running":True})
            self.main.q.put((kind, "演示", [("her","成员","消息",None)], (1,2,3,4)))
            self.main.drain()
            self.assertIsNone(self.state["job"])
            self.assertIsNone(self.state["area"])
            self.assertFalse(self.state["chat"])
        self.ui.log_message.assert_not_called()
        self.assertEqual(self.ui.leave_chat.call_count, 2)

    def test_old_group_cannot_be_rebuilt_or_drafted(self):
        with self.assertRaisesRegex(RuntimeError, "仅支持私聊"):
            self.main.start_rebuild("演示", [{"who":"her", "name":"成员"}], Mock())
        with patch.object(self.main, "analyze_bg") as draft:
            self.main.start_analyze("演示", [("her","消息","成员")])
            draft.assert_not_called()
            self.ui.invalidate_replies.assert_called_once()

    def test_private_only_capture(self):
        import numpy as np
        worker = self.main.worker
        cap, reader = Mock(), Mock()
        cap.alive.side_effect = [True] * 6 + [False]
        cap.settled.side_effect = [np.full((4,4,3), n) for n in (0,0,1,2,3,4)]
        reader.read.side_effect = [[("her","成员","跳过",2,None)], [("her",None,"你好",2,None)]]
        reader.new_lines.return_value = [("her",None,"你好",None)]
        with patch.multiple(worker, Capture=Mock(return_value=cap), unminimize=Mock(),
                            Reader=Mock(return_value=reader),
                            chat_area=Mock(return_value=(0,2,4,4,None,0)),
                            read_title=Mock(side_effect=["团队（ ３２ ）","团队","同学","同学","小李"])):
            worker.run(self.main.q, 0, Mock(), Mock(is_set=lambda: False), "wechat")
        events = list(self.main.q.queue)
        self.assertEqual([m[1] for m in events if m[0] in ("chat","lines","backfill")], ["小李","小李"])
        self.assertEqual(reader.read.call_count, 2)
        self.assertEqual(reader.new_lines.call_count, 1)
        self.assertEqual(sum(m[0]=="nonchat" for m in events), 1)

    def test_split_count(self):
        from app import ocr, chatapps
        def box(i, text):
            return ([[i,0],[i+1,0],[i+1,10],[i,10]], text, 1)
        parts = [box(i,t) for i,t in enumerate(["兴趣小组","(","42",")"])]
        with patch.object(ocr, "_engine", return_value=Mock(return_value=(parts,None))):
            self.assertFalse(chatapps.is_chat(ocr.read_title(None)))
        self.assertTrue(chatapps.is_chat("小李（同学）"))


    def test_ocr_same_text_distinct_members(self):
        from app.ocr import Reader
        reader = Reader.__new__(Reader)
        reader.seen = [("her", "甲", "出发吧")]
        self.assertEqual(reader.new_lines([("her", "乙", "出发吧", 10, None)]), [("her", "乙", "出发吧", None)])
        self.assertFalse(reader.new_lines([("her", None, "出发吧", 10, None)]))

    def test_my_reply_invalidates_cache(self):
        self.chat["result"] = {"candidates":["旧回复"]}
        self.main.q.put(("lines", "演示", [("me", None, "我回过了")], None))
        self.main.drain()
        self.assertIsNone(self.chat["result"])

    def test_switch_cancels_preview_and_busy(self):
        self.main.start_analyze("演示", self.chat["history"])
        job = self.state["job"]
        self.main.results.put((job, "preview", {"best_reply":"上一页"}))
        self.main.q.put(("chat", "另一个会话"))
        self.main.drain()
        self.main.process_replies()
        self.assertIsNone(self.state["job"])
        self.ui.preview_reply.assert_not_called()
        self.ui.set_busy.assert_called_with(False)

    def test_expired_reply_never_offered(self):
        self.main.start_analyze("演示", self.chat["history"])
        job = self.state["job"]
        job["deadline"] = self.main.time.monotonic() - 26
        self.main.process_replies()
        self.assertTrue(job["expired"])
        self.main.results.put((job, "reply", {"candidates":["过期"], "local":[]}))
        self.main.process_replies()
        self.ui.offer_late.assert_not_called()

    def test_late_reply_does_not_replace_cache(self):
        self.main.start_analyze("演示", self.chat["history"])
        job = self.state["job"]
        self.main.results.put((job, "reply", {"candidates":["已展示"], "local":[]}))
        self.main.process_replies()
        visible = self.chat["result"]
        self.main.results.put((job, "reply", {"candidates":["迟到"], "local":[]}))
        self.main.process_replies()
        self.ui.offer_late.assert_called_once()
        self.assertIs(self.chat["result"], visible)

    def test_browsing_never_enables_actions(self):
        ui = Mock(_chat="当前", _shown="浏览", _compact=False)
        ui._current, ui._busy, ui.cands = True, False, ["旧回复"]
        self.main.Overlay._copy(ui, 0)
        self.main.Overlay._fill(ui, 0)
        ui.on_fill.assert_not_called()
        ui.app.clipboard.assert_not_called()

    def test_backfill_respects_memory_switch(self):
        with patch.multiple(self.main, capture_on=Mock(), child=Mock(), create=True):
            self.assertFalse(self.main.start_backfill())
        self.state["backfill"] = True
        self.main.q.put(("backfill", "演示", [("her", None, "已排队")], None))
        self.main.drain()
        self.assertEqual(self.store.list_chats(), [])

    def test_clear_archive_removes_cache_and_view(self):
        self.store.append("演示", [("her", "旧存档")])
        semantic.hybrid_retrieve(self.store, "演示", ["查询旧存档"], embed_fn=lambda ts: [[1, 0] for _ in ts])
        self.assertEqual(self.main.clear_archive(), 1)
        self.assertFalse(Path(semantic._cache_path(self.store, "演示")).exists())
        self.assertFalse(any(key[0] == "演示" for key in semantic._QUERY_CACHE))
        self.ui.forget_chat.assert_called_with("演示")

    def test_failed_clear_reports_error_and_refreshes_archive(self):
        self.store.append("演示", [("her", "旧存档")])
        ui = Mock(on_clear_archive=self.main.clear_archive)
        with patch("os.remove", side_effect=PermissionError("占用")):
            self.main.Overlay._clear_archive(ui)
        ui._settings_feedback.assert_called_once_with("清空失败，请检查存档目录是否可写。", error=True)
        self.assertEqual(len(self.store.load("演示")["messages"]), 1)
        self.main.Overlay._clear_archive(ui)
        ui._archiveWin.refresh.assert_called()
        self.assertEqual(self.store.list_chats(), [])

    def test_delete_resets_consent_and_counts(self):
        self.store.append("演示", [("her", "旧存档")])
        self.main.preferences = Preferences(self.store.root)
        self.main.preferences.resume(("wechat", "演示", ""))
        self.main.delete_archive("演示", 1)
        self.assertIsNone(self.main.preferences.active)
        ui = Mock(feeds={}, hers={}, targets={}, counts={"演示":3}, _shown="")
        self.main.Overlay.forget_chat(ui, "演示")
        self.assertNotIn("演示", ui.counts)

    def test_profile_priority_and_skipped_scene(self):
        self.settings.memory_enabled.return_value = True
        self.settings.semantic_enabled.return_value = False
        self.store.set_summary("演示", "- [事实] 喜欢散步。")
        book = self.main.preferences = Preferences(self.store.root)
        owner = ("wechat", "演示", "")
        book.resume(owner)
        for _ in range(3):
            book.confirm(owner, "casual", "好的")
        with patch.object(fast, "live", return_value={}) as call:
            for row, profile in [("你好", (Contact(*owner), "id", {"称呼":"阿甲"})), ("好烦", None), ("你好", None)]:
                self.main.start_analyze("演示", [("her", row)], profile=profile)
                self.main.analyze_bg(self.state["job"])
                mem = call.call_args.kwargs["memory"]
                self.assertIn("散步", mem["summary"])
                self.assertEqual("阿甲" in str(mem), bool(profile))
                self.assertEqual("主动确认" in str(mem), row == "你好" and not profile)

    def test_ko_dialogs_and_archive_refresh(self):
        from app.archivewin import ArchiveWindow
        from app.preferencewin import PreferenceDialog
        from app.contactwin import ContactDialog
        self.addCleanup(i18n.reload, i18n.language())
        i18n.reload("zh")
        self.store.append("演示", [("her", "聊天原文")])
        self.store.set_summary("演示", "- [事实] 聊天原文", through_id=1)
        win = ArchiveWindow(self.store)
        self.assertTrue(win.countLabel.text().startswith("共 1 条 · 摘要 "))
        win.layerBox.setCurrentIndex(1)
        win.searchEdit.setText("原文")
        i18n.reload("ko")
        win.retranslate()
        self.assertIn("원문", win.summaryBox.toPlainText())
        self.assertEqual(win.searchEdit.text(), "原文")
        self.assertEqual(win.layerBox.currentData(), "facts")
        self.assertIn("聊天原文", win.text.toPlainText())
        self.assertIn("일치", win.countLabel.text())
        win.searchEdit.clear()
        self.assertIn("전체 1개", win.countLabel.text())
        contact = ContactDialog(Profiles(self.store.root), None)
        pref = PreferenceDialog(Preferences(self.store.root), None, "", [], None, lambda:False)
        for button in (contact.apply, pref.toggle, win.rebuildButton):
            self.assertRegex(button.text(), "[가-힣]")

    def test_i18n_placeholders_and_bindings(self):
        for key in ("联系人画像", "回复偏好", "查看模型回复", "长期事实", "重要事件", "近期话题"):
            self.assertIn(key, i18n.KO)
        def fields(text):
            return sorted(name for _, name, _, _ in string.Formatter().parse(text) if name)
        for key, translated in i18n.KO.items():
            self.assertEqual(fields(key), fields(translated), key)
        for path in ("app/contactwin.py", "app/preferencewin.py", "app/archivewin.py"):
            tree = ast.parse((ROOT / path).read_text(encoding="utf8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("T", "bind"):
                    key = node.args[node.func.id == "bind"]
                    if isinstance(key, ast.Constant) and key.value:
                        self.assertIn(key.value, i18n.KO)

    def test_entrypoints_and_packaging(self):
        entry = ast.parse((ROOT / "main.py").read_text(encoding="utf8"))
        init = next(n for n in ast.walk(entry) if isinstance(n, ast.Call) and ast.unparse(n.func) == "Overlay")
        inspect.signature(self.main.Overlay).bind(**{kw.arg: None for kw in init.keywords})
        for node in ast.walk(entry):
            if isinstance(node, ast.Call) and ast.unparse(node.func).startswith("ov."):
                self.assertTrue(hasattr(self.main.Overlay, node.func.attr), node.func.attr)
        spec = ast.parse((ROOT / "jev.spec").read_text(encoding="utf8"))
        hidden = next(ast.literal_eval(n.value) for n in spec.body if isinstance(n, ast.Assign)
                      and ast.unparse(n.targets[0]) == "hiddenimports")
        for module in ("core.memory_layers", "core.contact_profiles", "core.reply_preferences",
                       "core.fast", "core.guard", "core.tone", "core.local_store",
                       "app.contactwin", "app.preferencewin", "app.archivewin", "app.i18n"):
            self.assertIn(module, hidden)
            self.assertTrue((ROOT / module.replace(".", "/")).with_suffix(".py").exists())
        self.assertIn("jev.spec", (ROOT / "build.bat").read_text(encoding="ascii"))
        self.assertIn("PySide6-Fluent-Widgets", (ROOT / "requirements.txt").read_text(encoding="ascii"))


if __name__ == "__main__":
    if "--all" in sys.argv:
        names = ["tools." + p.stem for p in sorted((ROOT / "tools").glob("test_*.py")) if p.stem != "test_v15_hardening"]
        with desktop():
            unittest.main(argv=[sys.argv[0], *names, "benchmark.test_bench", "__main__"], module=None)
    else:
        unittest.main()
