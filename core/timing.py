"""Numeric draft timings only. Never capture prompts or API credentials."""
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic

current = ContextVar("draft_trace", default=None)
latest = {}


@dataclass
class Trace:
    started: float
    ocr_ms: float | None = None
    preparation: float | None = None
    prepared: float | None = None
    api: float | None = None
    first: float | None = None
    preview: float | None = None
    finished: float | None = None
    tokens: tuple | None = None
    chars: int = 0
    attempts: int = 0

    def finish(self, key):
        self.finished = monotonic()
        if len(latest) >= 16 and key not in latest:
            latest.pop(next(iter(latest)))
        latest[key] = self

    def report(self):
        def diff(end, begin):
            if end is None or begin is None:
                return "—"
            return f"{max(0,end-begin):.2f}s"
        ocr = "—" if self.ocr_ms is None else f"{self.ocr_ms:.0f}ms"
        usage = ""
        if self.tokens:
            usage = "\nToken 输入 / 输出 / 推理 " + " / ".join(str(n) if n is not None else "—" for n in self.tokens)
        return (f"OCR {ocr} · 记忆 {diff(self.prepared,self.preparation)} · 首字 {diff(self.first,self.api)}\n"
                f"预览 {diff(self.preview,self.started)} · 总计 {diff(self.finished,self.started)}"
                f" · {self.chars} 字 · {self.attempts} 次请求" + usage)


def begin_request():
    trace = current.get()
    if trace:
        trace.attempts += 1
        if trace.api is None:
            trace.api = monotonic()


def first_text():
    trace = current.get()
    if trace and trace.first is None:
        trace.first = monotonic()
