"""Compare streaming latency with a fixed fictional message. Live mode is explicit."""
import argparse
import json
import os
from time import monotonic
from urllib.parse import urlsplit
from core import fast, timing, runtime

MESSAGE = "周末有空一起吃饭吗？"


def measure(base, model):
    trace = timing.Trace(monotonic())
    token = timing.current.set(trace)
    def preview(_):
        trace.preview = monotonic()
    try:
        result = fast.generate([("her", MESSAGE, None, 1)], "", provider="custom_openai",
                               model=model, base_url=base, keep=12, note="", target=None,
                               memory=None, timeout=30, on_preview=preview, retry=False)
        outcome = {"valid":3-len(result["local"])}
    except Exception as exc:
        outcome = {"error":runtime.message(exc)}
    finally:
        timing.current.reset(token)
    start = trace.api or trace.started
    return dict(model=model, attempts=trace.attempts, chars=trace.chars,
                first_ms=round((trace.first-start)*1000) if trace.first else None,
                preview_ms=round((trace.preview-start)*1000) if trace.preview else None,
                total_ms=round((monotonic()-start)*1000), **outcome)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live",action="store_true",help="one billable call per model, no retries")
    p.add_argument("--base",required=True)
    p.add_argument("models",nargs="+")
    args = p.parse_args()
    if not args.live or urlsplit(args.base).scheme != "https" or not os.environ.get("LLM_API_KEY"):
        p.error("Provide --live, an HTTPS base URL, and LLM_API_KEY.")
    import openai
    for model in dict.fromkeys(args.models):
        print(json.dumps(measure(args.base,model),ensure_ascii=False),flush=True)
