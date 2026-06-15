"""
Example: using ratelimiter with Eli's actual stack.
"""

import urllib.request
import json
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ratelimiter import RateLimiter, call_with_retry, RateLimitedHTTPError


# ------------------------------------------------------------------
# 1) Load plans from YAML
# ------------------------------------------------------------------
limiter = RateLimiter.from_yaml(os.path.join(os.path.dirname(__file__), "..", "plans.yaml"))


# ------------------------------------------------------------------
# 2) Build a tokenrouter call
# ------------------------------------------------------------------
API_KEY = "YOUR_TOKENROUTER_KEY"
API_URL = "https://api.tokenrouter.com/v1/chat/completions"

def call_tokenrouter(prompt: str, model: str = "MiniMax-M3") -> str:
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 200,
    }).encode()
    req = urllib.request.Request(
        API_URL, data=payload, method="POST",
        headers={
            "Authorization": f"Bearer {API_KEY}",
            "Content-Type": "application/json",
        }
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        body = json.loads(r.read())
        return body["choices"][0]["message"]["content"]


# ------------------------------------------------------------------
# 3) Wrap with rate limit + auto-429 retry
# ------------------------------------------------------------------
def tokenrouter_safe(prompt: str, model: str = "MiniMax-M3") -> str:
    return call_with_retry(
        limiter, "tokenrouter", model,
        call_tokenrouter, prompt, model,
        max_retries=5,
    )


# ------------------------------------------------------------------
# 4) Pipeline usage
# ------------------------------------------------------------------
if __name__ == "__main__":
    prompts = ["hola", "¿qué es Python?", "dame un chiste corto"] * 5

    for i, p in enumerate(prompts):
        try:
            ans = tokenrouter_safe(p)
            print(f"[{i+1:2d}/{len(prompts)}] {p!r:40s} → {ans[:60]!r}")
        except RateLimitedHTTPError as e:
            print(f"[{i+1:2d}] FAILED: {e}")
        # Print status every 5 calls
        if (i + 1) % 5 == 0:
            s = limiter.status("tokenrouter", "MiniMax-M3")
            print(f"     [status] rpm={s['rpm_used']}/{s['rpm_limit']} tier={s['tier']}")
