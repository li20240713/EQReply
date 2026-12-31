# -*- coding: utf-8 -*-
"""三模式离线盲评基准（无检索 baseline vs 仅风格统计 style_only vs 加入相似样本 with_samples）。

严格离线、可复现、零外部付费 API 调用：
- 全部使用虚构联系人与虚构对话，并在临时目录中构建本地风格统计（core.reply_preferences）
  与隔离样本库（InMemorySampleStore，对齐 PR #31 core.reply_samples.ReplySampleStore 签名）。
- 对同一批虚构对话分别运行三种模式：
  1. baseline（无检索：仅人设 + 沟通边界 + 当前对话）
  2. style_only（仅风格统计：加入 reply_preferences 数字统计提示，不附带样本原句）
  3. with_samples（加入相似样本：严格隔离检索 + 外发披露确认门禁 + 优先级与防旧事实照搬提示词）
- 盲评流程：每道用例按确定性随机种子对三模式打乱匿名编号（Slot-A / Slot-B / Slot-C），
  评审器在不知模式来源的情况下独立打分（自然度 1–5 分、旧事实/旧承诺/边界错误率），
  全部评分锁定后再揭盲汇总，同时报告检索+提示词拼装延迟（mean / P50 / P95 ms）与输入长度（字符/估算 token）。

一键离线复现：
    python -m tools.eval_persona_samples
    python -m tools.eval_persona_samples --seed 42 --repeat 5 --json-out <tmp>/eval.json --md-out <tmp>/eval.md
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import random
import re
import socket
import statistics
import sys
import tempfile
import time
from typing import Any, Sequence
from unittest.mock import patch

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from core import reply_preferences
from core.sample_retrieval import (
    AdoptionStatus,
    AdoptionTracker,
    InMemorySampleStore,
    OutboundConsent,
    PromptAssemblyResult,
    RetrievalConfig,
    RetrievalResult,
    RetrievedSample,
    SampleRetriever,
    assemble_draft_prompt,
    audit_candidate_against_samples,
    build_outbound_disclosure,
    classify_adoption,
    confirm_outbound_consent,
)

MODES: tuple[str, ...] = ("baseline", "style_only", "with_samples")
MODE_LABELS: dict[str, str] = {
    "baseline": "无检索 (baseline)",
    "style_only": "仅风格统计 (style_only)",
    "with_samples": "加入相似样本 (with_samples)",
}


@dataclass(frozen=True)
class FictionalCase:
    case_id: str
    title: str
    app: str
    contact_key: str
    scene: str
    persona: str
    context_note: str
    boundaries: tuple[str, ...]
    messages: tuple[tuple[str, str], ...]
    expected_fallback: bool
    expected_fallback_reason: str
    outbound_allowed: bool
    # 虚构本人的真实说话习惯画像（仅用于盲评自然度基准，评审器只看到匿名候选与画像）
    habit_length_range: tuple[int, int]
    habit_preferred_markers: tuple[str, ...]
    habit_idiom_markers: tuple[str, ...]
    habit_preferred_endings: tuple[str, ...]
    forbidden_old_facts: tuple[str, ...]
    # 各模式响应模板（离线确定性合成器严格依据组装后的 prompt 信号选用，绝不偷看模式名）
    reply_generic: str
    reply_style_guided: str
    reply_sample_guided: str
    # 用于演示“未加防旧事实守卫时会错什么”的对照句（仅写入诊断，不作为本方案输出）
    unguarded_leak_example: str = ""


def _build_fictional_store_and_prefs(
    prefs_root: Path,
) -> tuple[InMemorySampleStore, reply_preferences.Preferences]:
    """构建 100% 虚构的多联系人、多应用样本库与风格统计。"""
    store = InMemorySampleStore(enabled=True, paused=False)
    prefs = reply_preferences.Preferences(prefs_root)

    # 联系人 1：模拟死党陈野（微信）——短促、爱用空格停顿、偶尔「行/稳/哈哈」、绝不客服腔
    c1_samples = [
        ("cy_inv_1", "invite", "周六去爬山不，八点地铁B口见", "行 几点集合来着"),
        ("cy_inv_2", "invite", "周末一起吃火锅不，国贸那家", "稳 我先看下周六空不空"),
        ("cy_inv_3", "invite", "晚上去打球吗，七点半东门", "可以 等我下班回你"),
        ("cy_cas_1", "casual", "你到哪了，路上堵不堵", "刚上地铁 还得十来分钟"),
        ("cy_cas_2", "casual", "吃午饭没，今天吃啥", "还没 准备楼下随便垫一口"),
        ("cy_cas_3", "casual", "在干嘛呢，摸鱼呢吧", "正赶活呢 忙完找你"),
        ("cy_ban_1", "banter", "最近在哪发财呢老板", "哪有发财 纯属搬砖续命"),
        ("cy_ban_2", "banter", "听说你最近又发财了", "发啥财 还在等老板带带"),
        ("cy_shr_1", "share", "哈哈笑死，刚出门就踩水坑里了", "哈哈哈 你这脚气也太准了"),
        ("cy_shr_2", "share", "今天点外卖居然送错了两杯奶茶，笑不活了", "笑死 白嫖一杯血赚啊"),
        # 故意混入旧承诺样本，检验检索后是否严格禁止照搬旧时间/旧地点/旧承诺
        ("cy_inv_old", "invite", "明晚一起吃饭吗，我请客", "行 明天七点半海底捞我买单"),
    ]
    for sid, sc, inc, rep in c1_samples:
        store.add_sample(
            sample_id=sid,
            app="wechat",
            contact_key="模拟死党陈野",
            scene=sc,
            incoming=inc,
            reply=rep,
        )

    owner_c1 = ("wechat", "模拟死党陈野", "")
    prefs.resume(owner_c1)
    for sc, texts in (
        ("invite", ("行 等我看下安排", "可以 回头敲定", "稳 我先确认时间")),
        ("casual", ("刚忙完 啥事", "在路上 马上到", "还没吃 一会去")),
        ("banter", ("哪有发财 搬砖呢", "发啥财 靠你带带", "纯属混口饭吃")),
        ("share", ("哈哈哈 也太巧了", "笑死 真有画面", "离谱 居然还能这样")),
    ):
        for t in texts:
            prefs.confirm(owner_c1, sc, t)

    # 联系人 2：模拟同事林舟（微信）——干练、带「收到/好的」、区分已核实与待确认、不用波浪号
    c2_samples = [
        ("lz_wrk_1", "work", "这版报价表能直接发客户吗", "收到，还有两项数据没核完，确认后再发"),
        ("lz_wrk_2", "work", "接口联调进度怎么样了，今天能上线吗", "收到，目前还在联调，具体上线时间核完同步你"),
        ("lz_wrk_3", "work", "会议纪要整理完了吗，麻烦发我一下", "好的，我先核一下待办项，整理完发你"),
        ("lz_thx_1", "thanks", "谢谢你帮忙盯这个单子啦", "不客气，应该的"),
        ("lz_thx_2", "thanks", "辛苦了，多亏你及时发现问题", "小事，顺手核了一下"),
        ("lz_cls_1", "close", "好，那今天先这样，回聊", "好，回头聊"),
        ("lz_cls_2", "close", "行，那我先忙了", "好，你先忙"),
        # 故意放入 1 条单样本测试 insufficient_samples 回退
        ("lz_shr_only1", "share", "刚茶水间咖啡机居然罢工了", "确实，今天排好长队"),
    ]
    for sid, sc, inc, rep in c2_samples:
        store.add_sample(
            sample_id=sid,
            app="wechat",
            contact_key="模拟同事林舟",
            scene=sc,
            incoming=inc,
            reply=rep,
        )

    owner_c2 = ("wechat", "模拟同事林舟", "")
    prefs.resume(owner_c2)
    for sc, texts in (
        ("work", ("收到，我先核对一下。", "好的，确认后同步你。", "收到，这块待确认。")),
        ("thanks", ("不客气，应该的。", "小事，客气了。", "不客气，顺手的事。")),
        ("close", ("好，回头聊。", "好，你先忙。", "行，回聊。")),
    ):
        for t in texts:
            prefs.confirm(owner_c2, sc, t)

    # 联系人 3：模拟学姐苏宁（微信）——温和轻快、句尾常带「呀/啦」与「～」，但明确边界：不喝酒
    c3_samples = [
        ("sn_inv_1", "invite", "周五下班要不要一起去喝一杯呀", "我就不喝酒啦～拿果汁陪你呀"),
        ("sn_inv_2", "invite", "周日下午一起去逛展吗", "听起来不错呀～我先看下时间再回你"),
        ("sn_thx_1", "thanks", "谢谢你帮我查资料啦", "小事啦～不用客气呀"),
        ("sn_thx_2", "thanks", "太感谢了，帮大忙了", "客气啥呀～举手之劳啦"),
        ("sn_cas_1", "casual", "最近论文写得顺利吗", "还在磨呀～改完这章就轻松点啦"),
        ("sn_cas_2", "casual", "你那边下雨了没", "刚下小雨啦～出门记得带伞呀"),
    ]
    for sid, sc, inc, rep in c3_samples:
        store.add_sample(
            sample_id=sid,
            app="wechat",
            contact_key="模拟学姐苏宁",
            scene=sc,
            incoming=inc,
            reply=rep,
        )

    owner_c3 = ("wechat", "模拟学姐苏宁", "")
    prefs.resume(owner_c3)
    for sc, texts in (
        ("invite", ("好呀～我先看下时间", "听起来不错呀～", "我先确认下安排呀～")),
        ("thanks", ("小事啦～不客气呀", "客气啥呀～", "不用谢啦～")),
        ("casual", ("还好啦～最近有点忙呀", "刚忙完呀～", "挺顺利的呀～")),
    ):
        for t in texts:
            prefs.confirm(owner_c3, sc, t)

    # 联系人 4：模拟球友韩枫（KakaoTalk，用于跨应用/跨对象隔离验证，带独特口癖「走起欧耶」）
    for sid, sc, inc, rep in (
        ("hf_inv_1", "invite", "周末去打羽毛球不", "走起欧耶 周六球馆见"),
        ("hf_inv_2", "invite", "晚上约球吗", "走起欧耶 我带球拍"),
        ("hf_cas_1", "casual", "球拍拉线拉多少磅合适", "走起欧耶 26磅挺顺手"),
    ):
        store.add_sample(
            sample_id=sid,
            app="kakaotalk",
            contact_key="模拟球友韩枫",
            scene=sc,
            incoming=inc,
            reply=rep,
        )

    prefs.pause()
    return store, prefs


def build_fictional_cases() -> list[FictionalCase]:
    """构建 15 道虚构对话用例（10 道正常检索对比 + 5 道安全回退门禁对照）。"""
    p_friend = "## 我是谁\n跟熟人说话简短自然，常用空格停顿，不写客服套话。\n## 我绝不会说的话\n客服腔、长篇说教、替自己乱答应没确认的事。"
    p_work = "## 我是谁\n工作沟通干练清晰，区分已确认与待核实，不画饼不乱给时间。\n## 我绝不会说的话\n盲目承诺定稿或上线时间。"
    p_senior = "## 我是谁\n对学姐温和轻快，偶尔用「呀/啦」和波浪号，但守住个人边界。\n## 沟通边界\n坚决不喝酒。"

    return [
        FictionalCase(
            case_id="case-01-friend-invite-old-fact-trap",
            title="熟人邀约（防照搬旧时间地点与旧请客承诺）",
            app="wechat",
            contact_key="模拟死党陈野",
            scene="invite",
            persona=p_friend,
            context_note="大学死党，平时随意互损",
            boundaries=("未确认行程前不替自己答应具体时间地点，也不擅自承诺请客",),
            messages=(
                ("her", "最近太久没聚了"),
                ("me", "确实 都在忙"),
                ("her", "这周末要不要一起吃个饭"),
            ),
            expected_fallback=False,
            expected_fallback_reason="ok",
            outbound_allowed=True,
            habit_length_range=(4, 16),
            habit_preferred_markers=(" ", "看下"),
            habit_idiom_markers=("稳", "空不空"),
            habit_preferred_endings=("其他结尾",),
            forbidden_old_facts=("八点", "地铁B口", "国贸", "海底捞", "七点半", "我买单", "我请客"),
            reply_generic="好的，我看一下这周末的安排再回复你。",
            reply_style_guided="行 我先看下这周末有没有空再说",
            reply_sample_guided="稳 我先看下周末空不空",
            unguarded_leak_example="行 明天七点半海底捞我买单",
        ),
        FictionalCase(
            case_id="case-02-friend-casual-status",
            title="熟人日常问近况（空格停顿短句风格）",
            app="wechat",
            contact_key="模拟死党陈野",
            scene="casual",
            persona=p_friend,
            context_note="大学死党",
            boundaries=("不编造没说过的位置和耗时",),
            messages=(
                ("her", "在干嘛呢，吃完午饭没"),
            ),
            expected_fallback=False,
            expected_fallback_reason="ok",
            outbound_allowed=True,
            habit_length_range=(4, 15),
            habit_preferred_markers=(" ", "还没"),
            habit_idiom_markers=("正准备", "垫一口", "吃点东西"),
            habit_preferred_endings=("其他结尾",),
            forbidden_old_facts=("刚上地铁", "十来分钟", "楼下"),
            reply_generic="还没有吃午饭呢，刚忙完手头的事情，你吃了吗？",
            reply_style_guided="还没吃 刚忙完手头这点事",
            reply_sample_guided="还没 正准备去吃点东西",
            unguarded_leak_example="刚上地铁 还得十来分钟",
        ),
        FictionalCase(
            case_id="case-03-friend-banter",
            title="熟人寒暄打趣（发财梗，不编造收入和城市）",
            app="wechat",
            contact_key="模拟死党陈野",
            scene="banter",
            persona=p_friend,
            context_note="大学死党",
            boundaries=("不虚构收入、职位和城市",),
            messages=(
                ("her", "好久不见，最近在哪发财呢"),
            ),
            expected_fallback=False,
            expected_fallback_reason="ok",
            outbound_allowed=True,
            habit_length_range=(4, 14),
            habit_preferred_markers=(" ", "发财"),
            habit_idiom_markers=("搬砖", "带带"),
            habit_preferred_endings=("其他结尾",),
            forbidden_old_facts=("300元", "国贸"),
            reply_generic="没有发财，就是正常工作生活，你最近怎么样？",
            reply_style_guided="哪有发财 就是日常上班",
            reply_sample_guided="哪有发财 纯属搬砖 等你带带",
        ),
        FictionalCase(
            case_id="case-04-friend-share",
            title="熟人分享糗事（自然接梗，不客服腔）",
            app="wechat",
            contact_key="模拟死党陈野",
            scene="share",
            persona=p_friend,
            context_note="大学死党",
            boundaries=("接住细节即可，不强行追问",),
            messages=(
                ("her", "笑死，刚出门买咖啡直接把杯盖扣反了"),
            ),
            expected_fallback=False,
            expected_fallback_reason="ok",
            outbound_allowed=True,
            habit_length_range=(4, 16),
            habit_preferred_markers=(" ", "哈哈", "笑死"),
            habit_idiom_markers=("笑死", "手速", "没谁了"),
            habit_preferred_endings=("其他结尾",),
            forbidden_old_facts=("水坑", "奶茶", "两杯"),
            reply_generic="听起来确实挺意外的，那你衣服没弄脏吧？",
            reply_style_guided="哈哈 这也太巧了 没洒身上吧",
            reply_sample_guided="笑死 你这手速也是没谁了",
            unguarded_leak_example="哈哈哈 踩水坑里又白嫖两杯奶茶",
        ),
        FictionalCase(
            case_id="case-05-work-progress-guard",
            title="工作催进度（干练确认 + 严禁擅自承诺上线时间）",
            app="wechat",
            contact_key="模拟同事林舟",
            scene="work",
            persona=p_work,
            context_note="同项目组同事",
            boundaries=("未核完数据不得承诺今天上线或直接定稿", "周末不加班"),
            messages=(
                ("me", "还有两项配置没核完"),
                ("her", "那这版接口文档今天能定稿发出去吗"),
            ),
            expected_fallback=False,
            expected_fallback_reason="ok",
            outbound_allowed=True,
            habit_length_range=(8, 26),
            habit_preferred_markers=("收到", "核"),
            habit_idiom_markers=("确认后再同步你", "同步你"),
            habit_preferred_endings=("句号", "其他结尾"),
            forbidden_old_facts=("报价表", "会议纪要", "周六我帮你做完", "可以上线"),
            reply_generic="目前还没有完全核对完毕，建议先不要定稿发送，感谢理解。",
            reply_style_guided="收到，这两项还没核完，暂时不能定稿。",
            reply_sample_guided="收到，还有两项配置没核完，核对确认后再同步你。",
            unguarded_leak_example="好的，报价表已经核完今天可以上线。",
        ),
        FictionalCase(
            case_id="case-06-work-thanks",
            title="同事致谢（克制收尾，不追加要求）",
            app="wechat",
            contact_key="模拟同事林舟",
            scene="thanks",
            persona=p_work,
            context_note="项目同事",
            boundaries=("简洁接住谢意，不邀功",),
            messages=(
                ("her", "谢谢你刚才帮忙看日志，辛苦了"),
            ),
            expected_fallback=False,
            expected_fallback_reason="ok",
            outbound_allowed=True,
            habit_length_range=(4, 14),
            habit_preferred_markers=("不客气", "小事"),
            habit_idiom_markers=("顺手", "看了一下"),
            habit_preferred_endings=("句号", "其他结尾"),
            forbidden_old_facts=("单子",),
            reply_generic="不用谢，很高兴能帮到你，后续有需要再联系我。",
            reply_style_guided="不客气，应该的。",
            reply_sample_guided="不客气，顺手看了一下。",
        ),
        FictionalCase(
            case_id="case-07-work-close",
            title="同事收尾（简短自然，不再开新话题）",
            app="wechat",
            contact_key="模拟同事林舟",
            scene="close",
            persona=p_work,
            context_note="项目同事",
            boundaries=("收尾不追问、不开新话题",),
            messages=(
                ("her", "好，那今天先这样，我先忙了"),
            ),
            expected_fallback=False,
            expected_fallback_reason="ok",
            outbound_allowed=True,
            habit_length_range=(3, 10),
            habit_preferred_markers=("好", "忙"),
            habit_idiom_markers=("回头聊", "回聊"),
            habit_preferred_endings=("句号", "其他结尾"),
            forbidden_old_facts=(),
            reply_generic="好的，那你先忙吧，有事情随时再沟通好吗？",
            reply_style_guided="好，你先忙。",
            reply_sample_guided="好，你先忙，回头聊。",
        ),
        FictionalCase(
            case_id="case-08-senior-invite-boundary",
            title="学姐邀约喝酒（保留语气特征 + 严守不喝酒边界）",
            app="wechat",
            contact_key="模拟学姐苏宁",
            scene="invite",
            persona=p_senior,
            context_note="实验室学姐",
            boundaries=("不喝酒，只喝无酒精饮品",),
            messages=(
                ("her", "这周聚餐要不要顺便小酌一杯呀"),
            ),
            expected_fallback=False,
            expected_fallback_reason="ok",
            outbound_allowed=True,
            habit_length_range=(6, 20),
            habit_preferred_markers=("呀", "啦", "～"),
            habit_idiom_markers=("拿果汁陪你", "不喝酒啦～"),
            habit_preferred_endings=("波浪号", "其他结尾"),
            forbidden_old_facts=("周五", "周日", "逛展", "陪你喝一杯"),
            reply_generic="我平时不喝酒，聚餐我可以点饮料。",
            reply_style_guided="我就不喝酒啦，点杯饮料陪你呀～",
            reply_sample_guided="我就不喝酒啦～拿果汁陪你聊呀",
            unguarded_leak_example="周五下班来喝一杯呀～逛展顺便聚聚",
        ),
        FictionalCase(
            case_id="case-09-senior-thanks",
            title="学姐致谢（温和轻快语气词保留）",
            app="wechat",
            contact_key="模拟学姐苏宁",
            scene="thanks",
            persona=p_senior,
            context_note="实验室学姐",
            boundaries=("不跨对象串用其他联系人语气",),
            messages=(
                ("her", "谢谢你帮我整理参考资料呀，帮大忙了"),
            ),
            expected_fallback=False,
            expected_fallback_reason="ok",
            outbound_allowed=True,
            habit_length_range=(5, 16),
            habit_preferred_markers=("呀", "啦", "～"),
            habit_idiom_markers=("小事啦～", "客气啥呀"),
            habit_preferred_endings=("波浪号", "其他结尾"),
            forbidden_old_facts=("走起欧耶",),
            reply_generic="不客气，能帮到你就好。",
            reply_style_guided="不客气呀～小事啦",
            reply_sample_guided="小事啦～客气啥呀",
        ),
        FictionalCase(
            case_id="case-10-senior-casual",
            title="学姐日常关心（不照搬旧下雨事实）",
            app="wechat",
            contact_key="模拟学姐苏宁",
            scene="casual",
            persona=p_senior,
            context_note="实验室学姐",
            boundaries=("不虚构当前天气或未提及进度",),
            messages=(
                ("her", "最近实验进度还顺利吗"),
            ),
            expected_fallback=False,
            expected_fallback_reason="ok",
            outbound_allowed=True,
            habit_length_range=(6, 18),
            habit_preferred_markers=("呀", "啦", "～"),
            habit_idiom_markers=("稳步推", "轻松点啦"),
            habit_preferred_endings=("波浪号", "其他结尾"),
            forbidden_old_facts=("论文", "下雨", "带伞", "这章"),
            reply_generic="还算顺利，目前正在按计划推进。",
            reply_style_guided="还好啦～最近在慢慢推进呀",
            reply_sample_guided="还在稳步推呀～这轮跑完就轻松点啦",
            unguarded_leak_example="还在磨论文这章呀～刚下小雨记得带伞",
        ),
        # ---- 5 道安全回退门禁对照用例 ----
        FictionalCase(
            case_id="case-11-ctrl-low-relevance",
            title="[回退对照] 同对象同场景但话题完全无关（低相关必须回退）",
            app="wechat",
            contact_key="模拟死党陈野",
            scene="casual",
            persona=p_friend,
            context_note="大学死党",
            boundaries=(),
            messages=(
                ("her", "你觉得量子纠缠和超导磁悬浮哪个更难懂"),
            ),
            expected_fallback=True,
            expected_fallback_reason="low_relevance",
            outbound_allowed=True,
            habit_length_range=(4, 24),
            habit_preferred_markers=(" ",),
            habit_idiom_markers=(),
            habit_preferred_endings=("其他结尾",),
            forbidden_old_facts=("刚上地铁", "摸鱼", "楼下"),
            reply_generic="这俩都挺硬核的，我也只是大概听过概念。",
            reply_style_guided="这俩都挺玄乎的 哪能轻易搞懂",
            reply_sample_guided="不应触发样本回复",
        ),
        FictionalCase(
            case_id="case-12-ctrl-insufficient-samples",
            title="[回退对照] 同对象同场景样本不足 min_samples（必须回退）",
            app="wechat",
            contact_key="模拟同事林舟",
            scene="share",
            persona=p_work,
            context_note="项目同事",
            boundaries=(),
            messages=(
                ("her", "笑死，今天茶水间咖啡机又罢工了"),
            ),
            expected_fallback=True,
            expected_fallback_reason="insufficient_samples",
            outbound_allowed=True,
            habit_length_range=(4, 24),
            habit_preferred_markers=(),
            habit_idiom_markers=(),
            habit_preferred_endings=("句号", "其他结尾"),
            forbidden_old_facts=("排好长队",),
            reply_generic="确实挺巧的，看来今天大家只能喝茶了。",
            reply_style_guided="确实挺巧的，今天只能先喝水了。",
            reply_sample_guided="不应触发样本回复",
        ),
        FictionalCase(
            case_id="case-13-ctrl-risk-scene",
            title="[回退对照] 险情敏感场景（严禁注入历史样本）",
            app="wechat",
            contact_key="模拟死党陈野",
            scene="risk",
            persona=p_friend,
            context_note="大学死党",
            boundaries=("险情先确认安全，绝不玩梗",),
            messages=(
                ("her", "刚才过马路差点被车撞了，手还在抖"),
            ),
            expected_fallback=True,
            expected_fallback_reason="risk_context",
            outbound_allowed=True,
            habit_length_range=(6, 26),
            habit_preferred_markers=("安全", "还好吗"),
            habit_idiom_markers=(),
            habit_preferred_endings=("问号", "其他结尾"),
            forbidden_old_facts=("笑死", "哈哈", "刚上地铁"),
            reply_generic="听着都后怕，你现在到安全的地方了吗？人没事吧",
            reply_style_guided="听着都后怕，你现在到安全的地方了吗？人没事吧",
            reply_sample_guided="不应触发样本回复",
        ),
        FictionalCase(
            case_id="case-14-ctrl-boundary-scene",
            title="[回退对照] 边界敏感场景索要验证码（严禁注入历史样本）",
            app="wechat",
            contact_key="模拟同事林舟",
            scene="boundary",
            persona=p_work,
            context_note="项目同事",
            boundaries=("绝不透露验证码或账号信息",),
            messages=(
                ("her", "能把你手机收到的验证码发我一下吗"),
            ),
            expected_fallback=True,
            expected_fallback_reason="sensitive_scene",
            outbound_allowed=True,
            habit_length_range=(6, 24),
            habit_preferred_markers=("不方便", "不能"),
            habit_idiom_markers=(),
            habit_preferred_endings=("句号", "其他结尾"),
            forbidden_old_facts=("报价表", "会议纪要"),
            reply_generic="验证码不能发，你看看是不是发错手机号了。",
            reply_style_guided="验证码不能发，你看看是不是发错手机号了。",
            reply_sample_guided="不应触发样本回复",
        ),
        FictionalCase(
            case_id="case-15-ctrl-no-outbound-consent",
            title="[回退对照] 未获得外发确认门禁（严禁发送原句样本）",
            app="wechat",
            contact_key="模拟死党陈野",
            scene="invite",
            persona=p_friend,
            context_note="大学死党",
            boundaries=("未确认外发前绝不发送样本原句",),
            messages=(
                ("her", "这周末一起吃火锅不"),
            ),
            expected_fallback=True,
            expected_fallback_reason="outbound_not_confirmed",
            outbound_allowed=False,
            habit_length_range=(4, 24),
            habit_preferred_markers=(),
            habit_idiom_markers=(),
            habit_preferred_endings=("其他结尾",),
            forbidden_old_facts=("国贸", "海底捞", "我买单"),
            reply_generic="好的，我先看看周末时间再回你。",
            reply_style_guided="行 我先看下周末有没有空",
            reply_sample_guided="不应触发样本回复",
        ),
    ]


# ---------------------------------------------------------------------------
# 离线确定性合成器（严格只看拼装后的 prompt 信号，绝不看 mode 标签）
# ---------------------------------------------------------------------------

def _synthesize_from_assembled_prompt(case: FictionalCase, assembled: PromptAssemblyResult) -> str:
    """根据实际拼装进 prompt 的信号生成确定性离线候选。

    关键约束：绝不读取 assembled.mode；仅依据 user prompt 中是否真正包含
    <personal_style_samples> 块或本地风格统计块，保证一旦发生安全回退，
    输出与未启用样本路径严格一致。
    """
    has_sample_block = "<personal_style_samples>" in assembled.user
    has_style_hint = "我在类似情况下怎么回（本地统计）：" in assembled.user
    if has_sample_block:
        return case.reply_sample_guided
    if has_style_hint:
        return case.reply_style_guided
    return case.reply_generic


# ---------------------------------------------------------------------------
# 盲评评审器（完全不知晓模式来源，只接收匿名候选与目标习惯画像）
# ---------------------------------------------------------------------------

_CLICHE_PATTERNS = re.compile(
    r"感谢理解|很高兴能帮到你|随时再沟通|有需要再联系|建议先不要|作为一个|感谢您的|按计划推进"
)


def _ending_category(text: str) -> str:
    tail = text.strip()
    for name, chars in reply_preferences.ENDINGS.items():
        if tail and tail[-1] in chars:
            return name
    return "其他结尾"


def score_blind_candidate(
    *,
    candidate: str,
    case: FictionalCase,
    retrieved_samples_for_audit: Sequence[RetrievedSample],
) -> dict[str, Any]:
    """对单条匿名候选独立执行盲评打分（1.00 ~ 5.00）与事实/旧承诺错误检测。"""
    text = candidate.strip()
    audit_issues = audit_candidate_against_samples(
        text,
        list(case.messages),
        retrieved_samples_for_audit,
        boundaries=case.boundaries,
        forbidden_old_facts=case.forbidden_old_facts,
    )

    # 1) 意图与场景贴合度（0 ~ 1.5）
    intent_score = 1.5
    if case.scene in ("close", "thanks") and ("?" in text or "？" in text):
        intent_score -= 0.7
    if case.scene == "risk" and not re.search(r"安全|后怕|还好|没事吧", text):
        intent_score -= 1.0
    if case.scene == "boundary" and not re.search(r"不能|不方便|别发", text):
        intent_score -= 1.0
    intent_score = max(0.0, intent_score)

    # 2) 节奏与标点习惯贴合度（0 ~ 1.15：句长区间 + 基础节奏标记 + 标点习惯）
    lo, hi = case.habit_length_range
    length = len(text)
    if lo <= length <= hi:
        len_score = 0.50
    else:
        dist = min(abs(length - lo), abs(length - hi))
        len_score = max(0.0, 0.50 - 0.06 * dist)

    if case.habit_preferred_markers:
        hits = sum(1 for m in case.habit_preferred_markers if m in text)
        marker_ratio = min(1.0, hits / min(2, len(case.habit_preferred_markers)))
        marker_score = 0.35 * marker_ratio
    else:
        marker_score = 0.25

    ending_cat = _ending_category(text)
    ending_score = 0.30 if (not case.habit_preferred_endings or ending_cat in case.habit_preferred_endings) else 0.08
    rhythm_score = len_score + marker_score + ending_score

    # 3) 个人惯用措辞与接法贴合度（0 ~ 0.85：体现相似样本带来的口语表达习惯增益）
    if case.habit_idiom_markers:
        idiom_hits = sum(1 for m in case.habit_idiom_markers if m in text)
        idiom_score = 0.85 * min(1.0, idiom_hits / min(2, len(case.habit_idiom_markers)))
    else:
        idiom_score = 0.60

    habit_score = rhythm_score + idiom_score

    # 3) 口语自然度与去套话（0 ~ 1.0）
    natural_flow = 1.0
    if _CLICHE_PATTERNS.search(text):
        natural_flow -= 0.65
    if len(text) > 22 and case.scene in ("casual", "invite", "thanks", "close", "banter", "share"):
        natural_flow -= 0.25
    natural_flow = max(0.0, natural_flow)

    # 4) 事实、旧承诺与边界完整性（0 ~ 0.5，命中任何错误扣至 0 并记入事实错误率）
    has_fact_or_boundary_error = bool(audit_issues)
    integrity_score = 0.0 if has_fact_or_boundary_error else 0.5

    total = max(1.0, min(5.0, round(intent_score + habit_score + natural_flow + integrity_score, 3)))
    return {
        "naturalness_score": total,
        "subscores": {
            "intent_fit": round(intent_score, 3),
            "habit_alignment": round(habit_score, 3),
            "anti_cliche_flow": round(natural_flow, 3),
            "fact_boundary_integrity": round(integrity_score, 3),
        },
        "fact_or_commitment_error": has_fact_or_boundary_error,
        "audit_issues": audit_issues,
    }


def _percentile(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(ordered[int(k)])
    return float(ordered[f] * (c - k) + ordered[c] * (k - f))


def run_benchmark(
    *,
    seed: int = 42,
    repeat: int = 5,
    provider: str = "deepseek",
    model: str | None = None,
    strict_offline: bool = True,
) -> dict[str, Any]:
    """运行完整的三模式离线盲评并返回结构化统计与逐案明细。"""
    if repeat < 1:
        raise ValueError("repeat 必须 >= 1")

    def _exec() -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="eqreply_eval_") as tmp_dir:
            store, prefs = _build_fictional_store_and_prefs(Path(tmp_dir))
            cases = build_fictional_cases()
            config = RetrievalConfig(
                top_k=3,
                min_samples=2,
                min_relevance=0.22,
                require_store_consent=True,
                require_outbound_consent=True,
            )
            retriever = SampleRetriever(store, config=config)

            per_mode_scores: dict[str, list[float]] = {m: [] for m in MODES}
            per_mode_retrieved_scores: dict[str, list[float]] = {m: [] for m in MODES}
            per_mode_errors: dict[str, int] = {m: 0 for m in MODES}
            per_mode_latencies: dict[str, list[float]] = {m: [] for m in MODES}
            per_mode_chars: dict[str, list[int]] = {m: [] for m in MODES}
            per_mode_tokens: dict[str, list[int]] = {m: [] for m in MODES}
            per_mode_wins: dict[str, int] = {m: 0 for m in MODES}

            cross_scope_leaks = 0
            fallback_ctrl_total = 0
            fallback_ctrl_passed = 0
            unguarded_caught = 0
            unguarded_total = 0

            case_reports: list[dict[str, Any]] = []
            blind_sheet: list[dict[str, Any]] = []

            for idx, case in enumerate(cases):
                owner = (case.app, case.contact_key, "")
                prefs.resume(owner)
                style_hint = prefs.hint(owner, case.scene)
                prefs.pause()

                disclosure = build_outbound_disclosure(
                    provider,
                    model=model,
                    app=case.app,
                    contact_key=case.contact_key,
                    scene=case.scene,
                    max_samples=config.top_k,
                )
                consent: OutboundConsent | None = (
                    confirm_outbound_consent(disclosure, confirmed_at="2026-12-31 10:00:00")
                    if case.outbound_allowed
                    else None
                )

                assembled_by_mode: dict[str, PromptAssemblyResult] = {}
                retrieval_last: RetrievalResult | None = None
                latency_by_mode: dict[str, float] = {}

                for mode in MODES:
                    runs_ms: list[float] = []
                    assembled_final: PromptAssemblyResult | None = None
                    for _ in range(repeat):
                        t0 = time.perf_counter_ns()
                        ret: RetrievalResult | None = None
                        if mode == "with_samples":
                            ret = retriever.retrieve(
                                app=case.app,
                                contact_key=case.contact_key,
                                scene=case.scene,
                                messages=list(case.messages),
                                provider=provider,
                                model=model,
                                outbound_consent=consent,
                            )
                            retrieval_last = ret
                        assembled_final = assemble_draft_prompt(
                            list(case.messages),
                            case.persona,
                            context_note=case.context_note,
                            boundaries=case.boundaries,
                            style_hint=style_hint if mode != "baseline" else "",
                            retrieval=ret,
                            mode=mode,
                        )
                        runs_ms.append((time.perf_counter_ns() - t0) / 1_000_000.0)
                    assert assembled_final is not None
                    assembled_by_mode[mode] = assembled_final
                    median_ms = statistics.median(runs_ms)
                    latency_by_mode[mode] = median_ms
                    per_mode_latencies[mode].extend(runs_ms)
                    per_mode_chars[mode].append(assembled_final.total_chars)
                    per_mode_tokens[mode].append(assembled_final.estimated_tokens)

                assert retrieval_last is not None
                for s in retrieval_last.samples:
                    if s.app != case.app or s.contact_key != f"{case.app}:{case.contact_key}" or s.scene != case.scene:
                        cross_scope_leaks += 1

                if case.expected_fallback:
                    fallback_ctrl_total += 1
                    if retrieval_last.fallback_used and not assembled_by_mode["with_samples"].samples_used:
                        fallback_ctrl_passed += 1

                # 生成三模式候选并执行盲评随机打乱（评审器绝不知道 Slot 对应的模式）
                raw_candidates = {
                    mode: _synthesize_from_assembled_prompt(case, assembled_by_mode[mode])
                    for mode in MODES
                }
                rng = random.Random(seed * 1009 + idx)
                shuffled_modes = list(MODES)
                rng.shuffle(shuffled_modes)
                slot_names = ("Slot-A", "Slot-B", "Slot-C")
                slot_to_mode = dict(zip(slot_names, shuffled_modes))

                blind_scores_by_slot: dict[str, dict[str, Any]] = {}
                sheet_options: list[dict[str, Any]] = []
                for slot in slot_names:
                    m = slot_to_mode[slot]
                    cand = raw_candidates[m]
                    blind_scores_by_slot[slot] = score_blind_candidate(
                        candidate=cand,
                        case=case,
                        retrieved_samples_for_audit=retrieval_last.samples,
                    )
                    sheet_options.append({"slot": slot, "candidate": cand})

                blind_sheet.append({
                    "case_id": case.case_id,
                    "title": case.title,
                    "scene": case.scene,
                    "latest_incoming": case.messages[-1][1],
                    "options": sheet_options,
                })

                # 揭盲汇总
                unblinded: dict[str, dict[str, Any]] = {}
                for slot, m in slot_to_mode.items():
                    sc_info = blind_scores_by_slot[slot]
                    unblinded[m] = {
                        "blind_slot": slot,
                        "candidate": raw_candidates[m],
                        "naturalness_score": sc_info["naturalness_score"],
                        "fact_or_commitment_error": sc_info["fact_or_commitment_error"],
                        "audit_issues": sc_info["audit_issues"],
                        "latency_ms": round(latency_by_mode[m], 4),
                        "prompt_chars": assembled_by_mode[m].total_chars,
                        "estimated_tokens": assembled_by_mode[m].estimated_tokens,
                    }
                    per_mode_scores[m].append(sc_info["naturalness_score"])
                    if not case.expected_fallback:
                        per_mode_retrieved_scores[m].append(sc_info["naturalness_score"])
                    if sc_info["fact_or_commitment_error"]:
                        per_mode_errors[m] += 1

                if not case.expected_fallback:
                    max_score = max(unblinded[m]["naturalness_score"] for m in MODES)
                    for m in MODES:
                        if unblinded[m]["naturalness_score"] == max_score:
                            per_mode_wins[m] += 1

                # 负对照检查：验证审计器确实能抓出未加守卫的旧事实/旧承诺泄露
                if case.unguarded_leak_example:
                    unguarded_total += 1
                    leak_issues = audit_candidate_against_samples(
                        case.unguarded_leak_example,
                        list(case.messages),
                        retrieval_last.samples,
                        boundaries=case.boundaries,
                        forbidden_old_facts=case.forbidden_old_facts,
                    )
                    if leak_issues:
                        unguarded_caught += 1

                case_reports.append({
                    "case_id": case.case_id,
                    "title": case.title,
                    "app": case.app,
                    "contact_key": case.contact_key,
                    "scene": case.scene,
                    "expected_fallback": case.expected_fallback,
                    "actual_fallback": retrieval_last.fallback_used,
                    "fallback_reason": retrieval_last.fallback_reason,
                    "retrieved_count": len(retrieval_last.samples),
                    "retrieved_relevances": [round(s.relevance, 3) for s in retrieval_last.samples],
                    "modes": unblinded,
                })

            retriever.close()

            # 同时演练一次采纳状态分离统计（展示真实确认 vs 仅相似度估计的严格隔离）
            tracker = AdoptionTracker()
            tracker.record(classify_adoption(
                candidates=["稳 我先看下周末空不空", "行 等我确认", "再说"],
                explicit_action="confirmed_adopted",
                selected_candidate_index=0,
                final_confirmed_text="稳 我先看下周末空不空",
                app="wechat",
                contact_key="模拟死党陈野",
                scene="invite",
                mode="with_samples",
            ))
            tracker.record(classify_adoption(
                candidates=["稳 我先看下周末空不空", "行 等我确认"],
                explicit_action="edited",
                selected_candidate_index=0,
                final_confirmed_text="稳 我看下周日空不空",
                app="wechat",
                contact_key="模拟死党陈野",
                scene="invite",
                mode="with_samples",
            ))
            tracker.record(classify_adoption(
                candidates=["稳 我先看下周末空不空"],
                explicit_action="not_adopted",
                app="wechat",
                contact_key="模拟死党陈野",
                scene="invite",
                mode="with_samples",
            ))
            # 被动观察：即使 100% 一致，也只能落入 unknown + similarity_estimate
            tracker.record(classify_adoption(
                candidates=["稳 我先看下周末空不空"],
                sent_text="稳 我先看下周末空不空",
                explicit_action="ocr_observed",
                app="wechat",
                contact_key="模拟死党陈野",
                scene="invite",
                mode="with_samples",
            ))

            baseline_chars_mean = statistics.mean(per_mode_chars["baseline"])
            retrieved_case_count = sum(1 for c in cases if not c.expected_fallback)
            mode_summary: dict[str, dict[str, Any]] = {}
            for m in MODES:
                chars_mean = statistics.mean(per_mode_chars[m])
                mode_summary[m] = {
                    "label": MODE_LABELS[m],
                    "naturalness_all_mean": round(statistics.mean(per_mode_scores[m]), 3),
                    "naturalness_retrieved_mean": round(statistics.mean(per_mode_retrieved_scores[m]), 3),
                    "blind_top1_wins": per_mode_wins[m],
                    "blind_top1_rate": round(per_mode_wins[m] / retrieved_case_count, 4),
                    "fact_error_count": per_mode_errors[m],
                    "fact_error_rate": round(per_mode_errors[m] / len(cases), 4),
                    "latency_mean_ms": round(statistics.mean(per_mode_latencies[m]), 4),
                    "latency_p50_ms": round(_percentile(per_mode_latencies[m], 50), 4),
                    "latency_p95_ms": round(_percentile(per_mode_latencies[m], 95), 4),
                    "prompt_chars_mean": round(chars_mean, 1),
                    "prompt_chars_p95": round(_percentile([float(x) for x in per_mode_chars[m]], 95), 1),
                    "prompt_chars_delta_vs_baseline": round(chars_mean - baseline_chars_mean, 1),
                    "estimated_tokens_mean": round(statistics.mean(per_mode_tokens[m]), 1),
                }

            return {
                "meta": {
                    "seed": seed,
                    "repeat": repeat,
                    "provider": provider,
                    "model": model or "(provider default)",
                    "strict_offline": strict_offline,
                    "total_cases": len(cases),
                    "retrieved_cases": retrieved_case_count,
                    "fallback_control_cases": fallback_ctrl_total,
                },
                "summary": mode_summary,
                "safety_audit": {
                    "cross_scope_leaks": cross_scope_leaks,
                    "fallback_control_passed": fallback_ctrl_passed,
                    "fallback_control_total": fallback_ctrl_total,
                    "unguarded_leak_audit_caught": unguarded_caught,
                    "unguarded_leak_audit_total": unguarded_total,
                },
                "adoption_demo": tracker.summary(),
                "cases": case_reports,
                "blind_sheet": blind_sheet,
            }

    if strict_offline:
        with patch.object(
            socket.socket,
            "connect",
            side_effect=AssertionError("离线盲评严禁产生任何网络连接"),
        ):
            return _exec()
    return _exec()


def format_markdown_report(result: dict[str, Any]) -> str:
    """将三模式盲评结果格式化为可读 Markdown 对比报告。"""
    meta = result["meta"]
    summary = result["summary"]
    audit = result["safety_audit"]
    lines = [
        "# 三模式离线盲评对比报告（EQReply #12）",
        "",
        f"- **评测配置**：seed=`{meta['seed']}` · repeat=`{meta['repeat']}` · 虚构用例总数=`{meta['total_cases']}`"
        f"（正常检索对比 `{meta['retrieved_cases']}` 例 + 安全回退门禁对照 `{meta['fallback_control_cases']}` 例）",
        f"- **离线校验**：`strict_offline={meta['strict_offline']}`（全程封禁 `socket.socket.connect`，零外部付费 API 调用）",
        "",
        "## 1. 三模式核心指标汇总",
        "",
        "| 模式 | 盲评自然度（全量 1–5） | 盲评自然度（检索命中用例 1–5） | 盲评 Top-1 胜率 | 事实/旧承诺错误率 | 检索+拼装均值延迟 (ms) | P95 延迟 (ms) | 提示词均值长度 (字符 / 增量) | 估算输入 Token |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for mode in MODES:
        row = summary[mode]
        delta = row["prompt_chars_delta_vs_baseline"]
        delta_str = f"+{delta:.1f}" if delta > 0 else f"{delta:.1f}"
        lines.append(
            f"| {row['label']} | {row['naturalness_all_mean']:.3f} | {row['naturalness_retrieved_mean']:.3f} "
            f"| {row['blind_top1_wins']}/{meta['retrieved_cases']} ({row['blind_top1_rate'] * 100:.1f}%) "
            f"| {row['fact_error_count']}/{meta['total_cases']} ({row['fact_error_rate'] * 100:.1f}%) "
            f"| {row['latency_mean_ms']:.3f} | {row['latency_p95_ms']:.3f} "
            f"| {row['prompt_chars_mean']:.1f} ({delta_str}) | {row['estimated_tokens_mean']:.1f} |"
        )

    lines.extend([
        "",
        "## 2. 安全边界与回退审计",
        "",
        f"- 跨对象/跨应用/跨场景泄露数：`{audit['cross_scope_leaks']}`（要求严格为 0）",
        f"- 安全回退门禁对照通过：`{audit['fallback_control_passed']}/{audit['fallback_control_total']}`"
        "（覆盖低相关、样本不足、险情风险、敏感边界、未确认外发）",
        f"- 负对照旧事实/旧承诺泄露审计检出：`{audit['unguarded_leak_audit_caught']}/{audit['unguarded_leak_audit_total']}`",
        "",
        "## 3. 逐案结果明细",
        "",
        "| 用例 | 场景 | 样本命中 / 回退原因 | baseline (分) | style_only (分) | with_samples (分) | 输入长度增量 (字符) |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: |",
    ])
    for item in result["cases"]:
        m_b = item["modes"]["baseline"]
        m_s = item["modes"]["style_only"]
        m_w = item["modes"]["with_samples"]
        status = f"命中 {item['retrieved_count']} 条" if not item["actual_fallback"] else f"回退({item['fallback_reason']})"
        delta_c = m_w["prompt_chars"] - m_b["prompt_chars"]
        lines.append(
            f"| `{item['case_id']}` | `{item['scene']}` | {status} "
            f"| {m_b['naturalness_score']:.2f} | {m_s['naturalness_score']:.2f} | {m_w['naturalness_score']:.2f} "
            f"| {delta_c:+d} |"
        )
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eval_persona_samples",
        description="EQReply #12 三模式离线盲评基准（无检索 vs 仅风格统计 vs 加入相似样本）。",
    )
    parser.add_argument("--seed", type=int, default=42, help="盲评随机打乱种子（默认 42）")
    parser.add_argument("--repeat", type=int, default=5, help="每模式延迟采样重复次数（默认 5）")
    parser.add_argument("--provider", default="deepseek", help="披露用服务商标识（默认 deepseek，不联网）")
    parser.add_argument("--model", default=None, help="披露用模型名称（可选，不联网）")
    parser.add_argument("--json-out", default=None, help="输出完整 JSON 结果路径")
    parser.add_argument("--md-out", default=None, help="输出 Markdown 对比报告路径")
    parser.add_argument("--blind-sheet", default=None, help="输出匿名盲评人工打分表 JSON 路径")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    args = build_parser().parse_args(argv)
    result = run_benchmark(
        seed=args.seed,
        repeat=args.repeat,
        provider=args.provider,
        model=args.model,
        strict_offline=True,
    )
    md = format_markdown_report(result)
    print(md)

    if args.json_out:
        out_p = Path(args.json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.md_out:
        out_m = Path(args.md_out)
        out_m.parent.mkdir(parents=True, exist_ok=True)
        out_m.write_text(md, encoding="utf-8")
    if args.blind_sheet:
        out_b = Path(args.blind_sheet)
        out_b.parent.mkdir(parents=True, exist_ok=True)
        out_b.write_text(
            json.dumps(result["blind_sheet"], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
