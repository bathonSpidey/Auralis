"""High-level Spotify operations returning Auralis models.

Written against the Development Mode API (search capped at 10 per page, no
batch artist lookup, playlist contents under /items). This is the layer the
agent and, later, the MCP server sit on.
"""

import os
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from models.device import Device
from models.playlist import Playlist
from models.song_key import normalize
from models.song import Song
from spotify.auth import (
    DEFAULT_REDIRECT_URI,
    SpotifyAuth,
    TokenStore,
)
from spotify.client import SpotifyClient, SpotifyError

_SEARCH_PAGE = 10
_PLAYLIST_ADD_BATCH = 100
_DESCRIPTION_LIMIT = 300


class NoDeviceError(RuntimeError):
    pass


@dataclass
class PlaylistBuild:
    playlist: Playlist
    added: List[Song]
    not_found: List[str]


def _to_song(track: Optional[dict]) -> Optional[Song]:
    if not track or track.get("type", "track") != "track" or not track.get("id"):
        return None
    return Song(**track)


def _dedupe(songs: List[Song]) -> List[Song]:
    seen = set()
    unique = []
    for song in songs:
        if song.uri not in seen:
            seen.add(song.uri)
            unique.append(song)
    return unique


class Spotify:
    def __init__(self, client: SpotifyClient):
        self.client = client
        self._genre_cache: Dict[str, List[str]] = {}

    @classmethod
    def from_env(cls) -> "Spotify":
        client_id = os.getenv("SPOTIFY_CLIENT_ID") or os.getenv("SPOTIPY_CLIENT_ID")
        redirect_uri = os.getenv("SPOTIFY_REDIRECT_URI") or DEFAULT_REDIRECT_URI
        auth = SpotifyAuth(client_id, redirect_uri, TokenStore())
        return cls(SpotifyClient(auth))

    def logged_in(self) -> bool:
        """Whether a Spotify login exists (reads the token file, no request)."""
        return self.client.auth.store.load() is not None

    # ── listening history ───────────────────────────────────────────────
    def me(self) -> dict:
        return self.client.get("/me")

    def recently_played(self, limit: int = 50) -> List[Song]:
        body = self.client.get("/me/player/recently-played", {"limit": min(limit, 50)})
        songs = [_to_song(item.get("track")) for item in body.get("items", [])]
        return _dedupe([song for song in songs if song])

    def recent_plays(self, limit: int = 50) -> List[Song]:
        """Every recent play, repeats kept, so plays can be counted. Spotify
        only remembers the last 50."""
        body = self.client.get("/me/player/recently-played", {"limit": min(limit, 50)})
        songs = [_to_song(item.get("track")) for item in body.get("items", [])]
        return [song for song in songs if song]

    def top_tracks(
        self, limit: int = 20, time_range: str = "medium_term"
    ) -> List[Song]:
        items = self.client.get_all(
            "/me/top/tracks", {"time_range": time_range}, max_items=limit
        )
        return [song for song in map(_to_song, items) if song]

    def user_playlists(self, limit: int = 50) -> List[Playlist]:
        items = self.client.get_all("/me/playlists", max_items=limit)
        return [Playlist(**item) for item in items if item]

    def playlist_songs(self, playlist_id: str, limit: int = 200) -> List[Song]:
        """Only works for playlists the user owns or collaborates on."""
        items = self.client.get_all(f"/playlists/{playlist_id}/items", max_items=limit)
        songs = [_to_song(item.get("item") or item.get("track")) for item in items]
        return [song for song in songs if song]

    def liked_songs(self, limit: int = 1000) -> List[Song]:
        """The listener's liked songs, newest first (up to `limit`)."""
        items = self.client.get_all("/me/tracks", max_items=limit)
        return _dedupe(
            [song for song in (_to_song(i.get("track")) for i in items) if song]
        )

    def artist_genres(self, artist_uris: Sequence[str]) -> Dict[str, List[str]]:
        """One request per artist (no batch endpoint), cached for the process."""
        genres = {}
        for uri in artist_uris:
            if uri not in self._genre_cache:
                try:
                    artist = self.client.get(f"/artists/{uri.split(':')[-1]}")
                except SpotifyError:
                    continue
                self._genre_cache[uri] = artist.get("genres", [])
            genres[uri] = self._genre_cache[uri]
        return genres

    # ── search ──────────────────────────────────────────────────────────
    def search_tracks(self, query: str, limit: int = 10) -> List[Song]:
        items = self.client.get_all(
            "/search",
            {"q": query, "type": "track"},
            page_size=_SEARCH_PAGE,
            max_items=limit,
            pick=lambda body: body.get("tracks", {}),
        )
        return [song for song in map(_to_song, items) if song]

    def find_track(self, title: str, artist: str) -> Optional[Song]:
        """Best match for a title and artist, or None. Prefers no result over a
        different artist's song."""
        for query in (f'track:"{title}" artist:"{artist}"', f"{title} {artist}"):
            matches = [
                song
                for song in self.search_tracks(query)
                if self._artist_matches(song, artist)
            ]
            if matches:
                wanted = normalize(title)
                for song in matches:
                    if normalize(song.name) == wanted:
                        return song
                return matches[0]
        return None

    @staticmethod
    def _artist_matches(song: Song, artist: str) -> bool:
        wanted = normalize(artist)
        for candidate in song.artists:
            name = normalize(candidate.name)
            if name and (name in wanted or wanted in name):
                return True
        return False

    # ── playlists ───────────────────────────────────────────────────────
    def create_playlist(self, name: str, description: str = "") -> Playlist:
        body = self.client.post(
            "/me/playlists",
            json={
                "name": name,
                "description": description[:_DESCRIPTION_LIMIT],
                "public": False,
            },
        )
        return Playlist(**body)

    def delete_playlist(self, playlist_uri: str) -> None:
        """Removes a playlist from the user's library (Spotify's 'delete')."""
        self.client.request("DELETE", "/me/library", params={"uris": playlist_uri})

    def add_to_playlist(self, playlist_id: str, uris: Sequence[str]) -> None:
        for start in range(0, len(uris), _PLAYLIST_ADD_BATCH):
            self.client.post(
                f"/playlists/{playlist_id}/items",
                json={"uris": list(uris[start : start + _PLAYLIST_ADD_BATCH])},
            )

    def find_own_playlist(self, name: str) -> Optional[Playlist]:
        """The listener's own playlist with exactly this name, if any."""
        me = self.me().get("id")
        for item in self.client.get_all("/me/playlists", max_items=500):
            if (
                item
                and item.get("name") == name
                and ((item.get("owner") or {}).get("id") == me)
            ):
                return Playlist(**item)
        return None

    def replace_playlist_items(self, playlist_id: str, uris: Sequence[str]) -> None:
        """Make the playlist hold exactly `uris`, in order."""
        uris = list(uris)
        self.client.put(
            f"/playlists/{playlist_id}/items",
            json={"uris": uris[:_PLAYLIST_ADD_BATCH]},
        )
        self.add_to_playlist(playlist_id, uris[_PLAYLIST_ADD_BATCH:])

    def update_playlist_details(self, playlist_id: str, description: str) -> None:
        self.client.put(
            f"/playlists/{playlist_id}",
            json={"description": description[:_DESCRIPTION_LIMIT]},
        )

    def build_playlist(
        self, name: str, songs: Sequence[Tuple[str, str]], description: str = ""
    ) -> PlaylistBuild:
        """Resolve (title, artist) pairs and create the playlist. Songs that
        can't be matched are reported, not guessed."""
        found: List[Song] = []
        not_found: List[str] = []
        for title, artist in songs:
            song = self.find_track(title, artist)
            if song is None:
                not_found.append(f"{title} - {artist}")
            else:
                found.append(song)
        found = _dedupe(found)
        if not found:
            raise LookupError("None of the suggested songs were found on Spotify")
        playlist = self.create_playlist(name, description)
        self.add_to_playlist(playlist.id, [song.uri for song in found])
        return PlaylistBuild(playlist, found, not_found)

    # ── playback ────────────────────────────────────────────────────────
    def devices(self) -> List[Device]:
        body = self.client.get("/me/player/devices")
        return [Device(**device) for device in body.get("devices", [])]

    def is_playing(self) -> bool:
        body = self.client.get("/me/player/currently-playing")
        return bool(body and body.get("is_playing"))

    def now_playing(self) -> Optional[Song]:
        """The track that is playing right now, or None (paused, an ad, a
        podcast episode, or nothing)."""
        body = self.client.get("/me/player/currently-playing")
        if not body or not body.get("is_playing"):
            return None
        item = body.get("item") or {}
        return _to_song(item) if item.get("type") == "track" else None

    def active_device(self) -> Optional[Device]:
        return next((d for d in self.devices() if d.is_active), None)

    def find_device(self, name: str) -> Optional[Device]:
        """An online device by name (exact, else part of the name), ignoring
        case. Device ids change; the name is what a person knows."""
        wanted = (name or "").casefold().strip()
        if not wanted:
            return None
        devices = self.devices()
        exact = next((d for d in devices if d.name.casefold() == wanted), None)
        return exact or next((d for d in devices if wanted in d.name.casefold()), None)

    def current_device(self) -> Optional[Device]:
        """The device that is playing now, else the last one Spotify remembers.

        The device list only holds devices that are online right now; the
        player state also remembers the last device used, which is usually the
        one a listener means by "where I was listening"."""
        active = self.active_device()
        if active:
            return active
        body = self.client.get("/me/player")
        device = (body or {}).get("device") or {}
        if not device.get("id"):  # restricted devices cannot be targeted
            return None
        return Device(**device)

    def play_track(self, uri: str, device_id: Optional[str] = None) -> None:
        self.client.put(
            "/me/player/play",
            params={"device_id": self._target_device(device_id)},
            json={"uris": [uri]},
        )

    def play_playlist(self, uri: str, device_id: Optional[str] = None) -> None:
        self.client.put(
            "/me/player/play",
            params={"device_id": self._target_device(device_id)},
            json={"context_uri": uri},
        )

    def queue_track(self, uri: str, device_id: Optional[str] = None) -> None:
        params = {"uri": uri}
        if device_id:
            params["device_id"] = device_id
        self.client.post("/me/player/queue", params=params)

    def _target_device(self, device_id: Optional[str]) -> str:
        """The chosen device, else the one already active. Never an arbitrary
        speaker: starting music in another room is worse than not playing."""
        if device_id:
            return device_id
        active = self.active_device()
        if active is None:
            raise NoDeviceError("No active Spotify device and none was chosen")
        return active.id
