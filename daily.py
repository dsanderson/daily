#!/usr/bin/env python3
"""Build a personal daily newspaper.

    uv run daily.py                  # fetch, filter, render, publish
    uv run daily.py --no-llm         # skip the OpenRouter filtering step
    uv run daily.py --no-publish     # render but don't rsync
    uv run daily.py --config x.toml  # use a different paper

Writes <outdir>/<YYYY-MM-DD>.html and an identical <outdir>/index.html, each
linking back to the most recent earlier edition, then rsyncs the whole
directory to config's rsync_dest.

The paper's contents live in config.toml, one [[sections]] block per section.
Adding a feed is a config edit; adding a *kind* of feed means writing one
fetcher below and registering it in FETCHERS. A section can also print a game
instead of a feed; those are built by PUZZLES.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import logging
import os
import re
import subprocess
import sys
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from email.utils import parsedate_to_datetime
from pathlib import Path
from xml.etree import ElementTree as ET

import requests
from jinja2 import Template

import combinations
import keys
import squaredle

HERE = Path(__file__).resolve().parent
TIMEOUT = 30
HEADERS = {"User-Agent": "daily-paper/1.0 (personal newspaper generator)"}

log = logging.getLogger("daily")


def setup_logging(logdir: Path, stamp: str) -> None:
    """Log to logs/<date>.log and to stdout, both timestamped.

    The timestamps are the point: when a model call hangs, the gap between
    two lines tells you which item it hung on and for how long.
    """
    logdir.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname).1s %(message)s", "%H:%M:%S")
    for handler in (
        logging.FileHandler(logdir / f"{stamp}.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ):
        handler.setFormatter(fmt)
        log.addHandler(handler)


@dataclass
class Item:
    title: str
    url: str
    description: str = ""
    meta: str = ""              # small grey line: authors, points, source
    comments_url: str = ""      # optional secondary link (HN discussion)
    date: dt.datetime | None = None


@dataclass
class Section:
    title: str
    items: list[Item] = field(default_factory=list)
    note: str = ""              # shown when the section came up empty
    puzzle: dict | None = None  # a game, printed instead of items


# --------------------------------------------------------------------------- #
# Text
# --------------------------------------------------------------------------- #
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
# arXiv wraps every abstract in a bookkeeping preamble; drop it.
ARXIV_RE = re.compile(r"^arXiv:\S+\s*Announce Type:\s*\w+\s*", re.I)


def clean(text: str, limit: int | None = None) -> str:
    """Feed text (often HTML) to a single line of plain prose."""
    text = WS_RE.sub(" ", html.unescape(TAG_RE.sub(" ", text or ""))).strip()
    text = ARXIV_RE.sub("", text)
    text = re.sub(r"^Abstract:\s*", "", text)
    if limit and len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + "…"
    return text


def parse_date(text: str) -> dt.datetime | None:
    text = (text or "").strip()
    if not text:
        return None
    for parse in (parsedate_to_datetime, dt.datetime.fromisoformat):
        try:
            when = parse(text)
        except (TypeError, ValueError):
            continue
        return when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)
    return None


# --------------------------------------------------------------------------- #
# Fetchers: section config -> list of Item.  Register new ones in FETCHERS.
# --------------------------------------------------------------------------- #
def _tag(node) -> str:
    return node.tag.rsplit("}", 1)[-1]  # strip any XML namespace


def _child(node, *names):
    return next((c for c in node if _tag(c) in names), None)


def _text(node, *names) -> str:
    el = _child(node, *names)
    return (el.text or "") if el is not None else ""


def fetch_rss(sec: dict, problems: list[str]) -> list[Item]:
    """Any RSS or Atom feed, or a list of them. Optional max_age_hours drops
    stale entries.

    With `feeds = [{ name, url }, ...]` in place of `url`, every feed is fetched
    in parallel and merged, each item's meta naming its feed. A dead feed is
    one line in `problems`, not a dead section; only all of them failing is.
    """
    if "url" in sec:
        return _fetch_feed(sec, sec["url"], "")

    feeds = sec["feeds"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda f: _try(lambda: _fetch_feed(sec, f["url"], f["name"])), feeds
        ))
    items, dead = [], []
    for feed, (got, err) in zip(feeds, results):
        if err:
            dead.append(f"{feed['name']} ({err})")
            log.warning("  feed %s failed: %s", feed["name"], err)
        else:
            items += got
    if dead and len(dead) == len(feeds):
        raise RuntimeError(f"all {len(feeds)} feeds failed")
    if dead:
        problems.append(f"{len(dead)} of {len(feeds)} feeds failed: " + "; ".join(dead))
    seen: set[str] = set()  # the same story syndicated to two feeds
    return [it for it in items if not (it.url in seen or seen.add(it.url))]


def _try(fn):
    try:
        return fn(), None
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"[:160]


def _fetch_feed(sec: dict, url: str, name: str) -> list[Item]:
    # Some sites refuse anything that doesn't start like a browser (Imperial
    # 403s ours); a section can say so with user_agent.
    headers = {**HEADERS, "User-Agent": sec.get("user_agent", HEADERS["User-Agent"])}
    resp = requests.get(url, timeout=TIMEOUT, headers=headers)
    resp.raise_for_status()
    # Some feeds (Penn's, since 2026-12) emit blank lines before the XML
    # declaration, which the parser rejects outright.
    root = ET.fromstring(resp.content.lstrip())

    cutoff = None
    if sec.get("max_age_hours"):
        cutoff = now_utc() - dt.timedelta(hours=sec["max_age_hours"])

    items = []
    for node in root.iter():
        if _tag(node) not in ("item", "entry"):
            continue
        when = parse_date(_text(node, "pubDate", "published", "updated"))
        if cutoff and when and when < cutoff:
            continue
        link = _child(node, "link")
        url = "" if link is None else (link.text or link.get("href") or "").strip()
        author = clean(_text(node, "creator", "author"), 140)
        items.append(
            Item(
                title=clean(_text(node, "title")),
                url=url,
                description=clean(_text(node, "description", "summary", "content")),
                meta=" · ".join(x for x in (name, author) if x),
                date=when,
            )
        )
    return items


def fetch_hackernews(sec: dict, problems: list[str]) -> list[Item]:
    """Yesterday's stories from the HN search API, best-scoring first."""
    start, end = yesterday_bounds()
    resp = requests.get(
        "https://hn.algolia.com/api/v1/search",
        params={
            "tags": "story",
            "numericFilters": ",".join(
                [
                    f"created_at_i>={int(start.timestamp())}",
                    f"created_at_i<{int(end.timestamp())}",
                    f"points>={sec.get('min_points', 50)}",
                ]
            ),
            "hitsPerPage": sec.get("candidates", 100),
        },
        timeout=TIMEOUT,
        headers=HEADERS,
    )
    resp.raise_for_status()
    hits = sorted(resp.json()["hits"], key=lambda h: h.get("points") or 0, reverse=True)

    items = []
    for hit in hits:
        discussion = f"https://news.ycombinator.com/item?id={hit['objectID']}"
        items.append(
            Item(
                title=clean(hit.get("title") or ""),
                # The story itself; text posts (Ask HN &c.) only live on HN.
                url=hit.get("url") or discussion,
                description=clean(hit.get("story_text") or ""),
                meta=f"{hit.get('points', 0)} points, {hit.get('num_comments', 0)} comments",
                comments_url=discussion,
                date=parse_date(hit.get("created_at", "")),
            )
        )
    return items


def fetch_github(sec: dict, problems: list[str]) -> list[Item]:
    """Repositories carrying any of `topics`, created in the last `days`.

    One search per topic (GitHub ANDs topics within a query), merged and sorted
    by stars. Pair with `only_new`: the window overlaps day to day, so the
    record is what keeps a repository from being printed twice. Unauthenticated
    search allows 10 queries a minute, plenty here; a GITHUB_TOKEN in keys.py
    is used if present.
    """
    since = (dt.date.today() - dt.timedelta(days=sec.get("days", 7))).isoformat()
    headers = {**HEADERS, "Accept": "application/vnd.github+json"}
    if token := getattr(keys, "GITHUB_TOKEN", ""):
        headers["Authorization"] = f"Bearer {token}"

    repos: dict[str, dict] = {}
    for topic in sec["topics"]:
        resp = requests.get(
            "https://api.github.com/search/repositories",
            params={
                "q": f"topic:{topic} created:>={since} stars:>={sec.get('min_stars', 0)}",
                "sort": "stars", "order": "desc",
                "per_page": sec.get("candidates", 100),
            },
            timeout=TIMEOUT, headers=headers,
        )
        resp.raise_for_status()
        for repo in resp.json()["items"]:
            repos.setdefault(repo["html_url"], repo)

    items = []
    for repo in sorted(repos.values(), key=lambda r: r["stargazers_count"], reverse=True):
        about = repo.get("description") or ""
        if (WAREZ_RE.search(f"{repo['full_name']} {about}")
                or len(WAREZ_TOPICS & set(repo.get("topics") or [])) >= 3):
            log.info("  dropping %s: looks like warez", repo["full_name"])
            continue
        topics = ", ".join(repo.get("topics") or [])
        items.append(
            Item(
                title=repo["full_name"],
                url=repo["html_url"],
                description=clean(f"{about}\nTopics: {topics}" if topics else about),
                meta=" · ".join(
                    x for x in (
                        f"★{repo['stargazers_count']}", repo.get("language") or "",
                        f"created {repo['created_at'][:10]}",
                    ) if x
                ),
                date=parse_date(repo.get("created_at", "")),
            )
        )
    return items


# GitHub search is full of repositories that dress pirated commercial software
# as a project, often with bot-bought stars: in practice a malware channel, and
# the digest posts links to real people. The model is told to reject these too;
# this is the check that doesn't depend on a model.
WAREZ_RE = re.compile(
    r"\b(free[- ]download|full[- ]version|pre-?activated|activat(?:ed|or|ion)|"
    r"crack(?:ed)?|keygen|license[- ]key|serial[- ]key|patch(?:ed)? version|"
    r"portable[- ]version|for windows (?:10|11)|download (?:now|here))\b",
    re.I,
)
# ...and they tag themselves like an app store listing, which real projects
# don't. Three of these on one repository is a listing, not a project.
WAREZ_TOPICS = {
    "windows", "windows-10", "windows-11", "desktop-app", "productivity",
    "software", "software-engineering", "utilities", "free", "download",
}


FETCHERS = {
    "rss": fetch_rss,
    "hackernews": fetch_hackernews,
    "github": fetch_github,
}

# Section kinds that print a game rather than a feed. A builder takes the
# section's config dict and the edition date and returns whatever its part of
# template.html expects; nothing else in the pipeline looks inside it.
PUZZLES = {
    "squaredle": squaredle.generate,
    "combinations": combinations.generate,
}


# --------------------------------------------------------------------------- #
# Filtering, via OpenRouter
# --------------------------------------------------------------------------- #
SYSTEM = """\
You are the editor of a personal daily newspaper. From the numbered candidates
you are given, select the ones worth printing under the editorial brief below,
and write each one's description yourself.

Rules:
- Return each selection's `id` exactly as it appears in its [brackets].
- Print nothing that does not fit the brief. An empty selection is a fine
  answer; padding the paper with filler is not.
- `score` is how strongly the item fits the brief, from 1 (marginal) to
  5 (lead story).
- Keep `title` close to the original; fix capitalisation and drop clickbait
  framing, but do not editorialise.

--- EDITORIAL BRIEF ---
{brief}
"""

# Appended when the paper has a [digest]. Tagging is a second, independent
# question about every candidate, so a story the brief rejects can still be
# tagged: the digest is its own list, not a subset of the paper.
TAG_SYSTEM = """
--- TAGGING ---
Separately from selection, list in `tagged` every candidate that matches the
definition below, whether or not you selected it: its `id`; in `makes`, the
thing whose design or manufacture it automates, in a few words; and in `kind`,
which of the listed kinds that thing is. Only a physical part, product or
structure matches: code, kernels, circuits, netlists, schedules, plans,
datasets, models and robot motions are not physical parts, however physical
their subject. If what you named is not a physical part, leave the candidate
out of `tagged` entirely; never list it to explain why it does not match. An
empty list is the usual answer.

{tag_brief}
"""

SCHEMA = {
    "name": "selection",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "picks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                        "score": {"type": "integer"},
                    },
                    "required": ["id", "title", "description", "score"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["picks"],
        "additionalProperties": False,
    },
}


TAG_KINDS = [
    "physical part, product or structure",
    "software or code",
    "electronic circuit, chip or netlist",
    "schedule, plan or policy",
    "data, model or benchmark",
    "robot motion or behaviour",
]


def schema(tagging: bool) -> dict:
    """SCHEMA, plus a `tagged` list of {id, makes} when the paper has a digest."""
    if not tagging:
        return SCHEMA
    inner = SCHEMA["schema"]
    return {
        **SCHEMA,
        "schema": {
            **inner,
            "properties": {
                **inner["properties"],
                # Naming the physical object is the check: general AI work has
                # none to name, and a model that must write one down tags far
                # less of it than one asked for a bare id.
                "tagged": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "makes": {"type": "string"},
                            # Classifying what it just named is an easier
                            # call than the tag itself, and catches the model
                            # naming "GPU kernels" or "charging schedules" as
                            # the thing made. Only the first kind is accepted.
                            "kind": {"type": "string", "enum": TAG_KINDS},
                        },
                        "required": ["id", "makes", "kind"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["picks", "tagged"],
        },
    }


class CallTimeout(RuntimeError):
    """A model call passed its wall-clock budget and was hung up on."""


def chat_json(
    api_key: str, model: str, system: str, user: str, json_schema: dict,
    timeout: int, params: dict | None = None,
):
    """One model call answering in `json_schema`, hard-limited to `timeout`
    seconds of wall clock. Returns the parsed answer.

    requests' read timeout is per socket read, not per call: it restarts every
    time any byte arrives. OpenRouter pads a slow completion with keepalive
    bytes, so a call that takes an hour never trips a 45-second read timeout —
    observed here as 20-to-190-minute gaps in the log, each ending in a
    truncated body rather than a timeout. So read the body ourselves and stop
    at the deadline no matter how busy the socket looks.
    """
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "response_format": {"type": "json_schema", "json_schema": json_schema},
    }
    # Anything else OpenRouter accepts, straight from config: reasoning,
    # temperature, provider routing. Set in [openrouter.params], or per
    # section in [sections.params].
    body.update(params or {})
    started = time.monotonic()
    with requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=body,
        # The read timeout is now only a backstop for a socket that goes fully
        # silent; the deadline below is what actually bounds the call.
        timeout=(10, timeout),
        stream=True,
    ) as resp:
        resp.raise_for_status()
        chunks: list[bytes] = []
        for chunk in resp.iter_content(8192):
            chunks.append(chunk)
            if time.monotonic() - started > timeout:
                raise CallTimeout(
                    f"no complete response after {timeout}s "
                    f"({sum(map(len, chunks))} bytes read)"
                )
        raw = b"".join(chunks)
    body = json.loads(raw)
    if "choices" not in body:  # OpenRouter reports upstream failures in-band
        raise RuntimeError(body.get("error", body))
    answer = json.loads(body["choices"][0]["message"]["content"])
    if not isinstance(answer, dict):  # a provider ignoring the schema
        raise RuntimeError(f"answer is a {type(answer).__name__}, not an object")
    return answer


def ask_openrouter(
    api_key: str, model: str, brief: str, candidates: str, timeout: int,
    params: dict | None = None, tag_brief: str | None = None,
) -> tuple[list[dict], list[dict] | None]:
    """Ask about one batch of candidates under a section's brief.

    Returns the picks, and the {id, makes, kind} tags for the digest when
    `tag_brief` is given (None when it is not, meaning "not asked" rather than
    "none").
    """
    system = SYSTEM.format(brief=brief)
    if tag_brief:
        system += TAG_SYSTEM.format(tag_brief=tag_brief)
    answer = chat_json(
        api_key, model, system, candidates, schema(bool(tag_brief)), timeout, params
    )
    tagged = answer.get("tagged", []) if tag_brief else None
    return answer["picks"], tagged


class Verdicts:
    """What the model has already said about each item, one JSON line each.

    Written as we go and fsynced, so a run killed halfway leaves a usable
    file. A rerun replays the answers it finds and only asks about what is
    missing: a rejection is an answer and is not re-asked, but a failure is
    not, so failed items are retried on the next run.
    """

    def __init__(self, path: Path, fresh: bool = False):
        self.path = path
        self.done: dict[str, dict] = {}
        path.parent.mkdir(parents=True, exist_ok=True)
        if fresh:
            path.unlink(missing_ok=True)
            return
        if not path.exists():
            return
        raw = path.read_text(encoding="utf-8")
        if raw and not raw.endswith("\n"):
            # A killed run can leave a half-written line. Close it off now, or
            # the next record appended to it would corrupt both.
            with path.open("a", encoding="utf-8") as f:
                f.write("\n")
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue  # a torn last line from a killed run
            if rec.get("ok"):
                self.done[rec["url"]] = rec

    def record(self, rec: dict) -> None:
        rec["at"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
            f.flush()
            os.fsync(f.fileno())
        if rec.get("ok"):
            self.done[rec["url"]] = rec


WORD_RE = re.compile(r"[a-z0-9]+")


def grounded(title: str, it: Item) -> bool:
    """Is the model's title about this item, or about some other one?

    A rewritten title reuses the source's words: across 255 printed items on
    2026-12-07 every honest one shared at least half of its words (of four
    letters or more) with the item's title, description, meta and URL. The one
    that shared 0.12 was the model describing a different paper altogether,
    under this one's link — and tagging it for the digest on that basis.
    """
    words = {w for w in WORD_RE.findall(title.lower()) if len(w) >= 4}
    if not words:
        return True
    source = f"{it.title} {it.description} {it.meta} {it.url}".lower()
    return len(words & set(WORD_RE.findall(source))) / len(words) >= 1 / 3


def select(
    items: list[Item], sec: dict, cfg: dict, api_key: str, verdicts: Verdicts,
    deadline: float | None = None, tag_brief: str | None = None,
) -> tuple[list[Item], list[Item], int, int]:
    """Ask the model about each item, then assemble the best of the answers.

    Returns the items to print, the items tagged for the digest (every one the
    record tags, printed or not; empty without a `tag_brief`), a count skipped
    because the call failed, and a
    count left unasked because `deadline` (a time.monotonic() value) arrived
    first. One bad call costs one item, never the section; a slow section
    costs the tail of its own feed, never the paper's publication time.
    """
    orc = cfg["openrouter"]
    model = sec.get("model", orc["model"])
    brief = (HERE / sec["prompt"]).read_text(encoding="utf-8").strip()
    batch = sec.get("batch_size", orc.get("batch_size", 1))
    budget = orc.get("desc_chars", 900)
    timeout = orc.get("timeout", 45)
    params = {**orc.get("params", {}), **sec.get("params", {})}

    failed = unasked = 0
    for start in range(0, len(items), batch):
        block = items[start : start + batch]
        if all(it.url in verdicts.done for it in block):
            continue  # answered on an earlier run

        if deadline is not None and time.monotonic() >= deadline:
            # Out of time. Print what we have rather than hold the edition;
            # nothing is recorded, so a rerun picks these up where we left off.
            unasked = sum(1 for it in items[start:] if it.url not in verdicts.done)
            log.warning("  out of time with %d item(s) unasked", unasked)
            break

        log.info("%s %d/%d %s", sec["id"], start + len(block), len(items),
                 block[0].title[:70])
        prompt = "\n\n".join(
            f"[{start + i}] {it.title}"
            + (f"\n{it.meta}" if it.meta else "")
            + (f"\n{clean(it.description, budget)}" if it.description else "")
            for i, it in enumerate(block)
        )
        try:
            picks, tagged = ask_openrouter(
                api_key, model, brief, prompt, timeout, params, tag_brief
            )
        except Exception as e:
            failed += len(block)
            log.warning("  skipped %d: %s", len(block), e)
            for it in block:
                verdicts.record(
                    {"url": it.url, "ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
                )
            continue

        # Map picks back by position. With batch_size = 1 the id is redundant
        # and models get it wrong, so ignore it; otherwise it must land inside
        # this block, not merely inside the feed.
        picked: dict[str, dict] = {}
        for pick in picks:
            idx = start if len(block) == 1 else pick.get("id", -1)
            if not start <= idx < start + len(block):
                log.warning("  ignoring out-of-range id %r", pick.get("id"))
                continue
            picked[items[idx].url] = pick

        # Tags are held to more than picks: the id must be exact even at
        # batch_size 1 (a wrong id there is the model emitting noise, seen in
        # testing), and the tag must name the physical thing it is about.
        tagged_urls: dict[str, str] = {}
        for tag in tagged or []:
            tid, makes = tag.get("id"), (tag.get("makes") or "").strip()
            if (isinstance(tid, int) and start <= tid < start + len(block) and makes
                    and tag.get("kind") == TAG_KINDS[0]):
                tagged_urls[items[tid].url] = makes

        for it in block:
            pick = picked.get(it.url)
            if pick and not grounded(pick.get("title") or "", it):
                # Keep the verdict, drop everything the confusion wrote: the
                # feed's own title and description print instead, and a tag
                # earned by a different item's content is no tag.
                log.warning("  ungrounded title %r for %s; using the feed's",
                            pick.get("title"), it.url)
                pick = {**pick, "title": "", "description": ""}
                tagged_urls.pop(it.url, None)
            verdicts.record(
                {
                    "url": it.url,
                    "ok": True,
                    "selected": pick is not None,
                    "title": (pick.get("title") or "").strip() if pick else "",
                    "description": (pick.get("description") or "").strip() if pick else "",
                    "score": int(pick.get("score", 3)) if pick else 0,
                    # Absent, not false, when the question wasn't asked, so a
                    # record from before the digest existed reads as unknown.
                    **({"tagged": it.url in tagged_urls} if tagged is not None else {}),
                    **({"makes": tagged_urls[it.url]} if it.url in tagged_urls else {}),
                }
            )

    # Assemble from the record, so a resumed run and a fresh one agree.
    chosen: list[tuple[int, int, Item]] = []
    for idx, it in enumerate(items):
        rec = verdicts.done.get(it.url)
        if not rec or not rec.get("selected"):
            continue
        chosen.append(
            (
                -int(rec.get("score", 3)),
                idx,
                replace(
                    it,
                    title=rec.get("title") or it.title,
                    description=rec.get("description") or it.description,
                ),
            )
        )
    chosen.sort(key=lambda row: row[:2])
    printed = [item for _, _, item in chosen[: sec.get("max_items", 10)]]

    # The digest takes every tagged item, in feed order, printed or not. A
    # rejected item keeps its feed title; there is no model description of it.
    # A section whose brief is what vets an item as safe to link to (GitHub,
    # where the junk is malware) sets digest_only_printed and gives the digest
    # only what made it into the paper: passed by the brief, and inside
    # max_items, so the section's best rather than everything it tolerated.
    if sec.get("digest_only_printed", False):
        in_paper = {it.url for it in printed}
        items = [it for it in items if it.url in in_paper]
    digest = [
        replace(it, title=rec.get("title") or it.title)
        for it in items
        if (rec := verdicts.done.get(it.url, {})).get("tagged")
    ]
    return printed, digest, failed, unasked


# --------------------------------------------------------------------------- #
# Weather
# --------------------------------------------------------------------------- #
WMO_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog",
    51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    56: "Light freezing drizzle", 57: "Dense freezing drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Heavy freezing rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    85: "Slight snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm w/ slight hail", 99: "Thunderstorm w/ heavy hail",
}


def get_weather(wx: dict) -> dict:
    """Today's forecast from Open-Meteo (free, no API key)."""
    resp = requests.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": wx["latitude"],
            "longitude": wx["longitude"],
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                     "precipitation_probability_max,sunrise,sunset",
            "temperature_unit": "fahrenheit",
            "timezone": wx["timezone"],
            "forecast_days": 1,
        },
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    d = resp.json()["daily"]
    return {
        "label": wx["label"],
        "summary": WMO_CODES.get(d["weather_code"][0], "Unknown"),
        "high": f"{d['temperature_2m_max'][0]:.0f}°",
        "low": f"{d['temperature_2m_min'][0]:.0f}°",
        "precip": f"{d['precipitation_probability_max'][0] or 0}%",
        "sunrise": d["sunrise"][0].split("T")[-1],
        "sunset": d["sunset"][0].split("T")[-1],
    }


# --------------------------------------------------------------------------- #
# Dates, output, publishing
# --------------------------------------------------------------------------- #
def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def yesterday_bounds() -> tuple[dt.datetime, dt.datetime]:
    """Local midnight-to-midnight covering yesterday."""
    tz = dt.datetime.now().astimezone().tzinfo
    today = dt.datetime.combine(dt.date.today(), dt.time.min, tzinfo=tz)
    return today - dt.timedelta(days=1), today


def previous_edition(outdir: Path, stamp: str) -> str | None:
    """Filename of the latest edition older than today, if any."""
    earlier = sorted(
        p.name for p in outdir.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].html")
        if p.stem < stamp
    )
    return earlier[-1] if earlier else None


def publish(outdir: Path, dest: str) -> None:
    subprocess.run(["rsync", "-az", f"{outdir}/", dest], check=True)


RANK_SCHEMA = {
    "name": "ranking",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "scores": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "why": {"type": "string"},
                        "score": {"type": "integer"},
                    },
                    "required": ["id", "why", "score"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["scores"],
        "additionalProperties": False,
    },
}


def rank_digest(
    items: list[Item], dg: dict, cfg: dict, api_key: str
) -> list[Item]:
    """The digest's best `top` items, best first, by one model call.

    The tag decides what is *in scope*; this decides what is worth a group's
    attention today, which wants every candidate side by side. The model
    scores each item 1-10 with a reason rather than ordering the list: asked
    for an ordering it kept off-topic papers and cut the best repository of
    the day, and always returned exactly `top`. Items below `min_score` are
    dropped, so a thin day posts less.

    Ids are only ever used to index `items`: unknown and repeated ones are
    dropped, so the model can reorder and cut the list but never put anything
    in it. An item it forgot to score is kept at the bottom, not lost. Raises
    on failure; the caller falls back.
    """
    top = dg.get("top", 10)
    floor = dg.get("min_score", 6)
    if len(items) <= 1:
        return items[:top]
    orc = cfg["openrouter"]
    brief = (HERE / dg["rank_prompt"]).read_text(encoding="utf-8").strip()
    listing = "\n\n".join(
        f"[{i}] {it.title}"
        + (f"\n{it.meta}" if it.meta else "")
        + f"\n{it.url}"
        + (f"\n{clean(it.description, 400)}" if it.description else "")
        for i, it in enumerate(items)
    )
    answer = chat_json(
        api_key, dg.get("model", orc["model"]),
        brief.replace("{top}", str(top)), listing, RANK_SCHEMA,
        orc.get("timeout", 45), {**orc.get("params", {}), **dg.get("params", {})},
    )
    scores: dict[int, int] = {}
    for row in answer["scores"]:
        i = row.get("id")
        if isinstance(i, int) and 0 <= i < len(items) and i not in scores:
            scores[i] = int(row.get("score", 0))
            log.info("  rank %2d  %s  (%s)", scores[i], items[i].title[:60],
                     (row.get("why") or "")[:100])
    if not scores:
        raise RuntimeError("ranking scored none of the items")
    order = sorted(range(len(items)), key=lambda i: (-scores.get(i, floor), i))
    return [items[i] for i in order if scores.get(i, floor) >= floor][:top]


def digest_message(title: str, date_long: str, items: list[Item]) -> str:
    lines = [f"{title} — {date_long}", ""]
    for n, it in enumerate(items, 1):
        lines += [f"{n}. {it.title}", it.url, ""]
    return "\n".join(lines).rstrip()


def post_signal(dg: dict, message: str) -> None:
    """Send one message to the digest's group as the linked signal-cli device.

    Receives first: a linked device that never drains its queue falls behind
    on keys and group state, and Signal eventually stops delivering to it.
    """
    cli = str(Path(dg.get("signal_cli", "signal-cli")).expanduser())
    account, group = keys.SIGNAL_ACCOUNT, keys.SIGNAL_GROUP_ID
    timeout = dg.get("send_timeout", 120)
    subprocess.run(
        [cli, "-a", account, "receive", "-t", "5"],
        check=True, capture_output=True, timeout=timeout,
    )
    subprocess.run(
        [cli, "-a", account, "send", "-g", group, "-m", message],
        check=True, capture_output=True, timeout=timeout,
    )


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def judged_before(datadir: Path, sec_id: str, stamp: str) -> set[str]:
    """Every URL the model answered for on an earlier edition of a section.

    This is what `only_new` drops, for feeds that show the same items day after
    day. It is read from the verdict record rather than kept separately, so
    today's own file never counts against today (reruns still print what they
    printed) and a failed or never-reached item was never answered and comes
    back tomorrow.
    """
    seen: set[str] = set()
    for path in datadir.glob(f"{sec_id}-*.jsonl"):
        day = path.stem[len(sec_id) + 1:]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or day >= stamp:
            continue  # today's own record, or another section's ("x-y-<date>")
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("ok"):
                seen.add(rec["url"])
    return seen


def build(
    cfg: dict, use_llm: bool, datadir: Path, stamp: str, fresh: bool
) -> tuple[list[Section], list[Item], list[str]]:
    errors: list[str] = []
    sections: list[Section] = []
    digest: list[Item] = []

    tag_brief = None
    if "digest" in cfg:
        try:
            tag_brief = (HERE / cfg["digest"]["prompt"]).read_text(encoding="utf-8").strip()
        except Exception as e:
            errors.append(f"digest: no tag definition, not tagging: {e}")

    api_key = keys.OPENROUTER_API_KEY #os.environ.get(cfg["openrouter"].get("api_key_env", "OPENROUTER_API_KEY"), "")
    if use_llm and not api_key:
        errors.append("No OpenRouter API key in the environment; printing feeds unfiltered.")

    # The whole filtering phase gets one wall-clock budget, split evenly over
    # the sections that use it. Each section is handed the remaining time
    # divided by the sections still to come, so a slow feed cannot starve the
    # ones behind it and time a fast feed leaves over rolls forward.
    minutes = cfg["paper"].get("deadline_minutes", 0)
    end = time.monotonic() + minutes * 60 if minutes else None
    llm_left = sum(
        1 for sec in cfg.get("sections", []) if sec.get("prompt")
    ) if use_llm and api_key else 0

    for sec in cfg.get("sections", []):
        log.info("section %s", sec["title"])
        section = Section(title=sec["title"], note=sec.get("empty_note", "Nothing today."))

        if sec["kind"] in PUZZLES:
            # A game has nothing to fetch and nothing to ask a model about, so
            # it skips both and takes no share of the filtering deadline. If it
            # fails it is reported like any other failure and the paper still
            # goes out, one section lighter.
            try:
                section.puzzle = PUZZLES[sec["kind"]](sec, stamp)
                log.info("  %d words", section.puzzle["total"])
            except Exception as e:
                errors.append(f"{sec['id']}: puzzle failed: {e}")
                log.warning("  puzzle failed: %s", e)
            sections.append(section)
            continue

        try:
            problems: list[str] = []
            items = FETCHERS[sec["kind"]](sec, problems)
            errors += [f"{sec['id']}: {p}" for p in problems]
            log.info("  fetched %d candidates", len(items))
            if sec.get("only_new"):
                old = judged_before(datadir, sec["id"], stamp)
                items = [it for it in items if it.url not in old]
                log.info("  %d not judged on an earlier day", len(items))
        except Exception as e:
            errors.append(f"{sec['id']}: fetch failed: {e}")
            log.warning("  fetch failed: %s", e)
            sections.append(section)
            continue

        if use_llm and api_key and sec.get("prompt"):
            verdicts = Verdicts(datadir / f"{sec['id']}-{stamp}.jsonl", fresh=fresh)
            share = None
            if end is not None:
                now = time.monotonic()
                share = now + max(end - now, 0) / llm_left
            llm_left -= 1
            try:
                items, tagged, failed, unasked = select(
                    items, sec, cfg, api_key, verdicts, deadline=share,
                    tag_brief=tag_brief,
                )
                digest += [it for it in tagged if it.url not in {d.url for d in digest}]
            except Exception as e:
                errors.append(f"{sec['id']}: filter failed, printing unfiltered: {e}")
                log.warning("  filter failed: %s", e)
                items, failed, unasked = items[: sec.get("max_items", 10)], 0, 0
            if failed:
                errors.append(
                    f"{sec['id']}: {failed} item(s) skipped after model call failures; "
                    f"rerun to retry them."
                )
            if unasked:
                errors.append(
                    f"{sec['id']}: out of time with {unasked} item(s) unread; "
                    f"printed what was ready by press time."
                )
            log.info("  printing %d", len(items))
        else:
            items = items[: sec.get("max_items", 10)]
            for it in items:
                it.description = clean(it.description, 400)

        section.items = items
        sections.append(section)

    return sections, digest, errors


def main() -> int:
    ap = argparse.ArgumentParser(description="Build a personal daily newspaper.")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--no-llm", action="store_true", help="skip OpenRouter filtering")
    ap.add_argument("--no-publish", action="store_true", help="skip the rsync step")
    ap.add_argument("--template", default="template.html")
    ap.add_argument(
        "--fresh",
        action="store_true",
        help="discard today's saved verdicts and re-ask about every item",
    )
    ap.add_argument(
        "--no-signal", action="store_true", help="don't post the digest to Signal"
    )
    args = ap.parse_args()

    cfg = tomllib.loads((HERE / args.config).read_text(encoding="utf-8"))
    paper = cfg["paper"]

    today = dt.date.today()
    stamp = today.isoformat()
    setup_logging(HERE / paper.get("logdir", "logs"), stamp)
    log.info("--- run start ---")

    sections, digest, errors = build(
        cfg,
        use_llm=not args.no_llm,
        datadir=HERE / paper.get("datadir", "data"),
        stamp=stamp,
        fresh=args.fresh,
    )

    weather = None
    try:
        weather = get_weather(cfg["weather"])
    except Exception as e:
        errors.append(f"weather: {e}")
        log.warning("weather: %s", e)

    date_long = today.strftime("%A, %B %-d, %Y")
    outdir = HERE / paper.get("outdir", "out")
    outdir.mkdir(parents=True, exist_ok=True)

    html_out = Template(
        (HERE / args.template).read_text(encoding="utf-8"), autoescape=True
    ).render(
        paper=paper,
        weather=weather,
        sections=sections,
        errors=errors,
        stamp=stamp,
        date_long=date_long,
        prev=previous_edition(outdir, stamp),
        generated=dt.datetime.now().astimezone().strftime("%H:%M %Z"),
    )

    for name in (f"{stamp}.html", "index.html"):
        (outdir / name).write_text(html_out, encoding="utf-8")
    log.info("wrote %s/%s.html and %s/index.html", outdir, stamp, outdir)

    dest = paper.get("rsync_dest", "")
    if dest and not args.no_publish:
        try:
            publish(outdir, dest)
            log.info("published to %s", dest)
        except Exception as e:
            errors.append(f"publish failed: {e}")
            log.warning("publish failed: %s", e)
    elif not dest:
        log.info("no rsync_dest configured; nothing published")

    # The digest goes to a group of people, so it goes once a day at most and
    # only from a real run: a marker in datadir stops reruns re-posting, and
    # --no-publish or --no-llm (which tags nothing) keeps it at home.
    dg = cfg.get("digest")
    datadir = HERE / paper.get("datadir", "data")
    sent = datadir / f"digest-{stamp}.sent"
    if dg and digest:
        # Cut the day's tagged items to the few most worth the group's time.
        # Ranking is a nicety: if it fails, the post goes out in feed order.
        top = dg.get("top", 10)
        if not args.no_llm and len(digest) > 1 and dg.get("rank_prompt"):
            try:
                ranked = rank_digest(digest, dg, cfg, keys.OPENROUTER_API_KEY)
                log.info("digest: ranked %d item(s), posting the top %d",
                         len(digest), len(ranked))
                digest = ranked
            except Exception as e:
                log.warning("digest: ranking failed, posting in feed order: %s", e)
                digest = digest[:top]
        else:
            digest = digest[:top]
        message = digest_message(dg.get("title", "Digest"), date_long, digest)
        log.info("digest: %d item(s)\n%s", len(digest), message)
        if args.no_publish or args.no_llm or args.no_signal:
            log.info("digest: not posting (--no-publish/--no-llm/--no-signal)")
        elif sent.exists():
            log.info("digest: already posted today (%s); not reposting", sent.name)
        else:
            try:
                post_signal(dg, message)
                sent.write_text(message, encoding="utf-8")
                log.info("digest: posted to Signal")
            except Exception as e:
                detail = getattr(e, "stderr", b"") or b""
                detail = detail.decode(errors="replace").strip()[-300:] if isinstance(detail, bytes) else detail
                errors.append(f"digest: Signal post failed: {e} {detail}".strip())
                log.warning("digest: Signal post failed: %s %s", e, detail)
    elif dg:
        log.info("digest: nothing tagged today; not posting")

    for e in errors:
        log.warning("! %s", e)
    log.info("--- run done, %d error(s) ---", len(errors))
    return 0


if __name__ == "__main__":
    sys.exit(main())
