"""Pure: Tunarr's XMLTV guide -> per-channel programmes -> schedule findings.

A programme with an <episode-num> is a series episode; one without is a film,
unless its title contains the off-air title (the clip a channel plays at
closedown) or is the channel's own name: Tunarr lists a gap (flex) in the
guide under the channel's name, e.g. "Horror" on "3 Horror", and those are
gaps, not films. Times are reported in the given local time zone."""

from __future__ import annotations

import collections
import datetime as dt
import itertools
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from zoneinfo import ZoneInfo

GAP_MIN = 10  # a silence longer than this between programmes is reported
PARTS = (("day 06-18", 6, 18), ("evening 18-24", 18, 24), ("night 00-06", 0, 6))
MAX_EXAMPLES = 10


@dataclass(frozen=True)
class Programme:
    channel: str  # "<number> <name>"
    start: dt.datetime
    stop: dt.datetime
    title: str
    episode: str | None  # on-screen episode number, e.g. "S02E03"
    kind: str  # "episode", "film", "off" (closedown clip) or "gap" (flex)

    @property
    def key(self) -> tuple[str, str | None]:
        return (self.title, self.episode)


def _when(s: str) -> dt.datetime:
    return dt.datetime.strptime(s, "%Y%m%d%H%M%S %z")


def parse(xml_text: str, off_air_title: str | None = None) -> list[Programme]:
    root = ET.fromstring(xml_text)
    names = {}
    for c in root.findall("channel"):
        shown = [d.text or "" for d in c.findall("display-name")]
        names[c.get("id")] = shown[0] if shown else c.get("id")
    out = []
    for p in root.findall("programme"):
        title = p.findtext("title") or ""
        eps = p.findall("episode-num")
        onscreen = next((e.text for e in eps if e.get("system") == "onscreen"), None)
        episode = onscreen or (eps[0].text if eps else None)
        shown = names.get(p.get("channel"), p.get("channel")) or ""
        if off_air_title and off_air_title.lower() in title.lower():
            kind = "off"
        elif not eps and title == shown.split(" ", 1)[-1]:
            kind = "gap"
        elif eps:
            kind = "episode"
        else:
            kind = "film"
        out.append(
            Programme(
                names.get(p.get("channel"), p.get("channel")),
                _when(p.get("start")),
                _when(p.get("stop")),
                title,
                episode,
                kind,
            )
        )
    return out


def channel_number(name: str) -> str:
    """'5 Drama' -> '5' (Tunarr's first display-name is '<number> <name>')."""
    return name.split(" ", 1)[0]


def _by_channel(progs: list[Programme]) -> dict[str, list[Programme]]:
    out = collections.defaultdict(list)
    for p in progs:
        out[p.channel].append(p)
    for v in out.values():
        v.sort(key=lambda p: p.start)
    return dict(sorted(out.items(), key=lambda kv: (len(channel_number(kv[0])), kv[0])))


def _fmt(t: dt.datetime, tz: ZoneInfo) -> str:
    return t.astimezone(tz).strftime("%a %d %H:%M")


def _nights(progs: list[Programme], tz: ZoneInfo) -> list[str]:
    """One 'Sun 06 00:55-06:00' entry per off-air stretch: when programming
    ended and when it came back."""
    out = []
    for prev, p in itertools.pairwise(progs):
        if p.kind == "off" and prev.kind != "off":
            end = next(
                (q for q in progs if q.start >= p.start and q.kind in ("episode", "film")), None
            )
            back = end.start.astimezone(tz).strftime("%H:%M") if end else "?"
            night = (prev.stop.astimezone(tz) - dt.timedelta(hours=6)).strftime("%a %d")
            out.append(f"{night} {prev.stop.astimezone(tz):%H:%M}-{back}")
    return out


def check(
    progs: list[Programme],
    tz: ZoneInfo,
    same_episode_hours: float = 6,
    film_days: float = 3,
) -> dict:
    """Findings over the whole guide window.

    - per channel: programme counts, distinct vs repeated episodes and the
      shortest gap before an episode comes round again, gaps and overlaps,
      and (with an off-air title) each night's closing and reopening time;
    - series_on_air: per part of the day, the fewest and average channels
      on a series episode while at least one channel is on air;
    - same_episode: one episode on two channels within `same_episode_hours`;
    - film_repeats: one film shown twice (any channels) within `film_days`."""
    chans = _by_channel(progs)
    if not chans:
        return {"error": "the guide has no programmes"}
    start = max(v[0].start for v in chans.values())
    end = min(v[-1].stop for v in chans.values())

    channels = {}
    for name, l in chans.items():
        eps = [p for p in l if p.kind == "episode"]
        seen = collections.defaultdict(list)
        for p in eps:
            seen[p.key].append(p.start)
        gaps_d = [
            (b - a).total_seconds() / 86400 for v in seen.values() for a, b in itertools.pairwise(v)
        ]
        gaps, overlaps = [], []
        for a, b in itertools.pairwise(l):
            d = (b.start - a.stop).total_seconds() / 60
            if d < 0:
                overlaps.append(f"{_fmt(b.start, tz)} {a.title} / {b.title}")
            elif d > GAP_MIN and a.kind not in ("off", "gap"):
                gaps.append(f"{_fmt(a.stop, tz)} {d:.0f} min after {a.title}")
        ch = {
            "programmes": len(l),
            "episodes": len(eps),
            "distinct_episodes": len(seen),
            "films": sum(p.kind == "film" for p in l),
        }
        if gaps_d:
            ch["episode_repeat_min_days"] = round(min(gaps_d), 1)
        if gaps:
            ch["gaps"] = gaps[:MAX_EXAMPLES]
        if overlaps:
            ch["overlaps"] = overlaps[:MAX_EXAMPLES]
        if any(p.kind == "off" for p in l):
            ch["off_air"] = _nights(l, tz)
        channels[name] = ch

    parts = {label: [] for label, _, _ in PARTS}
    t = start
    while t < end:
        now = [next((p.kind for p in l if p.start <= t < p.stop), "none") for l in chans.values()]
        if any(k in ("episode", "film") for k in now):
            h = t.astimezone(tz).hour
            label = next(lbl for lbl, a, b in PARTS if a <= h < b)
            parts[label].append(now.count("episode"))
        t += dt.timedelta(minutes=5)
    series_on_air = {
        k: {"min": min(v), "avg": round(sum(v) / len(v), 1)} for k, v in parts.items() if v
    }

    by_key = collections.defaultdict(list)
    films = collections.defaultdict(list)
    for p in progs:
        if p.kind == "episode":
            by_key[p.key].append(p)
        elif p.kind == "film":
            films[p.title].append(p)
    same_ep = []
    for k, v in by_key.items():
        v.sort(key=lambda p: p.start)
        for a, b in itertools.pairwise(v):
            h = (b.start - a.start).total_seconds() / 3600
            if a.channel != b.channel and h <= same_episode_hours:
                same_ep.append((h, k, a, b))
    same_ep.sort(key=lambda x: x[0])
    film_rep = []
    for title, v in films.items():
        v.sort(key=lambda p: p.start)
        for a, b in itertools.pairwise(v):
            d = (b.start - a.start).total_seconds() / 86400
            if d <= film_days:
                film_rep.append((d, title, a, b))
    film_rep.sort(key=lambda x: x[0])

    return {
        "window": f"{_fmt(start, tz)} - {_fmt(end, tz)} ({tz.key})",
        "channels": channels,
        "series_on_air": series_on_air,
        "same_episode": {
            "count": len(same_ep),
            "closest": [
                f"{h:.1f} h: {k[0]} {k[1]} on {a.channel} {_fmt(a.start, tz)}"
                f" / {b.channel} {_fmt(b.start, tz)}"
                for h, k, a, b in same_ep[:MAX_EXAMPLES]
            ],
        },
        "film_repeats": {
            "count": len(film_rep),
            "closest": [
                f"{d:.1f} d: {t} on {a.channel} {_fmt(a.start, tz)} / {b.channel} {_fmt(b.start, tz)}"
                for d, t, a, b in film_rep[:MAX_EXAMPLES]
            ],
        },
    }


def compare(
    tunarr: list[Programme], jellyfin: list[dict], since: dt.datetime, until: dt.datetime
) -> dict:
    """Match Tunarr's programmes starting in [since, until) against Jellyfin's
    guide ({"channel": number, "start": datetime, "title": str}), by channel
    number, start minute and title. Off-air programmes are left out."""

    def key(number: str, start: dt.datetime, title: str):
        return (number, start.astimezone(dt.UTC).replace(second=0, microsecond=0), title)

    want = {
        key(channel_number(p.channel), p.start, p.title)
        for p in tunarr
        if p.kind != "off" and since <= p.start < until
    }
    have = {
        key(j["channel"], j["start"], j["title"]) for j in jellyfin if since <= j["start"] < until
    }
    missing = sorted(want - have)
    extra = sorted(have - want)
    per = collections.Counter(k[0] for k in missing)
    return {
        "tunarr_programmes": len(want),
        "matched": len(want & have),
        "missing_in_jellyfin": len(missing),
        "extra_in_jellyfin": len(extra),
        "missing_by_channel": dict(per),
        "examples": [f"{c} {s:%a %H:%M}Z {t}" for c, s, t in missing[:5]],
        "unexpected_in_jellyfin": [f"{c} {s:%a %H:%M}Z {t}" for c, s, t in extra[:5]],
    }
