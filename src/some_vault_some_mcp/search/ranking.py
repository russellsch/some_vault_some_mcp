"""Bounded candidate ordering, score conversion and pooled BM25 scoring."""

import heapq
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

_WORDS = re.compile(r"\w+")
# Hybrid scoring weights shared by local and multi-vault ranking.
_SEMANTIC_WEIGHT = 0.7
_KW_WEIGHT = 0.3
_BOOST_FACTOR = 1.2


def _distinct_title(path: str, title) -> str | None:
    if not isinstance(title, str):
        return None
    clean = title.strip()
    if not clean or clean.casefold() == Path(path).stem.strip().casefold():
        return None
    return title


def _score_int(score: float) -> int:
    return int(round(min(1.0, max(0.0, float(score))) * 100))


@dataclass
class _Candidate:
    # Heap root is the least desirable hit, including tie order.
    key: tuple
    hit: dict = field(compare=False)

    def __lt__(self, other):
        return self.key > other.key


class _Best:
    def __init__(self, limit):
        self.limit = limit
        self.heap = []
        self.count = 0

    def add(self, key, hit):
        self.count += 1
        candidate = _Candidate(key, hit)
        if len(self.heap) < self.limit:
            heapq.heappush(self.heap, candidate)
        elif key < self.heap[0].key:
            heapq.heapreplace(self.heap, candidate)

    def hits(self):
        return [entry.hit for entry in sorted(self.heap, key=lambda entry: entry.key)]

    def extend(self, other):
        for candidate in other.heap:
            self.add(candidate.key, candidate.hit)
        self.count += other.count - len(other.heap)


@dataclass
class _Bm25:
    terms: set[str]
    count: int = 0
    total_length: int = 0
    frequency: Counter = field(default_factory=Counter)
    maximum: float = 0.0

    def stats(self, vault, row):
        tokens = Counter(_WORDS.findall(row["content"].casefold()))
        self.count += 1
        self.total_length += tokens.total()
        self.frequency.update(self.terms.intersection(tokens))

    def score(self, row):
        if not self.total_length or not self.terms:
            return 0.0
        tokens = Counter(_WORDS.findall(row["content"].casefold()))
        average = self.total_length / self.count
        length_factor = 1.2 * (0.25 + 0.75 * tokens.total() / average)
        return math.fsum(math.log1p((self.count - self.frequency[term] + 0.5) / (self.frequency[term] + 0.5))
                         * 2.2 * tokens[term] / (tokens[term] + length_factor)
                         for term in self.terms if tokens[term])

    def observe(self, vault, row):
        self.maximum = max(self.maximum, self.score(row))


def _rank_candidate(best, vector, bm25, vault, row):
    values = row["vector"]
    norm = math.hypot(*values)
    cosine = max(0.0, min(1.0, math.fsum(q * (v / norm) for q, v in zip(vector, values))))
    score = cosine
    if bm25 is not None:
        keyword = bm25.score(row) / bm25.maximum if bm25.maximum else 0.0
        score = _SEMANTIC_WEIGHT * cosine + _KW_WEIGHT * keyword
        if cosine and keyword:
            score *= _BOOST_FACTOR
    path, content = row["file_path"], row["content"]
    hit = {"vault": vault, "path": path}
    if title := _distinct_title(path, row["title"]):
        hit["title"] = title
    if heading := row["heading"]:
        hit["heading"] = heading
    hit["score"] = _score_int(score)
    hit["snippet"] = content[:300]
    if len(content) > 300:
        hit["clipped"] = True
    hit.update(
        _digest=row["content_hash"],
        _source_start_byte=row["source_start_byte"],
        _source_end_byte=row["source_end_byte"],
    )
    best.add((-score, vault, path, row["source_start_byte"], row["chunk_index"]), hit)
