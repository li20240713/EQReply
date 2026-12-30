"""Choose a recent-message window locally. No model call or persistent state."""
import re

from . import guard, tone

_SIMPLE = re.compile(r"(?:在吗|在不在|你好呀?|嗨+|早(?:安|上好)?|晚安|哈{2,}|嘿嘿+|嗯+|哦+|好[的呀啊吧]?|收到|行[啊吧]?|谢+啦?|谢谢你|不客气|拜拜|ok+|hi|hello)[\s。！!？?~～，,]*", re.I)
_HISTORY = re.compile(r"几点见|在哪见|上次|之前|当时|前几天|还记得|原来那个|说好|约好|老地方|照旧|改期|取消|不去了|改到|改成|推迟|上回|答应过|照原计划")
_REFERENCE = re.compile(r"^(?:那(?:你呢|个|件事|边|就|怎么办|呢|天|样)|这个|这件事|后来呢|然后呢|他呢|她呢|你说呢|你觉得呢|什么意思|为啥|为什么|真的[吗啊]?|咋办|怎么办|怎么说|哪一个|哪个|几点|在哪见|去哪儿|还有呢|还是吗|可以吗|不行吗|算了|继续|对啊|是的|一样)")
_SENSITIVE = re.compile(r"好累|有点累|不想干了|失恋|分手|离婚|失业|裁员|去世|焦虑|抑郁|撑不住|不想活|难过|伤心|生气|委屈|崩溃|别联系|不要再|不想去|不方便|不能答应|没答应")
_COMPLEX = {"risk", "space", "boundary", "conflict", "listen", "vent"}


def choose(messages, target, maximum):
    """Return the budget, not the number of available messages."""
    rows = guard.focus(messages, target)[-maximum:]
    if not rows:
        return min(8, maximum)
    ctx = guard.context(rows, target, maximum)
    scene = tone.scene(rows, target, maximum, ctx)
    incoming = []
    for row in reversed(rows):
        if row[0] != "her":
            break
        incoming.append(str(row[1]).strip())
    turn = " ".join(reversed(incoming)) or ctx["latest"]
    last = ctx["latest"].strip()
    nearby = " ".join(str(m[1]) for m in rows[-5:])
    if (_HISTORY.search(turn) or any(_REFERENCE.search(line) for line in incoming) or
            scene in _COMPLEX or guard.RISK.search(nearby) or _SENSITIVE.search(nearby)
            or len(turn) >= 120 or len(re.findall(r"[?？]+", turn)) >= 2):
        return maximum
    # A brief acknowledgement can depend on the preceding offer or refusal.
    simple = bool(_SIMPLE.fullmatch(last)) and len(incoming) <= 1
    if (scene in {"invite", "work", "news"} or (scene == "share" and not simple) or guard.INVITE.search(nearby)
            or guard.WORK.search(nearby) or guard.QUANTITY.search(nearby)
            or len(turn) >= 48 or len(incoming) >= 3):
        size = 12
    elif simple:
        size = 4
    else:
        size = 8
    # Keep consecutive incoming messages and the preceding exchange together.
    return min(maximum, max(size, len(incoming) + 2))
