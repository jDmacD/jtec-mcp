"""audiobookshelf_*: Audible candidates, the import from slskd through
FileBrowser into the library, and matching with series-subtitle cleanup."""

import base64
import json

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

from jtec_mcp import server as srv
from jtec_mcp.audiobookshelf import naming, tools
from jtec_mcp.audiobookshelf.client import AudiobookshelfClient
from jtec_mcp.config import ServiceConfig
from jtec_mcp.errors import ToolError
from jtec_mcp.filebrowser.client import FilebrowserClient
from jtec_mcp.slskd.client import SlskdClient


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def sleep(_):
        return None

    monkeypatch.setattr(tools.asyncio, "sleep", sleep)


TIAMAT = {
    "title": "Tiamat's Wrath",
    "subtitle": "The Expanse, Book 8",
    "author": "James S. A. Corey",
    "narrator": "Jefferson Mays",
    "asin": "1980006520",
    "series": [{"series": "Expanse", "sequence": "8"}],
    "language": "English",
    "duration": 1148,
    "publishedYear": "2019",
}
ITALIAN = {**TIAMAT, "title": "L'ira di Tiamat", "asin": "3748031505", "language": "Italian"}


# --- pure helpers


def test_author_folder_reuses_differently_spelt_existing():
    assert (
        naming.author_folder("James S. A. Corey", ["James S.A. Corey", "Iain M. Banks"])
        == "James S.A. Corey"
    )
    assert naming.author_folder("Ann Leckie", ["James S.A. Corey"]) == "Ann Leckie"


def test_safe_name_and_primary_author():
    assert naming.safe_name("Dune: Part One/Two.") == "Dune - Part One-Two"
    assert naming.safe_name("And Another Thing ...") == "And Another Thing"
    assert naming.primary_author("Terry Pratchett, Neil Gaiman") == "Terry Pratchett"


@pytest.mark.parametrize(
    ("subtitle", "series", "expected"),
    [
        ("The Expanse, Book 8", [{"series": "Expanse", "sequence": "8"}], True),
        (
            "Expanse Series, Book 4",
            [{"name": "The Expanse (Chronological)", "sequence": "4"}],
            True,
        ),
        ("The Expanse, Book 18", [{"name": "The Expanse", "sequence": "8"}], False),
        (
            "The Complete Expanse Story Collection",
            [{"name": "The Expanse", "sequence": None}],
            False,
        ),
        (None, [{"name": "Culture", "sequence": "4"}], False),
    ],
)
def test_series_position_subtitle(subtitle, series, expected):
    assert naming.series_position_subtitle(subtitle, series) is expected


def test_pick_files_and_duration_warning():
    keep, skipped, excluded = naming.pick_files(
        [{"name": "01.mp3"}, {"name": "cover.jpg"}, {"name": "book.epub"}, {"name": "x.cue"}]
    )
    assert [f["name"] for f in keep] == ["01.mp3", "cover.jpg"]
    assert skipped == ["book.epub", "x.cue"] and excluded == 0
    assert naming.duration_warning(1148 * 60 * 1.01, 1148) is None
    assert "off" in naming.duration_warning(1148 * 60 * 0.6, 1148)


@pytest.mark.parametrize(
    ("include", "expected"),
    [
        ("mostly harmless", ["05 Mostly Harmless - 01.mp3", "05 Mostly Harmless - 02.mp3"]),
        ("05 *", ["05 Mostly Harmless - 01.mp3", "05 Mostly Harmless - 02.mp3"]),
        ("*restaurant*01.mp3", ["02 The Restaurant - 01.mp3"]),
        (
            "",
            [
                "02 The Restaurant - 01.mp3",
                "05 Mostly Harmless - 01.mp3",
                "05 Mostly Harmless - 02.mp3",
                "cover.jpg",
            ],
        ),
    ],
)
def test_include_filters_one_book_out_of_a_series_folder(include, expected):
    files = [
        {"name": n}
        for n in [
            "02 The Restaurant - 01.mp3",
            "05 Mostly Harmless - 01.mp3",
            "05 Mostly Harmless - 02.mp3",
            "cover.jpg",
        ]
    ]
    keep, _, excluded = naming.pick_files(files, include or None)
    assert [f["name"] for f in keep] == expected
    assert excluded == len(files) - len(expected)


# --- the services


class Fake:
    """ABS, FileBrowser and slskd behind one transport, told apart by host."""

    def __init__(self, match_warning=None, item_seconds=1148 * 60.0):
        self.match_warning = match_warning
        self.item_seconds = item_seconds
        self.library: dict[str, int] = {}  # books-source path -> size
        self.slskd = {
            "/downloads/Tiamat": [
                ("01.mp3", 100),
                ("02.mp3", 200),
                ("cover.jpg", 5),
                ("book.epub", 9),
            ]
        }
        self.items: list[dict] = []
        self.calls: list[tuple[str, str]] = []
        self.providers: list[str] = []  # provider of each search and match
        self.patched: list[dict] = []
        self.deleted: list[str] = []
        self.metadata = {"subtitle": None}

    def _item(self, rel):
        return {
            "id": "li1",
            "relPath": rel,
            "media": {
                "duration": self.item_seconds,
                "metadata": {
                    "title": "Tiamat's Wrath",
                    "subtitle": self.metadata["subtitle"],
                    "authorName": "James S. A. Corey",
                    "narrators": ["Jefferson Mays"],
                    "series": [{"name": "The Expanse", "sequence": "8"}],
                    "asin": "1980006520",
                },
            },
            "libraryFiles": [],
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path, m = request.url.host, request.url.path, request.method
        q = request.url.params
        self.calls.append((m, f"{host}{path}"))
        if host == "abs.test":
            if path == "/api/search/books":
                self.providers.append(q.get("provider"))
                return httpx.Response(200, json=[TIAMAT, ITALIAN])
            if path == "/api/libraries":
                return httpx.Response(
                    200,
                    json={"libraries": [{"id": "lib1", "name": "Audiobooks", "mediaType": "book"}]},
                )
            if path == "/api/libraries/lib1/scan":
                rel = next(
                    (p.split("/audiobooks/", 1)[1].rsplit("/", 1)[0] for p in self.library), None
                )
                if rel:
                    self.items = [self._item(rel)]
                return httpx.Response(200)
            if path == "/api/libraries/lib1/items":
                return httpx.Response(200, json={"results": self.items, "total": len(self.items)})
            if path == "/api/items/li1/match":
                self.providers.append(json.loads(request.content)["provider"])
                if self.match_warning:
                    return httpx.Response(200, json={"warning": self.match_warning})
                self.metadata["subtitle"] = "The Expanse, Book 8"
                return httpx.Response(
                    200, json={"updated": True, "libraryItem": self._item(self.items[0]["relPath"])}
                )
            if path == "/api/items/li1/scan":
                self.item_seconds += 240
                return httpx.Response(200, json={"result": "UPDATED"})
            if path == "/api/items/li1/media":
                self.patched.append(json.loads(request.content))
                self.metadata["subtitle"] = None
                return httpx.Response(
                    200, json={"libraryItem": self._item(self.items[0]["relPath"])}
                )
            if path == "/api/items/li1":
                return httpx.Response(200, json=self._item(self.items[0]["relPath"]))
        if host == "files.test":
            source, p = q.get("source"), q.get("path", "").rstrip("/")
            if path == "/api/resources" and m == "GET":
                if source == "slskd" and p in self.slskd:
                    return httpx.Response(
                        200,
                        json={
                            "files": [{"name": n, "size": s} for n, s in self.slskd[p]],
                            "folders": [],
                        },
                    )
                if source == "books" and p == "/audiobooks":
                    return httpx.Response(
                        200, json={"folders": [{"name": "James S.A. Corey"}], "files": []}
                    )
                if source == "books":
                    files = [
                        {"name": k.rsplit("/", 1)[1], "size": v}
                        for k, v in self.library.items()
                        if k.rsplit("/", 1)[0] == p
                    ]
                    return (
                        httpx.Response(200, json={"files": files, "folders": []})
                        if files
                        else httpx.Response(404)
                    )
                return httpx.Response(404)
            if path == "/api/resources" and m == "POST":
                return httpx.Response(200)
            if path == "/api/resources" and m == "PATCH":
                body = json.loads(request.content)
                for it in body["items"]:
                    size = dict(self.slskd["/downloads/Tiamat"])[it["fromPath"].rsplit("/", 1)[1]]
                    self.library[it["toPath"]] = size
                return httpx.Response(200, json=[])
        if host == "slskd.test" and m == "DELETE":
            self.deleted.append(base64.b64decode(path.rsplit("/", 1)[1]).decode())
            return httpx.Response(204)
        return httpx.Response(404)


def build(fake, with_files=True):
    t = httpx.MockTransport(fake)
    abs_ = AudiobookshelfClient(ServiceConfig("audiobookshelf", "https://abs.test", "A"), "k", t)
    fb = (
        FilebrowserClient(ServiceConfig("filebrowser", "https://files.test", "F"), "tok", t)
        if with_files
        else None
    )
    sl = (
        SlskdClient(ServiceConfig("slskd", "https://slskd.test", "S"), "k", t)
        if with_files
        else None
    )
    server = MCPServer("t")
    tools.register(server, abs_, fb, sl)
    return server


async def call(server, name, **args):
    result = await server.call_tool(name, args)
    return json.loads(result.content[0].text)


@pytest.mark.anyio
async def test_search_keeps_the_language():
    out = await call(
        build(Fake()), "audiobookshelf_audible_search", title="Tiamat's Wrath", author="Corey"
    )
    assert [c["asin"] for c in out] == ["1980006520"]
    assert out[0]["series"] == ["Expanse #8"] and out[0]["minutes"] == 1148


@pytest.mark.anyio
async def test_import_dry_run_plans_without_writing():
    fake = Fake()
    out = await call(
        build(fake),
        "audiobookshelf_import",
        slskd_folder="Tiamat",
        asin="1980006520",
        title="Tiamat's Wrath",
    )
    assert out["dry_run"] is True
    assert out["to"] == "books:/audiobooks/James S.A. Corey/Tiamat's Wrath"
    assert out["files"] == 3 and out["skipped"] == ["book.epub"]
    assert not any(m in ("PATCH", "DELETE") for m, _ in fake.calls)


@pytest.mark.anyio
async def test_import_copies_matches_blanks_subtitle_and_deletes_source():
    fake = Fake()
    out = await call(
        build(fake),
        "audiobookshelf_import",
        slskd_folder="Tiamat",
        asin="1980006520",
        title="Tiamat's Wrath",
        dry_run=False,
    )
    assert set(fake.library) == {
        "/audiobooks/James S.A. Corey/Tiamat's Wrath/01.mp3",
        "/audiobooks/James S.A. Corey/Tiamat's Wrath/02.mp3",
        "/audiobooks/James S.A. Corey/Tiamat's Wrath/cover.jpg",
    }
    assert fake.patched == [{"metadata": {"subtitle": None}}]
    assert out["imported"]["title"] == "Tiamat's Wrath" and "subtitle" not in out["imported"]
    assert out["source_deleted"] is True and fake.deleted == ["Tiamat"]


@pytest.mark.anyio
async def test_import_keeps_source_on_runtime_warning():
    fake = Fake(item_seconds=1148 * 60 * 0.5)
    out = await call(
        build(fake),
        "audiobookshelf_import",
        slskd_folder="Tiamat",
        asin="1980006520",
        title="Tiamat's Wrath",
        dry_run=False,
    )
    assert "off" in out["warning"] and out["source_deleted"] is False and fake.deleted == []


@pytest.mark.anyio
async def test_import_refuses_an_asin_not_in_the_results():
    with pytest.raises(ToolError, match="isn't among"):
        await build(Fake()).call_tool(
            "audiobookshelf_import",
            {"slskd_folder": "Tiamat", "asin": "B000000000", "title": "Tiamat's Wrath"},
        )


@pytest.mark.anyio
async def test_match_reports_a_provider_miss():
    fake = Fake(match_warning="No audible.uk match found")
    fake.items = [fake._item("James S.A. Corey/Tiamat's Wrath")]
    with pytest.raises(ToolError, match="No audible.uk match"):
        await build(fake).call_tool(
            "audiobookshelf_match", {"book": "tiamat", "asin": "1980006520", "dry_run": False}
        )


@pytest.mark.anyio
async def test_import_needs_filebrowser_and_slskd(monkeypatch):
    names = {t.name for t in await build(Fake(), with_files=False).list_tools()}
    assert names == {
        "audiobookshelf_audible_search",
        "audiobookshelf_match",
        "audiobookshelf_rescan",
    }
    monkeypatch.setenv("A", "k")
    monkeypatch.setenv("F", "tok")
    monkeypatch.setenv("S", "k")
    services = {
        "audiobookshelf": ServiceConfig("audiobookshelf", "https://abs.test", "A"),
        "filebrowser": ServiceConfig("filebrowser", "https://files.test", "F"),
        "slskd": ServiceConfig("slskd", "https://slskd.test", "S"),
    }
    assert "audiobookshelf_import" in {t.name for t in await srv.build(services).list_tools()}


@pytest.mark.anyio
async def test_include_imports_part_of_a_folder_and_keeps_the_source():
    fake = Fake()
    out = await call(
        build(fake),
        "audiobookshelf_import",
        slskd_folder="Tiamat",
        asin="1980006520",
        title="Tiamat's Wrath",
        include="0*.mp3",
        dry_run=False,
    )
    assert sorted(p.rsplit("/", 1)[1] for p in fake.library) == ["01.mp3", "02.mp3"]
    assert out["source_deleted"] is False and fake.deleted == []


@pytest.mark.anyio
async def test_include_with_explicit_delete_removes_the_folder():
    fake = Fake()
    out = await call(
        build(fake),
        "audiobookshelf_import",
        slskd_folder="Tiamat",
        asin="1980006520",
        title="Tiamat's Wrath",
        include="0",
        delete_source=True,
        dry_run=False,
    )
    assert out["source_deleted"] is True and fake.deleted == ["Tiamat"]


@pytest.mark.anyio
async def test_include_matching_no_audio_is_refused():
    with pytest.raises(ToolError, match="matching 'harmless'"):
        await build(Fake()).call_tool(
            "audiobookshelf_import",
            {
                "slskd_folder": "Tiamat",
                "asin": "1980006520",
                "title": "Tiamat's Wrath",
                "include": "harmless",
            },
        )


@pytest.mark.anyio
async def test_a_refused_cleanup_is_reported_not_raised():
    fake = Fake()
    orig = fake.__call__

    def refuse_delete(request):
        if request.url.host == "slskd.test" and request.method == "DELETE":
            return httpx.Response(403)
        return orig(request)

    t = httpx.MockTransport(refuse_delete)
    abs_ = AudiobookshelfClient(ServiceConfig("audiobookshelf", "https://abs.test", "A"), "k", t)
    fb = FilebrowserClient(ServiceConfig("filebrowser", "https://files.test", "F"), "tok", t)
    sl = SlskdClient(ServiceConfig("slskd", "https://slskd.test", "S"), "k", t)
    server = MCPServer("t")
    tools.register(server, abs_, fb, sl)
    out = await call(
        server,
        "audiobookshelf_import",
        slskd_folder="Tiamat",
        asin="1980006520",
        title="Tiamat's Wrath",
        dry_run=False,
    )
    assert out["imported"]["title"] == "Tiamat's Wrath"
    assert out["source_deleted"].startswith("not deleted") and "403" in out["source_deleted"]


def test_provider_for_region():
    abs_ = AudiobookshelfClient(ServiceConfig("audiobookshelf", "https://abs.test", "A"), "k")
    assert abs_.provider == "audible.uk"
    assert abs_.provider_for("us") == "audible"
    assert abs_.provider_for("DE") == "audible.de"
    assert abs_.provider_for("") == "audible.uk"


@pytest.mark.anyio
async def test_region_reaches_search_and_match():
    fake = Fake()
    server = build(fake)
    await call(server, "audiobookshelf_audible_search", title="Tiamat's Wrath")
    await call(
        server,
        "audiobookshelf_import",
        slskd_folder="Tiamat",
        asin="1980006520",
        title="Tiamat's Wrath",
        dry_run=False,
        region="us",
    )
    assert fake.providers == ["audible.uk", "audible", "audible"]


@pytest.mark.anyio
async def test_rescan_one_book_reports_before_and_after():
    fake = Fake(item_seconds=10 * 3600.0)
    fake.items = [fake._item("James S.A. Corey/Tiamat's Wrath")]
    out = await call(build(fake), "audiobookshelf_rescan", book="tiamat")
    assert out["result"] == "UPDATED"
    assert out["before"]["hours"] == 10.0 and out["after"]["hours"] == 10.07
    assert ("POST", "abs.test/api/items/li1/scan") in fake.calls
