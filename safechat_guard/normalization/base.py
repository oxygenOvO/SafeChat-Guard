from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class NormalizationStep:
    normalizer: str
    before: str
    after: str
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        return self.before != self.after


@dataclass(frozen=True)
class NormalizationResult:
    original_text: str
    normalized_text: str
    steps: list[NormalizationStep]
    adversarial_text: str | None = None
    adversarial_to_normalized: tuple[int, ...] = ()

    def trace_payload(self) -> dict[str, Any]:
        adversarial = self.adversarial_text or self.normalized_text
        return {
            "status": "executed",
            "normalized_text": self.normalized_text,
            "adversarial_text": adversarial,
            "changed": self.normalized_text != self.original_text or adversarial != self.original_text,
            "steps": [
                {"normalizer": step.normalizer, "before": step.before, "after": step.after}
                for step in self.steps
            ],
        }


class BaseNormalizer(Protocol):
    name: str
    enabled: bool

    def normalize(self, text: str) -> tuple[str, dict[str, Any]]:
        ...
