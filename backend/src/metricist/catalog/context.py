"""The metric definitions a question needs, as the text the model sees.

Selection is deterministic: words in the question are matched against
each definition's name, synonyms, description and dimensions, and the
best-scoring definitions come first, ties broken by name. The model only
ever sees what this module renders: names, descriptions, units and
dimensions. Tables, columns, metric names and labels behind a definition
stay out, and a dimension or text that config doesn't allow, or marks
sensitive, is never rendered, even if a definition got past the loader.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from metricist.catalog.loader import Catalog, mentions, sensitive_fields
from metricist.config import Config
from metricist.domain.catalog import MetricDefinition
from metricist.policy.engine import allowlist

MAX_DEFINITIONS = 8

# Words that say nothing about which metric is meant.
_STOPWORDS = frozenset(
    """a an and are as at be by did do does for from how in is it last many me
    much of on or over past per show the this to was were what when which who
    with during since between than vs versus compare compared today yesterday
    day days week weeks month months quarter quarters year years hour hours
    minute minutes now current previous ago""".split()
)

# Weights: a hit on the name or a synonym says far more than one in prose.
_NAME = 3
_TEXT = 1


def words(text: str) -> set[str]:
    """Lower-case word stems: plurals fold onto the singular."""
    found: set[str] = set()
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        # Single letters are leftovers like the "s" in "what's".
        if word in _STOPWORDS or len(word) < 2:
            continue
        found.add(word[:-1] if len(word) > 3 and word.endswith("s") else word)
    return found


@dataclass(frozen=True)
class CatalogContext:
    definitions: tuple[MetricDefinition, ...]
    # The only catalog text that goes into a prompt.
    text: str


class ContextBuilder:
    def __init__(self, catalog: Catalog, config: Config) -> None:
        self._catalog = catalog
        self._sensitive = sensitive_fields(config)
        self._allowed = {
            source.name: {
                entity.name: {f.name for f in entity.fields if not f.sensitive}
                for entity in allowlist(source).entities
            }
            for source in config.sources
        }

    def select(
        self, question: str, limit: int = MAX_DEFINITIONS
    ) -> list[MetricDefinition]:
        """The definitions that match the question, best first."""
        asked = words(question)
        scored = [
            (self._score(asked, d), d.name, d)
            for d in self._catalog.definitions
            if self._safe(d)
        ]
        ranked = sorted((s for s in scored if s[0] > 0), key=lambda s: (-s[0], s[1]))
        return [d for _, _, d in ranked[:limit]]

    def build(self, question: str) -> CatalogContext:
        chosen = self.select(question)
        return CatalogContext(definitions=tuple(chosen), text=self.render(chosen))

    def render(self, definitions: Sequence[MetricDefinition]) -> str:
        blocks: list[str] = []
        for d in definitions:
            if not self._safe(d):
                continue
            dimensions = self.dimensions(d)
            blocks.append(
                "\n".join(
                    [
                        f"metric: {d.name} (version {d.version})",
                        f"  description: {d.description}",
                        f"  unit: {d.unit}",
                        f"  dimensions: {', '.join(dimensions) or 'none'}",
                    ]
                )
            )
        return "\n\n".join(blocks)

    def _score(self, asked: set[str], d: MetricDefinition) -> int:
        named = words(" ".join([d.name.replace("_", " "), *d.synonyms]))
        described = words(" ".join([d.description, *d.dimensions]))
        return _NAME * len(asked & named) + _TEXT * len(asked & (described - named))

    def dimensions(self, d: MetricDefinition) -> list[str]:
        """The definition's dimensions that config allows and doesn't mark sensitive."""
        target = d.plan.table if d.plan.kind == "postgres" else d.plan.metric
        allowed = self._allowed.get(d.source, {}).get(target, set())
        return [name for name in d.dimensions if name in allowed]

    def _safe(self, d: MetricDefinition) -> bool:
        """False for definitions whose text names a sensitive field."""
        text = " ".join([d.name, d.description, *d.synonyms])
        return d.source in self._allowed and not mentions(
            text, self._sensitive.get(d.source, set())
        )
