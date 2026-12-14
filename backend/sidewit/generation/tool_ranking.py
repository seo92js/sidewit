"""Deterministic lexical relevance of saved Tools to a request (no LLM, no embeddings).

Used only when the full Tool catalog exceeds the selection budget: the most relevant Tools are
sent in full and the rest are left out. BM25 over character bigrams works for Korean, where
particles attach to words (`서울에`, `서울의`), as well as for space-separated languages.
"""

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence

_WORD = re.compile(r"[^\W_]+")
_K1 = 1.2
_B = 0.75


def terms(text: str) -> list[str]:
    """Whole words plus their character bigrams, case- and width-normalized."""
    found: list[str] = []
    for word in _WORD.findall(unicodedata.normalize("NFKC", text).casefold()):
        found.append(word)
        found.extend(word[i : i + 2] for i in range(len(word) - 1))
    return found


def rank(query: str, documents: Sequence[str]) -> list[int]:
    """Document indexes from most to least relevant to `query`. Ties keep document order,
    so equally relevant (or unrelated) Tools stay in catalog order."""
    bags = [Counter(terms(document)) for document in documents]
    if not bags:
        return []
    lengths = [sum(bag.values()) for bag in bags]
    average = sum(lengths) / len(lengths) or 1.0
    frequency = Counter(term for bag in bags for term in bag)
    count = len(bags)
    wanted = set(terms(query))

    def score(index: int) -> float:
        bag, length = bags[index], lengths[index]
        total = 0.0
        for term in sorted(wanted):  # fixed summation order: ties stay stable across runs
            occurrences = bag.get(term, 0)
            if not occurrences:
                continue
            idf = math.log(1 + (count - frequency[term] + 0.5) / (frequency[term] + 0.5))
            norm = occurrences + _K1 * (1 - _B + _B * length / average)
            total += idf * occurrences * (_K1 + 1) / norm
        return total

    scores = [score(index) for index in range(count)]
    return sorted(range(count), key=lambda index: -scores[index])
