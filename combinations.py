#!/usr/bin/env python3
"""The day's other game: a Combinations grid of word chunks.

    uv run combinations.py                    # today's chunks and its answers
    uv run combinations.py --date 2026-01-01  # some other day's
    uv run combinations.py --seed anything    # a one-off grid
    uv run combinations.py --quiet            # the chunks alone

The rules: build a word by picking two to four of the twelve chunks, each at
most once, in any order. The corner of a chunk counts the answers still to
find that use it, and a chunk with nothing left in it greys out.

`generate()` is what `daily.py` calls. Like `squaredle.generate` it is seeded
from the edition's date, so rebuilding the paper reprints the same puzzle.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import random
from collections import Counter

# The two games agree on what counts as a playable word — lowercase letters
# only, which drops the system dictionary's possessives and proper nouns — so
# they share the one loader rather than each keeping its own rule.
from squaredle import DICTIONARY, load_words

# Chunks are cut from real words, and short ones combine far more freely: a
# grid of four-letter chunks makes almost nothing. These weights are what a
# split leans on, not a hard limit.
LENGTHS = {2: 6, 3: 3, 4: 1}


# --------------------------------------------------------------------------- #
# Chunks
# --------------------------------------------------------------------------- #
def cut(rng: random.Random, word: str, weights: dict[int, int]) -> list[str] | None:
    """Cut a word into chunks, favouring the shorter lengths.

    Returns None when the word cannot be cut at all — a five-letter word has
    no split into pieces of two or four, for instance.
    """
    shortest = min(weights)
    pieces, at = [], 0
    while at < len(word):
        left = len(word) - at
        options = [
            n for n in weights
            if n <= left and (left == n or left - n >= shortest)
        ]
        if not options:
            return None
        take = rng.choices(options, [weights[n] for n in options])[0]
        pieces.append(word[at : at + take])
        at += take
    return pieces


def deal(rng: random.Random, seeds: list[str], weights: dict[int, int],
         count: int) -> list[str]:
    """A starting set of chunks, cut from random words."""
    chunks: list[str] = []
    for _ in range(400):
        if len(chunks) >= count:
            break
        for piece in cut(rng, rng.choice(seeds), weights) or []:
            if piece not in chunks and len(chunks) < count:
                chunks.append(piece)
    return chunks


def solve(chunks: list[str], words: set[str], most: int) -> dict[str, list[tuple]]:
    """Every word spellable from distinct chunks, with each way of spelling it.

    Exhaustive, and cheap enough to be: twelve chunks in runs of two to four
    is under fourteen thousand strings to look up, so a grid solves in a few
    milliseconds and the search below can afford to try thousands.
    """
    found: dict[str, list[tuple]] = {}

    def walk(spelled: str, used: tuple[int, ...]) -> None:
        if len(used) >= 2 and spelled in words:
            found.setdefault(spelled, []).append(used)
        if len(used) == most:
            return
        for i, chunk in enumerate(chunks):
            if i not in used:
                walk(spelled + chunk, used + (i,))

    walk("", ())
    return found


def uses(found: dict[str, list[tuple]], count: int) -> Counter:
    """How many answers each chunk appears in."""
    tally: Counter = Counter({i: 0 for i in range(count)})
    for ways in found.values():
        for i in {i for way in ways for i in way}:
            tally[i] += 1
    return tally


# --------------------------------------------------------------------------- #
# Generation
# --------------------------------------------------------------------------- #
def generate(sec: dict, stamp: str) -> dict:
    """Build one grid of chunks for the given edition date.

    A grid cut straight from random words holds about ten answers, which is a
    thin puzzle, so the search climbs: solve, find the chunk carrying the
    least, swap it for a fresh one, and keep the swap if it found more words
    without overshooting. That walks a grid up into the target range in a
    couple of dozen steps. It stops the moment the grid is good rather than
    running to the top, because a grid stuffed with every word it can hold is
    mostly obscure ones.

    Raises if nothing passes, which `daily.py` catches: a missing puzzle costs
    the paper the puzzle, not the edition.
    """
    count = sec.get("chunks", 12)
    most = sec.get("max_pieces", 4)
    lo = sec.get("min_words", 18)
    hi = sec.get("max_words", 32)
    long_words = sec.get("min_long_words", 3)
    deals = sec.get("deals", 60)
    steps = sec.get("steps", 120)
    weights = {int(k): v for k, v in sec.get("chunk_lengths", LENGTHS).items()}

    words = load_words(sec.get("dictionary", DICTIONARY), 2 * min(weights), 60)
    # Sorted, and it matters: `words` is a set, Python randomises string
    # hashing per process, and an unsorted list off a set would hand the RNG a
    # different deck every run. The grid has to be a function of the date.
    seeds = sorted(w for w in words if 5 <= len(w) <= 11)
    if not seeds:
        raise RuntimeError(f"no usable words in {sec.get('dictionary', DICTIONARY)}")

    rng = random.Random(f"combinations/{count}/{sec.get('seed') or stamp}")

    for attempt in range(1, deals + 1):
        chunks = deal(rng, seeds, weights, count)
        if len(chunks) < count:
            continue
        found = solve(chunks, words, most)
        for _ in range(steps):
            if lo <= len(found) <= hi and playable(found, count, long_words):
                return _puzzle(chunks, found, sec, attempt)

            # Replace whichever chunk is pulling the least weight. Ties are
            # broken at random so a stuck grid does not keep retrying one.
            tally = uses(found, count)
            fewest = min(tally.values())
            spare = rng.choice([i for i, n in tally.items() if n == fewest])

            pieces = cut(rng, rng.choice(seeds), weights) or []
            fresh = [p for p in pieces if p not in chunks]
            if not fresh:
                continue
            trial = list(chunks)
            trial[spare] = rng.choice(fresh)
            grown = solve(trial, words, most)
            if len(found) < len(grown) <= hi:
                chunks, found = trial, grown

    raise RuntimeError(f"no grid met the criteria in {deals} deals")


def playable(found: dict[str, list[tuple]], count: int, long_words: int) -> bool:
    """Is this grid worth printing?

    Every chunk has to earn its square — one that starts greyed out is just
    clutter — and a grid of nothing but two-chunk words is a spelling test
    rather than a puzzle, so a few have to want three or four. Words that can
    be built two different ways are turned away as well: the corner counts and
    the hint both name a word's chunks, and that has to mean one thing.
    """
    if any(len(ways) > 1 for ways in found.values()):
        return False
    if any(n == 0 for n in uses(found, count).values()):
        return False
    return sum(1 for ways in found.values() if len(ways[0]) >= 3) >= long_words


def _puzzle(chunks: list[str], found: dict[str, list[tuple]], sec: dict,
            attempt: int) -> dict:
    """Package a solved grid for the template.

    Chunks are ordered by how many answers use them, most first, so the grid
    reads busiest-first and the squares that go quiet sink towards the end.
    The answers ship as runs of chunk numbers rather than as words, which the
    page joins back up — the page has to carry them either way, and this at
    least keeps a stray View Source from reading like an answer key.
    """
    tally = uses(found, len(chunks))
    order = sorted(range(len(chunks)), key=lambda i: (-tally[i], i))
    seat = {old: new for new, old in enumerate(order)}
    seated = [chunks[i] for i in order]

    answers = sorted(
        tuple(seat[i] for i in ways[0]) for ways in found.values()
    )
    packed = base64.b64encode(
        "\n".join(",".join(str(i) for i in seq) for seq in answers).encode()
    ).decode("ascii")
    sizes = sorted({len(seq) for seq in answers})

    return {
        "game": "combinations",
        # Identifies the puzzle to the page's saved progress: change the
        # chunks or the answers and a new game starts.
        "id": hashlib.sha256(f"{'|'.join(seated)}:{packed}".encode()).hexdigest()[:12],
        "chunks": [c.upper() for c in seated],
        "columns": sec.get("columns", 4),
        "counts": [
            sum(1 for seq in answers if i in seq) for i in range(len(seated))
        ],
        "words": ["".join(seated[i] for i in seq) for seq in answers],
        "pieces": [len(seq) for seq in answers],
        "packed": packed,
        "total": len(answers),
        "tally": [
            {"pieces": n, "count": sum(1 for seq in answers if len(seq) == n)}
            for n in sizes
        ],
        "attempt": attempt,
    }


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="Generate a Combinations grid.")
    ap.add_argument("--date", default=dt.date.today().isoformat())
    ap.add_argument("--seed", help="override the date as the grid's seed")
    ap.add_argument("--dictionary", default=DICTIONARY)
    ap.add_argument("--chunks", type=int, default=12)
    ap.add_argument("--columns", type=int, default=4)
    ap.add_argument("--min-words", type=int, default=18)
    ap.add_argument("--max-words", type=int, default=32)
    ap.add_argument("--quiet", action="store_true", help="print the chunks only")
    args = ap.parse_args()

    puzzle = generate(
        {
            "seed": args.seed,
            "dictionary": args.dictionary,
            "chunks": args.chunks,
            "columns": args.columns,
            "min_words": args.min_words,
            "max_words": args.max_words,
        },
        args.date,
    )

    cols = puzzle["columns"]
    for row in range(0, len(puzzle["chunks"]), cols):
        print("  " + "  ".join(
            f"{c:<5}{n:>2}" for c, n in zip(
                puzzle["chunks"][row : row + cols], puzzle["counts"][row : row + cols])
        ))
    if args.quiet:
        return 0
    print(f"\n{puzzle['total']} words, grid {puzzle['attempt']} of the deal, "
          f"id {puzzle['id']}")
    for group in puzzle["tally"]:
        words = [w for w, n in zip(puzzle["words"], puzzle["pieces"])
                 if n == group["pieces"]]
        print(f"\n{group['pieces']} chunks ({group['count']}):")
        print("  " + " ".join(words))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
