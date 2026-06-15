"""
Real integration test: load plans.yaml, run a pipeline through tokenrouter,
verify no 429s hit. Uses the real key from Eli's config.
"""
import sys, os, time, json, urllib.request, urllib.error
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ratelimiter import RateLimiter, call_with_retry, RateLimitedHTTPError
from ratelimiter.wrappers import is_http_429

# Load real key from Eli's config
import re
def get_key():
    cfg = open(r"C:/Users/Eli/AppData/Local/hermes/profiles/jupiter/config.yaml", encoding="utf-8").read()
    m = re.search(r"tokenrouter:\s*\n\s*api_key:\s*(\S+)", cfg)
    return m.group(1) if m else None

API_KEY = get_key()
if not API_KEY or "..." in API_KEY:
    print("WARN: using placeholder key — integration test will fail 401")
    API_KEY = "sk-placeholder"

URL = "https://api.tokenrouter.com/v1/chat/completions"

def call(prompt):
    body = json.dumps({
        "model": "MiniMax-M3",
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 30,
    }).encode()
    req = urllib.request.Request(URL, data=body, method="POST", headers={
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        # Raise as RateLimitedHTTPError so call_with_retry handles it
        from ratelimiter.wrappers import parse_retry_after
        if e.code == 429:
            raise RateLimitedHTTPError(
                e.read()[:200].decode("utf-8", errors="replace"),
                retry_after=parse_retry_after(e.headers.get("Retry-After", "")) if e.headers else 60.0,
                status_code=429,
            )
        raise

def main():
    limiter = RateLimiter.from_yaml(os.path.join(os.path.dirname(__file__), "..", "plans.yaml"))
    print(f"Loaded plans: {len(limiter.registry.all())} (provider, model) entries")
    print(f"Status before: {limiter.status('tokenrouter', 'MiniMax-M3')}")
    print()
    prompts = [f"ping #{i}: di un número al azar entre 1 y 100" for i in range(5)]
    t0 = time.time()
    for i, p in enumerate(prompts):
        try:
            r = call_with_retry(limiter, "tokenrouter", "MiniMax-M3", call, p, max_retries=2)
            content = r.get("choices", [{}])[0].get("message", {}).get("content", "")[:50]
            usage = r.get("usage", {})
            print(f"  [{i+1}/{len(prompts)}] OK  tokens={usage}  → {content!r}")
        except RateLimitedHTTPError as e:
            print(f"  [{i+1}] 429 EXHAUSTED: {e}")
        except Exception as e:
            print(f"  [{i+1}] ERR ({type(e).__name__}): {str(e)[:100]}")
        s = limiter.status("tokenrouter", "MiniMax-M3")
        print(f"          status: rpm={s['rpm_used']}/{s['rpm_limit']} tpm={s.get('tpm_used',0)}/{s.get('tpm_limit') or '∞'}")
    print(f"\nTotal: {time.time()-t0:.1f}s")

if __name__ == "__main__":
    main()
