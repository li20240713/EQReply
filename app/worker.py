# -*- coding: utf-8 -*-
"""子进程：截图 → 定位消息区 → OCR 头部会话名和消息 → 按会话去重，全在这边跑。
一次 OCR 250~800ms，放父进程的 Qt 主线程界面就僵了。
只往队列里丢纯 tuple/str（底色 bg 是 numpy，留在这边不过队列）。帧全程内存，绝不落盘。"""
import ctypes
import time
import traceback

import numpy as np

from app import chatapps
from app.capture import Capture, chat_area, unminimize
from app.ocr import Reader, read_title


def _err(q):
    """异常压成一行发给父进程，子进程的 stderr 一般没人看得见。"""
    q.put(("status", " ".join(traceback.format_exc().split())[-200:]))


def _packet(full, area, title, reader, lines):
    """调试视图的一帧：整帧缩到长边 ≤1100 再走队列（原帧 2560 宽裸传要 20MB），只在内存里传，不落盘。
    整数步长切片够用，不引新依赖；框和坐标照发原始值，画的那边按 scale 折算。"""
    k = max(1, -(-max(full.shape[:2]) // 1100))
    small = np.ascontiguousarray(full[::k, ::k])
    return {"w": small.shape[1], "h": small.shape[0], "rgb": small.tobytes(), "scale": k,
            "area": tuple(int(v) for v in area[:4]) if area else None,
            "pane_top": int(area[5]) if area else 0, "title": title,
            "boxes": reader.last_boxes if reader else [],
            "lines": [(w, n, t) for w, n, t, _y, _ts in lines],
            "ocr_ms": reader.last_ms if reader else 0, "ts": time.time()}


def live_anchor(previous, title, lines, new):
    """Only accept a single new outgoing line below the previous visible tail."""
    if not previous or len(new) != 1 or new[0][0] != "me" or len(lines) < 2:
        return None
    before, after = lines[-2:]
    if (before[0] == "her" and previous == (title, before[:3])
            and after[:3] == new[0][:3] and after[3] > before[3]):
        return before[:3]
    return None


def run(q, hwnd, enabled, debug_on, app_key=None, backfill_on=None):
    """enabled 置位=采集，清掉=暂停。暂停时停掉 WGC 会话（Windows 那圈黄色采集边框也跟着没了），
    恢复时重开一个；readers 一直留着，去重状态不丢，恢复后不会把屏幕上的旧消息再报一遍。
    debug_on 置位才往队列里送整帧（一帧 2~3MB），关着一点额外活都不干。"""
    ctypes.windll.user32.SetProcessDPIAware()
    app = chatapps.get(app_key)
    cap = None
    readers = {}  # {会话名: Reader}，一个会话一套去重状态
    last_backfill_sig = None  # 上一次发过的补录快照，屏幕没动就不重复发
    blocked_head = None
    blocked_titles = set()
    title, head = "", None  # 当前会话名 / 上一帧的头部像素
    last_area = None  # 上次发给父进程的 4 元组，变了才再发一次
    previous = None
    warned = False  # 消息区识别失败是否已经报过，拖窗口时别每帧刷一条
    while True:
        if not enabled.is_set():
            previous = None
            if cap is not None:
                cap.stop()
                cap = None
                q.put(("paused",))
            enabled.wait()
            continue
        if cap is None:
            try:
                cap = Capture(hwnd)
            except Exception as e:
                q.put(("dead", "无法开始采集：" + (" ".join(str(e).split())[:120] or type(e).__name__)))
                enabled.clear()  # 自己清掉，下一圈就去等着，别一秒重试几十次
                continue
            q.put(("resumed",))
        if not cap.alive():
            break
        try:
            unminimize(hwnd)
            full = cap.settled()
            if full is not None:
                reader, lines = None, []  # 调试视图要用，消息区没认出来时就是空的
                wechat = app.key == "wechat"
                area = chat_area(full, require_input=wechat)
                name = ""
                if area is not None:
                    x0, y0, x1, y1, bg, y_pane = area
                    crop = full[y_pane:y0, x0:x1]
                    if blocked_head is not None and np.array_equal(crop, blocked_head):
                        time.sleep(0.05)
                        continue
                    blocked_head = None
                    if head is not None and np.array_equal(crop, head):
                        name = title
                    else:
                        try:
                            raw = read_title(crop, app) if crop.size else ""
                        except Exception:
                            _err(q)
                            raw = ""
                        if not wechat:
                            raw = raw or title or "当前会话"
                        if chatapps.group_title(raw) or raw in blocked_titles:
                            if chatapps.group_title(raw):
                                blocked_titles.add(raw.replace("（", "(").rsplit("(", 1)[0].strip())
                            blocked_head = crop.copy()
                        elif chatapps.is_chat(raw, app.key):
                            name = raw  # 会话标题是存档和偏好的边界，不能按消息相似度合并
                            head = crop.copy()
                if not name:
                    previous = None
                    if not warned:
                        q.put(("nonchat",))
                        warned = True
                    title, head, last_area, last_backfill_sig = "", None, None, None
                else:
                    rect = (x0, y0, x1, y1)
                    reader = readers.setdefault(name, Reader(app))
                    backfilling = backfill_on is not None and backfill_on.is_set()
                    if backfilling:
                        # 向上滚时整屏可能没有时间线；别拿上一帧（更晚）的时间兜底，
                        # 交给 main 按相邻时间线近似。正常采集才沿用上一帧时间。
                        reader.last_known_ts = None
                    ocr_start = time.monotonic()
                    lines = reader.read(full[y0:y1, x0:x1], bg)
                    ocr_ms = (time.monotonic()-ocr_start)*1000
                    if any(w == "her" and n for w, n, *_ in lines):
                        blocked_titles.add(name)
                        blocked_head = crop.copy()
                        previous = head = last_area = last_backfill_sig = None
                        title = ""
                        if not warned:
                            q.put(("nonchat",))
                        warned = True
                        time.sleep(0.05)
                        continue
                    warned = False
                    cap.area = area
                    rect = (x0, y0, x1, y1)
                    if rect != last_area:
                        q.put(("area", rect))
                        last_area = rect
                    if name != title:
                        title = name
                        q.put(("chat", title))
                    new = reader.new_lines(lines)
                    anchor = live_anchor(previous, title, lines, new)
                    previous = (title, lines[-1][:3]) if lines and not backfilling and lines[-1][0] == "her" else None
                    # 补录模式：把当前可见的整屏消息按旧→新发给父进程做序列合并；
                    # 正常模式仍只发已知行下方的新消息（往上滚出来的旧消息不算新消息）。
                    if backfilling:
                        snap = [(w, n, t, ts) for w, n, t, _y, ts in lines]
                        sig = (title, tuple(snap))
                        if snap and sig != last_backfill_sig:
                            q.put(("backfill", title, snap, rect))
                            last_backfill_sig = sig
                    elif new:
                        last_backfill_sig = None
                        q.put(("lines", title, new, rect, anchor, time.monotonic(), ocr_start, ocr_ms))
                if debug_on.is_set():
                    q.put(("debug", _packet(full, area, title, reader, lines)))
        except Exception:
            _err(q)  # 一帧出错不退出
        time.sleep(0.05)
    q.put(("dead", "采集停了（聊天窗口关了？）"))
    try:
        cap.wait()  # 采集线程若是报错死的，这里把错抛出来
    except Exception:
        _err(q)
