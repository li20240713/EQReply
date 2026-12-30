"""离线验证用户主动确认的偏好，不操作真实聊天、剪贴板或模型。"""
import json
import queue
import tempfile
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication, QMessageBox

import main
from app.overlay import Overlay
from app.preferencewin import PreferenceDialog
from core import fast
from core.reply_preferences import Preferences, features, scenario


class PreferenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.book = Preferences(root.name)
        self.owner = ("wechat", "模拟同名", "")

    def teach(self, name=""):
        self.book.resume(self.owner, name)
        for text in ("等一下呀！🙂", "好呀！", "快到了呀！"):
            self.book.confirm(self.owner, "casual", text)

    def test_requires_opt_in_and_repeated_feedback(self):
        self.assertFalse(self.book.hint(self.owner, "casual"))
        with self.assertRaises(ValueError):
            self.book.confirm(self.owner, "casual", "好呀")
        self.assertFalse(self.book.path.exists())
        self.book.resume(self.owner)
        for _ in range(2):
            self.book.confirm(self.owner, "casual", "好呀！🙂")
            self.assertFalse(self.book.hint(self.owner, "casual"))
        self.book.confirm(self.owner, "casual", "行呀！")
        hint = self.book.hint(self.owner, "casual")
        self.assertIn("平均每句 2.0", hint)
        self.assertIn("「呀」3 次", hint)
        self.assertIn("表情 2 次", hint)
        self.assertIn("感叹号 3 次", hint)
        self.assertFalse(Preferences(self.book.path.parent).hint(self.owner, "casual"))

    def test_no_raw_reply_or_contact_names(self):
        self.teach("本地区分名")
        raw = self.book.path.read_text(encoding="utf8")
        for piece in ("模拟同名", "本地区分名", "wechat", "快到了", "等一下", "🙂"):
            self.assertNotIn(piece, raw)
        group = next(iter(json.loads(raw)["groups"].values()))
        self.assertTrue(all(type(n) is int for n in group["casual"].values()))

    def test_contact_member_alias_and_scene_isolation(self):
        self.teach("学校")
        for other in (("kakaotalk", "模拟同名", ""), ("wechat", "乙", ""),
                      ("wechat", "模拟同名", "甲"), ("wechat", "模拟同名", "乙"), None):
            self.assertFalse(self.book.hint(other, "casual"))
        self.assertFalse(self.book.hint(self.owner, "work"))
        self.book.resume(self.owner, "公司")
        self.assertFalse(self.book.hint(self.owner, "casual"))
        self.book.resume(self.owner, "学校")
        self.assertIn("3 条", self.book.hint(self.owner, "casual"))

    def test_pause_reset_and_bad_data(self):
        self.teach()
        old = self.book.path.read_bytes()
        self.book.pause()
        self.assertFalse(self.book.hint(self.owner, "casual"))
        with self.assertRaises(ValueError):
            self.book.confirm(self.owner, "casual", "不会学习")
        self.assertEqual(self.book.path.read_bytes(), old)
        self.book.resume(self.owner)
        self.assertTrue(self.book.hint(self.owner, "casual"))
        self.book.reset(self.owner)
        self.assertFalse(self.book.hint(self.owner, "casual"))
        self.assertFalse(self.book.path.exists())
        self.book.path.write_text("{}", encoding="utf8")
        self.book.resume(self.owner)
        self.assertFalse(self.book.hint(self.owner, "casual"))
        with self.assertRaises(ValueError):
            self.book.confirm(self.owner, "casual", "不覆盖损坏文件")
        self.assertEqual(self.book.path.read_text(), "{}")

    def test_empty_or_oversized_samples(self):
        for bad in ("", " ", "。", "甲" * 501):
            with self.assertRaises(ValueError):
                features(bad)
        self.assertEqual(features("好的。明天来。")["sentences"], 2)

    def test_sensitive_scenes_never_learn(self):
        self.teach()
        self.assertEqual(scenario([("her", "差点出了车祸")], None, 10), "")
        self.assertEqual(scenario([("her", "先别联系我")], None, 10), "")
        self.assertEqual(scenario([("her", "谢谢"), ("me", "小事")], None, 10), "thanks")
        for kind in ("risk", "boundary", "space", "conflict", "listen", "vent", ""):
            with self.assertRaises(ValueError):
                self.book.confirm(self.owner, kind, "小事")
            self.assertFalse(self.book.hint(self.owner, kind))

    def test_copy_fill_and_cancel_are_not_adoptions(self):
        self.book.resume(self.owner)
        ui = Mock(_busy=False, _current=True, _shown="聊天", _chat="聊天", cands=["原候选"])
        Overlay._copy(ui, 0)
        self.assertEqual(Overlay.preference_choices(ui)[1], ("复制", 0))
        Overlay._fill(ui, 0)
        self.assertEqual(Overlay.preference_choices(ui)[1], ("填入", 0))
        ui.on_fill.assert_called_once_with("原候选")
        dlg = PreferenceDialog(self.book, self.owner, "casual", *Overlay.preference_choices(ui), lambda: True)
        dlg.source.setCurrentIndex(1)
        self.assertEqual(dlg.sample.toPlainText(), "原候选")
        dlg.reject()
        self.assertFalse(self.book.path.exists())

    def test_only_the_confirmed_edit_is_counted(self):
        valid = Mock(return_value=True)
        dlg = PreferenceDialog(self.book, self.owner, "casual", ["一条较长的候选回复。"], ("复制", 0), valid)
        self.addCleanup(dlg.close)
        self.assertFalse(dlg.confirm.isEnabled())
        dlg.toggle.click()
        dlg.source.setCurrentIndex(1)
        dlg.sample.setPlainText("好呀")
        valid.return_value = False
        dlg.confirm.click()
        self.assertFalse(self.book.path.exists())
        valid.return_value = True
        dlg.confirm.click()
        dlg.confirm.click()
        counts = self.book.stats(self.owner)["casual"]
        self.assertEqual((counts["samples"], counts["chars"]), (1, 2))
        dlg.toggle.click()
        self.assertIsNone(self.book.active)
        with patch.object(QMessageBox, "question", side_effect=[QMessageBox.Cancel, QMessageBox.Yes]):
            dlg.clear.click()
            self.assertTrue(self.book.path.exists())
            dlg.clear.click()
            self.assertFalse(self.book.path.exists())

    def test_switch_to_another_chat_pauses_learning(self):
        self.teach()
        msgs = queue.Queue()
        msgs.put(("chat", "另一会话"))
        state = dict(job=None, app="wechat", chat=self.owner[1])
        with patch.multiple(main, preferences=self.book, state=state, ov=Mock(), q=msgs, create=True):
            main.drain()
        self.assertIsNone(self.book.active)

    def test_group_default_is_not_consent_and_member_switch_pauses(self):
        chat = dict(target=None, history=[], senders=["甲", "乙"])
        state = dict(job=None, app="wechat", chat="群")
        with patch.multiple(main, preferences=self.book, state=state, chats={"群": chat},
                            ov=Mock(), create=True), patch.object(main.settings, "reply_target", return_value=True):
            self.assertIsNone(main.preference_owner("群"))
            chat["target"] = "甲"
            self.assertIsNone(main.preference_owner("群"))
            self.assertIsNone(self.book.active)

    def test_pausing_discards_an_in_flight_style_reply(self):
        self.teach()
        job = dict(style_hint="统计", style_activation=self.book.activation)
        state = {"job": job}
        responses = queue.Queue()
        responses.put((job, "reply", {}))
        ui = Mock()
        with patch.multiple(main, preferences=self.book, state=state, results=responses, ov=ui, create=True):
            self.book.pause()
            self.book.resume(self.owner)
            main.process_replies()
        self.assertIsNone(state["job"])
        ui.show.assert_not_called()

    def test_generation_uses_style_only_while_active(self):
        self.teach()
        title = self.owner[1]
        rows = [("her", "在路上吗", None)]
        chat = dict(rev=1, target=None, senders=[], result=None, history=rows)
        state = dict(job=None, backfill=False, chat=title, app="wechat")
        settings = Mock()
        settings.context.return_value = 10
        settings.persona.return_value = "明确设置"
        settings.has_jev_key.return_value = False
        settings.memory_enabled.return_value = False
        with patch.multiple(main, preferences=self.book, state=state, ov=Mock(), settings=settings,
                            results=queue.Queue(), chats={title: chat}, create=True), \
                patch.object(fast, "live", return_value={}) as live:
            main.start_analyze(title, rows)
            main.analyze_bg(state["job"])
            self.assertEqual(live.call_args.args[1], "明确设置")
            self.assertIn("3 条", live.call_args.kwargs["memory"]["voice"])
            main.pause_preferences()
            main.start_analyze(title, rows)
            main.analyze_bg(state["job"])
            self.assertIsNone(live.call_args.kwargs["memory"])
