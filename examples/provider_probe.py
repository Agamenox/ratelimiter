"""One low-volume chat probe per selected provider. Requires httpx.

Run from the checkout with python3 -m examples.provider_probe for offline checks.
Live mode requires --live and explicit credential file paths. Never pass raw keys.
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from ratelimiter import RateLimitedHTTPError, RateLimiter, call_with_retry


@dataclass(frozen=True)
class Target:
    url: str
    plan_model: str
    api_model: str
    key_prefix: str


TARGETS = {
    "nvidia": Target(
        "https://integrate.api.nvidia.com/v1/chat/completions",
        "nemotron-3-super",
        "nvidia/nemotron-3-super-120b-a12b",
        "nvapi-",
    ),
    "minimax": Target(
        "https://api.minimax.io/v1/chat/completions",
        "MiniMax-M3",
        "MiniMax-M3",
        "sk-cp-",
    ),
}
PLANS = Path(__file__).resolve().parents[1] / "plans.yaml"


def read_key(path: Path, target: Target) -> str:
    key = path.expanduser().read_text(encoding="utf-8").strip()
    if not key.startswith(target.key_prefix) or not re.fullmatch(r"[A-Za-z0-9._-]+", key):
        raise ValueError("unexpected credential format")
    return key


def probe(name, limiter, client, key):
    target = TARGETS[name]
    model = target.plan_model
    if limiter.registry.get(name, model) is None:
        raise ValueError("unregistered model")
    report = {"provider": name, "model": target.api_model, "http": None, "posts": 0}

    def send():
        report["posts"] += 1
        response = client.post(
            target.url,
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": target.api_model,
                "messages": [{"role": "user", "content": "Reply OK."}],
                "max_tokens": 16,
                "stream": False,
            },
        )
        report["http"] = response.status_code
        response.raise_for_status()
        return response

    start = time.monotonic()
    try:
        # A hard cap of one HTTP attempt. Never retry a real probe to trigger 429s.
        response = call_with_retry(
            limiter, name, model, send, max_retries=0, estimated_tokens_fn=lambda: 64
        )
    except RateLimitedHTTPError:
        report["result"] = "remote_429" if report["http"] == 429 else "local_block"
    except httpx.HTTPStatusError:
        report["result"] = "http_error"
    except httpx.RequestError as exc:
        report["result"] = type(exc).__name__
        cause = exc
        while cause is not None:
            if isinstance(cause, socket.gaierror):
                report["result"] = "dns_error"
                break
            cause = cause.__cause__ or cause.__context__
    else:
        try:
            data = response.json()
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("choices"), list) and data["choices"]:
            report["result"] = "completion"
            usage = data.get("usage")
            if isinstance(usage, dict) and type(usage.get("total_tokens")) is int:
                report["reported_tokens"] = usage["total_tokens"]
        else:
            report["result"] = "invalid_completion"
            base = data.get("base_resp") if isinstance(data, dict) else None
            if isinstance(base, dict) and type(base.get("status_code")) is int:
                report["provider_error_code"] = base["status_code"]
    report["elapsed_ms"] = round((time.monotonic() - start) * 1000)
    state = limiter.status(name, model)
    report["rpm_used"] = state["rpm_used"]
    report["retry_after"] = round(state["retry_after"], 3)
    return report


def offline():
    """Run the exact client request path with fake auth and a virtual clock."""
    check_cooldown("nvidia", "minimax", 120)
    check_cooldown("minimax", "nvidia", 300)


def check_cooldown(limited, independent, duration):
    now = 0
    limiter = RateLimiter.from_yaml(PLANS, clock=lambda: now, max_wait=0)
    sent = []

    def respond(request):
        if request.headers["authorization"] != "Bearer fake":
            raise RuntimeError("unexpected offline credentials")
        sent.append((now, str(request.url), json.loads(request.content)["model"]))
        if len(sent) == 1:
            return httpx.Response(429, headers={"Retry-After": str(duration)})
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    with httpx.Client(transport=httpx.MockTransport(respond), trust_env=False) as client:
        for now, provider, expected, delay in [
            (0, limited, "remote_429", duration),
            (5, limited, "local_block", duration - 5),
            (5, independent, "completion", 0),
            (duration - 0.001, limited, "local_block", 0.001),
            (duration, limited, "completion", 0),
        ]:
            report = probe(provider, limiter, client, "fake")
            print(json.dumps({"mode": "simulated", "second": now, **report}))
            if (report["result"], report["retry_after"]) != (expected, delay):
                raise RuntimeError("unexpected admission or cooldown")
    expected_calls = [
        (t, TARGETS[name].url, TARGETS[name].api_model)
        for t, name in [(0, limited), (5, independent), (duration, limited)]
    ]
    if sent != expected_calls:
        raise RuntimeError("unexpected upstream requests")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    for name in TARGETS:
        parser.add_argument(f"--{name}-key-file", type=Path)
    args = parser.parse_args()
    paths = {name: getattr(args, f"{name}_key_file") for name in TARGETS}
    if not args.live:
        if any(paths.values()):
            parser.error("Use --live to enable credential files")
        offline()
        return 0
    if not any(paths.values()):
        parser.error("Specify at least one provider key file")
    limiter = RateLimiter.from_yaml(PLANS, max_wait=0)
    success = True
    with httpx.Client(timeout=25, follow_redirects=False, trust_env=False) as client:
        for name, path in paths.items():
            if not path:
                continue
            try:
                key = read_key(path, TARGETS[name])
            except (OSError, ValueError):
                report = {"provider": name, "result": "credential_file_error"}
            else:
                report = probe(name, limiter, client, key)
            print(json.dumps({"mode": "live", **report}), flush=True)
            success = success and report["result"] == "completion"
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
