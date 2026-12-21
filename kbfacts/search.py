"""Deterministic BM25 over heading-level fragments of markdown notes.

It stands in for what an agent gets when it searches the vault: the top
fragments for a question, with no model involved.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

K1 = 1.5
B = 0.75
MAX_CHARS = 2000
TOKEN = re.compile(r"[a-z0-9]+")
COMPOUND = re.compile(r"[a-z0-9]+(?:[.#/-][a-z0-9]+)+")
STOP = frozenset("a an and are does for in is of the to what which".split())


@dataclass(frozen=True)
class Fragment:
    """One retrievable piece of a note."""

    note: str
    heading: str
    text: str


def tokens(text: str) -> list[str]:
    """Lowercase words plus compounds such as `spec-runner` or `2.0.0`."""
    low = text.lower()
    words = [word for word in TOKEN.findall(low) if word not in STOP]
    return words + COMPOUND.findall(low)


def fragments(note: str, text: str) -> list[Fragment]:
    """A note split at headings; a long section is cut on line boundaries."""
    body = text.partition("\n---\n")[2] if text.startswith("---") else text
    sections: list[tuple[str, list[str]]] = [("", [])]
    for line in body.splitlines():
        if line.startswith("#"):
            sections.append((line, []))
        else:
            sections[-1][1].append(line)
    result = []
    for heading, lines in sections:
        piece: list[str] = []
        size = 0
        for line in [*lines, None]:
            if line is None or (size + len(line) > MAX_CHARS and piece):
                if any(item.strip() for item in piece):
                    result.append(Fragment(note, heading, "\n".join([heading, *piece])))
                piece, size = [], 0
            if line is not None:
                piece.append(line)
                size += len(line) + 1
    return result


class Index:
    """BM25 index over a fixed list of fragments."""

    def __init__(self, corpus: list[Fragment]) -> None:
        self.corpus = corpus
        self.counts = [Counter(tokens(f"{item.note} {item.text}")) for item in corpus]
        self.lengths = [sum(count.values()) for count in self.counts]
        self.mean = sum(self.lengths) / max(len(corpus), 1)
        self.frequency: Counter[str] = Counter()
        for count in self.counts:
            self.frequency.update(count.keys())

    def score(self, query: list[str], index: int) -> float:
        """The BM25 score of one fragment for the query terms."""
        total = 0.0
        norm = K1 * (1 - B + B * self.lengths[index] / self.mean)
        for term in set(query):
            hits = self.counts[index].get(term, 0)
            if hits:
                seen = self.frequency[term]
                idf = math.log(1 + (len(self.corpus) - seen + 0.5) / (seen + 0.5))
                total += idf * hits * (K1 + 1) / (hits + norm)
        return total

    def search(self, question: str, k: int) -> list[Fragment]:
        """The top k fragments; ties break by note path and position."""
        query = tokens(question)
        ranked = sorted(
            (-self.score(query, index), item.note, index)
            for index, item in enumerate(self.corpus)
        )
        return [self.corpus[index] for score, _, index in ranked[:k] if score < 0]
