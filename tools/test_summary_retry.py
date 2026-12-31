"""离线回归：不完整的增量不能让未处理消息越过摘要游标。"""
import tempfile
import unittest
from unittest.mock import patch

from core import memory


MEETING = '{"pending":["周五三点在图书馆见面。"],"resolved":[],"facts":[]}'
DUPLICATE = r'{"pending":["周五三点在图书馆见面。"],"pend\u0069ng":[],"resolved":[],"facts":["喜欢喝茶。"]}'


class SummaryRetryTests(unittest.TestCase):
    def test_ambiguous_fields_are_not_valid_updates(self):
        for reply in (DUPLICATE, '{"unchanged":false,"unchanged":true}',
                      '{"pending":[],"resolved":[1],"resolved":[],"facts":["喜欢喝茶。"]}',
                      '{"pending":[],"resolved":[],"facts":["喜欢喝茶。"],"facts":["喜欢读书。"]}'):
            with self.subTest(reply=reply), self.assertRaises(memory.SummaryError):
                memory.parse_summary(reply, "- [约定] 明天交稿。")

    def test_duplicate_items_in_legacy_array_still_deduplicate(self):
        self.assertEqual(memory.parse_summary('["喜欢喝茶。","喜欢喝茶。"]'), "- 喜欢喝茶。")

    def test_retry_starts_at_failed_chunk(self):
        for bad in (DUPLICATE, MEETING[:-1]):
            with self.subTest(reply=bad), tempfile.TemporaryDirectory() as root:
                store = memory.MemoryStore(root)
                chat = "虚构会话"
                store.append(chat, [("her", "喜欢读书。"), ("her", "喜欢喝茶。"),
                                    ("her", "周五三点在图书馆见面。")])
                store.set_summary(chat, "- 喜欢读书。", included_ids=[1])

                def update():
                    return memory.ensure_summary(store, chat, provider="custom_openai", every=1)

                with patch.object(memory, "SUMMARY_CHUNK", 1), \
                        patch("core.jev_client._api_key", return_value="offline"), \
                        patch("core.llm.chat", side_effect=['["喜欢喝茶。"]', bad, MEETING]) as model:
                    with self.assertRaises(memory.SummaryError):
                        update()
                    self.assertEqual(store.summarized_ids(chat), {1, 2})
                    self.assertEqual([m["id"] for m in store.unsummarized(chat)], [3])
                    self.assertIn("喜欢读书。", store.get_summary(chat))
                    self.assertIn("喜欢喝茶。", store.get_summary(chat))
                    result = update()

                self.assertEqual(model.call_count, 3)
                self.assertEqual(model.call_args_list[1].args[5], model.call_args_list[2].args[5])
                self.assertEqual(store.summarized_ids(chat), {1, 2, 3})
                self.assertIn("[约定] 周五三点在图书馆见面。", result)
                self.assertEqual(store.get_summary(chat), result)
