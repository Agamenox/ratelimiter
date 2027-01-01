"""
Plan definitions for LLM rate limiting.

Each plan describes the limits a (provider, model) pair exposes. Limits are
expressed as:
    rpm  — requests per minute (sliding 60s window)
    tpm  — tokens per minute (sliding 60s window); None = unlimited
    rpd  — requests per day (sliding 24h window); None = unlimited
    burst — max requests allowed in a tight burst (defaults to rpm)
    tier — "free" | "paid" | "enterprise" | "local" (informational)
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Optional

import yaml


@dataclass
class ProviderLimits:
    """Rate limits for a (provider, model) pair. All fields optional except rpm."""
    rpm: int                                   # requests per minute
    tpm: Optional[int] = None                  # tokens per minute
    rpd: Optional[int] = None                  # requests per day
    burst: Optional[int] = None                # max burst (defaults to rpm)
    tier: str = "paid"                         # free | paid | enterprise | local
    notes: str = ""                            # human-readable note
    # 429 observation (filled in empirically)
    observed_rpm: Optional[int] = None
    observed_window: Optional[int] = None      # seconds (60 typically)

    def __post_init__(self):
        for name in ("rpm", "tpm", "rpd"):
            value = getattr(self, name)
            if value is None and name != "rpm":
                continue
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.burst is None:
            self.burst = self.rpm
        if self.tier not in ("free", "paid", "enterprise", "local"):
            raise ValueError(f"tier must be free/paid/enterprise/local, got {self.tier!r}")


class PlanRegistry:
    """
    Holds a mapping of (provider, model) → ProviderLimits.
    Supports glob patterns on the model field (e.g. 'lmstudio/*' or 'openrouter/*:free').
    """

    def __init__(self, plans: Optional[dict] = None):
        # Key: (provider, model_pattern) → ProviderLimits
        self._plans: dict[tuple[str, str], ProviderLimits] = {}
        # Wildcards: provider → list of (model_pattern, ProviderLimits)
        self._wildcards: dict[str, list[tuple[str, ProviderLimits]]] = {}
        if plans:
            for (prov, model), lim in plans.items():
                self.set(prov, model, lim)

    @classmethod
    def from_dict(cls, data: dict) -> PlanRegistry:
        """Load from a nested dict {provider: {model: limits_dict}}."""
        reg = cls()
        for provider, models in data.items():
            if isinstance(models, dict):
                for model, lim in models.items():
                    if isinstance(lim, dict):
                        lim = ProviderLimits(**lim)
                    reg.set(provider, model, lim)
            else:
                raise ValueError(f"Invalid plan structure for provider {provider!r}")
        return reg

    @classmethod
    def from_yaml(cls, path: str) -> PlanRegistry:
        """Load from a YAML file. Format:
        ```
        tokenrouter:
          MiniMax-M3:
            rpm: 300
            tier: free
        openrouter:
          "*:free":
            rpm: 20
            rpd: 200
            tier: free
        ```
        Wildcards in model field are allowed.
        """
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return cls.from_dict(data)

    def set(self, provider: str, model: str, limits: ProviderLimits) -> None:
        if "*" in model or "?" in model:
            self._wildcards.setdefault(provider, []).append((model, limits))
        else:
            self._plans[(provider, model)] = limits

    def get(self, provider: str, model: str) -> Optional[ProviderLimits]:
        # Exact match first
        if (provider, model) in self._plans:
            return self._plans[(provider, model)]
        # Wildcard match
        import fnmatch
        for pattern, limits in self._wildcards.get(provider, []):
            if fnmatch.fnmatch(model, pattern):
                return limits
        return None

    def all(self) -> dict[tuple[str, str], ProviderLimits]:
        out = dict(self._plans)
        for prov, lst in self._wildcards.items():
            for pat, lim in lst:
                out[(prov, pat)] = lim
        return out

    def to_dict(self) -> dict:
        out: dict = {}
        for (prov, model), lim in self.all().items():
            out.setdefault(prov, {})[model] = asdict(lim)
        return out

    def to_yaml(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            yaml.safe_dump(self.to_dict(), f, sort_keys=False, allow_unicode=True)
