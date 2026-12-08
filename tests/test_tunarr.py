"""Tunarr guide analysis and tools against fake Tunarr and Jellyfin APIs."""

import datetime as dt
import json
from zoneinfo import ZoneInfo

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

from jtec_mcp.config import ServiceConfig
from jtec_mcp.jellyfin.client import JellyfinClient
from jtec_mcp.server import build
from jtec_mcp.tunarr import guide
from jtec_mcp.tunarr import tools as tunarr_tools
from jtec_mcp.tunarr.client import TunarrClient


@pytest.fixture
def anyio_backend():
    return "asyncio"


UTC = dt.UTC
TZ = ZoneInfo("Europe/London")
OFF = "Ghost Town"
SVC = ServiceConfig(
    "tunarr",
    "https://tunarr.test",
    "TUNARR",
    options={"timezone": "Europe/London", "off_air_title": OFF},
)
JF = ServiceConfig("jellyfin", "https://jellyfin.test", "JELLYFIN")


def xmltv(progs, day=dt.datetime(2026, 12, 7, tzinfo=UTC)):
    """progs: (channel number, start hour, end hour, title, episode or None).
    Hours past 24 run into the next day."""
    names = {1: "Sci-Fi", 2: "Drama", 3: "Crime"}
    chans = "".join(
        f'<channel id="C{n}.tunarr.com"><display-name>{n} {name}</display-name>'
        f"<display-name>{n}</display-name></channel>"
        for n, name in names.items()
    )

    def ts(h):
        return (day + dt.timedelta(hours=h)).strftime("%Y%m%d%H%M%S +0000")

    body = "".join(
        f'<programme start="{ts(a)}" stop="{ts(b)}" channel="C{n}.tunarr.com">'
        f"<title>{t}</title>"
        + (f'<episode-num system="onscreen">{e}</episode-num>' if e else "")
        + "</programme>"
        for n, a, b, t, e in progs
    )
    return f"<tv>{chans}{body}</tv>"


# Monday 7 Dec: Drama and Crime air Twin Peaks S01E01 an hour apart; Sci-Fi
# shows a film twice in two days; Crime has a 30-minute silence; all close.
DAY = [
    (1, 6, 7, "Stargate SG-1", "S01E01"),
    (1, 7, 9, "Inception", None),
    (1, 9, 24.5, "Stargate SG-1", "S01E02"),
    (1, 24.5, 30, "The Specials - Ghost Town", None),
    (1, 30, 32, "Inception", None),
    (2, 6, 7, "Twin Peaks", "S01E01"),
    (2, 7, 24.75, "Oz", "S01E01"),
    (2, 24.75, 30, "The Specials - Ghost Town", None),
    (2, 30, 31, "Oz", "S01E02"),
    (3, 6, 6.5, "Oz", "S01E02"),
    (3, 7, 8, "Twin Peaks", "S01E01"),
    (3, 8, 24.5, "Twin Peaks", "S01E02"),
    (3, 24.5, 30.5, "The Specials - Ghost Town", None),
    (3, 30.5, 31.5, "Oz", "S01E03"),
]


def test_parse_kinds_and_channel_names():
    progs = guide.parse(xmltv(DAY), OFF)
    kinds = {(p.channel, p.title): p.kind for p in progs}
    assert kinds[("1 Sci-Fi", "Inception")] == "film"
    assert kinds[("1 Sci-Fi", "Stargate SG-1")] == "episode"
    assert kinds[("2 Drama", "The Specials - Ghost Town")] == "off"
    assert guide.channel_number("6 Crime & Thriller") == "6"
    # Without an off-air title the closedown clip is just a long film.
    assert {p.kind for p in guide.parse(xmltv(DAY)) if "Ghost" in p.title} == {"film"}


def test_check_findings():
    r = guide.check(guide.parse(xmltv(DAY), OFF), TZ, same_episode_hours=6, film_days=3)
    crime = r["channels"]["3 Crime"]
    assert crime["gaps"] == ["Mon 07 06:30 30 min after Oz"]
    assert crime["off_air"] == ["Mon 07 00:30-06:30"]
    assert r["channels"]["2 Drama"]["off_air"] == ["Mon 07 00:45-06:00"]
    assert r["same_episode"]["count"] == 1
    assert r["same_episode"]["closest"][0].startswith("1.0 h: Twin Peaks S01E01 on 2 Drama")
    assert r["film_repeats"]["count"] == 1
    assert r["film_repeats"]["closest"][0].startswith("1.0 d: Inception on 1 Sci-Fi")
    # Sci-Fi's film at 07:00 leaves Drama and Crime on series.
    assert r["series_on_air"]["day 06-18"]["min"] == 1
    assert r["window"].endswith("(Europe/London)")


def test_gap_entries_named_after_the_channel_are_not_films():
    # Since 2026-12-08 closedown is one Ghost Town entry, then a gap Tunarr
    # lists under the channel's name until programming resumes.
    progs = guide.parse(
        xmltv(
            [
                (1, 6, 24.5, "Stargate SG-1", "S01E01"),
                (1, 24.5, 25.5, "The Specials - Ghost Town (1 hour)", None),
                (1, 25.5, 30, "Sci-Fi", None),
                (1, 30, 32, "Inception", None),
                (1, 32, 48.5, "Stargate SG-1", "S01E02"),
                (1, 48.5, 49.5, "The Specials - Ghost Town (1 hour)", None),
                (1, 49.5, 54, "Sci-Fi", None),
                (1, 54, 56, "Sci-Fi Movie", None),
            ]
        ),
        OFF,
    )
    kinds = {p.title: p.kind for p in progs}
    assert kinds["Sci-Fi"] == "gap" and kinds["Sci-Fi Movie"] == "film"
    r = guide.check(progs, TZ)
    ch = r["channels"]["1 Sci-Fi"]
    assert ch["films"] == 2 and r["film_repeats"]["count"] == 0
    assert ch["off_air"][0] == "Mon 07 00:30-06:00"
    assert "gaps" not in ch


def test_check_episode_repeat_gap():
    progs = guide.parse(
        xmltv(
            [
                (1, 6, 7, "Andor", "S01E05"),
                (1, 7, 8, "Andor", "S01E06"),
                (1, 100, 101, "Andor", "S01E05"),
            ]
        ),
        OFF,
    )
    ch = guide.check(progs, TZ)["channels"]["1 Sci-Fi"]
    assert ch["distinct_episodes"] == 2 and ch["episodes"] == 3
    assert ch["episode_repeat_min_days"] == 3.9


def test_compare_counts_missing_and_extra():
    day = dt.datetime(2026, 12, 7, tzinfo=UTC)
    progs = guide.parse(xmltv(DAY, day), OFF)
    since, until = day + dt.timedelta(hours=6), day + dt.timedelta(hours=9)
    jf = [
        {"channel": "1", "start": day + dt.timedelta(hours=6), "title": "Stargate SG-1"},
        {"channel": "1", "start": day + dt.timedelta(hours=7), "title": "Inception"},
        {"channel": "2", "start": day + dt.timedelta(hours=6), "title": "Twin Peaks"},
        {"channel": "2", "start": day + dt.timedelta(hours=7), "title": "Old Guide Item"},
    ]
    r = guide.compare(progs, jf, since, until)
    # Tunarr has 8 starts in the window; Jellyfin lacks Oz on 2 and all of 3.
    assert r["matched"] == 3
    assert r["missing_by_channel"] == {"2": 1, "3": 3}
    assert r["extra_in_jellyfin"] == 1


class FakeServices:
    """Tunarr and Jellyfin. Jellyfin's guide matches Tunarr's once its
    RefreshGuide task has run, unless `stale`."""

    def __init__(self, stale=False):
        self.stale = stale
        self.now = dt.datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        start = (self.now - dt.datetime(2026, 12, 7, tzinfo=UTC)).total_seconds() / 3600
        self.progs = [
            (n, start + h, start + h + 1, t, "S01E01")
            for n, t in ((1, "Stargate SG-1"), (2, "Oz"), (3, "Twin Peaks"))
            for h in range(1, 5)
        ]
        self.calls = []
        self.task_runs = 0

    def tunarr(self, req: httpx.Request):
        self.calls.append(("tunarr", req.method, req.url.path))
        if req.url.path == "/api/xmltv.xml":
            return httpx.Response(200, text=xmltv(self.progs))
        if req.url.path == "/api/xmltv/refresh":
            return httpx.Response(200)
        return httpx.Response(404, json={"message": "no route"})

    def jellyfin(self, req: httpx.Request):
        p = req.url.path
        self.calls.append(("jellyfin", req.method, p))
        task = {
            "Id": "t1",
            "Key": "RefreshGuide",
            "State": "Idle",
            "LastExecutionResult": {
                "Status": "Completed",
                "EndTimeUtc": f"2026-12-07T0{self.task_runs}:00:00Z",
            },
        }
        if p == "/ScheduledTasks":
            return httpx.Response(200, json=[{"Key": "Other", "Id": "x"}, task])
        if p == "/ScheduledTasks/Running/t1":
            self.task_runs += 1
            return httpx.Response(204)
        if p == "/ScheduledTasks/t1":
            return httpx.Response(200, json=task)
        if p == "/LiveTv/Channels":
            return httpx.Response(
                200, json={"Items": [{"Id": f"j{n}", "ChannelNumber": str(n)} for n in (1, 2, 3)]}
            )
        if p == "/LiveTv/Programs":
            day = dt.datetime(2026, 12, 7, tzinfo=UTC)
            items = [
                {
                    "ChannelId": f"j{n}",
                    "Name": "Old" if self.stale else t,
                    "StartDate": (day + dt.timedelta(hours=a)).strftime(
                        "%Y-%m-%dT%H:%M:%S.0000000Z"
                    ),
                }
                for n, a, _, t, _ in self.progs
            ]
            return httpx.Response(200, json={"Items": items, "TotalRecordCount": len(items)})
        return httpx.Response(404, json={"message": f"no route {p}"})


def make(fake, with_jellyfin=True):
    server = MCPServer("t")
    tc = TunarrClient(SVC, transport=httpx.MockTransport(fake.tunarr))
    jc = JellyfinClient(JF, "k", transport=httpx.MockTransport(fake.jellyfin))
    tunarr_tools.register(server, tc, jc if with_jellyfin else None)
    return server


async def call(server, tool, **args):
    result = await server.call_tool(tool, args)
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


@pytest.fixture
def fast_sleep(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(tunarr_tools.anyio, "sleep", no_sleep)


@pytest.mark.anyio
async def test_guide_refresh_runs_task_and_compares(fast_sleep):
    fake = FakeServices()
    r = await call(make(fake), "tunarr_guide_refresh", compare_hours=24)
    assert ("tunarr", "POST", "/api/xmltv/refresh") in fake.calls
    assert ("jellyfin", "POST", "/ScheduledTasks/Running/t1") in fake.calls
    assert r["jellyfin_refresh"]["status"] == "Completed"
    assert r["compare"]["in_sync"] is True
    assert r["compare"]["matched"] == 12


@pytest.mark.anyio
async def test_guide_refresh_reports_stale_jellyfin(fast_sleep):
    r = await call(make(FakeServices(stale=True)), "tunarr_guide_refresh")
    assert r["compare"]["in_sync"] is False
    assert r["compare"]["missing_in_jellyfin"] == 12


@pytest.mark.anyio
async def test_guide_refresh_without_jellyfin():
    fake = FakeServices()
    r = await call(make(fake, with_jellyfin=False), "tunarr_guide_refresh")
    assert r == {"tunarr_xmltv": "regenerated", "jellyfin": "not configured"}


@pytest.mark.anyio
async def test_schedule_check_tool_uses_configured_off_air_title():
    r = await call(make(FakeServices()), "tunarr_schedule_check")
    assert set(r["channels"]) == {"1 Sci-Fi", "2 Drama", "3 Crime"}


@pytest.mark.anyio
async def test_registered_without_a_key():
    server = build({"tunarr": SVC})
    names = {t.name for t in await server.list_tools()}
    assert {"tunarr_schedule_check", "tunarr_guide_refresh"} <= names
