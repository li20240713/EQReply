"""Local-only subset of the PR 35 tests."""
import json
import os
import unittest
from unittest.mock import patch
from core import data_boundary, questions, guard

_PLACEHOLDERS = dict(getattr(data_boundary, "_PLACEHOLDERS", {}))


BENIGN_CHAT = (
    "八点地铁口",
    "今晚十点半见",
    "这个6块",
    "明天见",
    "周末去爬山吗",
    "哈哈笑死我了",
    "好的我看看",
    "等下回你",
    "晚安",
    "谢谢啦",
)


SECRET_TURN = (
    "身份证 110101199003071234 银行卡 6222021234567890 "
    "密钥 sk-abcdefghijklmnop 邮箱 a.b@example.com "
    "密码是 hunter2xyz 验证码 482913 "
    "家庭住址是 上海市徐汇区漕溪北路 88 号 3 单元 502 室"
)


RAW_SECRETS = (
    "13800138000",
    "110101199003071234",
    "6222021234567890",
    "sk-abcdefghijklmnop",
    "a.b@example.com",
    "hunter2xyz",
    "482913",
    "上海市徐汇区漕溪北路 88 号 3 单元 502 室",
)


SUMMARY_MESSAGES = (
    {"who": "her", "text": "我在医院上班"},
    {"who": "me", "text": "那你注意休息"},
    {"who": "her", "text": "明天晚上八点地铁口见面"},
    {"who": "me", "text": "好，我准时到"},
    {"who": "her", "text": "我喜欢喝红茶"},
    {"who": "her", "text": "周末一起去看展"},
    {"who": "her", "text": "我的手机号是 13800138000"},
    {"who": "her", "text": "我的登录密码是 hunter2xyz"},
)


PROOFREAD_MESSAGES = (
    {"id": 1, "who": "her", "text": "  明天  见  "},
    {"id": 2, "who": "me", "text": "好的"},
    {"id": 3, "who": "her", "text": "88论"},
    {"id": 4, "who": "her", "text": "周末去爬山"},
    {"id": 5, "who": "her", "text": "今晚　十点　见"},
    {"id": 6, "who": "her", "text": "9论"},
    {"id": 7, "who": "me", "text": "晚安"},
    {"id": 8, "who": "her", "text": "好  的\n 收到"},
    {"id": 9, "who": "her", "text": "哈哈"},
    {"id": 10, "who": "me", "text": "等下回你"},
)


class RedactionTests(unittest.TestCase):
    def test_redaction_all_eight_categories_and_no_false_positives(self):
        cases = (
            ("phone_number", "手机号 13800138000", "13800138000"),
            ("phone_number", "手机号 +86 139-1234-5678", "139-1234-5678"),
            ("phone_number", "座机 010-88886666", "010-88886666"),
            ("id_card", "身份证 110101199003071234", "110101199003071234"),
            ("bank_card", "卡号 6222021234567890", "6222021234567890"),
            ("bank_card", "信用卡 6222 0212 3456 7890", "6222 0212 3456 7890"),
            ("bank_card", "cvv: 123", "123"),
            ("api_key_or_token", "密钥 sk-abcdefghijklmnop", "sk-abcdefghijklmnop"),
            ("api_key_or_token", "ghp_abcdefghijklmnopqrstuvwx", "ghp_abcdefghijklmnopqrstuvwx"),
            ("api_key_or_token", "AIzaSyA1234567890abcdefghijklmnop",
             "AIzaSyA1234567890abcdefghijklmnop"),
            ("api_key_or_token", "token 是 Bearer abcdefghij1234567890",
             "Bearer abcdefghij1234567890"),
            ("email", "邮箱 a.b+c@example.com", "a.b+c@example.com"),
            ("password", "登录密码是 hunter2xyz", "hunter2xyz"),
            ("password", "password: Tr0ub4dor", "Tr0ub4dor"),
            ("verification_code", "验证码 482913", "482913"),
            ("verification_code", "取件码 5521", "5521"),
            ("verification_code", "otp 839201", "839201"),
            ("private_address", "家庭住址是 上海市徐汇区漕溪北路 88 号 3 单元 502 室",
             "上海市徐汇区漕溪北路 88 号 3 单元 502 室"),
        )
        self.assertEqual(len({case[0] for case in cases}), 8)

        for category, text, raw in cases:
            with self.subTest(category=category, text=text):
                result = data_boundary.redact_text(text)
                self.assertNotIn(raw, result.text)
                self.assertIn(_PLACEHOLDERS[category], result.text)
                self.assertGreaterEqual(result.counts.get(category, 0), 1)
                self.assertIn(category, result.categories)
                self.assertEqual(result.total_redactions, sum(result.counts.values()))

        # counts are accurate, not just non-zero
        exact = data_boundary.redact_text("手机号 13800138000")
        self.assertEqual(exact.counts, {"phone_number": 1})
        self.assertEqual(exact.total_redactions, 1)

        # a live provider env var value is redacted as a key
        with patch.dict(os.environ, {"LLM_API_KEY": "live-secret-value-123"}):
            result = data_boundary.redact_text("环境里的 live-secret-value-123 别外传")
            self.assertNotIn("live-secret-value-123", result.text)
            self.assertIn(_PLACEHOLDERS["api_key_or_token"], result.text)

        # benign chat is untouched
        for text in BENIGN_CHAT:
            with self.subTest(benign=text):
                result = data_boundary.redact_text(text)
                self.assertEqual(result.text, text)
                self.assertEqual(result.total_redactions, 0)
                self.assertEqual(result.counts, {})

        # redact_payload walks nested dict / list / tuple and leaks nothing
        payload = {
            "note": "手机号 13800138000",
            "items": [
                "邮箱 a.b+c@example.com",
                ("密码是 hunter2xyz", {"id": "身份证 110101199003071234"}),
            ],
            "count": 3,
            "flag": True,
        }
        redacted, summary = data_boundary.redact_payload(payload)
        self.assertIsInstance(redacted["items"][1], tuple)
        self.assertEqual(redacted["count"], 3)
        self.assertIs(redacted["flag"], True)
        blob = json.dumps(redacted, ensure_ascii=False, default=str)
        summary_blob = json.dumps(summary, ensure_ascii=False)
        for raw in ("13800138000", "a.b+c@example.com", "hunter2xyz", "110101199003071234"):
            self.assertNotIn(raw, blob)
            self.assertNotIn(raw, summary_blob)
        self.assertGreaterEqual(summary["total_redactions"], 4)
        self.assertEqual(summary["total_redactions"], sum(summary["counts"].values()))


class LocalHelperTests(unittest.TestCase):
    def test_local_helpers_schema_and_behavior(self):
        turns = (
            [("her", "刚才差点被车撞了，手还在抖")],
            [("her", "你根本没在听我说")],
            [("her", "把验证码发我一下")],
            [("her", "我想静静，先别问了")],
            [("her", "周末一起去爬山吗")],
            [("her", "最近在哪发财呢")],
            [("her", "晚安")],
            [("her", "今天天气不错")],
        )
        for messages in turns:
            with self.subTest(latest=messages[-1][1]):
                out = data_boundary.local_classify_intent(list(messages), keep=20)
                answers = out["answers"]
                self.assertEqual(set(answers), set(questions.JUDGE_QUESTIONS))
                for name, spec in questions.JUDGE_QUESTIONS.items():
                    answer = answers[name]
                    self.assertEqual(answer["type"], spec["type"])
                    if spec["type"] == "noul":
                        self.assertIsInstance(answer["noul"], (int, float))
                    elif spec["type"] == "choice":
                        self.assertIn(answer["choice"], spec["criteria"])
                    else:
                        self.assertIsInstance(answer["score"], (int, float))
                self.assertEqual(out["source"], "local")
                self.assertTrue(questions.guidance_text(answers))

        # summarization extracts commitments/facts and redacts secrets
        summary = data_boundary.local_summarize_messages(
            "", [dict(m) for m in SUMMARY_MESSAGES], max_chars=1200)
        lines = summary.splitlines()
        self.assertTrue(any(line.startswith("[约定]") and "明天晚上八点地铁口见面" in line
                            for line in lines))
        self.assertTrue(any(line.startswith("[约定]") and "周末一起去看展" in line
                            for line in lines))
        self.assertTrue(any(line.startswith("[事实]") and "我在医院上班" in line
                            for line in lines))
        self.assertTrue(any(line.startswith("[事实]") and "我喜欢喝红茶" in line
                            for line in lines))
        self.assertNotIn("13800138000", summary)
        self.assertNotIn("hunter2xyz", summary)
        self.assertIn(_PLACEHOLDERS["phone_number"], summary)
        self.assertIn(_PLACEHOLDERS["password"], summary)

        # proofreading fixes whitespace and drops short OCR noise
        proofed = data_boundary.local_proofread_messages(
            [dict(m) for m in PROOFREAD_MESSAGES], force=True)
        self.assertEqual(set(proofed["deleted_ids"]), {3, 6})
        whitespace_ids = {int(c["id"]) for c in proofed["corrections"]
                          if c.get("reason") == "whitespace"}
        self.assertEqual(whitespace_ids, {1, 5, 8})
        touched = {int(c["id"]) for c in proofed["corrections"]} | set(proofed["deleted_ids"])
        for clean_id in (2, 4, 7, 9, 10):
            self.assertNotIn(clean_id, touched)

        # drafting returns three local candidates with no egress
        drafted = data_boundary.local_draft_replies([("her", "晚安")], "",
                                                    target=None, keep=20)
        self.assertEqual(len(drafted["candidates"]), 3)
        self.assertEqual(drafted["source"], "local_only")
        self.assertIs(drafted["data_boundary"]["egress"], False)
        self.assertEqual(drafted["data_boundary"]["destination"], "local")
        ctx = guard.context([("her", "晚安")], None, 20)
        for candidate in drafted["candidates"]:
            self.assertEqual(guard.reason(candidate, ctx), "")
