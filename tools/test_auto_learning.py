import tempfile,unittest,time
from unittest.mock import patch,Mock
from pathlib import Path
from queue import Queue
from PySide6.QtWidgets import QApplication,QMessageBox
import main
from app import worker,settings
from app.preferencewin import PreferenceDialog
from core.reply_preferences import AutoPreferences,Preferences


class AutoLearning(unittest.TestCase):
    def setUp(self):
        self.root=self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(settings,"_CONFIG",str(Path(self.root)/"config.json")))
        self.enterContext(patch.object(settings,"data_dir",return_value=self.root))
        self.enterContext(patch("socket.socket.connect",side_effect=AssertionError))
        self.book=AutoPreferences(self.root)
        self.owner=("wechat","模拟甲","")
        self.row=("her","最近怎样",None)
        self.anchor=("her",None,"最近怎样")
        self.sent=("me",None,"在忙呀",None)
        self.ui=Mock()
        self.ui.current_chat.return_value="模拟甲"
        self.enterContext(patch.multiple(main,preferences=None,chats={},ov=self.ui,q=Queue(),
            state=dict(chat="模拟甲",job=None,app="wechat",backfill=False),create=True))
        self.enterContext(patch.object(main,"maybe_summarize"))
        self.enterContext(patch.object(settings,"has_llm_key",return_value=True))

    def test_off_and_persist(self):
        self.assertFalse(settings.auto_learn())
        settings.save(auto_learn_on=True)
        settings.save(context_n=8)
        self.assertTrue(settings.auto_learn())
        settings.save(auto_learn_on=False)
        self.assertFalse(settings.auto_learn())

    def test_live_transition(self):
        lines=[(*self.anchor,10,None),("me",None,"在忙呀",30,None)]
        self.assertEqual(worker.live_anchor(("甲",self.anchor),"甲",lines,[self.sent]),self.anchor)
        for previous in [None,("乙",self.anchor),("甲",("her",None,"其他内容"))]:
            self.assertIsNone(worker.live_anchor(previous,"甲",lines,[self.sent]))
        self.assertIsNone(worker.live_anchor(("甲",self.anchor),"甲",lines,[self.sent,self.sent]))

    def test_threshold_privacy_reset(self):
        for i in range(3):
            self.assertTrue(self.book.learn(self.owner,[self.row],self.anchor,self.sent,20,["在忙呀"]))
            self.assertEqual(bool(self.book.suggestion(self.owner,"casual")),i==2)
        self.assertEqual(self.book.stats(self.owner)["casual"]["same"],3)
        text=self.book.path.read_text(encoding="utf8")
        for s in ("在忙呀","模拟甲","最近怎样"):
            self.assertNotIn(s,text)
        self.assertFalse(self.book.stats(("wechat","模拟乙","")))
        self.assertFalse(Preferences(self.root).stats(self.owner))
        self.book.reset(self.owner)
        self.assertFalse(self.book.stats(self.owner))

    def test_reject(self):
        for sample in ["验证码123456","[图片]","https://example.invalid","我出车祸了"]:
            self.assertFalse(self.book.learn(self.owner,[self.row],self.anchor,("me",None,sample),20))
        self.assertFalse(self.book.learn(self.owner,[("her","我撞车了")],("her",None,"我撞车了"),self.sent,20))
        self.assertFalse(self.book.learn(("wechat","群","乙"),[("her","你好","甲")],("her","甲","你好"),self.sent,20))
        self.assertFalse(self.book.path.exists())

    def test_pipeline(self):
        settings.save(memory_enabled_on=False)
        def send(enabled,anchor=True):
            settings.save(auto_learn_on=enabled)
            main.q.put(("lines","模拟甲",[self.anchor],None,None,time.monotonic()))
            main.q.put(("lines","模拟甲",[self.sent],None,self.anchor if anchor else None,time.monotonic()))
            main.drain()
        send(False)
        send(True,False)
        self.assertFalse(self.book.path.exists())
        for _ in range(3):
            send(True)
        self.assertEqual(self.book.stats(self.owner)["casual"]["samples"],3)
        main.start_analyze("模拟甲",[self.row])
        self.assertTrue(main.state["job"]["auto_hint"])
        settings.save(auto_learn_on=False)
        main.start_analyze("模拟甲",[self.row])
        self.assertFalse(main.state["job"].get("auto_hint"))

    def test_dialog(self):
        app=QApplication.instance() or QApplication([])
        self.book.learn(self.owner,[self.row],self.anchor,self.sent,20)
        dlg=PreferenceDialog(Preferences(self.root),self.owner,"casual",[],None,lambda:True,
                             automatic=self.book,enabled=True)
        self.assertTrue(dlg.auto_view)
        self.assertTrue(dlg.confirm.isHidden())
        self.assertIn("1",dlg.stats.toPlainText())
        with patch.object(QMessageBox,"question",return_value=QMessageBox.Yes):
            dlg._reset(True)
        self.assertFalse(self.book.path.exists())
        dlg.mode.setCurrentIndex(0)
        self.assertFalse(dlg.auto_view)
        dlg.close()

    def test_skip_backfill_and_unselected_member(self):
        settings.save(auto_learn_on=True,memory_enabled_on=False,reply_target_on=True)
        chat=main.chat_of("模拟甲")
        chat["history"].append(("me","在忙呀",None))
        main.state["backfill"]=True
        args=("模拟甲",chat,[self.sent],self.anchor,time.monotonic(),[self.row],[])
        self.assertFalse(main.learn_live(*args))
        main.state["backfill"]=False
        chat["senders"]=["甲"]
        group=("模拟甲",chat,[self.sent],("her","甲","最近怎样"),time.monotonic(),[("her","最近怎样","甲")],[])
        self.assertFalse(main.learn_live(*group))
        chat["target"]="甲"
        self.assertFalse(main.learn_live(*group))
        main.state["chat"]="模拟乙"
        self.assertFalse(main.learn_live(*group))
        self.assertFalse(self.book.stats(self.owner))

    def test_manual_and_automatic_do_not_double_count(self):
        settings.save(auto_learn_on=True,memory_enabled_on=False)
        chat=main.chat_of("模拟甲")
        chat["history"].append(("me","在忙呀",None))
        main.preferences=Preferences(self.root)
        main.preferences.resume(self.owner)
        self.assertFalse(main.learn_live("模拟甲",chat,[self.sent],self.anchor,time.monotonic(),[self.row],[]))
        self.assertFalse(self.book.path.exists())
