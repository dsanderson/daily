# The Daily

A personal newspaper. A cron job fetches a handful of feeds, asks an LLM
(through OpenRouter) which items are worth printing, sets them in a
monochrome newspaper layout with the day's word games at the foot of it, and
rsyncs the result somewhere you can read it.

Each run writes two identical files: `index.html` (overwritten daily) and
`<YYYY-MM-DD>.html` (kept). Both link back to the most recent earlier
edition, so the archive is a chain you can walk backwards.

## Files

| File | What it is |
| --- | --- |
| `config.toml` | The whole paper: sections, feeds, models, output, rsync target. |
| `daily.py` | Fetch → filter → render → publish. About 400 lines. |
| `squaredle.py` | Deals and solves the day's letter grid. Runs standalone too. |
| `combinations.py` | Deals and solves the day's grid of word chunks. Ditto. |
| `template.html` | A Jinja2 template holding the entire page, CSS included. Edit freely. |
| `prompts/*.md` | One editorial brief per section, in plain markdown. |
| `out/` | Generated editions — the only directory that gets rsynced. |
| `logs/` | One timestamped log per day. |
| `data/` | One JSONL per section per day: every verdict the model gave. |

## Running

```bash
uv sync
echo 'OPENROUTER_API_KEY = "sk-or-..."' > keys.py   # gitignored
uv run daily.py
```

Useful flags: `--no-llm` prints the feeds unfiltered (handy while editing the
template), `--no-publish` skips the rsync, `--fresh` throws away today's saved
verdicts and re-asks about everything (use it after editing a prompt),
`--config other.toml` builds a different paper.

## Failure and resume

Nothing here is allowed to lose you the paper. A dead feed, a failed model
call, or a failed rsync is recorded, logged, and — for the first two — printed
in a "Trouble at the presses" box at the top of that day's edition. The rest of
the paper still goes out.

Every verdict is appended to `data/<section>-<date>.jsonl` and fsynced as it
arrives, so a run that hangs and gets killed loses nothing but the item it was
on. **Re-running the command is the recovery procedure**: answers already on
disk are replayed, and only the missing items are asked about again. A
rejection counts as an answer and is not re-asked; a *failure* does not, so
failed items are retried on the next run. A half-written last line from a
killed process is repaired on load.

Model calls are cut off at `[openrouter].timeout` seconds of wall clock, and
the whole filtering phase at `[paper].deadline_minutes`, so the edition goes
out on schedule even when the model is having a slow morning.
A call that exceeds it costs one item, never the section — the item is recorded
as failed, skipped for that edition, and the count appears in the error box.

## Cron

```cron
0 6 * * * cd /home/dsa/code/daily && /home/dsa/.local/bin/uv run daily.py >> logs/cron.log 2>&1
```

`cd` first: `uv run` resolves the project from the working directory, and cron
starts in `$HOME`. `uv` needs its absolute path because cron's `PATH` is bare.
The script writes its own timestamped `logs/<date>.log`; the redirect only
catches what happens before Python starts, such as `uv` itself failing. Keep
both out of `out/` — that directory is rsynced, so anything in it is published
with the paper.

Set `paper.rsync_dest` in `config.toml` first — a local path (`/srv/www/daily/`)
or anything rsync understands (`dsa@host:/var/www/daily/`). If it's empty,
nothing is published.

## The puzzles

Every edition carries two word games. Neither touches the network or a model,
so `--no-llm` builds both in full and the filtering deadline never applies to
them. Both are seeded from the edition's date, which has two consequences:
rebuilding and re-publishing today's paper reprints *today's* puzzles, so an
unattended rerun can't swap them out from under someone mid-game; and your
progress — kept in `localStorage`, keyed by a hash of the puzzle — survives a
reload but starts fresh the moment the puzzle actually changes. Old editions in
the archive stay playable and hold their own progress for a month.

Both ship their answers in the page, base64'd. That isn't a secret and can't be
— the page is static and plays offline — it just keeps View Source from
spoiling things by accident.

### Squaredle

A Squaredle-style word search: a 4x4 grid of letters
with a list of words hidden in it. Trace a word by stepping between touching
tiles — sideways, up, down or diagonally, turning as often as you like — using
each tile at most once per word. Four letters and up. Drag across the tiles,
tap them one at a time (tapping the tile you're standing on enters the word),
or just type; typing highlights the route as you go. The answer key below the
grid shows how many words there are of each length and fills in as you find
them.

Two kinds of help, both borrowed from the original:

- **Hint** opens the first three letters of one word you haven't found, picked
  at random from the ones still missing. Unrationed — press it until the whole
  key is showing if that's the day you're having.
- **Tile counts.** Once you're two fifths of the way through, each tile starts
  showing in its corner how many unfound words start there, and goes blank
  when it's exhausted. A word that can be traced from more than one tile
  counts on each of them.

Both survive a reload along with your progress, and both are cleared by
*Start over*.

The grid's gutters are wide on purpose. A diagonal drag passes close to the
two tiles either side of it, and on a tight grid it clips one and picks up a
stray letter; measured by dragging every diagonal answer with a sideways
wobble, the gutter is the whole tolerance budget.

The grid is dealt at random from English letter frequencies and then solved
against `/usr/share/dict/words`, and only kept if it makes a decent puzzle:
between 10 and 50 words, at least one of six letters or more, and no tile
that no answer touches. Dictionary words are filtered to lowercase letters
only, which drops both the possessives and the proper nouns.

```toml
[[sections]]
id = "squaredle"
title = "Squaredle"
kind = "squaredle"
dictionary = "/usr/share/dict/words"
size = 4
min_length = 4     # shortest word that counts
min_words = 10     # reject a grid with less in it than this
max_words = 50     # ...or more, so the answer key stays finishable
min_longest = 6    # and something worth hunting for
```

```bash
uv run squaredle.py                    # today's grid, with its answers
uv run squaredle.py --date 2026-01-01  # some other day's
uv run squaredle.py --seed x --quiet   # a one-off grid, no answers
```

### Combinations

Twelve chunks of two to four letters on a 3x4 board. Build a word out of two
to four of them, each used at most once, in any order, and hit *Submit*. The
corner of each chunk counts the words still to find that use it; a chunk with
nothing left in it greys out and stops taking clicks, and the board keeps
itself sorted by that count — though never while a word is half-built, because
tiles moving under the hand picking them is worse than a stale order. Below the
board, a line per word length: how many two-chunk words you have of how many,
then three, then four.

*Hint* marks the chunks one unfound word is made of, and stops there — the
order is yours to work out. Unrationed, like the other game's; pressing it
again moves the mark to a different word.

Boards are built by cutting chunks out of real words and then climbing: solve
the board, find the chunk carrying the least, swap it for a fresh one, keep the
swap if it found more words. A board cut straight from random words holds about
ten answers, which is thin; the climb walks it into the target range in a couple
of dozen steps and stops there rather than running to the top, because a board
stuffed with every word it can hold is mostly obscure ones. A board is only
printed if every chunk is in at least one answer, a few answers want three
chunks or four, and no answer can be built two different ways — the corner
counts and the hint both name a word's chunks, and that has to mean one thing.

```toml
[[sections]]
id = "combinations"
title = "Combinations"
kind = "combinations"
dictionary = "/usr/share/dict/words"
chunks = 12        # a 3x4 board
columns = 4
max_pieces = 4     # longest word, in chunks
min_words = 18     # reject a board with less in it than this
max_words = 32     # ...or more, so the board stays finishable
min_long_words = 3 # and at least this many wanting three chunks or four
```

```bash
uv run combinations.py                    # today's chunks, with its answers
uv run combinations.py --date 2026-01-01  # some other day's
uv run combinations.py --seed x --quiet   # a one-off board, no answers
```

## Adding a section

Most of the time, copy a `[[sections]]` block in `config.toml` and write a
prompt file:

```toml
[[sections]]
id = "lobsters"
title = "Lobsters"
kind = "rss"
url = "https://lobste.rs/rss"
prompt = "prompts/lobsters.md"
max_items = 6
max_age_hours = 30      # optional: drop entries older than this
model = "google/gemini-3.7-flash"   # optional: overrides [openrouter].model
empty_note = "Quiet day."
```

Sections print left to right in config order, wrapping into however many
columns the screen allows.

A section with no `prompt` skips the model entirely and prints the first
`max_items` entries as they come — fine for a feed you already trust.

For a source that isn't RSS, write a function taking the section's config
dict and returning a list of `Item`, then add it to the `FETCHERS` dict.
`fetch_hackernews` is the worked example, at about twenty lines.

## The editorial briefs

`prompts/*.md` are sent verbatim as the editor's brief, so they're the main
dial to turn. Say what to print, what to skip, and how descriptions should
read; the model returns a title, a description it writes itself, and a 1–5
score used to rank across batches. Links always come from the feed, never
from the model, so a hallucinated URL can't reach the page.

Items are sent in batches of `[openrouter].batch_size`; only the top
`max_items` by score are printed. At `batch_size = 1` the returned `id` is
redundant, so it is ignored and the answer is matched to the item by position —
models get that id wrong often enough to scramble a batch. Above 1, an id is
accepted only if it lands inside the batch it came from.

Cost and runtime scale with `batch_size = 1`: one call per candidate, and arXiv
runs 300+ papers a day. Reasoning tokens dominate that latency, so on a
reasoning model turn them off:

```toml
[openrouter.params]
reasoning = { enabled = false }
provider  = { sort = "throughput" }
```

`[openrouter.params]` is passed straight through to the OpenRouter request —
any parameter it accepts, no code change. A section can override with an inline
`params = { ... }` of its own; section keys win, the rest of the global table
still applies.

Two things worth knowing about the reasoning controls. Only
`reasoning.enabled = false` actually skips the work: `reasoning.exclude` merely
hides it from the response, and measured the same as no flag at all. And a
popular model is served by many providers at very different speeds (19 for
deepseek-v4-flash), so `provider.sort` does as much for worst-case latency as
the reasoning flag does for the median.

Measured on deepseek-v4-flash-0731, 8 Hacker News stories, reasoning on vs off:
147s vs 44s, with identical keep/skip decisions on all 8 and descriptions of
the same quality. That is why it is off in `config.toml`.

## The layout

`template.html` is a single self-contained page — no external requests, all
CSS in the `<style>` block, and the only JavaScript is the two word games, each
left out of the file entirely on a day its section isn't in the paper. The
paper reads and prints normally with scripting off. Sections are flex items
(`flex: 1 1 26rem`), so the paper is one column on a phone and as many as fit
on a desktop. The palette is six CSS variables at the top of the file, with a
dark-mode set below it. It prints cleanly, too.

To annotate an edition by hand, just edit the day's `<article>` in the
generated HTML; the file is meant to be readable.
