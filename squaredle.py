#!/usr/bin/env python3
"""The day's word game: a Squaredle-style 4x4 grid.

    uv run squaredle.py                    # today's grid and its answers
    uv run squaredle.py --date 2026-01-01  # some other day's
    uv run squaredle.py --seed anything    # a one-off grid
    uv run squaredle.py --tries            # how hard each grid was to find

The rules, for reference: trace a word by stepping between touching tiles —
all eight neighbours, turns allowed — using each tile at most once per word.
Words are four letters or longer. Every tile is reachable in at least one
answer, so nothing on the grid is dead weight.

`generate()` is what `daily.py` calls; everything else here supports it. The
grid is seeded from the edition's date, so rebuilding the same day's paper
produces the same puzzle and does not shuffle a half-finished game out from
under the reader.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import random
import re
from pathlib import Path

DICTIONARY = "/usr/share/dict/words"

# Letter frequencies in English text, as percentages. Uniform letters make
# mostly unplayable grids — a corner of J, V, X and Z has nothing in it — so
# the tiles are drawn against this instead.
WEIGHTS = {
    "e": 12.7, "t": 9.1, "a": 8.2, "o": 7.5, "i": 7.0, "n": 6.7, "s": 6.3,
    "h": 6.1, "r": 6.0, "d": 4.3, "l": 4.0, "c": 2.8, "u": 2.8, "m": 2.4,
    "w": 2.4, "f": 2.2, "g": 2.0, "y": 2.0, "p": 1.9, "b": 1.5, "v": 1.0,
    "k": 0.8, "j": 0.15, "x": 0.15, "q": 0.10, "z": 0.07,
}

VOWELS = frozenset("aeiou")
PLAIN = re.compile(r"[a-z]+$")   # no punctuation, no capitals
END = "."                        # trie terminal; never a letter


# --------------------------------------------------------------------------- #
# Dictionary
# --------------------------------------------------------------------------- #
def load_words(path: str, min_length: int, max_length: int) -> set[str]:
    """The playable words from a word-per-line dictionary.

    The system dictionary carries proper nouns (`Aachen`) and possessives
    (`cat's`) alongside ordinary words. Insisting on lowercase letters only
    drops both: the possessives are the punctuation to strip, and the proper
    nouns are not fair game in a word puzzle. What is left is about 63,000
    words, of which roughly 60,000 are long enough to appear here.
    """
    text = Path(path).read_text(encoding="utf-8", errors="ignore")
    return {
        word
        for word in map(str.strip, text.splitlines())
        if min_length <= len(word) <= max_length and PLAIN.match(word)
    }


def build_trie(words: set[str]) -> dict:
    """A nested-dict trie, each terminal node holding the word that ends there.

    The search below walks this rather than the word list: a path whose
    letters spell no prefix of any word is abandoned at the letter that made
    it hopeless, which is what makes solving a grid cheap enough to do
    thousands of times while hunting for a good one.
    """
    root: dict = {}
    for word in words:
        node = root
        for letter in word:
            node = node.setdefault(letter, {})
        node[END] = word
    return root


# --------------------------------------------------------------------------- #
# The grid
# --------------------------------------------------------------------------- #
def neighbours(size: int) -> dict[int, tuple[int, ...]]:
    """Cell index -> its touching cells, on a size x size board."""
    adj = {}
    for cell in range(size * size):
        row, col = divmod(cell, size)
        adj[cell] = tuple(
            (row + dr) * size + (col + dc)
            for dr in (-1, 0, 1)
            for dc in (-1, 0, 1)
            if (dr or dc) and 0 <= row + dr < size and 0 <= col + dc < size
        )
    return adj


def solve(letters: list[str], trie: dict, adj: dict) -> dict[str, tuple[int, ...]]:
    """Every dictionary word traceable through the grid, with a path for each.

    Depth-first from each cell, following the trie. The path is kept so the
    caller can check that no tile is stranded outside every answer.
    """
    found: dict[str, tuple[int, ...]] = {}
    path: list[int] = []
    seen = [False] * len(letters)

    def walk(cell: int, node: dict) -> None:
        word = node.get(END)
        if word is not None and word not in found:
            found[word] = tuple(path)
        for nxt in adj[cell]:
            if seen[nxt]:
                continue
            child = node.get(letters[nxt])
            if child is None:
                continue
            seen[nxt] = True
            path.append(nxt)
            walk(nxt, child)
            path.pop()
            seen[nxt] = False

    for cell, letter in enumerate(letters):
        node = trie.get(letter)
        if node is None:
            continue
        seen[cell] = True
        path.append(cell)
        walk(cell, node)
        path.pop()
        seen[cell] = False
    return found


# --------------------------------------------------------------------------- #
# Generation
# --------------------------------------------------------------------------- #
def generate(sec: dict, stamp: str) -> dict:
    """Build one puzzle for the given edition date.

    Deal a weighted random grid, solve it, and keep the first one that reads
    like a puzzle rather than an accident: enough words to work at, few enough
    to finish, one long word to aim for, and no tile left out of every answer.
    Rejection sampling is crude but a grid solves in about a millisecond, so
    the search costs a second or two.

    Raises if no grid passes inside `attempts`, which `daily.py` catches — a
    missing puzzle costs the paper the puzzle, not the edition.
    """
    size = sec.get("size", 4)
    cells = size * size
    min_length = sec.get("min_length", 4)
    lo = sec.get("min_words", 10)
    hi = sec.get("max_words", 50)
    min_longest = sec.get("min_longest", 6)
    attempts = sec.get("attempts", 20000)

    # A grid short of vowels almost never passes the word count, and one
    # drowning in them plays as mush. Rejecting on the letters alone is far
    # cheaper than solving first, so it goes before the search.
    min_vowels = sec.get("min_vowels", round(cells * 0.25))
    max_vowels = sec.get("max_vowels", round(cells * 0.45))

    words = load_words(sec.get("dictionary", DICTIONARY), min_length, cells)
    if not words:
        raise RuntimeError(f"no usable words in {sec.get('dictionary', DICTIONARY)}")
    trie = build_trie(words)
    adj = neighbours(size)
    alphabet, weights = zip(*WEIGHTS.items())

    # Seeded from the date (unless overridden), so the day's grid is a
    # function of the day: rebuilding the paper reprints the same puzzle.
    rng = random.Random(f"squaredle/{size}/{min_length}/{sec.get('seed') or stamp}")

    for attempt in range(1, attempts + 1):
        letters = rng.choices(alphabet, weights=weights, k=cells)
        if not min_vowels <= sum(letter in VOWELS for letter in letters) <= max_vowels:
            continue
        found = solve(letters, trie, adj)
        if not lo <= len(found) <= hi:
            continue
        if not found or max(map(len, found)) < min_longest:
            continue
        if len({cell for path in found.values() for cell in path}) < cells:
            continue  # a tile no answer touches
        return _puzzle(letters, sorted(found), size, min_length, attempt)

    raise RuntimeError(f"no grid met the criteria in {attempts} attempts")


def _puzzle(letters: list[str], answers: list[str], size: int,
            min_length: int, attempt: int) -> dict:
    """Package a solved grid for the template.

    The answers ride along in the page — they have to, the page is static and
    plays offline — so they are base64'd. That is not a secret, just a hedge
    against a stray View Source spoiling the puzzle.
    """
    packed = base64.b64encode("\n".join(answers).encode("utf-8")).decode("ascii")
    lengths = sorted({len(word) for word in answers})
    return {
        "game": "squaredle",
        # Identifies the puzzle to the page's saved progress. It covers the
        # grid and the answers, so any change to either starts a new game.
        "id": hashlib.sha256(
            f"{size}:{min_length}:{''.join(letters)}:{packed}".encode()
        ).hexdigest()[:12],
        "size": size,
        "cells": "".join(letters).upper(),
        "min_length": min_length,
        "words": answers,
        "packed": packed,
        "total": len(answers),
        "longest": max(map(len, answers)),
        "counts": [
            {"length": n, "count": sum(1 for w in answers if len(w) == n)}
            for n in lengths
        ],
        "attempt": attempt,
    }


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="Generate a Squaredle-style grid.")
    ap.add_argument("--date", default=dt.date.today().isoformat())
    ap.add_argument("--seed", help="override the date as the grid's seed")
    ap.add_argument("--dictionary", default=DICTIONARY)
    ap.add_argument("--size", type=int, default=4)
    ap.add_argument("--min-length", type=int, default=4)
    ap.add_argument("--min-words", type=int, default=10)
    ap.add_argument("--max-words", type=int, default=50)
    ap.add_argument("--min-longest", type=int, default=6)
    ap.add_argument("--quiet", action="store_true", help="print the grid only")
    args = ap.parse_args()

    puzzle = generate(
        {
            "seed": args.seed,
            "dictionary": args.dictionary,
            "size": args.size,
            "min_length": args.min_length,
            "min_words": args.min_words,
            "max_words": args.max_words,
            "min_longest": args.min_longest,
        },
        args.date,
    )

    size = puzzle["size"]
    for row in range(size):
        print("  " + " ".join(puzzle["cells"][row * size : (row + 1) * size]))
    if args.quiet:
        return 0
    print(
        f"\n{puzzle['total']} words, longest {puzzle['longest']}, "
        f"grid {puzzle['attempt']} of the deal, id {puzzle['id']}"
    )
    for group in puzzle["counts"]:
        words = [w for w in puzzle["words"] if len(w) == group["length"]]
        print(f"\n{group['length']} letters ({group['count']}):")
        print("  " + " ".join(words))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
