"""How good the ads a model found (ads.py) are, against what pod-block already cuts.

What pod-block cuts isn't the truth about ads. Fingerprints also cut themes,
intros and outros, and they miss an ad the first time it plays. So:

- the cuts are kept apart by what they are (`reference`), each second counted
  once, as the kind that says most about it: PRIORITY, in order;
- the kinds in LIKELY are taken for ads, until a person says otherwise;
- where the model and the cuts disagree, the stretch is listed with its words
  (`Score.extra`, `Score.missed`) for a person to judge. What they decide goes
  in a file (`judged`), and settles those seconds the next time.

What the model marked that is neither a likely ad nor judged is `unsure`: it
may be an ad fingerprints missed, or the show itself. It is never counted as
right or wrong.

An ad with no words (a jingle, or music between ads) can't be found by reading,
so missed seconds are told apart by whether anyone speaks in them.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import missing, phrases
from .ads import Ad, Line

KEPT, MISSING, BREAK, INTRO, OUTRO, HAND, SHOW, REPEATED = (
    "kept", "missing", "break", "intro", "outro", "by hand", "show", "repeated")
PRIORITY = (KEPT, MISSING, BREAK, INTRO, OUTRO, HAND, SHOW, REPEATED)
LIKELY = (MISSING, BREAK, HAND, SHOW, REPEATED)  # ads, mostly; REPEATED is also themes and credits
QUIET = 2.0  # seconds without a word that count as nobody speaking
LISTED = 3.0  # the shortest disagreement listed; less than that is where an edge falls
JOIN = 5.0  # finds and cuts this close make one stretch, when comparing where they start and end
EDGE = 15.0  # an edge with none to compare it with this close isn't the same edge

Span = tuple[float, float]


# ---- spans: lists of (start, end), in order and apart ------------------------------

def union(spans, join: float = 0.0) -> list[Span]:
    out: list[Span] = []
    for a, b in sorted((a, b) for a, b in spans if b > a):
        if out and a - out[-1][1] <= join:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def minus(spans, gone) -> list[Span]:
    out = union(spans)
    for x, y in union(gone):
        out = [piece for a, b in out for piece in ((a, min(b, x)), (max(a, y), b)) if piece[1] > piece[0]]
    return out


def both(spans, others) -> list[Span]:
    return union((max(a, x), min(b, y)) for a, b in union(spans) for x, y in union(others))


def seconds(spans) -> float:
    return sum(b - a for a, b in spans)


# ---- what pod-block cuts -------------------------------------------------------------

def reference(ep: sqlite3.Row, report: dict | None, edits=()) -> dict[str, list[Span]]:
    """What is cut from the episode, or kept in it by hand, as spans of each kind that don't overlap."""
    found: dict[str, list[Span]] = {kind: [] for kind in PRIORITY}
    for s in (report or {}).get("sections", []):
        found[REPEATED].append((s["start"], s["end"]))  # all of it; its parts say better below
        for p in s["parts"]:
            if p["type"] in found:
                found[p["type"]].append((p["start"], p["end"]))
    for k in [*(report or {}).get("kept", []), *(report or {}).get("not_repeats", [])]:
        found[KEPT].append((k["start"], k["end"]))
    found[KEPT] += missing.kept(ep)
    found[MISSING] += [(m["start"], m["end"]) for m in missing.saved(ep)]
    for p in phrases.saved(ep):
        found[p["type"]].append((p["start"], p["end"]))
    found[HAND] += [(e["start"], e["end"]) for e in edits]
    taken: list[Span] = []
    for kind in PRIORITY:
        found[kind] = minus(found[kind], taken)
        taken = union([*taken, *found[kind]])
    return found


def judged(path: Path) -> dict[int, list[dict]]:
    """A person's decisions, by episode, from a JSON list of {"episode", "start", "end", "ad": true or false}, with
    anything else ("note", say) left alone."""
    out: dict[int, list[dict]] = {}
    try:
        for j in json.loads(path.read_text(encoding="utf-8")):
            if not isinstance(j["ad"], bool) or not j["end"] > j["start"]:
                raise ValueError(f"it has {j}")
            out.setdefault(int(j["episode"]), []).append(j)
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ValueError(f"{path} isn't a list of judged stretches: {type(e).__name__}: {e}") from None
    return out


# ---- the score -----------------------------------------------------------------------

@dataclass
class Stretch:
    """A disagreement, for a person to judge."""
    start: float
    end: float
    kind: str  # the model's kind for it, or the cut's
    text: str  # the words in it; empty when nobody speaks


@dataclass
class Score:
    duration: float
    marked: float  # seconds the model marked
    right: float  # of those, likely ads, or judged to be
    new: float  # of those, ones pod-block doesn't cut
    wrong: float  # kept by hand, or judged not to be an ad
    unsure: float  # the rest
    missed: float  # seconds of ads with speech in them that it didn't mark
    quiet: float  # and without
    by_cut: dict[str, tuple[float, float]]  # kind of cut -> its seconds, and how many of them the model marked
    by_kind: dict[str, dict[str, float]]  # the model's kind -> its right, new, wrong and unsure seconds
    edges: list[float]  # how far each start and end is from the cut's: later is more than 0
    loose: int  # edges with no cut's near them
    extra: list[Stretch] = field(default_factory=list)  # marked, and not known to be an ad
    lost: list[Stretch] = field(default_factory=list)  # ads, and not marked


def _stretches(spans, kinds: list[tuple[float, float, str]], said: list[Line]) -> list[Stretch]:
    out = []
    for a, b in union(spans, join=1.0):
        if b - a < LISTED:
            continue
        share: dict[str, float] = {}
        for x, y, kind in kinds:
            share[kind] = share.get(kind, 0.0) + max(0.0, min(b, y) - max(a, x))
        text = " ".join(line.text for line in said if min(b, line.end) - max(a, line.start) > 0.3)
        out.append(Stretch(a, b, max(share, key=share.get) if share else "", text))
    return out


def _edges(found: list[Span], cuts: list[Span]) -> tuple[list[float], int]:
    found, cuts = union(found, JOIN), union(cuts, JOIN)
    off, loose = [], 0
    for side in (0, 1):
        for span in found:
            near = min((span[side] - c[side] for c in cuts), key=abs, default=None)
            if near is not None and abs(near) <= EDGE:
                off.append(round(near, 2))
            else:
                loose += 1
    return off, loose


def score(ads: list[Ad], cut: dict[str, list[Span]], said: list[Line], duration: float,
          decisions: list[dict] = ()) -> Score:
    yes = union((d["start"], d["end"]) for d in decisions if d["ad"])
    no = union([*((d["start"], d["end"]) for d in decisions if not d["ad"]), *minus(cut[KEPT], yes)])
    likely = union(s for kind in LIKELY for s in cut[kind])
    truth = minus([*likely, *yes], no)
    every_cut = union(s for kind in PRIORITY if kind != KEPT for s in cut[kind])
    talk = union(((line.start, line.end) for line in said), join=QUIET)

    def split(spans) -> dict[str, float]:
        good, bad = both(spans, truth), both(spans, no)
        return {"right": seconds(good), "new": seconds(minus(good, every_cut)), "wrong": seconds(bad),
                "unsure": seconds(minus(minus(spans, truth), no))}

    marked = union((a.start, a.end) for a in ads)
    by_kind: dict[str, dict[str, float]] = {}
    for kind in dict.fromkeys(a.kind for a in ads):
        by_kind[kind] = split(union((a.start, a.end) for a in ads if a.kind == kind))
    missed = minus(truth, marked)
    spoken = both(missed, talk)
    off, loose = _edges(marked, minus(likely, no))  # not what was judged: that is often the model's own stretch
    return Score(
        duration=duration, marked=seconds(marked), **split(marked), missed=seconds(spoken),
        quiet=seconds(missed) - seconds(spoken),
        by_cut={kind: (seconds(cut[kind]), seconds(both(cut[kind], marked))) for kind in PRIORITY if cut[kind]},
        by_kind=by_kind, edges=off, loose=loose,
        extra=_stretches(minus(marked, truth), [(a.start, a.end, a.kind) for a in ads], said),
        lost=_stretches(missed, [(a, b, kind) for kind in LIKELY for a, b in cut[kind]], said))


def total(scores: list[Score]) -> Score:
    """Several episodes' scores as one, without the disagreements."""
    by_cut: dict[str, tuple[float, float]] = {}
    by_kind: dict[str, dict[str, float]] = {}
    for s in scores:
        for kind, (there, marked) in s.by_cut.items():
            a, b = by_cut.get(kind, (0.0, 0.0))
            by_cut[kind] = (a + there, b + marked)
        for kind, parts in s.by_kind.items():
            sums = by_kind.setdefault(kind, dict.fromkeys(parts, 0.0))
            for k, n in parts.items():
                sums[k] += n
    sums = {k: sum(getattr(s, k) for s in scores)
            for k in ("duration", "marked", "right", "new", "wrong", "unsure", "missed", "quiet", "loose")}
    return Score(**sums, by_cut=by_cut, by_kind=by_kind, edges=[e for s in scores for e in s.edges])
