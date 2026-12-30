import queue
import tempfile
from pathlib import Path
from PySide6.QtCore import QTimer
from core import memory, semantic
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PySide6.QtWidgets import QApplication
from app import archivewin, capture, chatapps, worker
import main


class ArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_refresh(self):
        store = Mock()
        store.list_chats.return_value = [dict(chat=n,count=1) for n in "甲乙丙"]
        store.load.return_value = {"messages":[]}
        win = archivewin.ArchiveWindow(store)
        win.chatBox.setCurrentIndex(1)
        win.searchEdit.setText("测试")
        store.list_chats.return_value = [dict(chat=n,count=3) for n in "丙甲乙"]
        store.load.reset_mock()
        win.refresh()
        self.assertEqual(win.chatBox.currentData(),"乙")
        self.assertEqual(win.searchEdit.text(),"测试")
        store.load.assert_called_once_with("乙")
        store.list_chats.return_value = [dict(chat="甲",count=7)]
        win.refresh()
        self.assertEqual(win.chatBox.currentData(),"甲")
        store.list_chats.return_value = []
        win.refresh()
        self.assertIsNone(win.chatBox.currentData())
        win.close()

    def test_delete_dialog(self):
        with tempfile.TemporaryDirectory() as root:
            store = memory.MemoryStore(root)
            store.append("甲",[("her","早上好"),("me","你好呀")])
            store.append("乙",[("her","晚安")])
            store.set_summary("甲","旧摘要")
            semantic.warm_cache(store,"甲",embed_fn=lambda texts:[[1,0] for t in texts])
            cache = Path(semantic._cache_path(store,"甲"))
            self.assertTrue(cache.exists())
            state = dict(job={"title":"甲"},backfill=False)
            chats = {"甲":{},"乙":{}}
            with patch.multiple(main,memory_store=store,ov=Mock(),state=state,chats=chats,create=True):
                win = archivewin.ArchiveWindow(store,on_delete=main.delete_archive)
                win.chatBox.setCurrentIndex(win.chatBox.findData("甲"))
                win.searchEdit.setText("早上")
                seen=[]
                def choose(confirm):
                    box = QApplication.activeModalWidget()
                    seen.append((box.text(),box.defaultButton().text()))
                    next(b for b in box.buttons() if b.text()==confirm).click()
                QTimer.singleShot(0,lambda:choose("取消"))
                win.deleteButton.click()
                self.assertIn("全部 2 条",seen[0][0])
                self.assertEqual(seen[0][1],"取消")
                self.assertEqual(store.get_summary("甲"),"旧摘要")
                QTimer.singleShot(0,lambda:choose("确认删除"))
                win.deleteButton.click()
                self.assertIsNone(state["job"])
                self.assertFalse(cache.exists())
                self.assertEqual(store.get_summary("甲"),"")
                self.assertEqual(list(chats),["乙"])
                self.assertEqual(win.chatBox.currentData(),"乙")
                self.assertEqual(store.load("乙")["messages"][0]["text"],"晚安")
                QTimer.singleShot(0,lambda:choose("确认删除"))
                win.deleteButton.click()
                self.assertFalse(win.deleteButton.isEnabled())
                win.close()

    def test_changed_count(self):
        with tempfile.TemporaryDirectory() as root:
            store = memory.MemoryStore(root)
            store.append("甲",[("her","新消息")])
            with patch.object(main,"memory_store",store), self.assertRaises(RuntimeError):
                main.delete_archive("甲",0)
            self.assertEqual(len(store.load("甲")["messages"]),1)

    def test_late_summary(self):
        with tempfile.TemporaryDirectory() as root:
            store = memory.MemoryStore(root)
            store.append("甲",[("her","旧消息")])
            def late(*a,**kw):
                store.clear("甲")
                store.append("甲",[("her","新消息")])
                return "旧摘要"
            with patch.object(memory,"summarize_messages",side_effect=late):
                memory.ensure_summary(store,"甲",provider="custom_openai",every=1)
            self.assertEqual(store.get_summary("甲"),"")
            self.assertEqual(store.load("甲")["messages"][0]["text"],"新消息")

    def test_summary_only_queues_more_after_six_successful_chunks(self):
        with tempfile.TemporaryDirectory() as root:
            store = memory.MemoryStore(root)
            store.append("甲", [("her", f"讨论{i}") for i in range(6 * memory.SUMMARY_CHUNK + 1)])
            settings = Mock()
            settings.summary_every.return_value = 1
            results = queue.Queue()
            with patch.multiple(main, memory_store=store, settings=settings, state={},
                                summary_jobs=set(), review_jobs=set(), summary_result=results), \
                    patch.object(main.threading, "Thread", side_effect=lambda target, daemon: Mock(start=target)), \
                    patch.object(memory, "summarize_messages", side_effect=[None, OSError("offline")] + ["摘要"] * 6):
                main.maybe_summarize("甲")
                self.assertEqual(results.get_nowait()[:2], ("err", "甲"))
                self.assertTrue(results.empty())
                main.maybe_summarize("甲")
                self.assertEqual(results.get_nowait(), ("err", "甲", "offline"))
                self.assertTrue(results.empty())
                main.maybe_summarize("甲")
                self.assertEqual(results.get_nowait(), ("ok", "甲", 6))
                self.assertEqual(results.get_nowait(), ("more", "甲", 0))
                self.assertEqual(len(store.unsummarized("甲")), 1)

    def test_explicit_rebuild_requires_confirmation_and_includes_short_archives(self):
        with tempfile.TemporaryDirectory() as root:
            store = memory.MemoryStore(root)
            store.append("甲", [("her", "模拟消息")])
            store.set_summary("甲", "未完", through_id=1)
            results = queue.Queue()
            settings = Mock()
            settings.summary_every.return_value = 20
            win = archivewin.ArchiveWindow(store, on_rebuild=main.start_rebuild)
            self.addCleanup(win.close)

            def choose(label):
                box = QApplication.activeModalWidget()
                next(b for b in box.buttons() if b.text() == label).click()

            with patch.multiple(main, memory_store=store, settings=settings, state={},
                                summary_jobs=set(), review_jobs=set(), summary_result=results), \
                    patch.object(main.threading, "Thread", side_effect=lambda target, daemon: Mock(start=target)), \
                    patch.object(memory, "summarize_messages", return_value="- 完整。") as summarize:
                QTimer.singleShot(0, lambda: choose("取消"))
                win.rebuildButton.click()
                summarize.assert_not_called()
                self.assertEqual(store.get_summary("甲"), "未完")
                QTimer.singleShot(0, lambda: choose("重建摘要"))
                win.rebuildButton.click()
                kind, title, info = results.get_nowait()
                self.assertEqual((kind, title), ("rebuild", "甲"))
                main.finish_rebuild(title, info)
                self.assertEqual(store.get_summary("甲"), "- 完整。")
                self.assertEqual(store.load("甲")["messages"][0]["text"], "模拟消息")

    def test_late_cache(self):
        with tempfile.TemporaryDirectory() as root:
            store = memory.MemoryStore(root)
            store.append("甲",[("her","旧消息")])
            def late(texts):
                store.clear("甲")
                return [[1,0] for t in texts]
            semantic.warm_cache(store,"甲",embed_fn=late)
            self.assertFalse(Path(semantic._cache_path(store,"甲")).exists())

    def test_layers_can_be_checked_against_the_archive(self):
        with tempfile.TemporaryDirectory() as root:
            store = memory.MemoryStore(root)
            store.append("甲", [("her", "我喜欢绿茶。"), ("me", "收到。")])
            store.set_summary("甲", "- [事实] 我喜欢绿茶。", through_id=2)
            win = archivewin.ArchiveWindow(store)
            self.addCleanup(win.close)
            win.layerBox.setCurrentIndex(win.layerBox.findData("facts"))
            self.assertIn("原文 #1", win.summaryBox.toPlainText())
            self.assertIn("#1 ", win.text.toPlainText())
            win.searchEdit.setText("绿茶")
            self.assertNotIn("收到", win.text.toPlainText())
            win.layerBox.setCurrentIndex(0)
            self.assertEqual(win.summaryBox.toPlainText(), store.get_summary("甲"))

    def test_draft_selects_memory_even_if_search_fails(self):
        with tempfile.TemporaryDirectory() as root:
            store = memory.MemoryStore(root)
            store.append("甲", [("her", "我喜欢绿茶。")])
            store.set_summary("甲", "- [事实] 我喜欢绿茶。\n- [近期] 软件更新。", through_id=1)
            settings = Mock()
            settings.context.return_value = 10
            settings.semantic_enabled.return_value = False
            with patch.multiple(main, memory_store=store, settings=settings), \
                    patch.object(store, "retrieve", side_effect=OSError):
                result = main.prepare_memory("甲", [("her", "绿茶还有吗？")])
            self.assertIn("绿茶", result["summary"])
            self.assertNotIn("软件更新", result["summary"])
            self.assertEqual(result["relevant"], [])

    def test_titles(self):
        for title in ("", "  ", "微信", "WeChat", "当前会话", "服务 号（12）", "订阅号消息", "公众号", "服务通知","…"):
            self.assertFalse(chatapps.is_chat(title),title)
        for title in ("小王","微信开发群","服务号项目组","我的微信", "小王（客服）"):
            self.assertTrue(chatapps.is_chat(title))
        self.assertTrue(chatapps.is_chat("微信","kakaotalk"))

    def test_input_area(self):
        full = np.full((460,600,3),245,dtype=np.uint8)
        full[:,:180]=200
        self.assertIsNone(capture.chat_area(full,require_input=True))
        full[350,180:]=173
        self.assertEqual(capture.chat_area(full,require_input=True)[3],350)
        full[350:,180:]=255
        self.assertEqual(capture.chat_area(full,require_input=True)[3],350)

    def test_queue(self):
        q = queue.Queue()
        state = dict(chat="甲",area=(1,2,3,4),job=object(),backfill=True)
        for msg in [("nonchat",),("lines","甲",[],None),("backfill","服务号",[],None)]:
            q.put(msg)
        with patch.multiple(main,q=q,state=state,ov=Mock(),create=True), patch.object(main,"get_memory") as mem:
            main.drain()
            mem.assert_not_called()
            self.assertFalse(state["backfill"])
            self.assertIsNone(state["job"])
            self.assertEqual(state["chat"],"")

    def test_roundtrip(self):
        q=queue.Queue()
        enabled, debug = Mock(), Mock()
        enabled.is_set.return_value=True
        debug.is_set.return_value=False
        cap=Mock()
        cap.alive.side_effect=[True]*4+[False]
        frames=[]
        for i in range(4):
            f=np.full((460,600,3),245,dtype=np.uint8)
            f[:,:180]=200
            f[350,180:]=173
            f[20,210]=i
            frames.append(f)
        cap.settled.side_effect=frames
        with patch.multiple(worker,Capture=Mock(return_value=cap),unminimize=Mock(),
                            read_title=Mock(side_effect=["甲","服务号","","乙"]),Reader=Mock()) as _:
            worker.Reader.return_value.read.return_value=[("her",None,"模拟消息",10,None)]
            worker.Reader.return_value.new_lines.return_value=[("her",None,"模拟消息",None)]
            worker.run(q,0,enabled,debug,"wechat")
            self.assertEqual(worker.Reader.return_value.read.call_count,2)
        events=[x[:2] for x in list(q.queue) if x[0] in ("nonchat","lines")]
        self.assertEqual(events,[("lines","甲"),("nonchat",),("lines","乙")])
