# -*- coding: utf-8 -*-
"""V1.9 精简悬浮窗与整合管理中心离线无头 Qt 回归测试。

全程仅使用虚构对话、临时目录与 QT_QPA_PLATFORM=offscreen，不访问网络或真实微信。
覆盖：
1. 精简悬浮窗与整合管理中心入口（联系人、记忆、模型、回复效果、系统）。
2. 窄窗口（320px）、高 DPI（1.25x / 1.5x / 2.0x）、中韩文切换（zh/ko）、
   键盘操作（焦点/快捷键/Tab）与长文本显示（换行/不重叠/不污染原文）。
3. 既有核心操作零回归（三档建议展示与选择、模型流式预览、手动填入不自动发送、采集暂停/恢复）。
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from app import i18n, settings
from app.overlay import Overlay
from core.contact_profiles import Contact, Profiles
from core.memory import MemoryStore

_REAL_QT = QApplication.__module__.startswith("PySide6")
_ROOT = Path(__file__).resolve().parents[1]

_DEMO_RESULT = {
    "candidates": [
        "可以，六点见",
        "行啊，六点老地方见，我也馋那家的烤鱼了",
        "不是说过六点了吗，怎么又问",
    ],
    "best_index": 1,
    "best_reply": "行啊，六点老地方见，我也馋那家的烤鱼了",
    "levels": ["medium", "high", "low"],
    "answers": {
        "true_intent": {"type": "choice", "choice": "casual_chat"},
        "danger_level": {"type": "score", "score": 1},
        "best_action": {"type": "choice", "choice": "make_plan"},
        "she_needs": {"type": "choice", "choice": "action"},
    },
    "usage": {},
}


def _pump(app, rounds=4):
    for _ in range(rounds):
        app.processEvents()


def _make_demo_settings(data_dir: str, *, configured: bool = True, lang: str = "zh"):
    state = {
        "persona": "## 我是谁\n28岁后端开发，说话直接、短句为主，不客套。",
        "context_note": "大学室友，平时互损，最近约周末爬山",
        "context": 20,
        "lang": lang,
        "jev_key": "demo-jev-key" if configured else "",
        "llm_key": "demo-llm-key" if configured else "",
        "jev_provider": "openrouter",
        "jev_model": "typesafe/jev-1.13",
        "draft_provider": "deepseek",
        "draft_model": "deepseek-chat",
        "draft_base_url": "",
        "draft_effort": "",
        "auto_learn": True,
        "thinking": False,
        "check_update": True,
        "debug_view": False,
        "memory_enabled": True,
        "semantic_enabled": True,
        "backfill_pages": 20,
    }

    def save_fn(persona_text=None, context_note_text=None, context_n=None, *,
                jev_provider_text=None, jev_key_text=None, jev_model_text=None,
                draft_provider_text=None, llm_key_text=None, draft_model_text=None,
                draft_base_url_text=None, reply_target_on=None, thinking_on=None,
                check_update_on=None, debug_view_on=None, lang_text=None,
                effort_text=None, auto_learn_on=None, memory_enabled_on=None,
                backfill_pages_n=None, semantic_enabled_on=None, embedding_model_text=None):
        if persona_text is not None:
            state["persona"] = persona_text
        if context_note_text is not None:
            state["context_note"] = context_note_text
        if context_n is not None:
            state["context"] = max(3, min(30, int(context_n)))
        if jev_provider_text is not None:
            state["jev_provider"] = jev_provider_text
        if jev_key_text:
            state["jev_key"] = jev_key_text
        if jev_model_text is not None:
            state["jev_model"] = jev_model_text
        if draft_provider_text is not None:
            state["draft_provider"] = draft_provider_text
        if llm_key_text:
            state["llm_key"] = llm_key_text
        if draft_model_text is not None:
            state["draft_model"] = draft_model_text
        if draft_base_url_text is not None:
            state["draft_base_url"] = draft_base_url_text
        if effort_text is not None:
            state["draft_effort"] = effort_text
        for k, v in (
            ("auto_learn", auto_learn_on),
            ("thinking", thinking_on),
            ("check_update", check_update_on),
            ("debug_view", debug_view_on),
            ("memory_enabled", memory_enabled_on),
            ("semantic_enabled", semantic_enabled_on),
        ):
            if v is not None:
                state[k] = bool(v)
        if backfill_pages_n is not None:
            state["backfill_pages"] = int(backfill_pages_n)
        if lang_text is not None:
            state["lang"] = lang_text.strip().lower()

    patches = patch.multiple(
        settings,
        data_dir=lambda: data_dir,
        persona=lambda: state["persona"],
        context_note=lambda: state["context_note"],
        context=lambda: state["context"],
        language=lambda: state["lang"],
        has_key=lambda: bool(state["jev_key"]),
        has_jev_key=lambda: bool(state["jev_key"]),
        has_llm_key=lambda: bool(state["llm_key"]),
        jev_key=lambda: state["jev_key"],
        llm_key=lambda: state["llm_key"],
        jev_provider=lambda: state["jev_provider"],
        jev_model=lambda: state["jev_model"],
        draft_provider=lambda: state["draft_provider"],
        draft_model=lambda: state["draft_model"],
        draft_base_url=lambda: state["draft_base_url"],
        draft_effort=lambda: state["draft_effort"],
        auto_learn=lambda: state["auto_learn"],
        thinking=lambda: state["thinking"],
        check_update=lambda: state["check_update"],
        debug_view=lambda: state["debug_view"],
        memory_enabled=lambda: state["memory_enabled"],
        semantic_enabled=lambda: state["semantic_enabled"],
        backfill_pages=lambda: state["backfill_pages"],
        save=save_fn,
    )
    return state, patches


@unittest.skipUnless(_REAL_QT, "需要真实 PySide6 offscreen 环境")
class OverlayHubTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._orig_lang = i18n.language()
        i18n.reload("zh")
        self.addCleanup(i18n.reload, self._orig_lang)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state, self.settings_patch = _make_demo_settings(self.tmp.name)
        self.enterContext(self.settings_patch)

    def _create_overlay(self, **kwargs):
        fills = []
        callbacks = {
            "on_fill": kwargs.pop("on_fill", fills.append),
            "on_toggle_capture": kwargs.pop("on_toggle_capture", Mock()),
            "on_refresh": kwargs.pop("on_refresh", Mock()),
            "on_profiles": kwargs.pop("on_profiles", Mock()),
            "on_backfill_toggle": kwargs.pop("on_backfill_toggle", Mock()),
            "on_clear_archive": kwargs.pop("on_clear_archive", Mock(return_value=1)),
            "result_of": kwargs.pop("result_of", lambda t: _DEMO_RESULT if t == "林小周" else None),
        }
        callbacks.update(kwargs)
        ov = Overlay(**callbacks)
        self.addCleanup(ov.win.close)
        pref_cb = Mock()
        ov.bind_preferences(pref_cb)
        ov.log_message("her", "周五六点老地方吃烤鱼怎么样？", "", "18:40", "林小周")
        ov.log_message("her", "下周例会改到周二上午十点。", "", "10:15", "产品小陈")
        ov.set_chat("林小周")
        ov.show(_DEMO_RESULT)
        _pump(self.app)
        return ov, fills, callbacks, pref_cb

    def test_streamlined_home_and_unified_management_hub(self):
        # 准备虚构联系人画像与本地存档，验证管理中心整合摘要准确可读
        profiles = Profiles(self.tmp.name)
        profiles.save(Contact("wechat", "林小周", ""), "大学室友", {"relation": "室友", "tone": "轻松互损"})
        store = MemoryStore(self.tmp.name)
        store.append("林小周", [("her", "上次那家烤鱼很不错"), ("me", "确实，微辣加豆皮")])

        ov, _, callbacks, pref_cb = self._create_overlay()

        # 主界面保持回复建议为视觉核心：3 张卡片位于快捷管理入口之前
        self.assertEqual(ov.pages.currentWidget(), ov.home)
        self.assertEqual(len(ov.cards), 3)
        self.assertTrue(ov.manageDock.isVisible())
        cards_bottom = max(c.geometry().bottom() for c in ov.cards)
        self.assertLessEqual(cards_bottom, ov.manageDock.geometry().top() + 240)

        # 四个快捷管理入口直达管理中心对应分组
        for key in ("contacts", "memory", "models", "effect"):
            ov._back_home()
            _pump(self.app)
            ov.hubButtons[key].click()
            _pump(self.app)
            self.assertEqual(ov.pages.currentWidget(), ov.settingsPage)
            self.assertEqual(ov.current_hub_tab(), key)

        # 联系人页展示当前会话与本地画像统计并可触发回调
        ov.select_hub_tab("contacts")
        _pump(self.app)
        self.assertIn("林小周", ov.contactChatLabel.rawText())
        self.assertIn("1", ov.contactCountLabel.rawText())
        self.assertIn("大学室友", ov.contactMatchLabel.rawText())
        ov.profileButton.click()
        callbacks["on_profiles"].assert_called_once()

        # 记忆页展示本地存档计数并可触发补录与状态同步
        ov.select_hub_tab("memory")
        _pump(self.app)
        self.assertIn("1", ov.memorySummaryLabel.rawText())
        self.assertIn("2", ov.memorySummaryLabel.rawText())
        ov.set_backfill(True)
        _pump(self.app)
        self.assertEqual(ov.backfillButton.text(), "结束补录")
        ov._back_home()
        _pump(self.app)
        self.assertTrue(ov.backfillBanner.isVisible())
        ov.stopBackfillQuick.click()
        callbacks["on_backfill_toggle"].assert_called_with(False)
        ov.set_backfill(False)
        _pump(self.app)
        self.assertTrue(ov.backfillBanner.isHidden())

        # 回复效果页展示人设/上下文/自动学习状态并可打开回复偏好
        ov.open_settings("effect")
        _pump(self.app)
        self.assertEqual(ov.personaChip.text(), "人设已启用")
        self.assertIn("20", ov.contextChip.text())
        self.assertEqual(ov.autoLearnChip.text(), "自动学习已开启")
        ov.preferenceButton.click()
        pref_cb.assert_called_once()

        # 模型页展示起草与判断模型摘要
        ov.select_hub_tab("models")
        _pump(self.app)
        self.assertIn("deepseek-chat", ov.modelSummaryLabel.rawText())
        self.assertIn("typesafe/jev-1.13", ov.modelSummaryLabel.rawText())

    def test_unconfigured_open_settings_defaults_to_models_tab(self):
        self.state["jev_key"] = ""
        self.state["llm_key"] = ""
        ov = Overlay(on_fill=Mock())
        self.addCleanup(ov.win.close)
        ov.open_settings()
        _pump(self.app)
        self.assertEqual(ov.pages.currentWidget(), ov.settingsPage)
        self.assertEqual(ov.current_hub_tab(), "models")

    def test_core_operations_zero_regression(self):
        ov, fills, callbacks, _ = self._create_overlay()

        # 1) 三档建议排序与选择：best_index=1 (high) 排在第一张卡，点击填入传回原始候选文案
        self.assertEqual([c.card_index for c in ov.cards], [1, 0, 2])
        ov.cards[0].fillButton.click()
        self.assertEqual(fills, [_DEMO_RESULT["candidates"][1]])
        self.assertEqual(ov.preference_choices()[1], ("填入", 1))

        ov.cards[1].copyButton.click()
        self.assertEqual(self.app.clipboard().text(), _DEMO_RESULT["candidates"][0])
        self.assertEqual(ov.preference_choices()[1], ("复制", 0))

        # 浏览其它会话时禁用填入/复制，防止串会话误填
        idx = ov.chatBox.findText("产品小陈")
        self.assertGreaterEqual(idx, 0)
        ov.chatBox.setCurrentIndex(idx)
        _pump(self.app)
        self.assertEqual(ov.chatFollow.text(), "浏览中")
        ov._fill(0)
        self.assertEqual(len(fills), 1)

        # 切回当前会话恢复可用
        ov.set_chat("林小周")
        _pump(self.app)
        self.assertEqual(ov.chatFollow.text(), "跟随")
        self.assertTrue(all(c.fillButton.isEnabled() for c in ov.cards))

        # 2) 模型流式预览：busy 时展示 previewCard 并禁用旧卡；show() 后收起预览并展示三档
        ov.set_busy(True)
        _pump(self.app)
        self.assertTrue(all(not c.fillButton.isEnabled() for c in ov.cards))
        ov.preview_reply("行啊，六点老地方见，我先过去占座。")
        _pump(self.app)
        self.assertTrue(ov.previewCard.isVisible())
        self.assertIn("占座", ov.firstReply.rawText())

        updated = dict(_DEMO_RESULT, candidates=["新备选", "新推荐回复", "新慎用"])
        ov.show(updated)
        _pump(self.app)
        self.assertTrue(ov.previewCard.isHidden())
        self.assertEqual(ov.cards[0].text.rawText(), "新推荐回复")
        self.assertTrue(ov.cards[0].fillButton.isEnabled())

        # 迟到模型回复切换
        late = dict(_DEMO_RESULT, candidates=["迟到中档", "迟到推荐", "迟到慎用"])
        ov.offer_late(late)
        _pump(self.app)
        self.assertTrue(ov.lateButton.isVisible())
        ov.lateButton.click()
        _pump(self.app)
        self.assertEqual(ov.cards[0].text.rawText(), "迟到推荐")

        # 3) 采集暂停/恢复：触发回调且保留当前已有候选可供手动填入
        ov.captureSwitch.setChecked(False)
        _pump(self.app)
        callbacks["on_toggle_capture"].assert_called_with(False)
        self.assertEqual(len(ov.cards), 3)
        self.assertTrue(ov.cards[0].fillButton.isEnabled())

        ov.captureSwitch.setChecked(True)
        _pump(self.app)
        callbacks["on_toggle_capture"].assert_called_with(True)

        # 父进程回写 set_capture 不产生循环回调
        call_count = callbacks["on_toggle_capture"].call_count
        ov.set_capture(False)
        _pump(self.app)
        self.assertEqual(callbacks["on_toggle_capture"].call_count, call_count)
        self.assertFalse(ov.captureSwitch.isChecked())

        # 4) 刷新按钮触发 on_refresh
        ov.refreshButton.click()
        callbacks["on_refresh"].assert_called_once()

    def test_narrow_window_layout_no_clip_or_overlap(self):
        ov, _, _, _ = self._create_overlay()
        ov.win.resize(320, 720)
        _pump(self.app, 6)

        self.assertTrue(ov._compact)
        self.assertTrue(ov._dock_compact)
        self.assertTrue(ov._nav_compact)
        self.assertTrue(ov.brand.isHidden())
        self.assertTrue(ov.subtitle.isHidden())

        # 验证三档回复卡片纵向无重叠，且按钮不越过 320px 窗口右边界
        tops_bottoms = []
        for card in ov.cards:
            rect = card.geometry()
            tops_bottoms.append((rect.top(), rect.bottom()))
            fill_right = card.fillButton.mapTo(ov.win, card.fillButton.rect().bottomRight()).x()
            self.assertLessEqual(fill_right, ov.win.width(), "窄窗口下填入按钮超出右边界")
        for i in range(len(tops_bottoms) - 1):
            self.assertLessEqual(tops_bottoms[i][1], tops_bottoms[i + 1][0], "回复卡片发生纵向重叠")

        # 窄窗口下管理中心所有 5 个分页标签都在可视宽度内
        ov.open_settings("effect")
        _pump(self.app, 6)
        for key, btn in ov.hubNavButtons.items():
            right = btn.mapTo(ov.win, btn.rect().bottomRight()).x()
            self.assertLessEqual(right, ov.win.width(), f"窄窗口下分页 {key} 超出右边界")

    def test_zh_ko_language_switch_live_and_complete(self):
        ov, _, _, _ = self._create_overlay()
        self.assertEqual(ov.titleName.text(), "高情商回复")
        self.assertEqual(ov.cards[0].fillButton.text(), "填入")
        self.assertEqual(ov.tension.text(), "气氛轻松")

        # 通过管理中心快捷语言切换切到韩文
        ov.open_settings("effect")
        _pump(self.app)
        ov.langQuickButton.click()
        _pump(self.app, 6)

        self.assertEqual(i18n.language(), "ko")
        self.assertEqual(ov.langQuickButton.text(), "中文")
        self.assertEqual(ov.titleName.text(), "공감 답장")
        self.assertEqual(ov.hubNavButtons["contacts"].text(), "연락처")
        self.assertEqual(ov.hubNavButtons["memory"].text(), "기억")
        self.assertEqual(ov.hubNavButtons["models"].text(), "모델")
        self.assertEqual(ov.hubNavButtons["effect"].text(), "답장 효과")

        ov._back_home()
        _pump(self.app, 6)
        self.assertEqual(ov.cards[0].fillButton.text(), "입력창에 넣기")
        self.assertEqual(ov.cards[0].tag.label.text(), "추천 답장")
        self.assertEqual(ov.tension.text(), "분위기 편안")
        self.assertEqual(ov.chatFollow.text(), "따라가는 중")

        # 窄窗口 + 韩文长按钮文案也不得越出右边界
        ov.win.resize(320, 720)
        _pump(self.app, 6)
        for card in ov.cards:
            fill_right = card.fillButton.mapTo(ov.win, card.fillButton.rect().bottomRight()).x()
            self.assertLessEqual(fill_right, ov.win.width(), "韩文窄窗口下填入按钮超出右边界")

        # 切回中文恢复正常
        ov.open_settings("system")
        _pump(self.app)
        ov.languageBox.setCurrentIndex(0)
        _pump(self.app)
        self.assertEqual(i18n.language(), "zh")
        self.assertEqual(ov.titleName.text(), "高情商回复")

    def test_keyboard_shortcuts_and_focus_flow(self):
        ov, fills, callbacks, _ = self._create_overlay()

        # Ctrl+1/2/3 按展示顺序填入对应原始候选（不自动发送）
        ov._shortcut_card_action(1, fill=True)
        ov._shortcut_card_action(2, fill=False)
        self.assertEqual(fills[-1], _DEMO_RESULT["candidates"][1])
        self.assertEqual(self.app.clipboard().text(), _DEMO_RESULT["candidates"][0])

        # Ctrl+R / F5 刷新
        ov._shortcut_refresh()
        callbacks["on_refresh"].assert_called_once()

        # Ctrl+P 切换采集开关
        self.assertTrue(ov.captureSwitch.isChecked())
        ov._shortcut_toggle_capture()
        _pump(self.app)
        self.assertFalse(ov.captureSwitch.isChecked())
        ov._shortcut_toggle_capture()
        _pump(self.app)
        self.assertTrue(ov.captureSwitch.isChecked())

        # Ctrl+H 折叠/展开聊天记录
        self.assertTrue(ov.feed.isHidden())
        ov._shortcut_toggle_history()
        _pump(self.app)
        self.assertFalse(ov.feed.isHidden())
        ov._shortcut_toggle_history()
        _pump(self.app)
        self.assertTrue(ov.feed.isHidden())

        # Ctrl+, 打开管理中心，Alt+1..5 切换分页，Esc 返回主界面
        ov._shortcut_toggle_hub()
        _pump(self.app)
        self.assertEqual(ov.pages.currentWidget(), ov.settingsPage)
        ov.open_settings("memory")
        _pump(self.app)
        self.assertEqual(ov.current_hub_tab(), "memory")
        ov._shortcut_escape()
        _pump(self.app)
        self.assertEqual(ov.pages.currentWidget(), ov.home)

        # 所有关键交互按钮均支持键盘 Tab 焦点（StrongFocus）
        for widget in (ov.refreshButton, ov.chatBox, ov.captureSwitch, ov.settingsButton,
                       ov.cards[0].fillButton, ov.hubButtons["contacts"], ov.historyButton):
            self.assertEqual(widget.focusPolicy(), Qt.StrongFocus)

    def test_long_text_wrapping_preserves_raw_candidate(self):
        ov, fills, _, _ = self._create_overlay()
        long_url = "https://example.com/weekend-hiking-route/2026-autumn-trail-plan-without-spaces?ref=eqreply_v19_test"
        long_chat = "一个特别长特别长的私聊好友备注名称测试窄窗口与省略显示是否正常"
        long_reply = f"没问题，周五六点老地方烤鱼店集合，我把路线图发你：{long_url}，路上堵车的话先点招牌香辣清江鱼。"
        long_result = dict(_DEMO_RESULT, candidates=["可以，晚点见", long_reply, "你怎么老改时间"])

        ov.log_message("her", "长消息测试：" + "细节说明" * 45 + " " + long_url, "", "19:02", long_chat)
        ov.set_chat(long_chat)
        ov.show(long_result)
        ov.win.resize(320, 740)
        _pump(self.app, 6)

        # 窗口保持在 320px，不被长 URL 或长会话名撑宽
        self.assertEqual(ov.win.width(), 320)
        self.assertNotEqual(ov.chatBox.text(), long_chat)
        self.assertEqual(ov.chatBox.toolTip(), long_chat)

        # 卡片文本高度正常撑开且不与下一张卡重叠
        c0, c1 = ov.cards[0], ov.cards[1]
        self.assertGreater(c0.height(), 90)
        self.assertLessEqual(c0.geometry().bottom(), c1.geometry().top())

        # 填入和复制仍输出未插入零宽空格的原始文本
        c0.fillButton.click()
        c0.copyButton.click()
        self.assertEqual(fills[-1], long_reply)
        self.assertEqual(self.app.clipboard().text(), long_reply)
        self.assertNotIn("\u200b", fills[-1])

    def test_high_dpi_scale_factors_offscreen(self):
        script = (
            "import os, sys, tempfile\n"
            "from unittest.mock import patch\n"
            "os.environ['QT_QPA_PLATFORM'] = 'offscreen'\n"
            "from app import settings\n"
            "from app.overlay import Overlay\n"
            "with tempfile.TemporaryDirectory() as td, patch.multiple("
            "settings, data_dir=lambda: td, has_key=lambda: True, has_jev_key=lambda: True, "
            "has_llm_key=lambda: True, jev_key=lambda: 'k', llm_key=lambda: 'k', "
            "persona=lambda: '短句不客套', context_note=lambda: '', context=lambda: 20, "
            "language=lambda: 'zh', jev_provider=lambda: 'openrouter', jev_model=lambda: 'typesafe/jev-1.13', "
            "draft_provider=lambda: 'deepseek', draft_model=lambda: 'deepseek-chat', "
            "draft_base_url=lambda: '', draft_effort=lambda: '', auto_learn=lambda: False, "
            "thinking=lambda: False, check_update=lambda: True, debug_view=lambda: False, "
            "memory_enabled=lambda: True, semantic_enabled=lambda: True, backfill_pages=lambda: 20):\n"
            "    ov = Overlay(on_fill=lambda t: None)\n"
            "    ov.set_chat('测试好友')\n"
            "    ov.show({'candidates': ['行，六点见', '没问题，六点老地方见，我也想吃烤鱼了', '怎么又问'], "
            "             'best_index': 1, 'levels': ['medium', 'high', 'low'], 'answers': {}})\n"
            "    ov.win.resize(340, 680)\n"
            "    for _ in range(4): ov.app.processEvents()\n"
            "    dpr = round(ov.win.devicePixelRatioF(), 2)\n"
            "    assert dpr >= float(sys.argv[1]) - 0.05, f'dpr={dpr}'\n"
            "    for card in ov.cards:\n"
            "        r = card.fillButton.mapTo(ov.win, card.fillButton.rect().bottomRight()).x()\n"
            "        assert r <= ov.win.width(), f'overflow {r} > {ov.win.width()}'\n"
            "    ov.open_settings('models')\n"
            "    for _ in range(4): ov.app.processEvents()\n"
            "    ov.win.close()\n"
            "    print(f'ok dpr={dpr}')\n"
        )
        for scale in ("1.25", "1.5", "2"):
            with self.subTest(scale=scale):
                env = os.environ.copy()
                env["QT_QPA_PLATFORM"] = "offscreen"
                env["QT_SCALE_FACTOR"] = scale
                proc = subprocess.run(
                    [sys.executable, "-c", script, scale],
                    cwd=str(_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
                self.assertIn("ok dpr=", proc.stdout)

    def test_overlay_i18n_keys_covered_in_ko(self):
        tree = ast.parse((_ROOT / "app" / "overlay.py").read_text(encoding="utf-8"))
        missing = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("T", "bind", "_tlabel"):
                idx = 1 if node.func.id == "bind" else 0
                if len(node.args) > idx and isinstance(node.args[idx], ast.Constant) and isinstance(node.args[idx].value, str):
                    val = node.args[idx].value
                    if val and val not in i18n.KO:
                        missing.append(val)
        self.assertEqual(missing, [], f"overlay.py 存在未翻译的韩文键: {missing}")


if __name__ == "__main__":
    unittest.main()
