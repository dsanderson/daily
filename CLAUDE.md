# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A cron-driven personal newspaper. `daily.py` fetches feeds, asks an LLM (via
OpenRouter) which items are worth printing, generates the day's word games,
renders one self-contained HTML page from a Jinja2 template, and rsyncs the
output directory to a web server.
See `README.md` for the user-facing description; this file covers what matters
when changing the code.

## Commands

```bash
uv sync                                  # install deps into .venv
uv run daily.py                          # full run: fetch → filter → render → publish
uv run daily.py --no-llm --no-publish    # fastest loop when editing template.html
uv run daily.py --fresh                  # discard today's verdicts, re-ask everything
uv run daily.py --config other.toml      # build a different paper
uv run daily.py --template other.html

uv run squaredle.py                      # today's grid and its answers
uv run squaredle.py --date 2026-01-01    # any other day's
uv run squaredle.py --seed x --min-words 30

uv run combinations.py                   # today's chunks and its answers
uv run combinations.py --date 2026-01-01
```

There is no test suite, linter, or formatter configured. The `--no-llm
--no-publish` combination is the de facto smoke test: it exercises fetchers,
weather, and rendering without spending money or touching the server.

`keys.py` (gitignored) must exist and define `OPENROUTER_API_KEY`; it is
imported at module scope, so *any* invocation of `daily.py` fails without it.

## Architecture

Single-file pipeline in `daily.py`, driven entirely by `config.toml`. Adding a
feed is a config edit. Adding a *kind* of feed is one function plus a
`FETCHERS` entry.

**Flow:** `main()` loads config → `build()` loops `[[sections]]` → per section
`FETCHERS[kind](sec)` → `select()` (if the section has a `prompt`) → Jinja2
render → write `<date>.html` and an identical `index.html` → rsync. A section
whose `kind` is in `PUZZLES` takes a shorter path: it builds a game and skips
fetching, filtering and the deadline entirely.

Five boundaries worth knowing:

- **Fetchers** (`fetch_rss`, `fetch_hackernews`) take a section's raw config
  dict and return `list[Item]`. They own their own HTTP and their own quirks;
  everything downstream sees only `Item`. Register new ones in `FETCHERS`.
- **`select()`** is the only place that talks to the model, and it never lets
  a model influence a URL — links always come from the feed. It works in
  batches of `batch_size`; at `batch_size = 1` the returned `id` is ignored
  and matched by position, because models get it wrong. Above 1, an id is
  accepted only if it falls inside the batch it came from.
- **`Verdicts`** is the resume mechanism, and the reason reruns are cheap. One
  JSONL line per item in `data/<section>-<date>.jsonl`, appended and fsynced
  as each answer arrives. `select()` assembles its output *from the record*,
  not from the calls it just made, so a resumed run and a fresh run produce
  the same paper. Only `ok: true` records load into `self.done`, so failures
  are naturally retried next run while rejections are not.
- **`PUZZLES`** is the other half of `FETCHERS`: a builder takes the section
  config and the edition date and returns a dict, which lands on
  `Section.puzzle` and is read only by that game's part of the template. A
  section is a feed *or* a game, never both. Each dict carries a `game` key,
  which is what the template and the scripts dispatch on; add a game by
  writing a module with a `generate(sec, stamp)`, registering it here, and
  adding its `{% if %}` arm to the template.
- **`template.html`** holds the entire page including CSS. Rendered with
  `autoescape=True`. Its contract with `daily.py` is the render kwargs in
  `main()`: `paper, weather, sections, errors, stamp, date_long, prev,
  generated`. The only scripts are the games: a shared `paperStore` helper
  plus one block per game, each emitted only when that game is actually in the
  paper. Nothing else on the page depends on them, and the paper reads and
  prints fine with JavaScript off.

## Invariants to preserve

- **The paper always goes out.** Every failure is caught, appended to
  `errors`, and printed in a "Trouble at the presses" box at the top of the
  edition. A dead feed, a failed model call, a missing key, or a failed rsync
  degrades the paper; it must not abort the run. New failure paths should
  follow the same pattern rather than raising.
- **One bad model call costs one item, never the section.** The `try` inside
  `select()`'s batch loop is load-bearing.
- **Anything written into `out/` is published.** Logs and data deliberately
  live elsewhere (`logs/`, `data/`) for exactly this reason.
- **The day's grid is a function of the day.** `squaredle.generate` seeds its
  RNG from the edition date, so rebuilding and re-rsyncing an edition reprints
  the same puzzle rather than shuffling a half-finished game out from under
  the reader. The page's saved progress is keyed by a hash of the grid and its
  answers, so a changed puzzle starts a new game and an unchanged one resumes
  — which is what makes `--no-llm` rebuilds safe to publish over a live page.
- **The paper is ready on time.** Two wall clocks enforce this, and both are
  needed. `ask_openrouter()` reads the body itself and hangs up at
  `[openrouter].timeout` seconds, because requests' read timeout restarts on
  every byte and OpenRouter pads a slow completion with keepalive bytes — a
  45-second read timeout let single calls run for 190 minutes. `build()` then
  splits `[paper].deadline_minutes` evenly over the sections that filter, so
  no feed can starve the ones behind it; a section past its share stops
  asking, prints what it has, and says so in the presses box. Neither clock
  records a verdict, so the items they skip are simply picked up on a rerun.

## The puzzles

Two, and they share three things: `squaredle.load_words` (so both agree on what
a playable word is), `paperStore` in the template (so both save progress the
same way, under their own localStorage key), and the rule that the day's puzzle
is a function of the day.

That last one has a sharp edge. `load_words` returns a *set*, and Python
randomises string hashing per process, so any list built by iterating it is in
a different order every run. `combinations.py` sorts its seed words for exactly
this reason; a generator that feeds set-iteration order to the RNG is not
reproducible, and the bug is invisible until you run it twice.

The two games are also the only keyboard interfaces on the page, so they have
to stay out of each other's way. Both roots carry `class="game"`; Squaredle
listens on the document but ignores any event whose target sits inside a
different `.game`, and Combinations moves focus to its Submit button after a
chunk is pressed, so Return submits natively rather than through a handler that
would have to fight for the key.

### Squaredle

`squaredle.py` deals a weighted-random 4x4 grid, solves it by walking a trie
of the system dictionary, and keeps the first grid that passes: 10–50 words,
one of at least 6 letters, and no tile left out of every answer. Rejection
sampling, but a grid solves in about a millisecond and the median grid is
found inside twenty deals, so the whole thing costs a second.

Words come from `/usr/share/dict/words`, filtered to `[a-z]+` — which drops
the possessives (the punctuation to strip) and the proper nouns in one test.

The answers ship in the page base64'd. That is not a secret and cannot be:
the page is static and plays offline. It only keeps a stray View Source from
spoiling the puzzle.

Nothing here talks to a model or the network, so the game is unaffected by
`--no-llm`, `--fresh`, and the filtering deadline.

The page's two hints are pure client work and add nothing to what is shipped.
`route(word, start)` answers both questions the game asks of the grid — the
highlight for the word being entered, and, with a tile forced as the start,
which tiles a word can begin on. The latter is enumerated once at load into
`startsFrom` and the corner counts just tally what is still missing.

### Combinations

`combinations.py` cuts chunks out of real words, then hill-climbs: solve the
board, swap the chunk carrying the least for a fresh one, keep the swap if it
found more words without overshooting `max_words`. It stops as soon as the
board is good rather than running to the top — a board stuffed with every word
it can hold is mostly obscure ones. `solve` is exhaustive and can afford to be:
twelve chunks in runs of two to four is under fourteen thousand strings to look
up, so a board solves in milliseconds and generation costs under a tenth of a
second.

`playable()` holds the invariants worth keeping. Every chunk in at least one
answer, or it starts greyed out and is just clutter. A few answers of three
chunks or more, or it is a spelling test. And no answer buildable two different
ways — the corner counts and the hint both name a word's chunks, and that has
to mean one thing, which is also what lets the page ship answers as runs of
chunk numbers rather than as words.

### The grid's gutters

The grid's gutters are load-bearing: a diagonal drag passes close to the two
tiles either side of it, and on a tight grid it clips one and picks up a stray
letter. `.sq-grid`'s `gap` is the whole tolerance budget — dragging every
diagonal answer with a sideways wobble, 0.35rem tolerated none, 0.7rem took
6px, 1.1rem takes 10px. Past about 14px no gutter helps, since the pointer is
genuinely over the neighbour by then. Shrink it only against that test.

## Config notes

`[openrouter.params]` is merged straight into the OpenRouter request body, so
new API parameters need no code change. A section's inline `params = { ... }`
overrides per-key; the rest of the global table still applies.

`reasoning = { enabled = false }` is set deliberately: measured on
deepseek-v4-flash-0731, 147s → 44s over 8 HN stories with identical keep/skip
decisions. `reasoning.exclude` does *not* skip the work. Don't turn it back on
without a reason.

## Known wart

`build()` reads the key as `keys.OPENROUTER_API_KEY` with the
`cfg["openrouter"]["api_key_env"]` lookup commented out beside it. The config
key is therefore dead. If you touch this, pick one and delete the other.
