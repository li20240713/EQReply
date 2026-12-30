# -*- coding: utf-8 -*-
"""消息区截图 → 谁说了什么。RapidOCR 吃 numpy，不落盘。"""
import difflib
import re
import time
from datetime import datetime, timedelta

import numpy as np

from app.chatapps import DEFAULT, ChatApp

_ENGINES: dict = {}   # backend name -> engine, shared per process
_FELL_BACK = set()    # backends that failed once; don't retry every frame

_WEEKDAYS = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


class _RapidOcrEngine:
    """把 RapidOCR 3.x 的输出适配成旧 Reader 用的 `([box, text, score], elapse)`。

    v3 默认是 PP-OCRv6 small（比旧 rapidocr-onnxruntime 1.4 的 PP-OCRv4 更新）；
    也保留旧包回退，方便在没装 v3 的环境里跑测试。"""

    def __init__(self):
        try:  # RapidOCR 3.x（PP-OCRv6 模型，2026 起默认）
            from rapidocr import RapidOCR as _RapidOCR3
        except Exception:  # 旧环境回退：rapidocr-onnxruntime 1.4.x
            _RapidOCR3 = None
        try:
            from rapidocr_onnxruntime import RapidOCR as _RapidOCR2
        except Exception:
            _RapidOCR2 = None
        if _RapidOCR3 is not None:
            self._v3 = True
            self._e = _RapidOCR3(params={
                "Global.log_level": "error",
                "EngineConfig.onnxruntime.intra_op_num_threads": 4,
            })
        elif _RapidOCR2 is not None:
            self._v3 = False
            self._e = _RapidOCR2(intra_op_num_threads=4, det_limit_type="max",
                                 det_limit_side_len=4000)
        else:
            raise RuntimeError("没有可用的 RapidOCR 引擎")

    def __call__(self, img, use_cls=False):
        if not self._v3:
            return self._e(img, use_cls=use_cls)
        r = self._e(img, use_cls=use_cls)
        out = []
        if getattr(r, "boxes", None) is not None and getattr(r, "txts", None) is not None:
            for box, text, score in zip(r.boxes, r.txts, r.scores or []):
                out.append([box, text, float(score)])
        return out, float(getattr(r, "elapse", 0) or 0)


def parse_timeline_label(text: str, now: datetime | None = None) -> datetime | None:
    """把微信聊天界面的时间线灰字解析成真实聊天时间。

    支持：18:31 / 昨天 18:31 / 前天 18:31 / 星期一 18:31 / 12月20日 18:31 /
    2025年12月20日 18:31（以及 上午/下午/晚上/凌晨/中午 前缀、- / 分隔）。
    没有显示年月日的时间（18:31、昨天、星期几）按「当天」推算；12月20日 若落在未来则算去年。
    解析不了返回 None，调用方不能用它来覆盖观察时间。
    """
    if not text:
        return None
    s = text.strip().replace("：", ":").replace("／", "/").replace("－", "-")
    s = re.sub(r"\s+", " ", s).strip()
    now = now or datetime.now()
    ampm = ""
    m = re.match(r"^(上午|下午|晚上|凌晨|中午)\s*(.+)$", s)
    if m:
        ampm, s = m.group(1), m.group(2).strip()

    def hour24(hour: int) -> int:
        if ampm in ("下午", "晚上") and hour < 12:
            return hour + 12
        if ampm == "中午" and hour < 11:
            return hour + 12
        if ampm == "凌晨" and hour == 12:
            return 0
        return hour

    def make(y, mo, d, hh, mm):
        try:
            hh = hour24(int(hh))
            if not (0 <= int(hh) <= 23 and 0 <= int(mm) <= 59):
                return None
            return datetime(int(y), int(mo), int(d), int(hh), int(mm))
        except (TypeError, ValueError):
            return None

    # 18:31（只显示时间 → 当天）
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m:
        return make(now.year, now.month, now.day, m.group(1), m.group(2))

    # 昨天 / 前天 / 今天 [18:31]
    m = re.fullmatch(r"(昨天|前天|今天)(?:\s*(\d{1,2}):(\d{2}))?", s)
    if m:
        back = {"今天": 0, "昨天": 1, "前天": 2}[m.group(1)]
        d = now - timedelta(days=back)
        return make(d.year, d.month, d.day, m.group(2) or 0, m.group(3) or 0)

    # 星期一 / 周一 / 星期天 [18:31]（当天不会显示星期几，所以同名星期按 7 天前）
    m = re.fullmatch(r"(?:星期|周)\s*([一二三四五六日天])(?:\s*(\d{1,2}):(\d{2}))?", s)
    if m:
        delta = (now.weekday() - _WEEKDAYS[m.group(1)]) % 7
        if delta == 0:
            delta = 7
        d = now - timedelta(days=delta)
        return make(d.year, d.month, d.day, m.group(2) or 0, m.group(3) or 0)

    # 2025年12月20日 [18:31] / 2025-12-20 [18:31]
    m = re.fullmatch(
        r"(\d{4})\s*[年\-/]\s*(\d{1,2})\s*[月\-/]\s*(\d{1,2})\s*日?"
        r"(?:\s*(\d{1,2}):(\d{2}))?", s)
    if m:
        return make(m.group(1), m.group(2), m.group(3), m.group(4) or 0, m.group(5) or 0)

    # 12月20日 [18:31] / 12-20 [18:31]（没年份；落在未来就算去年）
    m = re.fullmatch(
        r"(\d{1,2})\s*[月\-/]\s*(\d{1,2})\s*日?"
        r"(?:\s*(\d{1,2}):(\d{2}))?", s)
    if m:
        cand = make(now.year, m.group(1), m.group(2), m.group(3) or 0, m.group(4) or 0)
        if cand and cand > now + timedelta(minutes=5):
            cand = make(now.year - 1, m.group(1), m.group(2), m.group(3) or 0, m.group(4) or 0)
        return cand
    return None


def _engine(app: ChatApp = DEFAULT):
    """OCR 引擎全进程共用：一个实例 ~40MB，每个会话一个 Reader，不能各带一个。
    默认走 RapidOCR 3.x（PP-OCRv6 small）；旧 rapidocr-onnxruntime 只在没装 v3 时回退。

    RapidOCR 的内置模型只有中英文，韩日文全是乱码，所以这类界面走 Windows 自带 OCR
    （离线、随系统语言包装好，见 app/ocr_windows.py）；没有对应识别器就退回 RapidOCR。"""
    want = app.ocr if app.ocr not in _FELL_BACK else "rapidocr"
    if want not in _ENGINES:
        if want == "windows":
            try:
                from app.ocr_windows import WindowsOcr
                _ENGINES[want] = WindowsOcr()
            except Exception:
                _FELL_BACK.add("windows")
                return _engine(app)
        else:
            _ENGINES[want] = _RapidOcrEngine()
    return _ENGINES[want]


def read_title(header, app: ChatApp = DEFAULT):
    """面板头部那一条截图 → 会话名（numpy RGB）。取最靠上的一行，同一行里取最左的
    （右边是图标按钮，OCR 不出字；下面那行是公告）。保留群人数供采集端过滤。
    认不出返回 ""。一次约 60ms，所以调用方只在头部像素变了时才问。"""
    res, _ = _engine(app)(header, use_cls=False)
    if not res:
        return ""
    first = min(res, key=lambda r: r[0][0][1])
    row = first[0][0][1] + (first[0][2][1] - first[0][0][1])  # 框底：顶在这之上的算同一行
    parts = sorted((r for r in res if r[0][0][1] < row), key=lambda r: r[0][0][0])
    joined = "".join(r[1].strip() for r in parts)
    match = re.search(r"[（(]\s*\d[\s\d]*\+?[)）]$", joined)
    return joined[:match.end()] if match else parts[0][1].strip()


def who_said(chat, box, app: ChatApp = DEFAULT):
    """按 OCR 框里的颜色分类，不看 x 坐标。返回 (谁, 底色, 墨高)：
    先看底色平不平：框里众数颜色占比 <45% 就是图片（头像/照片/表情包）里的字 → None 丢掉。
    绿底 → me；非绿且文字对底色对比度 ≥150 → her；其余（引用块、群里的发言人名、时间戳、系统提示、
    链接卡片描述——都是灰字，对比度 80~95）→ "gray"。
    实测：气泡正文对比度 178~208，me 绿泡 142~150，灰字 ≤ 93。深浅主题都靠这套。
    哪种底色算 "me" 由 app.is_me 决定（微信绿 / KakaoTalk 黄）。
    墨高 = 框里最长一段连续有字的行数（OCR 框对小字有固定 padding、还会蹭到上下行，不能拿框高比大小）。"""
    xs, ys = [p[0] for p in box], [p[1] for p in box]
    reg = chat[int(min(ys)):int(max(ys)), int(min(xs)):int(max(xs))].astype(int)
    if reg.size == 0:
        return None, None, 0
    vals, cnt = np.unique(reg.reshape(-1, 3), axis=0, return_counts=True)
    bg = vals[cnt.argmax()]
    if cnt.max() / reg.shape[0] / reg.shape[1] < 0.45:
        # 文字必须落在平底色上：WGC 帧是精确像素，气泡/面板里众数颜色占 0.56~0.82，
        # 头像/照片/表情包里只有 0.1~0.3——那是图片里的字（头像上的「借仲夏夜之梦」之类），不是消息。
        # ponytail: 只对精确像素的帧成立；缩放/压缩过的截图（比如拿预览窗再截一次的图）底色会糊成几百种颜色，全会被当图片。
        return None, bg, 0
    diff = np.abs(reg @ [0.299, 0.587, 0.114] - bg @ [0.299, 0.587, 0.114])
    ink_h = best = 0
    for r in (diff > 60).any(axis=1):
        best = best + 1 if r else 0
        ink_h = max(ink_h, best)
    if app.is_me(bg):  # 自己的气泡：微信是绿色，KakaoTalk 是 #FEE500（见 app/chatapps.py）
        return "me", bg, ink_h
    return ("her" if diff.max() >= 150 else "gray"), bg, ink_h


def similar(a, b):
    """同一段像素挪个位置 OCR 会抖（「傻逼了」↔「傻逼」、「不好意思」↔「不好竟思」），按相似度判同一条。"""
    if a == b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.75:
        return True
    return len(a) == len(b) >= 3 and sum(x != y for x, y in zip(a, b)) <= 1  # 短句错一个字


class Reader:
    """一个会话一个 Reader：lh/seen 各自算各自的，切走再切回来不会把旧消息当新的重报一遍。"""

    def __init__(self, app: ChatApp = DEFAULT):
        self.app = app
        self.ocr = _engine(app)
        self.lh = None  # 正常气泡字高，头一帧定
        self.seen = []  # [(who, name, text)]，累计，封顶 1200（补录可回顾上千条，别太快把旧消息忘掉）
        self.last_boxes = []  # 调试视图用：[(x0,y0,x1,y1,kind,text)]，消息区裁剪坐标
        self.last_ms = 0  # 上一帧 OCR 耗时
        self.last_timeline = []  # 本帧的时间线灰字 [(y, datetime)]
        self.last_known_ts = None  # 上一帧最后一条时间线（本帧完全没时间线时兜底）

    def read(self, chat, pane_bg):
        """→ [(who, name, text, y)]，同一气泡的多行已合并。who ∈ me/her；name 群聊里是发言人，单聊 None。
        顺带把每个框的分类记进 self.last_boxes（调试视图画框用，几十个 tuple，不开也不亏）。"""
        skip = self.app.trim_top(chat)   # 群聊置顶公告等：不是消息，整块跳过
        if skip:
            chat = chat[skip:]
        t0 = time.perf_counter()
        res, _ = self.ocr(chat, use_cls=False)
        self.last_ms = int((time.perf_counter() - t0) * 1000)
        self.last_boxes = []
        W = chat.shape[1]
        # 群聊：每条 her 气泡上方一行灰色发言人名（靠左、短、不带冒号、印在面板底色上），从上往下扫，名字带给后面的气泡。
        # 引用块/时间戳/公告带冒号，链接卡片灰字印在气泡底色上，都不会被当成名字。
        # ponytail: 名字行被 OCR 漏掉时会挂到上一个人头上。
        name, raw, timeline = None, [], []
        for box, text, _ in sorted(res or [], key=lambda r: r[0][0][1]):
            kind, bg, h = who_said(chat, box, self.app)
            xs, ys = [p[0] for p in box], [p[1] for p in box]
            rect = (int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys)))
            # 印在面板底色上的字都不是消息：气泡自带底色。微信的发言人名是灰字，
            # KakaoTalk 的是深色（对比度跟正文一样），所以不能只看 kind == "gray"。
            on_pane = np.abs(bg - pane_bg).sum() <= 6
            if kind == "gray" or (on_pane and kind == "her"):
                taken = bool(on_pane and box[0][0] < 0.25 * W and len(text) <= 16
                             and not re.search("[:：]", text))
                if taken:
                    name = text
                    self.last_boxes.append(rect + ("name", text))
                else:
                    # 微信时间线（18:31 / 昨天 18:31 / 12月20日 18:31）是居中的灰字；
                    # 它不是消息，但决定下面这些消息的真实聊天时间。
                    dt = parse_timeline_label(text)
                    if dt is not None:
                        timeline.append((float(min(ys)), dt))
                        self.last_boxes.append(rect + ("time", text))
                    else:
                        self.last_boxes.append(rect + ("gray", text))
                continue
            if kind is None or (self.lh and h < 0.6 * self.lh):
                # 字比正常气泡小得多 = 图片消息（截图/表情包）里的字，不是气泡
                self.last_boxes.append(rect + ("image" if kind is None else "tiny", text))
                continue
            self.last_boxes.append(rect + (kind, text))
            raw.append((kind, name if kind == "her" else None, text, box[0][1], box[2][1], h))
        if not self.lh and len(raw) >= 3:
            self.lh = float(np.median([r[5] for r in raw]))
        # 同一气泡的多行合并：同人、上一行底到这一行顶的间距不到半个字高（不同气泡之间至少隔一个字高）
        lines = []
        for who, nm, text, top, bottom, h in raw:
            if lines and lines[-1][0] == who and lines[-1][1] == nm and top - lines[-1][4] < 0.6 * (self.lh or h):
                lines[-1][2] += self.app.join + text
                lines[-1][4] = bottom
            else:
                lines.append([who, nm, text, top, bottom])
        # 给每条消息配真实聊天时间：取它上方最近的时间线；上方没有就沿用上一帧最后一条
        # （只对正常实时采集有意义，补录时 worker 会清掉），再没有就留空交给存档用相邻时间近似。
        timeline.sort(key=lambda item: item[0])
        self.last_timeline = timeline
        prev_known = self.last_known_ts
        out = []
        for w, n, t, y, _ in lines:
            dt = None
            if timeline:
                for ty, tdt in timeline:
                    if ty <= y + 2:
                        dt = tdt
                    else:
                        break
            if dt is None:
                # 在第一条时间线上方：用上一帧最后一条时间线（正常实时采集时就是更早的
                # 那个时间点）；没有就留空，交给存档用相邻消息近似，别错用下方更晚的时间。
                dt = prev_known
            out.append((w, n, t, y, dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None))
        if timeline:
            self.last_known_ts = timeline[-1][1]
        return out

    def new_lines(self, lines):
        """去重（滚动不重复）→ 这一帧里真正新出现的 [(who, name, text)]。
        本帧有已知行时只要已知行下方的：往上滚翻出来的旧消息在已知行上方，不算。
        本帧一行已知的都没有（大图把旧文字全顶出去了、切了聊天、滚远了）：全算，宁可多算不能漏。
        ponytail: 同一人连发两句一模一样的会吞一句——对触发分析无害。"""
        known_y = [y for w, n, t, y, _ts in lines if self._seen(w, n, t)]
        floor = max(known_y) if known_y else -1
        new = [(w, n, t, ts) for w, n, t, y, ts in lines
               if y > floor and not self._seen(w, n, t)]
        self.seen.extend((w, n, t) for w, n, t, _y, _ts in lines if not self._seen(w, n, t))
        del self.seen[:-1200]
        return new

    def _seen(self, who, name, text):
        # 仅在昵称滚出画面时容忍缺失，两个已知成员的相同发言不能互相吞掉。
        return any(w == who and (not n or not name or n == name) and similar(t, text)
                   for w, n, t in self.seen)
