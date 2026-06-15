name: Rate limit data point
about: Report an empirically measured rate limit for a provider/model
labels: [data, providers]
---

This issue type feeds the `plans.yaml` registry. Real numbers keep the project
honest.

## Provider
(e.g. tokenrouter, openrouter, nvidia)

## Model
(e.g. MiniMax-M3, nvidia/nemotron-3-ultra-550b-a55b:free)

## Test methodology
- [ ] Burst (N parallel, measure when 429 starts)
- [ ] Sustained (X req/s for Y seconds)
- [ ] Sliding window observed
- [ ] Fixed window observed (e.g. resets on minute boundary)

## Numbers
- Successful requests before first 429:
- Window in seconds:
- Total test duration:
- 429 response body (sanitized):

## Headers observed
Which of these did the provider send on 200 and/or 429?
- [ ] `X-RateLimit-Limit` / `-Remaining` / `-Reset`
- [ ] `Retry-After`
- [ ] Nothing

## Region / account tier
(e.g. us-east-1, free tier, pro tier, enterprise)

## Date tested
YYYY-MM-DD
