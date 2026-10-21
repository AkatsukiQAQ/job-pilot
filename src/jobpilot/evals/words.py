"""The labelling screen's wording, in whatever language the labeller reads.

Two reasons it is a data file rather than strings in the code: core modules may not carry CJK
literals (``tests/test_regions.py::test_core_code_has_no_cjk_literals``), and a human judging
eighteen categories at a glance needs them in the language they think in -- a category name read
in a second language is read a beat slower, and a slower read is a worse label. Adding a
language is dropping ``data/screen.<lang>.yaml`` next to the two that ship.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from importlib.resources import files
from typing import Any

import yaml

from jobpilot.domain import EmailCategory

PACKAGE = "jobpilot.evals"
FALLBACK_LANG = "en"


def _load(lang: str) -> dict[str, Any]:
    resource = files(PACKAGE) / "data" / f"screen.{lang}.yaml"
    if not resource.is_file():
        return {}
    doc = yaml.safe_load(resource.read_text(encoding="utf-8")) or {}
    return doc if isinstance(doc, dict) else {}


@dataclass
class Words:
    """One language's screen, with English underneath wherever it has a gap."""

    lang: str = FALLBACK_LANG
    categories: dict[str, str] = field(default_factory=dict)
    screen: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, lang: str) -> Words:
        base = _load(FALLBACK_LANG)
        chosen = _load(lang) if lang != FALLBACK_LANG else {}
        merged = cls(lang=lang)
        merged.categories = {**(base.get("categories") or {}), **(chosen.get("categories") or {})}
        merged.screen = {**(base.get("screen") or {}), **(chosen.get("screen") or {})}
        return merged

    def category(self, value: str | EmailCategory | None) -> str:
        if value is None:
            return "-"
        name = value.value if isinstance(value, EmailCategory) else str(value)
        return self.categories.get(name, name)

    def named(self, value: str | EmailCategory | None) -> str:
        """The reader's word plus the stored id, for the two lines that decide a keystroke."""
        if value is None:
            return "-"
        name = value.value if isinstance(value, EmailCategory) else str(value)
        word = self.categories.get(name)
        return f"{word} ({name})" if word and word != name else name

    def text(self, key: str) -> str:
        return self.screen.get(key, key)


def available_langs() -> list[str]:
    resource = files(PACKAGE) / "data"
    return sorted(
        path.name.split(".")[1]
        for path in resource.iterdir()
        if path.name.startswith("screen.") and path.name.endswith(".yaml")
    )


__all__ = ["FALLBACK_LANG", "Words", "available_langs"]
