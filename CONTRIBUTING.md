# Contributing

Thanks for considering a contribution. This project is small enough that a few
house rules keep it healthy.

## Setup

```bash
git clone https://github.com/Agamenox/ratelimiter.git
cd ratelimiter
pip install -e ".[dev]"
```

(`[dev]` extras pull in `pyyaml` and the test runner; only `pyyaml` is a hard
runtime dep.)

## Run the tests

```bash
python -m unittest discover -v -s tests
# or
python tests/test_limiter.py
```

The tests use a `FakeClock` so they finish in milliseconds with no real
sleeping. No external services are contacted.

## Pull request checklist

- [ ] Tests pass locally (`python tests/test_limiter.py`)
- [ ] New code has tests covering the happy path and at least one edge case
- [ ] Public API changes are documented in `README.md` and `references/api.md`
- [ ] New (provider, model) plans go in `plans.yaml` with realistic numbers
      and a `notes:` line explaining the source (empirical / docs / heuristic)
- [ ] Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/)
      (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`)

## Reporting a rate limit you measured

If you ran an empirical burst test against a provider and got different
numbers than what's in `plans.yaml`, please open an issue with:

- Provider and model
- Test methodology (sustained rate, burst, headers observed)
- Number of successful requests before 429
- 429 response body (sanitized)
- Timestamp and your geographic region (some limits vary by region)

That's the kind of data point that keeps this project useful.
