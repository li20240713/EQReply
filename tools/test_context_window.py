import unittest
from unittest.mock import Mock, patch
from core import context_window, fast
from core.persona import build_draft_user
import main


def history(last):
    return [("her" if i%2 else "me",f"闲聊消息{i:02d}",None,i) for i in range(19,0,-1)] + [("me","嗯",None,20),("her",last,None,21)]


class ContextWindow(unittest.TestCase):
    def test_bands(self):
        for text, expected in [
            ("在吗",4),("哈哈哈",4),("好的",4),("最近在哪里发财",8),
            ("周末一起吃饭吗",12),("项目进度怎么样",12),
            ("我真的很难过",20),("那就按之前的来",20),("明天几点见",20),
            ("那你呢",20),("取消吧",20),("我好累",20),("怎么走？坐什么车？",20)]:
            with self.subTest(text=text):
                self.assertEqual(context_window.choose(history(text),None,20),expected)

    def test_limit(self):
        for cap in (3,6,10,15,20,30):
            self.assertEqual(context_window.choose(history("上次说的事"),None,cap),cap)
            self.assertLessEqual(context_window.choose(history("你好"),None,cap),cap)

    def test_burst(self):
        burst = [("her","日常消息")] * 14
        self.assertGreaterEqual(context_window.choose(burst,None,20),14)
        rows = [("her","路上出车祸了"),("me","没事吧"),("her","哈哈哈")]
        self.assertEqual(context_window.choose(rows,None,20),20)

    def test_member_first(self):
        rows = [("her","在吗","甲"),("her","上次说的约定","乙")]
        self.assertEqual(context_window.choose(rows,"甲",20),4)
        self.assertEqual(context_window.choose(rows,"乙",20),20)

    def test_job_and_draft(self):
        rows = history("在吗")
        with patch.multiple(main,ov=Mock(),state={"job":None},chats={"t":{"rev":1}},create=True),              patch.object(main.settings,"context",return_value=20),              patch.object(main.settings,"has_llm_key",return_value=True),              patch.object(main.settings,"reply_target",return_value=False):
            main.start_analyze("t",rows)
            keep = main.state["job"]["keep"]
            self.assertEqual(keep,4)
        with patch.object(fast.draft,"chat",return_value="{}") as chat,              patch.object(fast.draft,"_api_key",return_value="mock"):
            fast.generate(rows,"",provider="custom_openai",base_url="https://example.invalid",
                          model="mock",keep=keep,note="",target=None,memory=None,timeout=10)
            prompt = chat.call_args.args[5][0]
        self.assertNotIn("闲聊消息03",prompt)
        self.assertIn("闲聊消息02",prompt)
        self.assertIn("在吗",prompt)

    def test_retrieval_excludes_only_window(self):
        store = Mock()
        store.retrieve.return_value = []
        store.reply_memory.return_value = ("",[])
        with patch.object(main,"get_memory",return_value=store),              patch.object(main.settings,"memory_enabled",return_value=True),              patch.object(main.settings,"semantic_enabled",return_value=False):
            main.prepare_memory("t",history("在吗"),keep=4)
        self.assertEqual(store.retrieve.call_args.kwargs["exclude_ids"],[2,1,20,21])
