"""The bridge against a fake Navidrome (Subsonic API) serving real audio files."""
import asyncio
import hashlib
import json
import time

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from conftest import FILES, FakeControl, FakeYotoAPI
from test_bridge import tone_at
from yotobridge.app import Bridge, make_app
from yotobridge.config import Config
from yotobridge.navidrome_client import DURATION_PAD

USER, PASSWORD = "kid", "s3cret"
SONG_SECONDS = 20                                  # the conftest audio files: 20 s tones of 440, 880, 1320 Hz


class FakeNavidrome:
    def __init__(self, audio_dir):
        self.audio_dir = audio_dir
        self.scrobbles: list[tuple[str, str]] = []  # (song id, submission)
        self.streams: list[str] = []
        self.songs = {f"s{i + 1}": {"id": f"s{i + 1}", "title": f"Song {i + 1}", "duration": SONG_SECONDS,
                                    "file": name} for i, (name, _) in enumerate(FILES)}
        self.albums = {
            "a1": {"id": "a1", "name": "First Album", "artist": "The Tones", "artistId": "ar1", "year": 2019,
                   "songs": ["s1", "s2", "s3"]},
            "a2": {"id": "a2", "name": "Second Album", "artist": "The Tones", "artistId": "ar1", "year": 2021,
                   "songs": ["s3", "s1"]},
        }
        self.playlists = {"p1": {"id": "p1", "name": "Bedtime", "owner": USER, "songs": ["s2", "s3"]}}

    def _album(self, a, songs=False):
        out = {k: v for k, v in a.items() if k != "songs"}
        out["duration"] = SONG_SECONDS * len(a["songs"])
        out["songCount"] = len(a["songs"])
        if songs:
            out["song"] = [self._song(s) for s in a["songs"]]
        return out

    def _song(self, sid):
        return {k: v for k, v in self.songs[sid].items() if k != "file"}

    def app(self):
        a = web.Application()

        def ok(**body):
            return web.json_response({"subsonic-response": {"status": "ok", "version": "1.16.1", **body}})

        def authed(q):
            return q.get("u") == USER and q.get("t") == hashlib.md5((PASSWORD + q.get("s", "")).encode()).hexdigest()

        async def handle(r: web.Request):
            q, ep = r.query, r.match_info["ep"]
            if not authed(q):
                return web.json_response({"subsonic-response": {"status": "failed",
                                                                "error": {"code": 40, "message": "Wrong username or password"}}})
            if ep == "ping":
                return ok()
            if ep == "getAlbum":
                if q["id"] not in self.albums:
                    return web.json_response({"subsonic-response": {"status": "failed", "error": {"code": 70, "message": "not found"}}})
                return ok(album=self._album(self.albums[q["id"]], songs=True))
            if ep == "getPlaylist":
                p = self.playlists[q["id"]]
                return ok(playlist={"id": p["id"], "name": p["name"], "owner": p["owner"],
                                    "entry": [self._song(s) for s in p["songs"]]})
            if ep == "getPlaylists":
                return ok(playlists={"playlist": [{"id": p["id"], "name": p["name"], "owner": p["owner"],
                                                   "duration": SONG_SECONDS * len(p["songs"])} for p in self.playlists.values()]})
            if ep == "getAlbumList2":
                albums = sorted(self.albums.values(), key=lambda x: -x["year"] if q["type"] == "newest" else 0)
                off, size = int(q.get("offset", 0)), int(q.get("size", 10))
                return ok(albumList2={"album": [self._album(x) for x in albums[off:off + size]]})
            if ep == "search3":
                return ok(searchResult3={"album": [self._album(x) for x in self.albums.values()
                                                   if q["query"].lower() in x["name"].lower()]})
            if ep == "getArtist":
                return ok(artist={"id": "ar1", "name": "The Tones",
                                  "album": [self._album(x) for x in self.albums.values() if x["artistId"] == q["id"]]})
            if ep == "getCoverArt":
                from yotobridge.icons import png
                return web.Response(body=png(bytes([200, 30, 30, 255]) * 256), content_type="image/png")
            if ep == "scrobble":
                self.scrobbles.append((q["id"], q["submission"]))
                return ok()
            if ep == "stream":
                self.streams.append(q["id"])
                return web.FileResponse(self.audio_dir / self.songs[q["id"]]["file"])
            return web.json_response({"subsonic-response": {"status": "failed", "error": {"code": 0, "message": ep}}})

        a.router.add_get("/rest/{ep}", handle)
        return a


@pytest_asyncio.fixture
async def nd(audio_dir, tmp_path):
    fnd, fyoto = FakeNavidrome(audio_dir), FakeYotoAPI()
    nd_srv, yoto_srv = TestServer(fnd.app()), TestServer(fyoto.app())
    await nd_srv.start_server()
    await yoto_srv.start_server()
    (tmp_path / "yoto_tokens.json").write_text(json.dumps(
        {"access_token": "t", "refresh_token": "r", "expires_in": 86400, "obtained_at": time.time()}))
    created = []

    async def make(password=PASSWORD, **overrides):
        cfg = Config(navidrome_url=str(nd_srv.make_url("")), navidrome_user=USER, navidrome_password=password,
                     public_url="http://bridge.test:8080", data_dir=str(tmp_path), yoto_client_id="cid",
                     yoto_api=str(yoto_srv.make_url("")), yoto_login=str(yoto_srv.make_url("")).rstrip("/"),
                     warm_start_seconds=0, **overrides)
        http = aiohttp.ClientSession()
        br = Bridge(cfg, http, control_factory=lambda: FakeControl())
        client = TestClient(TestServer(make_app(br)))
        await client.start_server()
        created.append((client, http))
        return br, client

    yield type("Env", (), {"nd": fnd, "yoto": fyoto, "make": staticmethod(make)})
    for client, http in created:
        await client.close()
        await http.close()
    await nd_srv.close()
    await yoto_srv.close()


async def test_library_views_search_and_playlists(nd):
    br, client = await nd.make()
    libs = await (await client.get("/api/libraries")).json()
    assert [l["id"] for l in libs] == ["recent", "albums", "artists", "starred", "playlists"]
    recent = await (await client.get("/api/books?library=recent")).json()
    assert [b["title"] for b in recent["items"]] == ["Second Album", "First Album"]
    assert recent["items"][0]["author"] == "The Tones" and recent["items"][0]["id"] == "al-a2"
    found = await (await client.get("/api/books?library=albums&q=first")).json()
    assert [b["id"] for b in found["items"]] == ["al-a1"]
    lists = await (await client.get("/api/books?library=playlists")).json()
    assert [(b["id"], b["title"]) for b in lists["items"]] == [("pl-p1", "Bedtime")]
    r = await client.get("/api/cover/al-a1")
    assert r.status == 200 and (await r.read()).startswith(b"\x89PNG")


async def test_album_is_one_chapter_per_song(nd):
    br, _ = await nd.make()
    item = await br.abs.item("al-a1")
    media = item["media"]
    assert [c["title"] for c in media["chapters"]] == ["Song 1", "Song 2", "Song 3"]
    assert media["duration"] == pytest.approx(3 * (SONG_SECONDS + DURATION_PAD))
    assert media["tracks"][1]["startOffset"] == pytest.approx(SONG_SECONDS + DURATION_PAD)
    assert "id=s2" in media["tracks"][1]["contentUrl"] and "format=raw" in media["tracks"][1]["contentUrl"]


async def test_artist_is_a_series_of_albums_in_release_order(nd):
    br, client = await nd.make()
    info = await (await client.get("/api/book/al-a2")).json()
    assert info["series"][0]["id"] == "ar1" and info["series"][0]["books"] == 2
    assert info["collections"] == []
    from yotobridge.series import group_books
    _, books = await group_books(br.abs, "series", "albums", "ar1")
    assert [b.item_id for b in books] == ["al-a1", "al-a2"]


async def test_album_card_streams_each_song_as_its_own_track(nd):
    br, client = await nd.make()
    r = await client.post("/api/cards", json={"item_id": "al-a1"})
    assert r.status == 200, await r.text()
    slot = (await r.json())["slot"]
    s = br.store.get(slot)
    chapters = nd.yoto.posts[-1]["content"]["chapters"]
    tracks = [t for c in chapters for t in c["tracks"]]
    assert [t["title"] for t in tracks] == ["1. Song 1", "2. Song 2", "3. Song 3"]
    assert nd.yoto.posts[-1]["title"] == "First Album"
    first = await client.get(f"/s/{s.slot}/{s.layout_id}/1.mp3")      # the tap: song 1, the saved place
    assert abs(tone_at(await first.read(), 1) - 440) < 40
    resp = await client.get(f"/s/{s.slot}/{s.layout_id}/2.mp3")      # the skip button: all of song 2
    mp3 = await resp.read()
    assert resp.status == 200
    want = (SONG_SECONDS + DURATION_PAD) * br.cfg.byterate
    assert abs(int(resp.headers["Content-Length"]) - want) < 0.05 * br.cfg.byterate   # the whole song, not cut short
    assert abs(tone_at(mp3, 1) - 880) < 40                         # song 2 is the 880 Hz file
    assert nd.nd.streams and nd.nd.streams[-1] == "s2"


async def test_progress_is_kept_and_songs_are_scrobbled(nd):
    br, _ = await nd.make()
    client = br.abs.abs
    sess = await client.play("al-a1", "yoto-x", "Yoto")
    assert sess["startTime"] == 0
    song = SONG_SECONDS + DURATION_PAD
    await client.sync(sess["id"], song + 5, 30, 3 * song)           # into song 2, past half of song 1
    assert ("s1", "true") in nd.nd.scrobbles and ("s2", "false") in nd.nd.scrobbles
    assert ("s2", "true") not in nd.nd.scrobbles
    await client.close(sess["id"], song + 15, 30, 3 * song)          # stopped past half of song 2
    assert ("s2", "true") in nd.nd.scrobbles and nd.nd.scrobbles.count(("s1", "true")) == 1
    assert (await client.progress("al-a1"))["currentTime"] == pytest.approx(song + 15)
    assert [i["id"] for i in await client.items_in_progress()] == ["al-a1"]
    again = await client.play("al-a1", "yoto-x", "Yoto")             # the next tap resumes there
    assert again["startTime"] == pytest.approx(song + 15)
    # and it survives a restart of the bridge
    br2, _ = await nd.make()
    assert (await br2.abs.progress("al-a1"))["currentTime"] == pytest.approx(song + 15)


async def test_scrobbling_can_be_turned_off(nd):
    br, _ = await nd.make(scrobble=False)
    sess = await br.abs.play("al-a1", "yoto-x", "Yoto")
    await br.abs.sync(sess["id"], 50, 50, 60)
    assert nd.nd.scrobbles == []


async def test_wrong_password_is_reported(nd):
    br, _ = await nd.make(password="nope")
    from yotobridge.abs_client import ABSError
    with pytest.raises(ABSError) as e:
        await br.abs.libraries()
    assert e.value.status == 401
    assert "Navidrome refused the bridge's login" in (await br.alerts._check_abs())
