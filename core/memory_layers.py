"""从已合并的记忆卡建立本地分层索引。原文和旧版 summary.text 始终独立可读。"""
from __future__ import annotations

import math
import re
from datetime import date

VERSION = 1
LIMITS = {"facts": 48, "events": 48, "recent": 8}
LABELS = {"facts": "长期事实", "events": "重要事件", "recent": "近期话题"}
EDITABLE_GROUPS = ("facts", "events")
EVENT_KINDS = ("event", "todo")
KIND_LABELS = {"event": "事件", "todo": "待办"}
MAX_ITEM_CHARS = 240
MAX_REASON_CHARS = 120
_SUMMARY_BUDGET = 1200

# 与 #15 共用的事件 / 记忆条目状态定义。旧存档仅含 closed/until 时按需兼容映射。
ACTIVE = "active"
CANCELLED = "cancelled"
RESCHEDULED = "rescheduled"
COMPLETED = "completed"
EXPIRED = "expired"
SUPERSEDED = "superseded"
DELETED = "deleted"
ENDED = "ended"

STATUS_LABELS = {
    ACTIVE: "有效",
    CANCELLED: "已取消",
    RESCHEDULED: "已改期",
    COMPLETED: "已完成",
    EXPIRED: "已过期",
    SUPERSEDED: "已失效",
    DELETED: "已删除",
    ENDED: "已结束",
}
INACTIVE_STATUSES = frozenset({
    CANCELLED, RESCHEDULED, COMPLETED, EXPIRED, SUPERSEDED, DELETED, ENDED,
})
VALID_STATUSES = frozenset(STATUS_LABELS)

_UNSET = object()
_TAG = re.compile(r"^\[(事实|事件|约定|待办|近期)\]\s*")
_DATE = re.compile(r"(?<!\d)(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})(?:日|号|\b|(?=\D))")
_MD_DATE = re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})(?:日|号)")
_ENDED = re.compile(r"已取消|已完成|已履行|已结束|已兑现|已过期|已改期")
_TODO_CUE = re.compile(
    r"^(?:待办|提醒|承诺|约定)[：:]|(?:我|对方|双方|我们)?(?:约好|约了|约定|承诺|答应|要记得|记得)"
    r"|待办|截止|交报告|还书|借书|交接|带给|买好"
)

_CANCEL_RE = re.compile(
    r"已取消|取消(?:了|掉|吧)?|作废|不去了|不见了|不见面了?|不开了|先算了|吹了|黄了|泡汤|撤销"
    r"|改天再约|以后再约|下次再约|下次再说|不约了|去不了了?|来不了了?|没法去了?"
)
_COMPLETE_RE = re.compile(r"已完成|已履行|已兑现|已结束|已见面|见面了|见完了|还完了|交完了|办完了|搞定了")
_RESCHED_RE = re.compile(r"已改期|改期|推迟|延后|延期|顺延|提前到|调整到|调到|改至|改到|改成|改为|换到|换回")
_PLACE_CHANGE_RE = re.compile(r"只换地点|换地点|换个地方|换地方|地点(?:换|改)|改在|换在|挪到|改到|换到|改为|改成")

_UNCONFIRMED_PROPOSAL = re.compile(
    r"尚未确认|未确认|待确认|待定|未定|还没定|暂定|提议|建议|询问|想约|打算约"
    r"|看情况|看天气|看排班|看安排|到时候再说|回头再定|再商量|不确定|不一定|考虑(?:一下|要不要)?"
    r"|要不要|行不行|可不可以|方便吗|去不去|来不来|是否"
)
_DEFINITE_CONFIRM = re.compile(
    r"约好了|说定了|就这么定了|已确认|确认好了|确认改|确认取消|重新约好了"
)
_TENTATIVE_FACT = re.compile(
    r"可能|也许|或许|大概|说不定|好像|似乎|据说|听说|不一定|不确定|还没决定|尚未确认|未确认|待定|暂定"
    r"|考虑(?:一下|换)?|想试试|试着|打算试试|偶尔|临时(?:喝|吃|买|试)|顺手|尝了一口|喝了一口|吃了一次|送了[一盒瓶杯包袋]"
    r"|要不要|行不行|好不好|可以吗|方便吗|[？?]$"
)
_PAST_CLAUSE = re.compile(r"^(?:对方|我|双方|我们)?(?:以前|原来|过去|曾经|之前|原先|原本)")
_EVENT_CUE = re.compile(
    r"约定|约好|约了|约在|承诺|见面|碰面|碰头|会面|面基|看展|逛展|开会|吃饭|聚餐|约饭|爬山|还书|借书|交接|截止|交报告|老地方"
)

_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
             "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_HOUR_RE = re.compile(r"(?:(\d{1,2})[:：](\d{2})|(\d{1,2}|[零一二两三四五六七八九十]{1,3})点(半|整|\d{1,2}分)?)")
_WEEKDAY_RE = re.compile(r"(本周|这周|下周)?周([一二三四五六日天])")
_REL_DAY_RE = re.compile(r"今天|明天|后天|大后天|本周末|下周末|周末|今晚|明早|明晚")
_PERIOD_PATTERNS = (
    ("上午", re.compile(r"早上|早晨|清晨|上午|明早")),
    ("中午", re.compile(r"中午|午间")),
    ("下午", re.compile(r"下午|午后|午饭后")),
    ("晚上", re.compile(r"晚上|晚间|傍晚|今晚|明晚|夜里")),
)

_PLACE_ALIASES = (
    ("图书馆", re.compile(r"图书馆|书馆")),
    ("咖啡馆", re.compile(r"咖啡馆|咖啡厅|咖啡店")),
    ("星巴克", re.compile(r"星巴克")),
    ("瑞幸", re.compile(r"瑞幸")),
    ("电影院", re.compile(r"电影院|影院")),
    ("美术馆", re.compile(r"美术馆|艺术馆")),
    ("博物馆", re.compile(r"博物馆")),
    ("展览馆", re.compile(r"展览馆|展馆")),
    ("地铁口", re.compile(r"地铁口|地铁站")),
    ("公园", re.compile(r"公园")),
    ("书店", re.compile(r"书店")),
    ("老地方", re.compile(r"老地方")),
    ("会议室", re.compile(r"会议室")),
    ("茶馆", re.compile(r"茶馆|茶室")),
    ("火锅店", re.compile(r"火锅店")),
    ("川菜店", re.compile(r"川菜店")),
    ("医院", re.compile(r"医院")),
)
_PLACE_PREP = re.compile(
    r"(?:在|去|到|改到|换到|改在|换在|约在|挪到)"
    r"([\u4e00-\u9fffA-Za-z0-9]{2,12}?)"
    r"(?=(?:见面|碰面|碰头|会面|面基|吃饭|聚餐|看展|逛展|喝|开会|自习|聊|打球|爬山|还书|借书|交接|拿|送|一起|，|。|！|？|\s|$))"
)
_PLACE_STOP = re.compile(
    r"^(?:今天|明天|后天|本周|这周|下周|周末|周[一二三四五六日天]|上午|中午|下午|晚上|今晚|明早|明晚|\d+点|以后|下次|改天|另约)"
)
_ROOM_RE = re.compile(r"Room\s*[A-Za-z0-9]+", re.I)

_ACTIVITY_GROUPS = (
    ("meet", re.compile(r"见面|碰面|碰头|会面|面基|见个面|线下见|线下碰|约见|叙旧|聚一下|聚会|相聚|碰个头")),
    ("meal", re.compile(r"吃饭|聚餐|约饭|午饭|晚饭|早饭|夜宵|火锅|川菜|日料|烤肉|下馆子|喝咖啡|喝茶|下午茶|吃顿饭")),
    ("show", re.compile(r"看展|逛展|展览|画展|美术展|看电影|观影|看片|看演出|演唱会|话剧")),
    ("handoff", re.compile(r"借书|还书|交接|带小说|带书|拿书|送书|书本|漫画|借阅|带东西|取东西|递给你|小说")),
    ("sport", re.compile(r"爬山|登山|徒步|跑步|游泳|打球|羽毛球|篮球|网球|健身|散步|逛公园|露营|骑行")),
    ("work", re.compile(r"开会|例会|讨论|评审|交报告|交稿|交付|汇报|自习|复习|排练|对需求")),
    ("trip", re.compile(r"出差|旅游|出行|自驾")),
)

# 常见偏好与属性概念表（支持完全换词时的语义归并）
_CONCEPTS = (
    ("coffee", "drink", re.compile(r"咖啡因|黑咖啡|冰美式|美式|拿铁|澳白|卡布奇诺|摩卡|手冲|咖啡豆|耶加雪菲|瑰夏|蓝山|浓缩|意式|咖啡")),
    ("black_tea", "drink", re.compile(r"红茶|正山小种|滇红|祁门|伯爵茶|金骏眉")),
    ("green_tea", "drink", re.compile(r"绿茶|龙井|碧螺春|毛峰|抹茶")),
    ("oolong_tea", "drink", re.compile(r"乌龙茶|乌龙|铁观音|大红袍|岩茶")),
    ("herbal_tea", "drink", re.compile(r"花茶|菊花茶|玫瑰茶|洋甘菊|薄荷茶|陈皮茶")),
    ("milk_tea", "drink", re.compile(r"奶茶|波霸|珍珠奶|果茶")),
    ("tea", "drink", re.compile(r"普洱|白茶|黑茶|茶叶|茶饮|热茶|冰茶|喝茶|品茶")),
    ("water", "drink", re.compile(r"温水|白开水|热水|凉白开|矿泉水|气泡水|苏打水|纯净水")),
    ("alcohol", "drink", re.compile(r"酒精|喝酒|饮酒|啤酒|红酒|白酒|威士忌|鸡尾酒|清酒|精酿")),
    ("spicy", "taste", re.compile(r"吃辣|重辣|麻辣|微辣|辣椒|川菜|湘菜|火锅|嗜辣|偏辣|(?<![不清忌])辣")),
    ("mild", "taste", re.compile(r"清淡|不辣|忌辣|少油少盐")),
    ("sweet", "taste", re.compile(r"甜食|甜品|甜点|含糖|嗜甜|糖分|吃甜|偏甜")),
    ("sugar_free", "taste", re.compile(r"无糖|控糖|戒糖|少糖|低糖|代糖")),
    ("meat", "diet", re.compile(r"吃肉|肉食|无肉不欢|牛排|烤肉|烧烤")),
    ("vegetarian", "diet", re.compile(r"吃素|素食|全素")),
    ("seafood", "diet", re.compile(r"海鲜|鱼虾|螃蟹|龙虾|贝类|生蚝|刺身")),
    ("cilantro", "diet", re.compile(r"香菜|芫荽")),
    ("early_bird", "sleep", re.compile(r"早起|早睡|规律作息")),
    ("night_owl", "sleep", re.compile(r"熬夜|晚起|晚睡|夜猫子|睡懒觉|通宵")),
    ("cold_sensitive", "temp", re.compile(r"怕冷|畏寒")),
    ("heat_sensitive", "temp", re.compile(r"怕热|畏热")),
    ("remote_work", "work_mode", re.compile(r"居家办公|远程办公|在家办公|远程")),
    ("onsite_work", "work_mode", re.compile(r"坐班|到岗|去公司办公|线下办公")),
)
_PARENT_CONCEPT = {
    "black_tea": "tea", "green_tea": "tea", "oolong_tea": "tea",
    "herbal_tea": "tea", "milk_tea": "tea",
}
_ANTONYMS = frozenset({
    frozenset(("spicy", "mild")),
    frozenset(("sweet", "sugar_free")),
    frozenset(("meat", "vegetarian")),
    frozenset(("early_bird", "night_owl")),
    frozenset(("cold_sensitive", "heat_sensitive")),
    frozenset(("remote_work", "onsite_work")),
})
_EXCLUSIVE_DOMAINS = frozenset({"drink", "residence", "work_mode", "sleep"})

_RESIDENCE_RE = re.compile(r"(?:住在|定居|搬到|搬去|搬离|现居|搬家|住[在到去]?)")
_RESIDENCE_TRANSITION = re.compile(r"搬到|搬去|搬离|现居|搬家|改住|换住")
_NEG_VERB = re.compile(
    r"(?:不再|彻底不|完全不|从不|坚决不|已经不|现在不|决不|再也不|以后不)?"
    r"(?:不喜欢|不爱喝|不爱吃|不爱|不喝|不吃|不听|不看|不用|不去|不玩|不住|戒掉|戒了|讨厌|反感|排斥|忌口|过敏|不碰|不沾|拒绝|放弃|告别|忌)"
    r"(?:了|掉)?([\u4e00-\u9fffA-Za-z0-9]{1,10})?"
)
_TRANS_VERB = re.compile(
    r"(?:改喝|改吃|改听|改看|改用|改去|改为|改成|换成|换到|转为|搬到|搬去|现居|只喝|只吃|只用|只听)"
    r"(?:了)?([\u4e00-\u9fffA-Za-z0-9]{1,10})?"
)
_POS_VERB = re.compile(
    r"(?:喜欢喝|喜欢吃|喜欢听|喜欢看|喜欢用|喜欢去|喜欢|爱喝|爱吃|爱听|爱看|偏好|偏爱|习惯喝|习惯吃|习惯用|习惯"
    r"|常喝|常吃|常去|常用|迷上|迷|热爱|每日饮用|每天喝|每天必|能吃|能喝|住在|定居)"
    r"(?:了)?([\u4e00-\u9fffA-Za-z0-9]{1,10})?"
)
_TARGET_TRIM = re.compile(r"(?:了|啦|呀|啊|呢|吧|的习惯|之类的|这种|那种|那些|这些|的)$")
_CJK = re.compile(r"[\u4e00-\u9fff]+")
_ALNUM = re.compile(r"[a-zA-Z0-9_]{2,}")


def _key(text):
    return re.sub(r"\s+", "", text).rstrip("。.!！")


def _simple_terms(text):
    out = set()
    low = str(text or "").lower()
    for run in _CJK.findall(low):
        if len(run) == 1:
            out.add(run)
        else:
            for i in range(len(run) - 1):
                out.add(run[i:i + 2])
    for word in _ALNUM.findall(low):
        out.add(word)
    return out


def _classify(line):
    text = re.sub(r"^[-*•]\s*", "", line.strip())
    tag = _TAG.match(text)
    if tag:
        kind = {"事实": "facts", "近期": "recent", "事件": "events", "约定": "events", "待办": "events"}[tag[1]]
        return kind, text[tag.end():].strip()
    # 无标签的旧摘要按整行迁移。尽量少把临时话题升级成长期事实。
    if re.search(r"约定|约好|约了|承诺|见面|截止|生日|重要事件|待办|提醒", text):
        return "events", text
    if re.match(r"称呼|关系|长期|偏好|习惯|忌口|雷区|共同梗|(?:对方|我)?(?:喜欢|不喜欢)", text):
        return "facts", text
    return "recent", text


def _classify_with_tag(line):
    text = re.sub(r"^[-*•]\s*", "", line.strip())
    tag = _TAG.match(text)
    tag_name = tag[1] if tag else ""
    group, cleaned = _classify(line)
    return group, cleaned, tag_name


def _deadline(text):
    # 仅识别明确的年月日。避免把录入时间当成约定时间，或给「下周」猜年份。
    matches = _DATE.findall(text)
    if len(matches) == 1:
        try:
            return date(*map(int, matches[0])).isoformat()
        except ValueError:
            pass
    return None


def parse_until(value):
    """解析并校验有效期/日期，支持留空清除或 YYYY-MM-DD（兼容 / . 年月日）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("有效期格式需为 YYYY-MM-DD")
    raw = value.strip()
    if not raw:
        return None
    m = re.fullmatch(r"(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})[日号]?", raw)
    if not m:
        raise ValueError("有效期格式需为 YYYY-MM-DD")
    try:
        return date(*map(int, m.groups())).isoformat()
    except ValueError as exc:
        raise ValueError("有效期日期无效") from exc


def _clean_text(text):
    if not isinstance(text, str):
        raise ValueError("记忆内容格式错误")
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        raise ValueError("记忆内容不能为空")
    if len(cleaned) > MAX_ITEM_CHARS:
        raise ValueError(f"单条记忆不能超过 {MAX_ITEM_CHARS} 字")
    if re.search(r"[\ud800-\udfff]", cleaned):
        raise ValueError("记忆内容包含无效字符")
    return cleaned


def _clean_reason(reason, default=""):
    if reason is None:
        return default
    if not isinstance(reason, str):
        raise ValueError("原因格式错误")
    cleaned = " ".join(reason.split()).strip()
    if len(cleaned) > MAX_REASON_CHARS:
        raise ValueError(f"原因不能超过 {MAX_REASON_CHARS} 字")
    return cleaned or default


def _infer_closed_status(text):
    s = str(text or "")
    if re.search(r"已取消|取消|作废|不见|不去|不开|算了|不约", s):
        return CANCELLED
    if re.search(r"已改期|改期|地点变更|换地点|推迟|延期", s):
        return RESCHEDULED
    if re.search(r"已完成|已履行|已兑现|已见面", s):
        return COMPLETED
    if re.search(r"已删除|删除", s):
        return DELETED
    if re.search(r"已过期|过期", s):
        return EXPIRED
    if re.search(r"已失效|已更正|手动更正|更正|冲突|已更新|已替换", s):
        return SUPERSEDED
    return ENDED


def item_status(item, today=None):
    """返回与 #15 共用的规范状态码。"""
    status = item.get("status")
    if status in INACTIVE_STATUSES:
        return status
    if item.get("closed"):
        return _infer_closed_status(item.get("reason") or item.get("text") or "")
    until = item.get("until")
    if until and until < (today or date.today()).isoformat():
        return EXPIRED
    return ACTIVE


def is_active(item, today=None):
    return item_status(item, today) == ACTIVE


def invalidation_reason(item, today=None):
    status = item_status(item, today)
    if status == ACTIVE:
        return ""
    return str(item.get("reason") or STATUS_LABELS.get(status, "已结束"))


def event_state(item, today=None):
    status = item_status(item, today)
    if status == ACTIVE:
        return "有效"
    if status == EXPIRED:
        return "已过期"
    return "已结束"


def infer_event_kind(item):
    """区分重要事件（event）与待办/约定（todo）。"""
    if isinstance(item, dict):
        kind = item.get("kind")
        if kind in EVENT_KINDS:
            return kind
        text = str(item.get("text") or "")
    else:
        text = str(item or "")
    return "todo" if _TODO_CUE.search(text) else "event"


def is_unconfirmed_proposal(text):
    """识别未确认的提议或待定邀约，避免误写入有效约定或覆盖已确认约定。"""
    s = str(text or "").strip()
    if not s or _DEFINITE_CONFIRM.search(s):
        return False
    return bool(_UNCONFIRMED_PROPOSAL.search(s))


def is_tentative_fact(text):
    """识别证据不足、试探性或偶发性的陈述，不自动覆盖已确认事实。"""
    s = str(text or "").strip()
    if not s:
        return True
    if _DEFINITE_CONFIRM.search(s) and not re.search(r"尚未确认|未确认|待定|暂定|[？?]$", s):
        return False
    return bool(_TENTATIVE_FACT.search(s))


def _norm_time_text(text):
    s = str(text or "")
    s = s.replace("礼拜", "周").replace("星期", "周").replace("周天", "周日")
    s = s.replace("这周", "本周").replace("这礼拜", "本周").replace("明儿", "明天")
    return s


def _parse_cn_hour(raw):
    if raw.isdigit():
        return int(raw) % 24
    if raw in _CN_DIGIT:
        return _CN_DIGIT[raw]
    if raw.startswith("十") and len(raw) == 2 and raw[1] in _CN_DIGIT:
        return 10 + _CN_DIGIT[raw[1]]
    if len(raw) == 2 and raw[0] in _CN_DIGIT and raw[1] == "十":
        return _CN_DIGIT[raw[0]] * 10
    if len(raw) == 3 and raw[1] == "十" and raw[0] in _CN_DIGIT and raw[2] in _CN_DIGIT:
        return _CN_DIGIT[raw[0]] * 10 + _CN_DIGIT[raw[2]]
    return None


def _extract_event_slots(text):
    s = _norm_time_text(text)
    dates = set()
    for y, m, d in _DATE.findall(s):
        try:
            dates.add(date(int(y), int(m), int(d)).isoformat())
        except ValueError:
            pass
    for m, d in _MD_DATE.findall(s):
        dates.add(f"{int(m):02d}-{int(d):02d}")

    specific_days, coarse_days = set(), set()
    for prefix, wd in _WEEKDAY_RE.findall(s):
        day = "周" + ("日" if wd == "天" else wd)
        specific_days.add((prefix or "") + day)
        specific_days.add(day)
        if day in ("周六", "周日"):
            coarse_days.add("周末")
    for rel in _REL_DAY_RE.findall(s):
        if "周末" in rel:
            coarse_days.add("周末")
        else:
            specific_days.add(rel.replace("今晚", "今天").replace("明早", "明天").replace("明晚", "明天"))

    periods = {name for name, pat in _PERIOD_PATTERNS if pat.search(s)}
    hours = set()
    for h1, m1, h2, tail in _HOUR_RE.findall(s):
        if h1:
            hr = int(h1)
            hours.add(f"{hr % 12 or 12}:{m1}")
        elif h2:
            hr = _parse_cn_hour(h2)
            if hr is not None:
                suffix = "30" if tail == "半" else "00"
                hours.add(f"{hr % 12 or 12}:{suffix}")

    places = set()
    for canonical, pat in _PLACE_ALIASES:
        if pat.search(s):
            places.add(canonical)
    for m in _ROOM_RE.findall(s):
        places.add(re.sub(r"\s+", "", m).lower())
    for raw in _PLACE_PREP.findall(s):
        cand = raw.strip("的 ")
        if len(cand) >= 2 and not _PLACE_STOP.match(cand):
            places.add(cand)

    activities = {name for name, pat in _ACTIVITY_GROUPS if pat.search(s)}
    return {
        "dates": dates,
        "days": specific_days,
        "coarse_days": coarse_days,
        "periods": periods,
        "hours": hours,
        "places": places,
        "activities": activities,
    }


def _places_match(a, b):
    if not a or not b:
        return False
    if a & b:
        return True
    return any(x in y or y in x for x in a for y in b if min(len(x), len(y)) >= 2)


def _time_relation(sa, sb):
    """返回 (same_or_compatible, changed)。"""
    has_a = bool(sa["dates"] or sa["days"] or sa["coarse_days"] or sa["periods"] or sa["hours"])
    has_b = bool(sb["dates"] or sb["days"] or sb["coarse_days"] or sb["periods"] or sb["hours"])
    if not has_a or not has_b:
        return False, False
    changed = False
    matched = False
    if sa["dates"] and sb["dates"]:
        if sa["dates"] & sb["dates"]:
            matched = True
        else:
            changed = True
    # 对比具体星期/相对日（忽略前导 本周/下周 仅在均无前缀或一致时）
    bare_a = {d[-2:] for d in sa["days"] if len(d) >= 2}
    bare_b = {d[-2:] for d in sb["days"] if len(d) >= 2}
    pref_a = {d for d in sa["days"] if d.startswith(("本周", "下周"))}
    pref_b = {d for d in sb["days"] if d.startswith(("本周", "下周"))}
    if pref_a and pref_b and not (pref_a & pref_b):
        changed = True
    elif bare_a and bare_b:
        if bare_a & bare_b:
            matched = True
        else:
            changed = True
    elif (sa["coarse_days"] and sb["coarse_days"]) and (sa["coarse_days"] & sb["coarse_days"]):
        matched = True
    if sa["periods"] and sb["periods"]:
        if sa["periods"] & sb["periods"]:
            matched = True
        else:
            changed = True
    if sa["hours"] and sb["hours"]:
        if sa["hours"] & sb["hours"]:
            matched = True
        else:
            changed = True
    return matched and not changed, changed


def _activities_compatible(sa, sb):
    a, b = sa["activities"], sb["activities"]
    if not a or not b:
        return False
    if a & b:
        return True
    # 「见面/碰头」可以与具体见面内容（如还书、看展、吃饭）兼容
    return "meet" in a or "meet" in b


def _detect_subject(text, speaker=None):
    s = str(text or "").strip()
    if re.search(r"^(?:双方|我们)", s):
        return "both"
    if re.search(r"^(?:对方|TA|他|她)", s):
        return "her"
    if re.search(r"^我(?!们)", s):
        return "her" if speaker == "her" else "me"
    if speaker == "me":
        return "me"
    return "her"


def _parse_clauses(text, speaker=None):
    """把一条事实或消息拆成若干结构化立场子句。忽略「以前/原来」描述的旧立场。"""
    s = str(text or "").strip()
    subject = _detect_subject(s, speaker)
    clauses = []
    for part in re.split(r"[，,；;。！!]+", s):
        part = part.strip()
        if not part or _PAST_CLAUSE.match(part):
            continue
        concepts, domains = set(), set()
        for cid, dom, pat in _CONCEPTS:
            if pat.search(part):
                concepts.add(cid)
                domains.add(dom)
        # 若同时命中具体茶类与泛称茶，保留具体类，泛称通过 _PARENT_CONCEPT 关联
        if "tea" in concepts and any(c in _PARENT_CONCEPT for c in concepts):
            concepts.discard("tea")
        if _RESIDENCE_RE.search(part):
            domains.add("residence")

        neg_m = _NEG_VERB.search(part)
        trans_m = _TRANS_VERB.search(part)
        pos_m = _POS_VERB.search(part)
        transition = bool(trans_m or _RESIDENCE_TRANSITION.search(part)
                          or re.search(r"不再|戒掉|戒了|改喝|改吃|改为|改成|换成|换到|只喝|只吃|现在不|已经不", part))
        if neg_m and (not pos_m or neg_m.start() <= pos_m.start()):
            polarity = -1
            raw_target = neg_m.group(1) or ""
        elif trans_m:
            polarity = 1
            raw_target = trans_m.group(1) or ""
        elif pos_m:
            polarity = 1
            raw_target = pos_m.group(1) or ""
        elif concepts & {"mild", "sugar_free"}:
            polarity = 1
            raw_target = ""
        else:
            polarity = 0
            raw_target = ""

        target = _TARGET_TRIM.sub("", raw_target.strip())
        if len(target) < 2 and target not in ("辣", "甜", "茶", "酒", "肉", "素"):
            target = ""
        if polarity or concepts or "residence" in domains or target:
            clauses.append({
                "subject": subject,
                "polarity": polarity,
                "transition": transition,
                "concepts": concepts,
                "domains": domains,
                "target": target,
                "text": part,
            })
    return clauses


def _subjects_compatible(a, b):
    if a == b:
        return True
    return "both" in (a, b)


def _targets_match(ta, tb):
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    if min(len(ta), len(tb)) >= 2 and (ta in tb or tb in ta):
        return True
    return bool(_simple_terms(ta) & _simple_terms(tb))


def _concepts_same_or_parent(ca, cb):
    if ca & cb:
        return True
    pa = {_PARENT_CONCEPT.get(c, c) for c in ca}
    pb = {_PARENT_CONCEPT.get(c, c) for c in cb}
    # 仅在其中一方是父类（如 tea）且另一方是其子类（如 black_tea）时视为覆盖关系
    return bool((ca & pb) or (cb & pa))


def _facts_conflict(old_text, new_text, *, old_speaker=None, new_speaker=None, allow_tentative=False):
    """判断 new_text 是否明确推翻/更新 old_text。证据不足或对象不同时返回 False。"""
    if not allow_tentative and is_tentative_fact(new_text):
        return False
    old_clauses = _parse_clauses(old_text, old_speaker)
    new_clauses = _parse_clauses(new_text, new_speaker)
    if not old_clauses or not new_clauses:
        return False
    for oc in old_clauses:
        for nc in new_clauses:
            if not _subjects_compatible(oc["subject"], nc["subject"]):
                continue
            # 1) 同一概念（或父子概念）极性反转
            if oc["polarity"] and nc["polarity"] and oc["polarity"] != nc["polarity"]:
                if oc["concepts"] and nc["concepts"] and _concepts_same_or_parent(oc["concepts"], nc["concepts"]):
                    return True
                if _targets_match(oc["target"], nc["target"]):
                    return True
            # 2) 反义轴反转（如 吃辣↔清淡、早起↔熬夜、含糖↔无糖、远程↔坐班）
            if oc["polarity"] >= 0 and nc["polarity"] >= 0:
                for ca in oc["concepts"]:
                    for cb in nc["concepts"]:
                        if frozenset((ca, cb)) in _ANTONYMS:
                            return True
            # 3) 互斥域上的明确切换（如 喜欢红茶 → 改喝绿茶/温水；住在海边 → 搬去市中心）
            shared_exclusive = (oc["domains"] & nc["domains"]) & _EXCLUSIVE_DOMAINS
            if shared_exclusive and nc["transition"] and oc["polarity"] >= 0 and nc["polarity"] >= 0:
                # 若只是重复完全相同的概念则不是冲突
                if "residence" in shared_exclusive:
                    if not _targets_match(oc["target"], nc["target"]):
                        return True
                elif not (oc["concepts"] and nc["concepts"] and oc["concepts"] == nc["concepts"]):
                    return True
    return False


def _events_same_target(old_text, new_text):
    """判断一条取消/完成声明是否指向某个既有事件。"""
    if _identity("events", old_text) == _identity("events", new_text):
        return True
    sa, sb = _extract_event_slots(old_text), _extract_event_slots(new_text)
    time_same, time_changed = _time_relation(sa, sb)
    place_same = _places_match(sa["places"], sb["places"])
    act_compat = _activities_compatible(sa, sb)
    if time_changed:
        return False
    if sa["places"] and sb["places"] and not place_same:
        return False
    if place_same and (act_compat or time_same or not sb["activities"]):
        return True
    if time_same and act_compat:
        return True
    if sa["dates"] and sb["dates"] and (sa["dates"] & sb["dates"]):
        return True
    # 明确提及核心词（如 借书/看展/交报告）且时间不冲突
    core_overlap = len(_simple_terms(old_text) & _simple_terms(new_text))
    if core_overlap >= 2 and (act_compat or place_same or time_same):
        return True
    return False


def _event_update_reason(old_text, new_text, *, same_batch=False, batch_text=""):
    """判断新确认事件是否覆盖旧有效事件；返回失效原因（地点变更 / 已改期）或空串。"""
    if is_unconfirmed_proposal(new_text):
        return ""
    if _identity("events", old_text) == _identity("events", new_text):
        return ""
    sa, sb = _extract_event_slots(old_text), _extract_event_slots(new_text)
    time_same, time_changed = _time_relation(sa, sb)
    place_same = _places_match(sa["places"], sb["places"])
    act_compat = _activities_compatible(sa, sb)
    explicit_place = bool(_PLACE_CHANGE_RE.search(new_text) or _PLACE_CHANGE_RE.search(batch_text))
    explicit_resched = bool(_RESCHED_RE.search(new_text) or _RESCHED_RE.search(batch_text))

    # 只换地点：时间一致，地点不同，且活动兼容（或有明确改地点措辞）
    if time_same and sa["places"] and sb["places"] and not place_same:
        if act_compat or explicit_place:
            return "地点变更"
    if explicit_place and time_same and sb["places"] and not place_same and (act_compat or not sa["places"]):
        return "地点变更"

    # 改期或时间细化（如「周末下午」推迟/细化为「周日下午四点」）：时间变化或显式改期且新时间更具体
    time_refined = (time_same and not same_batch and place_same and act_compat
                    and (bool(sb["days"] - sa["days"]) or bool(sb["hours"] - sa["hours"])
                         or bool(sb["dates"] - sa["dates"])))
    if time_changed or (explicit_resched and (time_refined or (place_same and act_compat))) or time_refined:
        # 同一批摘要中出现两个不同日期的独立事项（如 03-08 与 03-10 交报告），无明确改期词不自动合并
        if same_batch and not _RESCHED_RE.search(new_text):
            return ""
        if place_same and (act_compat or explicit_resched):
            return "已改期"
        if explicit_resched and (act_compat or place_same or len(_simple_terms(old_text) & _simple_terms(new_text)) >= 2):
            return "已改期"
        # 跨批次同特定活动（非泛化 meet），且有明确新时间
        specific_shared = (sa["activities"] & sb["activities"]) - {"meet"}
        if not same_batch and specific_shared and (place_same or not (sa["places"] and sb["places"])):
            return "已改期"
    return ""


def _semantic_related(text_a, text_b, terms):
    """基于关键词、概念或事件槽位判断两条文本是否谈论同一主题（支持完全换词）。"""
    if terms(text_a) & terms(text_b):
        return True
    sa, sb = _extract_event_slots(text_a), _extract_event_slots(text_b)
    time_same, time_changed = _time_relation(sa, sb)
    if _places_match(sa["places"], sb["places"]) and not time_changed:
        return True
    if time_same and _activities_compatible(sa, sb):
        return True
    if (sa["activities"] & sb["activities"]) - {"meet"}:
        return True
    ca = _parse_clauses(text_a)
    cb = _parse_clauses(text_b)
    concepts_a = {c for row in ca for c in row["concepts"]}
    concepts_b = {c for row in cb for c in row["concepts"]}
    if concepts_a and concepts_b:
        if _concepts_same_or_parent(concepts_a, concepts_b):
            return True
        for x in concepts_a:
            for y in concepts_b:
                if frozenset((x, y)) in _ANTONYMS:
                    return True
    dom_a = {d for row in ca for d in row["domains"]} & _EXCLUSIVE_DOMAINS
    dom_b = {d for row in cb for d in row["domains"]} & _EXCLUSIVE_DOMAINS
    if dom_a & dom_b and any(r["transition"] for r in ca + cb):
        return True
    return False


def _locate_evidence(group, text, batch_msgs, terms):
    """在批次消息中定位与改写摘要对应的具体原文编号，保留同批无关消息。"""
    if not batch_msgs:
        return []
    scored = []
    text_terms = terms(text)
    slots = _extract_event_slots(text) if group == "events" else None
    clauses = _parse_clauses(text) if group == "facts" else None
    f_concepts = {c for cl in (clauses or []) for c in cl["concepts"]}
    f_domains = {d for cl in (clauses or []) for d in cl["domains"]} & _EXCLUSIVE_DOMAINS
    f_targets = [cl["target"] for cl in (clauses or []) if cl["target"]]

    for m in batch_msgs:
        raw = str(m.get("text") or "")
        mid = m["id"]
        score = 0
        overlap = len(text_terms & terms(raw))
        score += overlap * 3
        if group == "events" and slots is not None:
            ms = _extract_event_slots(raw)
            time_same, _ = _time_relation(slots, ms)
            if time_same:
                score += 4
            if _places_match(slots["places"], ms["places"]):
                score += 5
            if _activities_compatible(slots, ms):
                score += 4
            if slots["dates"] and ms["dates"] and (slots["dates"] & ms["dates"]):
                score += 5
        elif group == "facts":
            mc = _parse_clauses(raw, speaker=m.get("who"))
            m_concepts = {c for cl in mc for c in cl["concepts"]}
            m_domains = {d for cl in mc for d in cl["domains"]} & _EXCLUSIVE_DOMAINS
            m_targets = [cl["target"] for cl in mc if cl["target"]]
            if f_concepts and m_concepts and _concepts_same_or_parent(f_concepts, m_concepts):
                score += 5
            if any(frozenset((x, y)) in _ANTONYMS for x in f_concepts for y in m_concepts):
                score += 4
            if f_domains and m_domains and (f_domains & m_domains):
                score += 3
            if any(_targets_match(a, b) for a in f_targets for b in m_targets):
                score += 4
        if score >= 3:
            scored.append((score, mid))
    if not scored:
        return []
    best = max(s for s, _ in scored)
    return sorted({mid for s, mid in scored if s >= max(3, best - 3)})


def _covered(summary, messages):
    if summary.get("included_ids"):
        return set(summary["included_ids"])
    through = int(summary.get("through_id") or 0)
    return {m["id"] for m in messages if m["id"] <= through}


def _identity(group, text):
    if group == "events":
        return _key(_ENDED.sub("", text)).strip("：:，,（）()")
    return _key(text)


def _trim_group(records, limit, today=None):
    if len(records) <= limit:
        return records
    indexed = list(enumerate(records))
    indexed.sort(key=lambda pair: (is_active(pair[1], today), pair[0]))
    kept = sorted(indexed[-limit:], key=lambda pair: pair[0])
    return [row for _, row in kept]


def _mark_closed(record, status, reason, closing_ids=()):
    record["closed"] = True
    record["status"] = status
    if reason:
        record["reason"] = reason
    if closing_ids:
        existing = list(record.get("closed_by") or [])
        record["closed_by"] = sorted(set(existing + list(closing_ids)))


def _record_refs(record):
    refs = list(record.get("superseded") or [])
    if record.get("source") == "quote":
        refs.extend(record.get("source_ids") or [])
    elif record.get("evidence_ids"):
        refs.extend(record["evidence_ids"])
    elif len(record.get("source_ids") or []) == 1:
        refs.extend(record["source_ids"])
    return sorted(set(refs))


def _scan_in_batch_tombstones(covered_msgs, groups, terms):
    """单批重建或模型漏报时，从已覆盖原文的时间顺序里补记明确取消或反转的失效记录。
    仅在存在明确取消/反转证据且无后续重新确认时触发，证据不足绝不覆盖。"""
    active_events = [r for r in groups["events"].values() if is_active(r)]
    active_facts = [r for r in groups["facts"].values() if is_active(r)]
    active_ev_max = max((max(r.get("evidence_ids") or r.get("source_ids") or [0]) for r in active_events), default=0)

    for idx, msg in enumerate(covered_msgs):
        text = str(msg.get("text") or "").strip()
        mid = msg["id"]
        if not text:
            continue
        # 1) 明确取消早先约定的消息
        if _CANCEL_RE.search(text) and not is_tentative_fact(text):
            # 找到此前最近的约定原句
            candidates = []
            for prev in covered_msgs[:idx]:
                ptext = str(prev.get("text") or "").strip()
                if not ptext or _CANCEL_RE.search(ptext) or is_unconfirmed_proposal(ptext):
                    continue
                if _EVENT_CUE.search(ptext) and (
                    _events_same_target(ptext, text)
                    or _semantic_related(ptext, text, terms)
                    or (len(text) <= 8 and not _extract_event_slots(text)["places"])
                ):
                    candidates.append(prev)
            if not candidates:
                continue
            target_prev = candidates[-1]
            # 若取消之后又有明确的重新确认，不生成失效墓碑
            reconfirmed = any(
                not _CANCEL_RE.search(str(later.get("text") or ""))
                and not is_unconfirmed_proposal(str(later.get("text") or ""))
                and (_DEFINITE_CONFIRM.search(str(later.get("text") or "")) or _EVENT_CUE.search(str(later.get("text") or "")))
                and (_events_same_target(target_prev["text"], later["text"]) or _semantic_related(target_prev["text"], later["text"], terms))
                for later in covered_msgs[idx + 1:]
            )
            if reconfirmed:
                continue
            # 若对应活跃事件已经被更新到取消之后，不误伤
            matched_active = [r for r in active_events if _events_same_target(r["text"], target_prev["text"])]
            if matched_active and active_ev_max > mid:
                continue
            key = _identity("events", target_prev["text"])
            if key and key not in groups["events"]:
                tomb = {
                    "text": target_prev["text"],
                    "source_ids": [target_prev["id"]],
                    "source": "quote",
                    "closed": True,
                    "status": CANCELLED,
                    "reason": "已取消",
                    "until": _deadline(target_prev["text"]),
                    "closed_by": [mid],
                }
                groups["events"][key] = tomb

        # 2) 明确反转早先偏好的消息（仅在同批已有对应反转表达且无后续复原时）
        if not is_tentative_fact(text) and _parse_clauses(text, msg.get("who")):
            for prev in covered_msgs[:idx]:
                ptext = str(prev.get("text") or "").strip()
                if not ptext or is_tentative_fact(ptext):
                    continue
                if _facts_conflict(ptext, text, old_speaker=prev.get("who"), new_speaker=msg.get("who")):
                    # 检查是否被更晚的消息复原
                    restored = any(
                        not is_tentative_fact(str(later.get("text") or ""))
                        and _facts_conflict(text, str(later.get("text") or ""),
                                            old_speaker=msg.get("who"), new_speaker=later.get("who"))
                        for later in covered_msgs[idx + 1:]
                    )
                    if restored:
                        continue
                    # 如果 active_facts 里已经有旧事实本身（未被新事实推翻），不越权覆盖
                    if any(_key(r["text"]) == _key(ptext) for r in active_facts):
                        continue
                    key = _identity("facts", ptext)
                    if key and key not in groups["facts"]:
                        groups["facts"][key] = {
                            "text": ptext,
                            "source_ids": [prev["id"]],
                            "source": "quote",
                            "closed": True,
                            "status": SUPERSEDED,
                            "reason": "偏好冲突",
                            "closed_by": [mid],
                        }


def _build(summary, messages, previous=None, removed=(), *, auto_retired=None):
    previous = previous or {}
    covered = _covered(summary, messages)
    added = covered - _covered(previous, messages)
    old = read(previous, messages) if previous and (added or not covered) else {}
    covered_msgs = [m for m in messages if m["id"] in covered]
    added_msgs = [m for m in messages if m["id"] in added] if added else covered_msgs
    batch_text = " ".join(str(m.get("text") or "") for m in added_msgs)
    originals = {m["id"]: _key(m["text"]) for m in covered_msgs}
    groups = {group: {} for group in LIMITS}
    old_topics = {_key(row["text"]): row for row in old.get("recent", [])}
    retired = {_key(_classify(line)[1]) for line in removed}
    closing_ids = sorted(added) if added else []

    for group in ("facts", "events"):
        for entry in old.get(group, []):
            record = dict(entry)
            if _key(record["text"]) in retired and is_active(record):
                if group == "events":
                    st = _infer_closed_status(batch_text) if batch_text else CANCELLED
                    if st == ENDED:
                        st = CANCELLED
                    reason = STATUS_LABELS.get(st, "已取消")
                else:
                    st, reason = SUPERSEDED, "已更新"
                _mark_closed(record, st, reason, closing_ids)
            groups[group][_identity(group, record["text"])] = record

    # 旧版未标注的事实也可能被分到近期层。明确纠正后保留失效来源，防止检索回流。
    for key in retired & old_topics.keys():
        entry = dict(old_topics[key])
        _mark_closed(entry, SUPERSEDED, "已更新", closing_ids)
        groups["facts"].setdefault(key, entry)

    old_keys = {g: set(groups[g].keys()) for g in ("facts", "events")}
    new_records = {"facts": [], "events": []}

    for line in summary["text"].splitlines():
        group, text, tag_name = _classify_with_tag(line)
        # 未确认提议不得作为有效约定写入 events
        if group == "events" and not _ENDED.search(text) and is_unconfirmed_proposal(text):
            group = "recent"
        key = _identity(group, text)
        if not key:
            continue
        bucket = groups[group]
        prior = bucket.pop(key, None)
        if group == "recent" and prior is None:
            prior = old_topics.get(key)
        match = _key(text)
        ids = [n for n, raw in originals.items() if match == raw or (len(match) >= 4 and match in raw)]
        record = {"text": text, "source_ids": ids, "source": "quote"}
        if prior and prior.get("source") == "manual" and _key(prior["text"]) == match and is_active(prior):
            record.update(source_ids=list(prior["source_ids"]), source="manual")
        elif not ids:
            if prior and _key(prior["text"]) == match:
                record.update(source_ids=prior["source_ids"], source=prior["source"])
                if prior.get("evidence_ids"):
                    record["evidence_ids"] = list(prior["evidence_ids"])
            else:
                # 改写后的摘要无法定位到单条原文。仅标明这次合并的输入范围，并附带证据消息编号。
                batch_ids = sorted(added or covered)
                record.update(source_ids=batch_ids, source="batch")
                scope_msgs = [m for m in covered_msgs if m["id"] in set(batch_ids)]
                ev_ids = _locate_evidence(group, text, scope_msgs, _simple_terms)
                if ev_ids:
                    record["evidence_ids"] = ev_ids
        if group == "events":
            record["kind"] = "todo" if tag_name in ("约定", "待办") else infer_event_kind(text)
            ended = bool(_ENDED.search(text) or _CANCEL_RE.search(text) or _COMPLETE_RE.search(text))
            status = _infer_closed_status(text) if ended else ACTIVE
            if ended and status == ENDED and _CANCEL_RE.search(text):
                status = CANCELLED
            record.update(closed=ended, status=status, until=_deadline(text))
            if ended:
                record["reason"] = STATUS_LABELS.get(status, "已结束")
                if closing_ids:
                    record["closed_by"] = list(closing_ids)
            if record["closed"] and prior:
                hidden = prior.get("superseded", []) + _record_refs(prior)
                record["superseded"] = sorted(set(hidden))
                if prior["source"] == "batch":
                    record.update(source="batch", source_ids=sorted(set(prior["source_ids"] + record["source_ids"])))
                    ev = sorted(set(prior.get("evidence_ids", []) + record.get("evidence_ids", [])))
                    if ev:
                        record["evidence_ids"] = ev
        elif group == "facts":
            record["status"] = ACTIVE
            if prior and prior.get("closed"):
                # 若新摘要重新写回有效事实，恢复为有效并保留前序来源
                record["closed"] = False
        if prior and _key(prior["text"]) == match and not record.get("closed"):
            if not is_active(prior) and not (set(ids) & added):
                # A repeated summary line alone cannot reopen a discarded item.
                record = dict(prior)
                if auto_retired is not None:
                    auto_retired.add(match)
            elif is_active(prior):
                for attr in ("until", "updated_at", "kind"):
                    if attr in prior:
                        record[attr] = prior[attr]
        bucket[key] = record
        if group in new_records:
            new_records[group].append((key, record, prior is None))

    # --- 自动冲突与失效对账（覆盖遗漏失效编号、完全改写和摘要重建）---
    # 1) 事件对账：新关闭事件关闭旧活跃事件；新确认事件按改期/换地点关闭旧活跃事件
    for new_key, new_rec, is_fresh in new_records["events"]:
        if not is_fresh:
            continue
        if new_rec.get("closed"):
            for old_key, old_rec in list(groups["events"].items()):
                if old_key == new_key or not is_active(old_rec):
                    continue
                if _events_same_target(old_rec["text"], new_rec["text"]) or (
                    len([r for r in groups["events"].values() if is_active(r)]) == 1
                    and _CANCEL_RE.search(new_rec["text"])
                ):
                    st = item_status(new_rec)
                    reason = invalidation_reason(new_rec) or "已取消"
                    _mark_closed(old_rec, st, reason, closing_ids or new_rec.get("source_ids", []))
                    new_rec["superseded"] = sorted(set(new_rec.get("superseded", []) + _record_refs(old_rec)))
                    if auto_retired is not None:
                        auto_retired.add(_key(old_rec["text"]))
        else:
            for old_key, old_rec in list(groups["events"].items()):
                if old_key == new_key or not is_active(old_rec):
                    continue
                same_batch = old_key not in old_keys["events"]
                reason = _event_update_reason(old_rec["text"], new_rec["text"],
                                              same_batch=same_batch, batch_text=batch_text)
                if reason:
                    _mark_closed(old_rec, RESCHEDULED, reason, closing_ids or new_rec.get("source_ids", []))
                    new_rec["superseded"] = sorted(set(new_rec.get("superseded", []) + _record_refs(old_rec)))
                    if auto_retired is not None:
                        auto_retired.add(_key(old_rec["text"]))

    # 2) 原文明确取消但模型遗漏 resolved 且未写取消事件时，关闭匹配的旧活跃事件
    if added and added_msgs:
        for msg in added_msgs:
            mtext = str(msg.get("text") or "").strip()
            if not _CANCEL_RE.search(mtext) or is_tentative_fact(mtext):
                continue
            active_old = [(k, r) for k, r in groups["events"].items()
                          if k in old_keys["events"] and is_active(r)]
            for old_key, old_rec in active_old:
                if _events_same_target(old_rec["text"], mtext) or (
                    len(active_old) == 1 and len(mtext) <= 12
                ):
                    # 若同批后续消息重新确认，则不取消
                    later_msgs = [m for m in added_msgs if m["id"] > msg["id"]]
                    if any(
                        not _CANCEL_RE.search(str(lm.get("text") or ""))
                        and not is_unconfirmed_proposal(str(lm.get("text") or ""))
                        and _events_same_target(old_rec["text"], str(lm.get("text") or ""))
                        for lm in later_msgs
                    ):
                        continue
                    _mark_closed(old_rec, CANCELLED, "已取消", [msg["id"]])
                    if auto_retired is not None:
                        auto_retired.add(_key(old_rec["text"]))

    # 3) 事实对账：新确认偏好/互斥属性自动推翻旧冲突事实（证据不足时不覆盖）
    for new_key, new_rec, is_fresh in new_records["facts"]:
        if not is_fresh or not is_active(new_rec):
            continue
        for old_key, old_rec in list(groups["facts"].items()):
            if old_key == new_key or not is_active(old_rec):
                continue
            if _facts_conflict(old_rec["text"], new_rec["text"]):
                reason = "偏好冲突" if not (_RESIDENCE_RE.search(old_rec["text"]) and _RESIDENCE_RE.search(new_rec["text"])) else "已更新"
                _mark_closed(old_rec, SUPERSEDED, reason, closing_ids or new_rec.get("source_ids", []))
                new_rec["superseded"] = sorted(set(new_rec.get("superseded", []) + _record_refs(old_rec)))
                if auto_retired is not None:
                    auto_retired.add(_key(old_rec["text"]))

    # 4) 单批全量重建或同批同意后取消/反转：从已覆盖原文补齐墓碑记录
    if covered_msgs and not previous:
        _scan_in_batch_tombstones(covered_msgs, groups, _simple_terms)

    result = {"version": VERSION}
    for group, limit in LIMITS.items():
        records = list(groups[group].values())
        if group in ("facts", "events"):
            records.sort(key=lambda r: is_active(r))
        result[group] = records[-limit:]
    return result


def read(summary, messages):
    """旧存档按需投影。未知版本、损坏的扩展或转换失败时由调用方使用原摘要。"""
    if "layers" not in summary:
        return _build(summary, messages) if summary.get("text") else {}
    layers = summary["layers"]
    if not isinstance(layers, dict) or layers.get("version") != VERSION:
        raise ValueError("未知记忆分层版本")
    for group in LIMITS:
        if not isinstance(layers.get(group), list):
            raise ValueError("未找到记忆分层")
        for row in layers[group]:
            if (not isinstance(row, dict) or not isinstance(row.get("text"), str)
                    or row.get("source") not in ("quote", "batch", "manual")
                    or not isinstance(row.get("source_ids"), list)
                    or not isinstance(row.get("superseded", []), list)
                    or not isinstance(row.get("evidence_ids", []), list)
                    or not isinstance(row.get("closed_by", []), list)
                    or not all(type(n) is int for n in row["source_ids"]
                               + row.get("superseded", [])
                               + row.get("evidence_ids", [])
                               + row.get("closed_by", []))
                    or (row.get("until") is not None and not isinstance(row["until"], str))
                    or (row.get("status") is not None and row["status"] not in VALID_STATUSES)
                    or (row.get("reason") is not None and not isinstance(row["reason"], str))
                    or (row.get("kind") is not None and row["kind"] not in EVENT_KINDS)
                    or (row.get("updated_at") is not None and not isinstance(row["updated_at"], str))):
                raise ValueError("记忆条目格式错误")
    return layers


def ensure_layers(data):
    """返回可编辑的分层字典；旧存档在首次编辑时按需迁移到 layers。"""
    summary = data.setdefault("summary", {})
    messages = data.get("messages") or []
    existing = read(summary, messages)
    if not existing:
        layers = {"version": VERSION, "facts": [], "events": [], "recent": []}
    else:
        layers = {
            "version": VERSION,
            "facts": [dict(row) for row in existing.get("facts", [])],
            "events": [dict(row) for row in existing.get("events", [])],
            "recent": [dict(row) for row in existing.get("recent", [])],
        }
    summary["layers"] = layers
    if not summary.get("included_ids") and summary.get("through_id"):
        summary["included_ids"] = sorted(_covered(summary, messages))
    return layers


def render_summary_text(layers, *, max_chars=_SUMMARY_BUDGET, today=None):
    """从当前有效分层同步旧版展示摘要，保证重启和后续增量摘要一致。"""
    open_events, active_facts, active_recent = [], [], []
    for row in layers.get("events", []):
        if is_active(row, today):
            prefix = "- [约定] " if infer_event_kind(row) == "todo" else "- [事件] "
            open_events.append(prefix + row["text"])
    for row in layers.get("facts", []):
        if is_active(row, today):
            active_facts.append("- [事实] " + row["text"])
    for row in layers.get("recent", []):
        if is_active(row, today):
            active_recent.append("- [近期] " + row["text"])

    chosen = []
    remaining = max(0, int(max_chars))
    for bucket in (open_events, list(reversed(active_facts)), list(reversed(active_recent))):
        picked = []
        for line in bucket:
            cost = len(line) + bool(chosen or picked)
            if cost <= remaining:
                picked.append(line)
                remaining -= cost
        if bucket is not open_events:
            picked.reverse()
        chosen.extend(picked)
    return "\n".join(chosen)


def _sync_summary_text(data, layers, now, today=None):
    summary = data.setdefault("summary", {})
    summary["layers"] = layers
    summary["text"] = render_summary_text(layers, today=today)
    if now:
        summary["updated_at"] = now


def _require_entry(layers, group, index):
    if group not in EDITABLE_GROUPS:
        raise ValueError("不支持编辑该分层")
    rows = layers.get(group, [])
    if type(index) is not int or not (0 <= index < len(rows)):
        raise ValueError("未找到指定记忆条目")
    return rows, rows[index]


def add_entry(data, group, text, *, until=None, kind=None, now="", today=None):
    """手动新增一条长期事实、重要事件或待办。"""
    if group not in EDITABLE_GROUPS:
        raise ValueError("不支持编辑该分层")
    cleaned = _clean_text(text)
    parsed_until = parse_until(until)
    if group == "events" and parsed_until is None:
        parsed_until = _deadline(cleaned)
    if kind is not None and kind not in EVENT_KINDS:
        raise ValueError("事件类型无效")
    layers = ensure_layers(data)
    rows = layers[group]
    key = _identity(group, cleaned)
    if any(is_active(r, today) and _identity(group, r["text"]) == key for r in rows):
        raise ValueError("已存在相同的有效记忆条目")
    record = {
        "text": cleaned,
        "source": "manual",
        "source_ids": [],
        "status": ACTIVE,
        "closed": False,
        "until": parsed_until,
        "reason": "",
        "updated_at": now,
    }
    if group == "events":
        record["kind"] = kind or infer_event_kind(cleaned)
    rows.append(record)
    layers[group] = _trim_group(rows, LIMITS[group], today)
    _sync_summary_text(data, layers, now, today)
    return dict(record)


def edit_entry(data, group, index, *, text=_UNSET, until=_UNSET, kind=_UNSET, reason=None, now="", today=None):
    """手动更正单条事实/事件/待办；改动来自原文或批次的条目时保留旧墓碑防止原文回流。"""
    layers = ensure_layers(data)
    rows, old = _require_entry(layers, group, index)
    if item_status(old, today) == DELETED:
        raise ValueError("已删除条目不可编辑")
    new_text = old["text"] if text is _UNSET else _clean_text(text)
    new_until = old.get("until") if until is _UNSET else parse_until(until)
    if group == "events" and until is _UNSET and text is not _UNSET:
        inferred = _deadline(new_text)
        if inferred is not None:
            new_until = inferred
    if kind is _UNSET:
        new_kind = infer_event_kind(old) if group == "events" else None
    elif kind in EVENT_KINDS:
        new_kind = kind
    else:
        raise ValueError("事件类型无效")

    text_changed = _key(new_text) != _key(old["text"])
    if text_changed:
        new_key = _identity(group, new_text)
        if any(i != index and is_active(r, today) and _identity(group, r["text"]) == new_key
               for i, r in enumerate(rows)):
            raise ValueError("已存在相同的有效记忆条目")
    if text_changed and old.get("source") in ("quote", "batch") and is_active(old, today):
        tombstone = dict(old)
        tombstone["status"] = SUPERSEDED
        tombstone["closed"] = True
        tombstone["reason"] = _clean_reason(reason, "手动更正")
        tombstone["updated_at"] = now
        edited = {
            "text": new_text,
            "source": "manual",
            "source_ids": list(old.get("source_ids", [])),
            "status": ACTIVE,
            "closed": False,
            "until": new_until,
            "reason": "",
            "updated_at": now,
        }
        if group == "events":
            edited["kind"] = new_kind
        rows[index] = tombstone
        rows.append(edited)
        layers[group] = _trim_group(rows, LIMITS[group], today)
        _sync_summary_text(data, layers, now, today)
        return dict(edited)

    old["text"] = new_text
    old["until"] = new_until
    if group == "events":
        old["kind"] = new_kind
    if text_changed:
        old["source"] = "manual"
    if until is not _UNSET:
        if new_until and new_until < (today or date.today()).isoformat():
            old["status"] = EXPIRED
            old["closed"] = False
            if reason is not None:
                old["reason"] = _clean_reason(reason, "已过期")
        elif item_status(old, today) == EXPIRED or old.get("status") == EXPIRED:
            old["status"] = ACTIVE
            old["closed"] = False
            old["reason"] = ""
    old["updated_at"] = now
    _sync_summary_text(data, layers, now, today)
    return dict(old)


def delete_entry(data, group, index, *, reason=None, now="", today=None):
    """软删除单条记忆，保留来源墓碑阻止旧原文在检索时回流，同时可查看失效原因。"""
    layers = ensure_layers(data)
    _rows, row = _require_entry(layers, group, index)
    row["status"] = DELETED
    row["closed"] = True
    row["reason"] = _clean_reason(reason, "已删除")
    row["updated_at"] = now
    _sync_summary_text(data, layers, now, today)
    return dict(row)


def cancel_entry(data, group, index, *, reason=None, now="", today=None):
    """将事件/待办（或事实）标记为已取消并记录原因。"""
    layers = ensure_layers(data)
    _rows, row = _require_entry(layers, group, index)
    if item_status(row, today) == DELETED:
        raise ValueError("已删除条目不可取消")
    row["status"] = CANCELLED
    row["closed"] = True
    row["reason"] = _clean_reason(reason, "已取消")
    row["updated_at"] = now
    _sync_summary_text(data, layers, now, today)
    return dict(row)


def complete_entry(data, index, *, reason=None, now="", today=None):
    """将事件或待办标记为已完成并记录原因。"""
    layers = ensure_layers(data)
    _rows, row = _require_entry(layers, "events", index)
    if item_status(row, today) == DELETED:
        raise ValueError("已删除条目不可标记完成")
    row["status"] = COMPLETED
    row["closed"] = True
    row["reason"] = _clean_reason(reason, "已完成")
    row["updated_at"] = now
    _sync_summary_text(data, layers, now, today)
    return dict(row)


def reschedule_entry(data, index, new_until, *, new_text=None, reason=None, kind=None, now="", today=None):
    """将事件或待办改期：原条目保留为已改期状态，同时新增改期后的有效条目。"""
    parsed_until = parse_until(new_until)
    if not parsed_until:
        raise ValueError("改期必须指定新日期（YYYY-MM-DD）")
    if kind is not None and kind not in EVENT_KINDS:
        raise ValueError("事件类型无效")
    layers = ensure_layers(data)
    rows, old = _require_entry(layers, "events", index)
    old_status = item_status(old, today)
    if old_status not in (ACTIVE, EXPIRED):
        raise ValueError("当前条目已结束，无法改期")
    if new_text is not None and str(new_text).strip():
        updated_text = _clean_text(new_text)
    elif _DATE.search(old["text"]):
        updated_text = _clean_text(_DATE.sub(parsed_until, old["text"], count=1))
    else:
        updated_text = _clean_text(f"{parsed_until} {old['text']}")

    old["status"] = RESCHEDULED
    old["closed"] = True
    old["reason"] = _clean_reason(reason, f"已改期至 {parsed_until}")
    old["updated_at"] = now

    next_entry = {
        "text": updated_text,
        "source": "manual",
        "source_ids": list(old.get("source_ids", [])),
        "status": ACTIVE,
        "closed": False,
        "until": parsed_until,
        "reason": "",
        "kind": kind or infer_event_kind(old),
        "updated_at": now,
    }
    rows.append(next_entry)
    layers["events"] = _trim_group(rows, LIMITS["events"], today)
    _sync_summary_text(data, layers, now, today)
    return dict(next_entry)


def set_expiry(data, group, index, until, *, reason=None, now="", today=None):
    """为单条事实、事件或待办设置或清除有效期（YYYY-MM-DD）。"""
    layers = ensure_layers(data)
    _rows, row = _require_entry(layers, group, index)
    cur_status = item_status(row, today)
    if cur_status in (CANCELLED, RESCHEDULED, COMPLETED, SUPERSEDED, DELETED, ENDED):
        raise ValueError("已失效条目不可修改有效期")
    parsed_until = parse_until(until)
    row["until"] = parsed_until
    if parsed_until and parsed_until < (today or date.today()).isoformat():
        row["status"] = EXPIRED
        row["closed"] = False
        row["reason"] = _clean_reason(reason, "已过期")
    else:
        row["status"] = ACTIVE
        row["closed"] = False
        if row.get("reason") == "已过期" or cur_status == EXPIRED:
            row["reason"] = ""
    row["updated_at"] = now
    _sync_summary_text(data, layers, now, today)
    return dict(row)


def attach(data, previous=None, text=None, removed=(), *, auto_retired=None):
    """只在正常保存时写扩展，不为迁移单独改写文件。"""
    summary = data.get("summary") or {}
    if "layers" in summary:
        return
    messages = data.get("messages") or []
    has_text = bool(summary.get("text") if text is None else str(text).strip())
    covered = _covered(summary, messages)
    if not has_text and not (previous or removed) and not covered:
        return
    try:
        # 分层取完整条目，不从旧版展示字段的字符上限处截取。
        source = summary if text is None else dict(summary, text=str(text))
        built = _build(source, messages, previous, removed, auto_retired=auto_retired)
        if has_text or previous or removed or any(built[g] for g in LIMITS):
            summary["layers"] = built
    except (ValueError, KeyError, TypeError, AttributeError):
        pass  # 派生索引失败不影响原存档写入


def keep_closed(data, previous):
    """整段重建可能直接略过已取消的约定或把旧取消项复活。保留仍有来源的失效记录，不误伤后续重新确认。"""
    if not previous:
        return set()
    summary, messages = data["summary"], data["messages"]
    try:
        old = read(previous, messages)
        layers = read(summary, messages)
    except (ValueError, KeyError, TypeError, AttributeError):
        return set()
    covered = _covered(summary, messages)
    retired_texts = set()
    for group in ("facts", "events"):
        rows = layers.get(group, [])
        present = {_identity(group, r["text"]) for r in rows}
        carry = []
        for r in old.get(group, []):
            if is_active(r):
                continue
            r_refs = set(r["source_ids"] + r.get("superseded", []) + r.get("evidence_ids", []))
            if not covered.intersection(r_refs):
                continue
            r_closed_max = max(r.get("closed_by") or r["source_ids"] or [0])
            r_status = item_status(r)
            # 检查重建后是否被错误复活（来源不晚于取消/失效时刻）
            revived = False
            for row in rows:
                if not is_active(row):
                    continue
                same = (_identity(group, row["text"]) == _identity(group, r["text"])
                        or (group == "events" and r_status != RESCHEDULED
                            and _events_same_target(row["text"], r["text"])))
                if not same:
                    continue
                row_refs = row.get("evidence_ids") or row.get("source_ids") or []
                row_max = max(row_refs, default=0)
                if row_max <= r_closed_max:
                    _mark_closed(row, r_status, invalidation_reason(r), r.get("closed_by", []))
                    row["superseded"] = sorted(set(row.get("superseded", []) + _record_refs(r)))
                    retired_texts.add(_key(row["text"]))
                revived = True
            if not revived and _identity(group, r["text"]) not in present:
                carry.append(dict(r))
        if carry:
            if not layers:
                layers = dict(version=VERSION, facts=[], events=[], recent=[])
            layers[group] = (carry + rows)[-LIMITS[group]:]
            summary["layers"] = layers
    return retired_texts


def for_update(data, chunk, terms, fit, today=None):
    """让移出展示摘要的相关记忆重新参与编号。仍优先保证未解除的约定。"""
    summary = data.get("summary") or {}
    text = str(summary.get("text") or "").strip()
    try:
        layers = read(summary, data["messages"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return text
    chunk_text = " ".join(str(m.get("text") or "") for m in chunk)
    query = terms(chunk_text)
    present = {_key(_classify(line)[1]) for line in text.splitlines()}
    related = []
    for group, label in (("events", "事件"), ("facts", "事实")):
        for row in layers.get(group, []):
            key = _key(row["text"])
            if not is_active(row, today) or key in present:
                continue
            overlap = len(query & terms(row["text"]))
            if not overlap and _semantic_related(row["text"], chunk_text, terms):
                overlap = 1
            line = f"- [{label}] {row['text']}"
            if overlap:
                related.append((overlap, line))
            elif group == "events":
                expanded = (text + "\n" + line).strip()
                if fit(expanded) == expanded:
                    text = expanded
            present.add(key)
    # fit 保留全部约定和尾部的完整条目。解析增量时复用同一份文字和编号。
    related.sort(key=lambda item: item[0])
    return fit("\n".join([text] + [line for _, line in related])) if related else text


def entry_sort_time(row, messages_by_id):
    """提取用于时间线排序的日期（优先事件/有效期日期，其次聊天时间线日期；不拿录入时间充当事件日期）。"""
    until = row.get("until")
    if until:
        return str(until)[:10]
    inferred = _deadline(str(row.get("text") or ""))
    if inferred:
        return inferred
    dates = []
    for mid in row.get("source_ids") or []:
        msg = messages_by_id.get(mid)
        if msg and msg.get("observed_at") and msg.get("time_source") in ("timeline", "timeline_approx"):
            dates.append(str(msg["observed_at"])[:10])
    return min(dates) if dates else ""


def source_messages(data, row):
    """返回条目关联的来源消息详情（已清理的消息保留编号标记）。"""
    by_id = {m.get("id"): m for m in data.get("messages", [])}
    return [{"id": mid, "message": by_id.get(mid)} for mid in row.get("source_ids", [])]


def list_entries(data, group, *, include_inactive=True, today=None, timeline=None):
    """返回结构化分层条目列表；事件与待办默认按时间线升序排列。"""
    entries = read(data.get("summary") or {}, data.get("messages") or []).get(group, [])
    by_id = {m.get("id"): m for m in data.get("messages", [])}
    items = []
    for idx, row in enumerate(entries):
        status = item_status(row, today)
        active = status == ACTIVE
        if not include_inactive and not active:
            continue
        items.append({
            "group": group,
            "index": idx,
            "text": row["text"],
            "status": status,
            "status_label": STATUS_LABELS.get(status, "已结束"),
            "active": active,
            "reason": invalidation_reason(row, today),
            "until": row.get("until"),
            "kind": infer_event_kind(row) if group == "events" else group,
            "source": row["source"],
            "source_ids": list(row["source_ids"]),
            "sources": source_messages(data, row),
            "sort_time": entry_sort_time(row, by_id),
            "updated_at": str(row.get("updated_at") or ""),
        })
    use_timeline = (group == "events") if timeline is None else bool(timeline)
    if use_timeline:
        items.sort(key=lambda item: (item["sort_time"] == "", item["sort_time"], item["index"]))
    return items


def describe(data, group, translate=str, *, today=None):
    """在存档窗口核对来源、有效期与失效原因，事件与待办按时间线展示。"""
    try:
        entries = list_entries(data, group, include_inactive=True, today=today)
    except (ValueError, KeyError, TypeError, AttributeError):
        return translate("无法读取分层，请查看原摘要。")
    lines = []
    available = {m.get("id") for m in data.get("messages", [])}
    for row in entries:
        ids = row["source_ids"]
        source = translate("原文" if row["source"] == "quote" else ("手动" if row["source"] == "manual" else "批次"))
        refs = "、".join(f"#{n}" + ("" if n in available else translate("（已清理）"))
                        for n in ids[:6]) or translate("无编号")
        if len(ids) > 6:
            refs += translate(" 等 {count} 条").format(count=len(ids))
        active = row["active"]
        base_status = event_state(row, today) if group == "events" else ("已失效" if not active else "")
        reason = row["reason"] if not active else ""
        parts = []
        if base_status:
            if reason and reason != base_status:
                parts.append(f"{translate(base_status)}（{translate(reason)}）")
            else:
                parts.append(translate(base_status))
        if row["until"]:
            parts.append(translate("有效期 {until}").format(until=row["until"]))
        parts.append(f"{source} {refs}")
        prefix = ""
        if group == "events":
            kind_tag = f"[{translate(KIND_LABELS.get(row['kind'], '事件'))}] "
            date_tag = f"[{row['sort_time']}] " if row["sort_time"] else ""
            prefix = date_tag + kind_tag
        lines.append(f"{prefix}{row['text']}（{' · '.join(parts)}）")
    return "\n".join(lines) or translate("暂无记录")


def _cosine(a, b):
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = math.fsum(x * y for x, y in zip(a, b))
    na = math.sqrt(math.fsum(x * x for x in a))
    nb = math.sqrt(math.fsum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _collect_filter_state(data, layers, *, terms, today=None):
    covered = _covered(data.get("summary") or {}, data.get("messages") or [])
    excluded = set()
    inactive = set()
    inactive_batches = []
    closed_events = []
    active_facts = []
    active_events = []
    if layers is None:
        return covered, excluded, inactive, inactive_batches, closed_events, active_facts, active_events
    for group in ("events", "facts", "recent"):
        for row in layers.get(group, []):
            text = row["text"]
            ids = row["source_ids"] if row["source"] == "quote" else []
            if not is_active(row, today):
                excluded.update(ids)
                excluded.update(row.get("evidence_ids", []))
                excluded.update(row.get("superseded", []))
                inactive.add(_identity(group, text))
                if group == "events":
                    closed_events.append(row)
                if row["source"] == "batch" and not row.get("evidence_ids"):
                    inactive_batches.append((
                        set(row["source_ids"]),
                        terms(text),
                        text,
                        list(row.get("closed_by") or []),
                    ))
                elif row["source"] == "batch" and row.get("closed_by"):
                    inactive_batches.append((
                        set(row["source_ids"]),
                        terms(text),
                        text,
                        list(row.get("closed_by") or []),
                    ))
            else:
                if group == "facts":
                    active_facts.append(row)
                elif group == "events":
                    active_events.append(row)
    return covered, excluded, inactive, inactive_batches, closed_events, active_facts, active_events


def _hit_is_blocked(hit, *, covered, excluded, inactive, inactive_batches, closed_events,
                    active_facts, active_events, terms, vectors=None, min_sim=0.65):
    mid = hit.get("id")
    text = str(hit.get("text") or "")
    if mid in excluded or _identity("events", text) in inactive:
        return True
    # 1) 摘要改写过原文时，按同批关键词、概念/槽位或缓存语义向量精准屏蔽失效原句，保留同批无关消息。
    for batch_ids, words, row_text, closed_by in inactive_batches:
        if mid not in batch_ids:
            continue
        if len(batch_ids) == 1:
            return True
        if words & terms(text) or _semantic_related(row_text, text, terms):
            return True
        if vectors and closed_by and mid in vectors:
            hvec = vectors[mid]
            if any(cid in vectors and _cosine(hvec, vectors[cid]) >= min_sim for cid in closed_by):
                return True
    # 2) 已取消事件：屏蔽早于或等于取消时刻且指向同一事件的旧消息（含取消原句本身，保留同批无关消息）
    for ev in closed_events:
        if item_status(ev) == EXPIRED:
            continue
        closed_by = ev.get("closed_by") or []
        if mid in closed_by and _CANCEL_RE.search(text):
            return True
        closed_max = max(closed_by or ev.get("source_ids") or [0])
        if closed_max and mid <= closed_max and mid in covered:
            if _events_same_target(ev["text"], text):
                return True
    # 3) 仅对已摘要覆盖范围内的旧消息检查与当前有效事实/事件的直接冲突，不屏蔽未摘要的最新消息
    if mid in covered:
        for fact in active_facts:
            fact_max = max(fact.get("source_ids") or [0])
            if fact_max and mid <= fact_max:
                if _facts_conflict(text, fact["text"], old_speaker=hit.get("who"), allow_tentative=False):
                    return True
        for ev in active_events:
            ev_max = max(ev.get("source_ids") or [0])
            if ev_max and mid <= ev_max:
                if _event_update_reason(text, ev["text"], same_batch=False):
                    return True
    return False


def excluded_hit_ids(data, hits, *, terms, today=None, vectors=None, min_sim=0.65):
    """返回应从历史检索候选中排除的消息编号集合（零额外模型调用）。"""
    summary = data.get("summary") or {}
    try:
        layers = read(summary, data.get("messages") or [])
    except (ValueError, KeyError, TypeError, AttributeError):
        return set()
    state = _collect_filter_state(data, layers, terms=terms, today=today)
    covered, excluded, inactive, inactive_batches, closed_events, active_facts, active_events = state
    blocked = set()
    for hit in hits or []:
        if _hit_is_blocked(
            hit,
            covered=covered,
            excluded=excluded,
            inactive=inactive,
            inactive_batches=inactive_batches,
            closed_events=closed_events,
            active_facts=active_facts,
            active_events=active_events,
            terms=terms,
            vectors=vectors,
            min_sim=min_sim,
        ):
            blocked.add(hit.get("id"))
    return blocked


def select(data, query, hits, *, budget, terms, format_hits, today=None, vectors=None, min_sim=0.65):
    """按最近问题排序，摘要和检索片段共用字符预算。不给模型发送来源索引。"""
    summary = data.get("summary") or {}
    try:
        layers = read(summary, data["messages"])
    except (ValueError, KeyError, TypeError, AttributeError):
        layers = None
    query_terms = terms(" ".join(query))
    state = _collect_filter_state(data, layers, terms=terms, today=today)
    covered, excluded, inactive, inactive_batches, closed_events, active_facts, active_events = state
    candidates = []
    active_keys = set()
    if layers is None:
        for line in str(summary.get("text") or "").splitlines():
            candidates.append((0, "legacy", line, []))
    else:
        for group, priority in (("events", 3), ("facts", 2), ("recent", 1)):
            for row in reversed(layers.get(group, [])):
                text = row["text"]
                ids = row["source_ids"] if row["source"] == "quote" else []
                if not is_active(row, today):
                    continue
                active_keys.add(_identity(group, text))
                active_keys.add(_key(text))
                overlap = len(query_terms & terms(text))
                if not overlap and group != "recent" and _semantic_related(text, " ".join(query), terms):
                    overlap = 1
                if group == "recent" and not overlap:
                    continue
                candidates.append((overlap * 4 + priority, group, f"- [{LABELS[group]}] {text}", ids))

    picked, history, seen = [], [], set()
    remaining = max(0, budget)
    quotas = {"facts": 3, "events": 3, "recent": 2, "legacy": 8}
    for _, group, line, ids in sorted(candidates, key=lambda x: -x[0]):
        size = len(line) + bool(picked)
        key = _key(re.sub(r"^- \[.*?\] ", "", line))
        if not quotas[group] or size > remaining or key in seen or (key in inactive and key not in active_keys):
            continue
        picked.append(line)
        quotas[group] -= 1
        remaining -= size
        seen.add(key)
        excluded.update(ids)
    originals = {m.get("id"): m for m in data["messages"]}
    for hit in hits:
        if originals.get(hit.get("id")) != hit:
            continue  # 检索时切了会话、删除了消息或 OCR 校对更改了原文
        text = hit.get("text") or ""
        if _key(text) in seen:
            continue
        if _hit_is_blocked(
            hit,
            covered=covered,
            excluded=excluded,
            inactive=inactive,
            inactive_batches=inactive_batches,
            closed_events=closed_events,
            active_facts=active_facts,
            active_events=active_events,
            terms=terms,
            vectors=vectors,
            min_sim=min_sim,
        ):
            continue
        line = format_hits([hit])[0]
        size = len(line) + bool(picked or history)
        if size <= remaining:
            history.append(line)
            seen.add(_key(text))
            remaining -= size
    return "\n".join(picked), history
