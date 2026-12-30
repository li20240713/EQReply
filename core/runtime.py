"""Shared admission control for draft, summary and proofreading requests."""
import time
import threading
from contextlib import contextmanager
from datetime import date

TRANSIENT = {408, 500, 502, 503, 504, 529}
MESSAGES = {400:"请求参数不兼容",401:"请检查密钥",402:"请检查余额",403:"模型权限不足",
            404:"检查模型名称和接口地址",408:"请求超时",422:"请求参数不兼容",
            429:"请求限流",500:"模型服务异常",502:"网关异常",503:"服务暂不可用",
            504:"网关超时",529:"模型服务过载"}


class Cooling(Exception):
    pass


def category(exc):
    code = getattr(exc, "status", None)
    if isinstance(code, int):
        return code
    text = str(exc).lower()
    if isinstance(exc, TimeoutError) or any(x in text for x in ("timeout","timed out","超时")):
        return 408
    if isinstance(exc, ConnectionError) or "connect" in text:
        return 502
    return 0


def message(exc):
    if isinstance(exc, Cooling):
        return str(exc)
    code = category(exc)
    if code and not getattr(exc, "status", None):
        return "模型响应超时" if code == 408 else "网络连接失败"
    if code:
        return f"{MESSAGES.get(code, '模型请求失败')}（{code}）"
    if "not set" in str(exc):
        return "请先配置起草密钥"
    return "模型返回异常，请检查接口兼容性"


class Scheduler:
    def __init__(self):
        self.cv = threading.Condition()
        self.active = 0
        self.busy = False
        self.quiet = 0
        self.health = {}
        self.closed = False
        self.epoch = 0
        self.changed_at = time.monotonic()
        self.no_stream = set()
        self.stats = {}

    def invalidate(self, close=False):
        with self.cv:
            self.epoch += 1
            self.changed_at = time.monotonic()
            self.closed = close
            self.cv.notify_all()

    def prioritize(self):
        with self.cv:
            self.quiet = time.monotonic() + 2

    @contextmanager
    def admit(self, key, live, epoch):
        with self.cv:
            end = time.monotonic() + 45
            while True:
                if self.closed or epoch != self.epoch:
                    raise InterruptedError
                now = time.monotonic()
                until = self.health.get(key, (0,0))[1]
                if until > now:
                    raise Cooling(f"接口冷却中，{int(until-now)+1} 秒后重试")
                if live:
                    if self.active >= 3:
                        raise Cooling("起草请求繁忙，请稍后刷新")
                    self.active += 1
                    break
                if not self.busy and not self.active and now >= self.quiet:
                    self.busy = True
                    break
                if now >= end:
                    raise TimeoutError
                self.cv.wait(min(1, end-now))
        try:
            yield
        finally:
            with self.cv:
                if live:
                    self.active -= 1
                    self.quiet = time.monotonic()+2
                else:
                    self.busy = False
                self.cv.notify_all()

    def record(self, key, live, elapsed, error=None):
        with self.cv:
            count, until = self.health.get(key,(0,0))
            code = category(error) if error else 0
            now = time.monotonic()
            count = count+1 if code in TRANSIENT or code == 429 else 0
            if code == 429 or count >= 3:
                until = max(until,now+30)
                count = 0
            self.health[key] = count, until
            if live:
                day = date.today()
                s = self.stats.get(key)
                if not s or s["day"] != day:
                    s = self.stats[key] = dict(day=day,total=0,ok=0,seconds=0,timeouts=0)
                s["total"] += 1
                s["ok"] += int(error is None)
                s["timeouts"] += int(code == 408)
                s["seconds"] += elapsed
                s["last"] = elapsed
                s["status"] = message(error) if error else "请求成功"

    def report(self, key):
        with self.cv:
            remaining = self.health.get(key,(0,0))[1]-time.monotonic()
            s = self.stats.get(key)
            title = f"冷却剩余 {int(remaining)+1} 秒" if remaining>0 else ""
            if not s or s["day"] != date.today():
                return title or "本次启动后暂无起草请求"
            n = s["total"]
            return (f"{title or s['status']} · 最近 {s['last']:.1f}s · 平均 {s['seconds']/n:.1f}s\n"
                    f"本次启动今日 {n} 次 · 成功 {s['ok']/n:.0%} · 超时 {s['timeouts']} 次")


pool = Scheduler()


def request(call, protocol, base_url, api_key, model, system, user_turns, **opts):
    live = opts.get("fast",False)
    retry = opts.pop("retry",True)
    key = (base_url or "",model)
    epoch = pool.epoch
    cancel = opts.get("cancelled") or (lambda: False)
    def stale():
        return pool.closed or pool.epoch != epoch or cancel()
    with pool.admit(key,live,epoch):
        start = time.monotonic()
        if key in pool.no_stream:
            opts.pop("on_chunk",None)
        received = False
        callback = opts.get("on_chunk")
        if callback:
            def chunk(text):
                nonlocal received
                received = True
                callback(text)
            opts["on_chunk"] = chunk
        for attempt in range(2):
            if stale():
                raise InterruptedError
            if attempt:
                with pool.cv:
                    if pool.health.get(key,(0,0))[1] > time.monotonic():
                        raise Cooling("接口冷却中，请稍后刷新")
            try:
                if live:
                    from . import timing
                    timing.begin_request()
                result = call(protocol,base_url,api_key,model,system,user_turns,**opts)
                if not result and opts.get("on_chunk") and not received and not stale():
                    raise ValueError("empty stream")
            except Exception as exc:
                code = category(exc)
                elapsed = time.monotonic()-start
                if live and retry and not attempt and not received and not stale() and elapsed < 20:
                    if opts.get("on_chunk") and (code in (400,422) or str(exc)=="empty stream"):
                        opts.pop("on_chunk")
                    elif code in TRANSIENT:
                        time.sleep(.35)
                    else:
                        pool.record(key,live,elapsed,exc)
                        raise
                    opts["timeout"] = min(opts.get("timeout",30),max(1,int(29-elapsed)))
                    continue
                if not stale() or code in (408,429):
                    pool.record(key,live,elapsed,exc)
                raise
            if stale():
                if live and time.monotonic()-start >= 29:
                    pool.record(key,live,time.monotonic()-start,TimeoutError())
                raise InterruptedError
            if callback and not opts.get("on_chunk") and result:
                pool.no_stream.add(key)
            pool.record(key,live,time.monotonic()-start,None if result else ValueError())
            return result
