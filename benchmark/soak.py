"""Offline soak with one synthetic job per tick and a 24-hour virtual clock."""
import argparse
import time
import tracemalloc
from types import SimpleNamespace
from unittest.mock import patch
from queue import Queue
from core import timing, runtime, fast
import main


class Display:
    def __init__(self):
        self.shown = 0

    def current_chat(self):
        return "sample"

    def show(self, value):
        assert value["candidates"][0] == "等你带我"
        self.shown += 1


def run(hours=24, interval=5, wall_seconds=0):
    ui = Display()
    msgs = [("her", "最近在哪发财")]
    data = '{"high":"等你带我","medium":"打工","low":"没"}'
    state = {"backfill":False}
    chats = {"sample":{"rev":0}}
    q = Queue()
    start = time.monotonic()
    pool = runtime.Scheduler()
    previous = timing.latest.copy()
    tracemalloc.start()
    try:
        with patch.multiple(main, ov=ui, state=state, chats=chats, results=q, create=True),                 patch.object(runtime,"pool",pool), patch("socket.socket.connect",side_effect=AssertionError):
            clock = SimpleNamespace(monotonic=lambda: instant)
            with patch.object(runtime,"time",clock),patch.object(main,"time",clock):
                for instant in range(0, hours*3600, interval):
                    job = dict(title="sample",rev=0,answers={},running=True,deadline=instant+30,
                               trace=timing.Trace(instant),route=("demo","model"))
                    state["job"] = job
                    q.put((job.copy(),"reply",{}))
                    result = runtime.request(lambda *a,**kw:data,"openai","demo","mock","model",
                                             "fiction",["sample"],fast=True)
                    q.put((job,"reply",fast.finish(msgs,None,result,8)))
                    main.process_replies()
                    assert q.empty() and pool.active == 0 and len(pool.stats) == 1
                    if wall_seconds:
                        due = start + wall_seconds * (instant + interval) / (hours*3600)
                        time.sleep(max(0,due-time.monotonic()))
            assert ui.shown == len(range(0,hours*3600,interval))
            print(dict(hours_simulated=hours, jobs=ui.shown, wall_s=round(time.monotonic()-start,1),
                       traced_peak_kib=tracemalloc.get_traced_memory()[1]//1024))
    finally:
        timing.latest.clear()
        timing.latest.update(previous)
        tracemalloc.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wall-seconds", type=int, default=0)
    run(wall_seconds=parser.parse_args().wall_seconds)
