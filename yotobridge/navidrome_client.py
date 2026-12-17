"""Navidrome (Subsonic API) as the bridge's library, in the shape the rest of the bridge expects.

The bridge was written for Audiobookshelf; everything else talks to an object with ABSClient's methods
and reads ABS-shaped JSON. This client offers the same methods on top of Navidrome's Subsonic API:

  - an album or a playlist is an "item" (ids "al-<id>" / "pl-<id>");
  - each song is one audio track AND one chapter of that item, so with chapter_tracks (the default)
    every song is its own Yoto track and the player's next/previous buttons skip songs;
  - an artist is a "series" whose "books" are the artist's albums in release order, so a series card
    plays everything by one artist;
  - "libraries" are views of the collection: recently added albums, albums A-Z, starred albums, playlists.

Navidrome has no per-album listening position, so the place each item was left at is kept here, in
<data_dir>/navidrome_progress.json, in ABS's progress shape. Playback sessions are the bridge's own;
with `scrobble` on, songs listened past their middle are scrobbled to Navidrome and the song playing is
reported as "now playing".
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import time
from pathlib import Path
from urllib.parse import urlencode

import aiohttp

from .abs_client import ABSError

log = logging.getLogger(__name__)

API_VERSION = "1.16.1"
CLIENT = "yoto-bridge"
# Subsonic gives song durations in whole seconds, rounded down. Each song is encoded for its listed length
# plus this much, so the end of a song is never cut off; the encoder pads the few tenths left with silence.
DURATION_PAD = 0.9
LIBRARIES = [
    {"id": "recent", "name": "Recently added"},
    {"id": "albums", "name": "Albums A-Z"},
    {"id": "artists", "name": "Artists"},
    {"id": "starred", "name": "Starred"},
    {"id": "playlists", "name": "Playlists"},
]
PAGE = 60
LIST_TYPES = {"recent": "newest", "albums": "alphabeticalByName", "starred": "starred"}


class NavidromeError(ABSError):
    pass


class ProgressStore:
    """Where each album or playlist was left: item id -> ABS-shaped progress."""

    def __init__(self, data_dir: str):
        self.path = Path(data_dir) / "navidrome_progress.json"
        self.data: dict[str, dict] = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text())
            except (OSError, ValueError):
                log.exception("could not read %s; every album starts from the beginning", self.path)

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data))
        tmp.replace(self.path)

    def get(self, item_id: str) -> dict | None:
        p = self.data.get(item_id)
        return dict(p) if p else None

    def all(self) -> list[dict]:
        return [dict(p) for p in self.data.values()]

    def set(self, item_id: str, current: float, duration: float, finished: bool = False):
        self.data[item_id] = {
            "libraryItemId": item_id, "currentTime": float(current), "duration": float(duration or 0),
            "progress": (current / duration) if duration else 0, "isFinished": bool(finished),
            "lastUpdate": int(time.time() * 1000)}
        self._save()


class NavidromeClient:
    def __init__(self, session: aiohttp.ClientSession, base_url: str, user: str, password: str,
                 data_dir: str, scrobble: bool = True):
        self.http = session
        self.base = base_url.rstrip("/")
        self.user = user
        self.password = password
        self.scrobble_on = scrobble
        self.progress_store = ProgressStore(data_dir)
        self.sessions: dict[str, dict] = {}       # session id -> {item_id, songs, scrobbled, now}
        self._items: dict[str, tuple[float, dict]] = {}

    # ---------------- transport ----------------

    def _auth(self) -> dict:
        salt = secrets.token_hex(6)
        token = hashlib.md5((self.password + salt).encode()).hexdigest()
        return {"u": self.user, "t": token, "s": salt, "v": API_VERSION, "c": CLIENT}

    def url(self, endpoint: str, **params) -> str:
        return f"{self.base}/rest/{endpoint}?{urlencode({**self._auth(), **params})}"

    async def _get(self, endpoint: str, timeout: float = 30, **params) -> dict:
        try:
            async with self.http.get(f"{self.base}/rest/{endpoint}", params={**self._auth(), "f": "json", **params},
                                     timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                if r.status >= 400:
                    raise NavidromeError(r.status, (await r.text())[:200])
                data = (await r.json(content_type=None)).get("subsonic-response", {})
        except asyncio.TimeoutError:
            raise NavidromeError(504, f"Navidrome did not answer within {timeout:g} s, try again") from None
        except aiohttp.ClientError as e:
            raise NavidromeError(502, f"cannot reach Navidrome at {self.base}: {e}") from None
        if data.get("status") != "ok":
            err = data.get("error") or {}
            code = int(err.get("code") or 0)
            # Subsonic error 70 = not found, 40/41/44 = bad credentials
            raise NavidromeError(404 if code == 70 else 401 if code in (40, 41, 44) else 500,
                                 err.get("message") or "Navidrome refused the request")
        return data

    async def _raw(self, endpoint: str, **params) -> bytes:
        async with self.http.get(f"{self.base}/rest/{endpoint}", params={**self._auth(), **params},
                                 timeout=aiohttp.ClientTimeout(total=30)) as r:
            if r.status >= 400 or (r.content_type or "").endswith("json") or r.content_type == "text/xml":
                raise NavidromeError(404, f"{endpoint}: no image")
            return await r.read()

    # What the streamer and playback code expect of the ABS client
    def full_url(self, content_url: str) -> str:
        return content_url

    def auth_header(self, key=None) -> str:
        return ""                                 # stream URLs carry the Subsonic token themselves

    # ---------------- items in ABS shape ----------------

    def _song_tracks(self, songs: list[dict]) -> tuple[list[dict], list[dict], float]:
        tracks, chapters, t = [], [], 0.0
        for i, s in enumerate(songs):
            d = float(s.get("duration") or 0) + DURATION_PAD
            title = s.get("title") or f"Track {i + 1}"
            tracks.append({"index": i + 1, "startOffset": t, "duration": d, "title": title, "songId": s["id"],
                           "contentUrl": self.url("stream", id=s["id"], format="raw")})
            chapters.append({"id": i, "start": t, "end": t + d, "title": title})
            t += d
        return tracks, chapters, t

    def _album_stub(self, a: dict, library: str = "albums") -> dict:
        """An album as listed (no songs): enough for the library list and series ordering."""
        year = a.get("year")
        series = [{"id": a["artistId"], "name": a.get("artist", ""), "sequence": str(year or "")}] if a.get("artistId") else []
        return {"id": f"al-{a['id']}", "libraryId": library,
                "media": {"duration": float(a.get("duration") or 0),
                          "metadata": {"title": a.get("name") or a.get("title") or "", "authorName": a.get("artist", ""),
                                       "series": series}}}

    def _playlist_stub(self, p: dict) -> dict:
        return {"id": f"pl-{p['id']}", "libraryId": "playlists", "media": {"duration": float(p.get("duration") or 0),
                          "metadata": {"title": p.get("name", ""), "authorName": p.get("owner", ""), "series": []}}}

    async def item(self, item_id: str, key=None) -> dict:
        hit = self._items.get(item_id)
        if hit and time.monotonic() - hit[0] < 60:
            return hit[1]
        kind, _, nd_id = item_id.partition("-")
        if kind == "al":
            a = (await self._get("getAlbum", id=nd_id))["album"]
            item, songs = self._album_stub(a), a.get("song") or []
        elif kind == "pl":
            p = (await self._get("getPlaylist", id=nd_id))["playlist"]
            item, songs = self._playlist_stub(p), p.get("entry") or []
        else:
            raise NavidromeError(404, f"unknown item {item_id}")
        tracks, chapters, duration = self._song_tracks(songs)
        item["media"].update({"tracks": tracks, "chapters": chapters, "duration": duration,
                              "numTracks": len(tracks)})
        self._items[item_id] = (time.monotonic(), item)
        return item

    async def item_tracks(self, item_id: str, key=None) -> list[dict]:
        return (await self.item(item_id, key))["media"]["tracks"]

    async def cover(self, item_id: str) -> bytes:
        # Navidrome's own artwork ids are "al-<album id>" / "pl-<playlist id>", the same as these item ids
        return await self._raw("getCoverArt", id=item_id, size=600)

    # ---------------- library ----------------

    async def libraries(self, key=None) -> list[dict]:
        await self._get("ping")                   # raises if Navidrome or the login is wrong
        return [dict(lib, mediaType="book") for lib in LIBRARIES]

    async def library_items(self, library_id: str, page=0, limit=PAGE, key=None) -> dict:
        if library_id == "playlists":
            lists = (await self._get("getPlaylists")).get("playlists", {}).get("playlist") or []
            return {"results": [self._playlist_stub(p) for p in lists], "total": len(lists)}
        if library_id == "artists":
            # every album, grouped by artist (A-Z); "make a series card" on any of them plays the artist
            data = await self._get("getAlbumList2", type="alphabeticalByArtist", size=limit, offset=page * limit)
        else:
            data = await self._get("getAlbumList2", type=LIST_TYPES.get(library_id, "newest"),
                                   size=limit, offset=page * limit)
        albums = data.get("albumList2", {}).get("album") or []
        return {"results": [self._album_stub(a, library_id) for a in albums],
                "total": page * limit + len(albums) + (limit if len(albums) == limit else 0)}

    async def search(self, library_id: str, q: str, key=None) -> list[dict]:
        if library_id == "playlists":
            lists = (await self._get("getPlaylists")).get("playlists", {}).get("playlist") or []
            return [self._playlist_stub(p) for p in lists if q.lower() in (p.get("name") or "").lower()]
        res = (await self._get("search3", query=q, albumCount=40, songCount=0, artistCount=0)).get("searchResult3", {})
        return [self._album_stub(a, library_id) for a in res.get("album") or []]

    async def series_items(self, library_id: str, series_id: str, key=None) -> list[dict]:
        """An artist's albums (series.py orders them by year, the series "sequence")."""
        artist = (await self._get("getArtist", id=series_id)).get("artist", {})
        return [self._album_stub(a, library_id) for a in artist.get("album") or []]

    async def collections(self, key=None) -> list[dict]:
        return []                                 # playlists are items of their own, not collections

    async def collection(self, collection_id: str, key=None) -> dict:
        raise NavidromeError(404, "collections are not used with Navidrome")

    # ---------------- progress (kept by the bridge) ----------------

    async def progress(self, item_id: str, key=None) -> dict | None:
        return self.progress_store.get(item_id)

    async def all_progress(self, key=None) -> list[dict]:
        return self.progress_store.all()

    async def mark_finished(self, item_id: str, duration: float, key=None):
        self.progress_store.set(item_id, duration, duration, finished=True)

    async def patch_progress(self, item_id: str, current: float, duration: float, key=None):
        self.progress_store.set(item_id, current, duration)

    async def items_in_progress(self, key=None) -> list[dict]:
        out = []
        for p in sorted(self.progress_store.all(), key=lambda p: -int(p.get("lastUpdate") or 0)):
            if p.get("isFinished") or len(out) >= 12:
                continue
            try:
                out.append(await self.item(p["libraryItemId"]))
            except ABSError:
                continue                          # deleted from Navidrome since
        return out

    # ---------------- playback sessions ----------------

    async def play(self, item_id: str, device_id: str, device_name: str, key=None) -> dict:
        item = await self.item(item_id)
        media = item["media"]
        prog = self.progress_store.get(item_id) or {}
        pos = media["duration"] if prog.get("isFinished") else float(prog.get("currentTime") or 0)
        sid = f"nd-{secrets.token_hex(6)}"
        self.sessions[sid] = {"item_id": item_id, "tracks": media["tracks"], "scrobbled": set(), "now": None,
                              "opened": time.time()}
        return {"id": sid, "duration": media["duration"], "startTime": pos, "currentTime": pos,
                "audioTracks": media["tracks"], "displayTitle": media["metadata"]["title"]}

    async def _report(self, session_id: str, current: float):
        """Now playing / scrobbles for the songs a session has reached."""
        s = self.sessions.get(session_id)
        if not s or not self.scrobble_on:
            return
        for t in s["tracks"]:
            start, d = float(t["startOffset"]), float(t["duration"])
            if start <= current < start + d and s["now"] != t["songId"]:
                s["now"] = t["songId"]
                await self._quiet("scrobble", id=t["songId"], submission="false")
            # scrobble rule used by Last.fm and most players: past half the song (or 4 minutes)
            if (current >= start + min(d / 2, 240) and t["songId"] not in s["scrobbled"]
                    and current - start < d + 60):
                s["scrobbled"].add(t["songId"])
                await self._quiet("scrobble", id=t["songId"], submission="true",
                                  time=int((time.time() - max(0.0, current - start)) * 1000))

    async def _quiet(self, endpoint: str, **params):
        try:
            await self._get(endpoint, timeout=10, **params)
        except ABSError as e:
            log.debug("Navidrome %s failed: %s", endpoint, e)

    async def sync(self, session_id: str, current: float, listened: float, duration: float, key=None):
        s = self.sessions.get(session_id)
        if s:
            self.progress_store.set(s["item_id"], current, duration)
            await self._report(session_id, current)

    async def close(self, session_id: str, current: float, listened: float, duration: float, key=None):
        s = self.sessions.get(session_id)
        if s:
            self.progress_store.set(s["item_id"], current, duration)
            await self._report(session_id, current)
            self.sessions.pop(session_id, None)
