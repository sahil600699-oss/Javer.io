import asyncio
import os
import random
import re
import time

import aiohttp
import discord
from discord.ext import commands
import wavelink
import config


states = {}

SPOTIFY_URL_RE = re.compile(
    r"https?://open\.spotify\.com/(?:intl-[a-z-]+/)?(track|playlist|album)/([A-Za-z0-9]+)"
)
YOUTUBE_URL_RE = re.compile(
    r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/",
    re.IGNORECASE,
)


class PendingTrack:
    """Lightweight queued item resolved to a wavelink.Playable right before playback."""

    def __init__(self, title, author, search_query, uri=None, length=0, artwork_url=None, source_name="spotify"):
        self.title = title
        self.author = author
        self.search_query = search_query
        self.uri = uri
        self.length = length
        self.artwork_url = artwork_url
        self.source_name = source_name
        self.identifier = None


class SpotifyResolver:
    def __init__(self):
        self._token = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        cid = str(getattr(config, "SPOTIFY_CLIENT_ID", "") or os.getenv("SPOTIFY_CLIENT_ID", "") or "").strip()
        sec = str(getattr(config, "SPOTIFY_CLIENT_SECRET", "") or os.getenv("SPOTIFY_CLIENT_SECRET", "") or "").strip()
        return bool(cid and sec)

    async def _get_token(self, session: aiohttp.ClientSession):
        if not self.enabled:
            return None
        now = time.monotonic()
        if self._token and now < self._expires_at - 30:
            return self._token

        async with self._lock:
            now = time.monotonic()
            if self._token and now < self._expires_at - 30:
                return self._token

            client_id = str(getattr(config, "SPOTIFY_CLIENT_ID", "") or os.getenv("SPOTIFY_CLIENT_ID", "")).strip()
            client_secret = str(getattr(config, "SPOTIFY_CLIENT_SECRET", "") or os.getenv("SPOTIFY_CLIENT_SECRET", "")).strip()
            auth = aiohttp.BasicAuth(client_id, client_secret)
            timeout = aiohttp.ClientTimeout(total=8)
            async with session.post(
                "https://accounts.spotify.com/api/token",
                data={"grant_type": "client_credentials"},
                auth=auth,
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    print(f"[SPOTIFY] Token error HTTP {resp.status}: {body[:200]}")
                    return None
                data = await resp.json()
                self._token = data.get("access_token")
                self._expires_at = now + float(data.get("expires_in", 3600))
                return self._token

    async def _api_get(self, path: str, params=None):
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            token = await self._get_token(session)
            if not token:
                return None
            headers = {"Authorization": f"Bearer {token}"}
            async with session.get(f"https://api.spotify.com/v1{path}", params=params, headers=headers) as resp:
                body = await resp.text()
                if resp.status != 200:
                    print(f"[SPOTIFY] GET {path} -> HTTP {resp.status}: {body[:250]}")
                    return None
                try:
                    import json
                    return json.loads(body)
                except Exception:
                    return None

    async def _scrape_embed_tracks(self, url: str, kind: str, limit: int = 100):
        """Extract tracks from Spotify embed page when Web API returns 403/404/empty."""
        match = SPOTIFY_URL_RE.search(url)
        if not match:
            return []
        ekind, eid = match.group(1), match.group(2)
        embed_url = f"https://open.spotify.com/embed/{ekind}/{eid}"
        timeout = aiohttp.ClientTimeout(total=10)
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        }
        items = []
        seen = set()
        playlist_title = ""
        try:
            # Spotify embed pages can expose the playlist heading in the same
            # title/subtitle format as track rows. Read the official oEmbed
            # title so that heading is never treated as a playable song.
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                try:
                    async with session.get(
                        "https://open.spotify.com/oembed", params={"url": url}
                    ) as meta_resp:
                        if meta_resp.status == 200:
                            meta = await meta_resp.json()
                            playlist_title = (meta.get("title") or "").strip().casefold()
                except Exception:
                    playlist_title = ""

                async with session.get(embed_url) as resp:
                    if resp.status != 200:
                        print(f"[SPOTIFY] embed GET {embed_url} -> HTTP {resp.status}")
                        return []
                    html = await resp.text()
                    for m in re.finditer(r'"title"\s*:\s*"([^"]{1,140})"\s*,\s*"subtitle"\s*:\s*"([^"]{1,140})"', html):
                        title = m.group(1).encode("utf-8").decode("unicode_escape", errors="ignore").strip()
                        artist = m.group(2).encode("utf-8").decode("unicode_escape", errors="ignore").strip()
                        if not title or title.lower() in {"spotify", "preview", "listen on spotify"}:
                            continue
                        # The playlist's own name is metadata, not a track.
                        if playlist_title and title.casefold() == playlist_title:
                            continue
                        key = (title.lower(), artist.lower())
                        if key in seen:
                            continue
                        seen.add(key)
                        query = f"ytsearch:{title} {artist}".strip()
                        items.append(
                            PendingTrack(
                                title=title,
                                author=artist or "Spotify",
                                search_query=query,
                                uri=url,
                                source_name="spotify",
                            )
                        )
                        if len(items) >= limit:
                            break
        except Exception as exc:
            print(f"[SPOTIFY] embed scrape error: {exc}")
        return items

    async def _oembed_fallback(self, url: str, limit: int = 100):
        match = SPOTIFY_URL_RE.search(url)
        kind = match.group(1) if match else "track"
        if kind in {"playlist", "album"}:
            return await self._scrape_embed_tracks(url, kind, limit=limit)
        timeout = aiohttp.ClientTimeout(total=8)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get("https://open.spotify.com/oembed", params={"url": url}) as resp:
                    if resp.status != 200:
                        return []
                    data = await resp.json()
                    title = (data.get("title") or "").strip()
                    if not title:
                        return []
                    return [
                        PendingTrack(
                            title=title,
                            author="Spotify",
                            search_query=f"ytsearch:{title}",
                            uri=url,
                            artwork_url=data.get("thumbnail_url"),
                            source_name="spotify",
                        )
                    ]
        except Exception:
            return []

    @staticmethod
    def _track_to_pending(track: dict):
        if not track or not isinstance(track, dict) or not track.get("name"):
            return None
        title = track["name"].strip()
        artists = ", ".join(a["name"] for a in track.get("artists", []) if isinstance(a, dict) and a.get("name"))
        album = track.get("album") or {}
        images = album.get("images") or []
        artwork = images[0]["url"] if images else None
        uri = (track.get("external_urls") or {}).get("spotify")
        query = f"ytsearch:{title} {artists}".strip()
        return PendingTrack(
            title=title,
            author=artists or "Unknown Artist",
            search_query=query,
            uri=uri,
            length=track.get("duration_ms", 0),
            artwork_url=artwork,
            source_name="spotify",
        )

    async def resolve_url(self, query: str, limit: int = 100):
        match = SPOTIFY_URL_RE.search(query.strip())
        if not match:
            return None

        kind, item_id = match.group(1), match.group(2)
        limit = max(1, min(int(limit or 100), 500))

        if not self.enabled:
            fallback = await self._oembed_fallback(query.strip())
            return (kind, fallback)

        try:
            if kind == "track":
                data = await self._api_get(f"/tracks/{item_id}")
                item = self._track_to_pending(data)
                if item:
                    return ("track", [item])
                return ("track", await self._oembed_fallback(query.strip()))

            if kind == "playlist":
                items = []
                offset = 0
                while len(items) < limit:
                    page = await self._api_get(
                        f"/playlists/{item_id}/items",
                        params={"limit": min(50, limit - len(items)), "offset": offset},
                    )
                    if not page:
                        break
                    entries = page.get("items") or []
                    if not entries:
                        break
                    for entry in entries:
                        if not isinstance(entry, dict):
                            continue
                        track_obj = entry.get("track") or entry.get("item")
                        pending = self._track_to_pending(track_obj)
                        if pending:
                            items.append(pending)
                    if not page.get("next"):
                        break
                    offset += len(entries)
                if items:
                    print(f"[SPOTIFY] API returned {len(items)} playlist tracks.")
                    return ("playlist", items)
                print(
                    f"[SPOTIFY] Playlist API returned no readable items for {item_id}; "
                    "trying Spotify embed fallback."
                )
                fallback_items = await self._oembed_fallback(query.strip(), limit=limit)
                print(f"[SPOTIFY] Embed fallback returned {len(fallback_items)} playlist tracks.")
                return ("playlist", fallback_items)

            if kind == "album":
                album = await self._api_get(f"/albums/{item_id}")
                if not album:
                    return ("album", await self._oembed_fallback(query.strip(), limit=limit))
                images = album.get("images") or []
                artwork = images[0]["url"] if images else None
                items = []
                for t in (album.get("tracks") or {}).get("items") or []:
                    t_copy = dict(t)
                    t_copy["album"] = {"images": [{"url": artwork}]} if artwork else {}
                    pending = self._track_to_pending(t_copy)
                    if pending:
                        items.append(pending)
                if items:
                    return ("album", items)
                return ("album", await self._oembed_fallback(query.strip(), limit=limit))
        except Exception as exc:
            print(f"[SPOTIFY] resolve_url error: {exc}")
            return (kind, await self._oembed_fallback(query.strip()))
        return None

    async def search_canonical_query(self, text: str):
        if not self.enabled:
            return None
        try:
            data = await self._api_get("/search", params={"q": text, "type": "track", "limit": 1})
            tracks = ((data or {}).get("tracks") or {}).get("items") or []
            if not tracks:
                return None
            pending = self._track_to_pending(tracks[0])
            return pending.search_query if pending else None
        except Exception:
            return None



class MusicState:
    def __init__(self):
        self.queue = []
        self.current = None
        # Keep the most recently started track available for explicit !leave,
        # even if Wavelink clears player.current during a track-end transition.
        self.last_track = None
        self.current_artwork = None
        self.text_channel = None
        self.panel_message = None
        self.volume = 100
        self.manual_stop = False
        self.transitioning = False
        self.playlist_sessions = {}
        self.track_playlist = {}
        self.finished_sessions = set()
        self.loop_mode = "off"  # off, one, all
        self.autoplay = False
        self.autoplay_history = set()


def get_state(guild_id):
    if guild_id not in states:
        states[guild_id] = MusicState()
    return states[guild_id]


def format_duration(milliseconds):
    try:
        total = max(0, int(milliseconds or 0) // 1000)
    except (TypeError, ValueError):
        return "Unknown"
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def _parse_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on", "https", "wss"}:
            return True
        if normalized in {"0", "false", "no", "off", "http", "ws", ""}:
            return False
    return default


def resolve_lavalink_config():
    node_cfg = getattr(config, "LAVALINK_NODE", None)
    if not isinstance(node_cfg, dict):
        node_cfg = {}

    host = node_cfg.get("host") or getattr(config, "LAVALINK_HOST", None)
    port = node_cfg.get("port") if node_cfg.get("port") is not None else getattr(config, "LAVALINK_PORT", None)
    password = node_cfg.get("password") or getattr(config, "LAVALINK_PASSWORD", None)

    if "secure" in node_cfg:
        secure = _parse_bool(node_cfg.get("secure"), default=False)
    else:
        secure = _parse_bool(getattr(config, "LAVALINK_SECURE", False), default=False)

    return host, port, password, secure


def _is_spotify_track(track) -> bool:
    return False


class MusicControls(discord.ui.View):
    def __init__(self, cog, guild_id, paused=False):
        super().__init__(timeout=None)
        self.cog = cog
        self.guild_id = guild_id
        self.paused = paused
        self.sync_pause_button()
        self.sync_mode_buttons()

    def sync_pause_button(self):
        self.pause_resume.label = "Resume" if self.paused else "Pause"

    def sync_mode_buttons(self):
        state = get_state(self.guild_id)
        mode_labels = {"off": "Loop: OFF", "one": "Loop: ONE", "all": "Loop: ALL"}
        self.loop_control.label = mode_labels.get(state.loop_mode, "Loop: OFF")
        self.loop_control.style = (
            discord.ButtonStyle.success if state.loop_mode != "off"
            else discord.ButtonStyle.secondary
        )
        self.autoplay_control.label = "Autoplay: ON" if state.autoplay else "Autoplay: OFF"
        self.autoplay_control.style = (
            discord.ButtonStyle.success if state.autoplay
            else discord.ButtonStyle.secondary
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild or interaction.guild.id != self.guild_id:
            await send_music_notice(interaction, "WRONG SERVER", "This music panel belongs to another server.", ephemeral=True)
            return False
        if not interaction.user.voice:
            await send_music_notice(interaction, "VOICE CHANNEL REQUIRED", "Join a voice channel to use the music controls.", ephemeral=True)
            return False
        vc = interaction.guild.voice_client
        if not vc:
            await send_music_notice(interaction, "NOT CONNECTED", "The music player is not connected to a voice channel.", ephemeral=True)
            return False
        if interaction.user.voice.channel != vc.channel:
            await send_music_notice(interaction, "WRONG VOICE CHANNEL", "Join the same voice channel as the music player.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Pause", style=discord.ButtonStyle.secondary, row=0)
    async def pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button):
        paused = await self.cog.toggle_track(interaction.guild)
        self.paused = paused
        self.sync_pause_button()
        await interaction.response.defer()
        await self.cog.update_panel(interaction.guild, self)

    @discord.ui.button(label="Skip", style=discord.ButtonStyle.secondary, row=0)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await self.cog.skip_track(interaction.guild)

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.secondary, row=0)
    async def stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await self.cog.stop_track(interaction.guild)

    @discord.ui.button(label="Shuffle", style=discord.ButtonStyle.secondary, row=0)
    async def shuffle(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = get_state(interaction.guild.id)
        if len(state.queue) < 2:
            return await send_music_notice(interaction, "NOT ENOUGH TRACKS", "Add at least 2 songs before shuffling the queue.", ephemeral=True)
        random.shuffle(state.queue)
        await send_music_notice(interaction, "QUEUE SHUFFLED", "The upcoming tracks have been shuffled.", ephemeral=True)
        await self.cog.update_panel(interaction.guild, self)

    @discord.ui.button(label="Queue", style=discord.ButtonStyle.secondary, row=1)
    async def queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = get_state(interaction.guild.id)
        if not state.queue:
            text = "The queue is empty."
        else:
            lines = [f"**{i}.** {track.title}" for i, track in enumerate(state.queue[:20], 1)]
            text = "**Queue**\n" + "\n".join(lines)
            if len(state.queue) > 20:
                text += f"\n…and {len(state.queue) - 20} more."
        await send_music_notice(interaction, "UP NEXT", text, ephemeral=True)

    @discord.ui.button(label="10s+", style=discord.ButtonStyle.secondary, row=1)
    async def forward_10(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await self.cog.seek_track(interaction.guild, 10)

    @discord.ui.button(label="10s-", style=discord.ButtonStyle.secondary, row=1)
    async def back_10(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await self.cog.seek_track(interaction.guild, -10)

    @discord.ui.button(label="Vol +10", style=discord.ButtonStyle.secondary, row=1)
    async def volume_up(self, interaction: discord.Interaction, button: discord.ui.Button):
        volume = await self.cog.change_volume(interaction.guild, 10)
        await interaction.response.defer()
        await self.cog.update_panel(interaction.guild, self)

    @discord.ui.button(label="Vol -10", style=discord.ButtonStyle.secondary, row=1)
    async def volume_down(self, interaction: discord.Interaction, button: discord.ui.Button):
        volume = await self.cog.change_volume(interaction.guild, -10)
        await interaction.response.defer()
        await self.cog.update_panel(interaction.guild, self)

    @discord.ui.button(label="Loop: OFF", style=discord.ButtonStyle.secondary, row=2)
    async def loop_control(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await self.cog.cycle_loop_mode(interaction.guild)
        self.sync_mode_buttons()
        await self.cog.update_panel(interaction.guild, self)

    @discord.ui.button(label="Autoplay: OFF", style=discord.ButtonStyle.secondary, row=2)
    async def autoplay_control(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await self.cog.toggle_autoplay(interaction.guild)
        self.sync_mode_buttons()
        await self.cog.update_panel(interaction.guild, self)



async def send_music_notice(destination, title, description, *, ephemeral=False):
    """Send music status messages as black embeds only."""
    embed = discord.Embed(
        title=str(title),
        description=str(description),
        color=discord.Color.from_rgb(0, 0, 0),
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text="GUN PARK  •  MUSIC PLAYER")
    if isinstance(destination, discord.Interaction):
        if destination.response.is_done():
            await destination.followup.send(embed=embed, ephemeral=ephemeral)
        else:
            await destination.response.send_message(embed=embed, ephemeral=ephemeral)
    else:
        await destination.send(embed=embed)
    return embed

class Music(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.artwork_cache = {}
        self._resolve_cache = {}
        self.spotify = SpotifyResolver()
        self._lavalink_task = None
        self._lavalink_connecting = False
        # Serialize the initial queue-and-skip handoff for each fresh playback.
        self._first_playback_retry_lock = asyncio.Lock()

    async def cog_load(self):
        self._lavalink_task = asyncio.create_task(self.setup_lavalink())

    async def cog_unload(self):
        if self._lavalink_task and not self._lavalink_task.done():
            self._lavalink_task.cancel()

    def _has_connected_node(self) -> bool:
        for node in wavelink.Pool.nodes.values():
            if getattr(node, "status", None) == wavelink.NodeStatus.CONNECTED:
                return True
        return False

    async def _clear_pool_nodes(self):
        for identifier in list(wavelink.Pool.nodes.keys()):
            node = wavelink.Pool.nodes.pop(identifier, None)
            if node is not None:
                try:
                    await node.close()
                except Exception:
                    pass

    def schedule_lavalink_reconnect(self, delay: float = 5.0):
        if self._lavalink_connecting:
            return
        if self._lavalink_task and not self._lavalink_task.done():
            return

        async def _delayed_setup():
            await asyncio.sleep(delay)
            await self.setup_lavalink(force=True)

        self._lavalink_task = asyncio.create_task(_delayed_setup())

    async def setup_lavalink(self, force: bool = False):
        await self.bot.wait_until_ready()

        if self._lavalink_connecting:
            return
        if not force and self._has_connected_node():
            return

        self._lavalink_connecting = True
        host, port, password, secure = resolve_lavalink_config()

        if not host or port is None or not password or password == "YOUR_LAVALINK_PASSWORD":
            print("[LAVALINK] Missing LAVALINK_PASSWORD (or host/port) in Render Environment Variables / config.py")
            self._lavalink_connecting = False
            return

        try:
            port_int = int(port)
        except (TypeError, ValueError):
            print(f"[LAVALINK] Invalid port: {port!r}")
            self._lavalink_connecting = False
            return

        scheme = "https" if secure else "http"
        uri = f"{scheme}://{host}:{port_int}"
        print(f"[LAVALINK] Connecting to {host}:{port_int} ({scheme.upper()}, secure={secure})")

        try:
            for attempt in range(1, 6):
                try:
                    await self._clear_pool_nodes()
                    node = wavelink.Node(
                        identifier="TorchliteNode",
                        uri=uri,
                        password=password,
                    )
                    await wavelink.Pool.connect(nodes=[node], client=self.bot)

                    if wavelink.Pool.nodes:
                        print("[LAVALINK] Node added to Wavelink pool.")
                        return

                    raise RuntimeError("Wavelink connected without registering a node")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(
                        f"[LAVALINK] Connection attempt {attempt}/5 failed: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    if attempt < 5:
                        await asyncio.sleep(min(10 * attempt, 30))

            print(
                "[LAVALINK] Could not connect after 5 attempts. Check that the "
                "Torchlite node is online, SSL/secure matches the server, the port "
                "is correct, and the password matches."
            )
        finally:
            self._lavalink_connecting = False

    async def _resolve_spotify_once(self, track):
        if not _is_spotify_track(track):
            return track

        title = str(getattr(track, "title", "") or "").strip()
        author = str(getattr(track, "author", "") or "").strip()
        query = f"{title} {author}".strip()
        if not query:
            return track

        cache_key = query.lower()
        if cache_key in self._resolve_cache:
            return self._resolve_cache[cache_key]

        try:
            results = await wavelink.Playable.search(f"ytsearch:{query}")
            if results:
                resolved = results[0]
                art = getattr(track, "artwork_url", None) or self.artwork_cache.get(str(getattr(track, "uri", "") or ""))
                if art and not getattr(resolved, "artwork_url", None):
                    setattr(resolved, "_fallback_artwork", art)
                self._resolve_cache[cache_key] = resolved
                return resolved
        except Exception:
            pass
        return track

    async def _start_track(self, player, track, state, channel, allow_spotify_resolve=False):
        # Apply volume before starting the stream. Keep artwork/embed work after
        # playback so Discord/network latency cannot hold up the audio pipeline.
        state.current = track
        state.last_track = track
        state.current_artwork = (
            getattr(track, "_fallback_artwork", None)
            or getattr(track, "artwork_url", None)
        )
        await player.set_volume(min(100, state.volume))
        await player.play(track)
        try:
            await self.send_now_playing(channel, track, state)
        except Exception as exc:
            # A panel failure must never interrupt music playback or queue flow.
            print(f"[MUSIC PANEL] Could not update now-playing panel: {type(exc).__name__}: {exc}")

    async def _start_initial_track_with_retry(self, player, track, state, channel):
        """Start a fresh track, then restart that exact Playable via the normal skip path."""
        async with self._first_playback_retry_lock:
            # This helper is called only when there is no active track. Add one
            # exact duplicate at the queue front so single songs and playlists
            # follow the same transition path. Do not re-search the track.
            state.queue.insert(0, track)
            try:
                state.current = track
                state.last_track = track
                state.current_artwork = (
                    getattr(track, "_fallback_artwork", None)
                    or getattr(track, "artwork_url", None)
                )
                await player.set_volume(min(100, state.volume))
                await player.play(track)
                # Let Lavalink begin the first stream, then skip to the exact
                # duplicate queued at the front. This avoids the first-track
                # startup delay while keeping the rest of the playlist queued.
                await asyncio.sleep(0.5)
                await self.skip_track(player.guild, announce=False)
            except Exception:
                # Remove only the duplicate inserted by this helper.
                for index, queued_track in enumerate(state.queue):
                    if queued_track is track:
                        state.queue.pop(index)
                        break
                raise

    @commands.Cog.listener()
    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload):
        print(f"Node {payload.node.identifier} READY!")

    @commands.Cog.listener()
    async def on_wavelink_node_closed(self, payload):
        node = getattr(payload, "node", None)
        identifier = getattr(node, "identifier", "TorchliteNode")
        print(f"[LAVALINK] Node {identifier} closed; scheduling reconnect.")
        if not self._has_connected_node():
            self.schedule_lavalink_reconnect(delay=5.0)

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload):
        player = getattr(payload, "player", None)
        if not player or not player.guild:
            return
        state = get_state(player.guild.id)
        if state.manual_stop or state.transitioning:
            return
        exception_text = str(getattr(payload, "exception", "") or "")
        track = getattr(payload, "track", None)
        print(f"[LAVALINK] Track exception for {getattr(track, 'title', 'unknown')}: {exception_text}")
        # Wavelink normally follows TrackException with TrackEnd(loadFailed).
        # Advancing here as well can consume TWO queue entries for one failure.
        # Let the TrackEnd listener perform the single queue transition.

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload):
        player = payload.player
        if not player or not player.guild:
            return

        state = get_state(player.guild.id)

        if state.manual_stop:
            state.manual_stop = False
            return

        if state.transitioning:
            return

        raw_reason = getattr(payload, "reason", None)
        # Wavelink/Lavalink versions may expose the end reason as a string
        # or as an enum (whose str() can be "TrackEndReason.finished").
        # Normalize both forms so natural track completion reliably triggers
        # autoplay and queue advancement.
        reason_name = getattr(raw_reason, "name", None)
        reason_value = getattr(raw_reason, "value", None)
        reason = str(reason_name or reason_value or raw_reason or "").lower()
        natural_finish = reason == "finished" or reason.endswith(".finished")
        track = getattr(payload, "track", None)
        if reason == "loadfailed" and track and _is_spotify_track(track) and not getattr(track, "_spotify_retried", False):
            setattr(track, "_spotify_retried", True)
            state.transitioning = True
            try:
                await self._start_track(player, track, state, state.text_channel or player.guild.system_channel, allow_spotify_resolve=True)
                return
            except Exception:
                pass
            finally:
                state.transitioning = False

        await self._play_next_in_queue(player, state, completed_track=track, natural=natural_finish)

    async def _find_autoplay_track(self, state, current_track):
        """Find a fresh, related track with as few Lavalink searches as possible."""
        title = str(getattr(current_track, "title", "") or "").strip()
        artist = str(getattr(current_track, "author", "") or "").strip()
        if not title and not artist:
            return None

        # A combined title + artist query usually returns closer matches and
        # avoids waiting on multiple sequential searches during a manual skip.
        primary = " ".join(part for part in (title, artist, "similar songs") if part)
        queries = [f"ytsearch:{primary}"]
        if artist and artist.lower() not in {"unknown", "unknown artist", "none"}:
            queries.append(f"ytsearch:{artist} songs")

        current_keys = {
            str(getattr(current_track, "identifier", None) or ""),
            str(getattr(current_track, "uri", None) or ""),
        }
        current_keys.discard("")
        for query in queries:
            try:
                results = await wavelink.Playable.search(query)
            except Exception as exc:
                print(f"[AUTOPLAY] Search failed: {type(exc).__name__}: {exc}")
                continue
            for candidate in results or []:
                candidate_id = str(getattr(candidate, "identifier", None) or "")
                candidate_uri = str(getattr(candidate, "uri", None) or "")
                key = candidate_id or candidate_uri or str(getattr(candidate, "title", ""))
                if not key or key in current_keys or key in state.autoplay_history:
                    continue
                state.autoplay_history.add(key)
                if len(state.autoplay_history) > 100:
                    state.autoplay_history.clear()
                    state.autoplay_history.add(key)
                return candidate
        return None

    async def _send_song_finished(self, state, track):
        channel = state.text_channel
        if channel is None:
            return
        title = str(getattr(track, "title", "Unknown Track") or "Unknown Track")
        author = str(getattr(track, "author", "Unknown Artist") or "Unknown Artist")
        uri = getattr(track, "_display_uri", None) or getattr(track, "uri", None)
        requester = str(getattr(state, "requester", "Unknown") or "Unknown")
        safe_title = discord.utils.escape_markdown(title)
        safe_author = discord.utils.escape_markdown(author)
        safe_requester = discord.utils.escape_markdown(requester)
        linked_title = f"[{safe_title}]({uri})" if uri else safe_title
        embed = discord.Embed(
            title="✦  SONG FINISHED",
            description=(
                f"🎵 **{linked_title}**\n"
                f"🎤 {safe_author}\n"
                f"⌁ Requested by: **{safe_requester}**"
            ),
            color=discord.Color.from_rgb(0, 0, 0),
        )
        artwork = await self.get_artwork(track)
        if artwork:
            embed.set_thumbnail(url=artwork)
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass

    async def _send_song_skipped(self, state, track):
        channel = state.text_channel
        if channel is None or track is None:
            return
        title = str(getattr(track, "title", "Unknown Track") or "Unknown Track")
        author = str(getattr(track, "author", "Unknown Artist") or "Unknown Artist")
        uri = getattr(track, "_display_uri", None) or getattr(track, "uri", None)
        requester = str(getattr(state, "requester", "Unknown") or "Unknown")
        safe_title = discord.utils.escape_markdown(title)
        safe_author = discord.utils.escape_markdown(author)
        safe_requester = discord.utils.escape_markdown(requester)
        linked_title = f"[{safe_title}]({uri})" if uri else safe_title
        embed = discord.Embed(
            title="⏭️  SONG SKIPPED",
            description=(
                f"🎵 **{linked_title}**\n"
                f"🎤 {safe_author}\n"
                f"⌁ Requested by: **{safe_requester}**"
            ),
            color=discord.Color.from_rgb(0, 0, 0),
        )
        artwork = await self.get_artwork(track)
        if artwork:
            embed.set_thumbnail(url=artwork)
        try:
            await channel.send(embed=embed)
        except discord.HTTPException as exc:
            print(f"[MUSIC PANEL] Could not send skip embed: {type(exc).__name__}: {exc}")

    async def _send_playlist_finished(self, state, session):
        channel = state.text_channel
        if channel is None or not session:
            return
        session_id = session.get("id")
        if session_id in state.finished_sessions:
            return
        state.finished_sessions.add(session_id)
        name = str(session.get("name") or "Playlist")
        url = session.get("url")
        safe_name = discord.utils.escape_markdown(name)
        playlist_text = f"[{safe_name}]({url})" if url else safe_name
        embed = discord.Embed(
            title="✦  PLAYLIST FINISHED",
            description=(
                f"🎶 **{playlist_text}**\n"
                "All songs in this playlist have finished playing."
            ),
            color=discord.Color.from_rgb(0, 0, 0),
        )
        artwork = session.get("artwork")
        if artwork:
            embed.set_thumbnail(url=artwork)
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass

    async def _complete_playlist_track(self, state, track):
        session_id = state.track_playlist.pop(id(track), None)
        if session_id is None:
            return False
        session = state.playlist_sessions.get(session_id)
        if not session:
            return True
        session["remaining"] = max(0, session.get("remaining", 0) - 1)
        if session["remaining"] == 0:
            await self._send_playlist_finished(state, session)
            state.playlist_sessions.pop(session_id, None)
        return True

    async def _play_next_in_queue(self, player, state, completed_track=None, natural=False):
        if state.transitioning:
            return
        state.transitioning = True
        try:
            old_track = completed_track or state.current

            # A natural finish must be announced even when the queue is empty.
            # Loop ONE is a repeat, not a completed listening session.
            if natural and old_track is not None and state.loop_mode != "one":
                asyncio.create_task(self._send_song_finished(state, old_track))

            # Loop ONE restarts the same track without finishing the playlist item.
            if natural and old_track is not None and state.loop_mode == "one":
                await self._start_track(
                    player, old_track, state,
                    state.text_channel or player.guild.system_channel,
                    allow_spotify_resolve=False,
                )
                return

            # Loop ALL puts the completed track at the back of the queue.
            # Playlist completion bookkeeping is deferred until looping is disabled.
            if natural and old_track is not None and state.loop_mode == "all":
                state.queue.append(old_track)

            elif completed_track is not None:
                await self._complete_playlist_track(state, completed_track)

            if not state.queue and natural and state.autoplay and old_track is not None:
                next_track = await self._find_autoplay_track(state, old_track)
                if next_track is not None:
                    state.queue.append(next_track)

            if not state.queue:
                state.current = None
                state.current_artwork = None
                if state.panel_message:
                    try:
                        await state.panel_message.delete()
                    except (discord.NotFound, discord.HTTPException):
                        pass
                state.panel_message = None
                return

            track = state.queue.pop(0)
            await self._start_track(
                player, track, state,
                state.text_channel or player.guild.system_channel,
                allow_spotify_resolve=False,
            )
        except Exception as e:
            print(f"Auto-next track error: {type(e).__name__}: {e}")
        finally:
            state.transitioning = False

    async def get_artwork(self, track):
        artwork = getattr(track, "artwork_url", None)
        if artwork:
            return artwork

        identifier = getattr(track, "identifier", None)
        source = str(getattr(track, "source_name", "") or "").lower()
        uri = str(getattr(track, "uri", "") or "")

        if identifier and (source in {"youtube", "youtube music"} or "youtube.com" in uri or "youtu.be" in uri):
            return f"https://i.ytimg.com/vi/{identifier}/hqdefault.jpg"

        if "spotify.com" in uri:
            cached = self.artwork_cache.get(uri)
            if cached:
                return cached
            try:
                url = "https://open.spotify.com/oembed?url=" + uri
                timeout = aiohttp.ClientTimeout(total=5)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(url) as response:
                        if response.status == 200:
                            data = await response.json()
                            image = data.get("thumbnail_url")
                            if image:
                                self.artwork_cache[uri] = image
                                return image
            except Exception:
                pass

        extra = getattr(track, "extras", None) or getattr(track, "extra", None)
        if extra:
            for key in ("artworkUrl", "artwork_url", "thumbnail", "thumbnailUrl", "image"):
                image = extra.get(key) if hasattr(extra, "get") else None
                if image:
                    return image
        return None

    async def make_embed(self, track, state, paused=False, player=None):
        title = str(getattr(track, "title", "Unknown Track") or "Unknown Track")
        author = str(getattr(track, "author", "Unknown Artist") or "Unknown Artist")
        length = int(getattr(track, "length", 0) or 0)
        duration = format_duration(length)
        position = max(0, int(getattr(player, "position", 0) or 0)) if player else 0

        if length:
            position = min(position, length)
            progress = min(11, int((position / length) * 11))
            bar = "━" * progress + "○" + "─" * (11 - progress)
        else:
            bar = "○───────────"

        uri = getattr(track, "_display_uri", None) or getattr(track, "uri", None)
        safe_title = discord.utils.escape_markdown(title)
        safe_author = discord.utils.escape_markdown(author)
        linked_title = f"[**{safe_title}**]({uri})" if uri else f"**{safe_title}**"
        requester = discord.utils.escape_markdown(
            str(getattr(state, "requester", "Null") or "Null")
        )

        queue_line = f"\nqueue `{len(state.queue)}`" if state.queue else ""
        volume_text = f"{state.volume}%"
        loop_status = {"off": "Off", "one": "One", "all": "All"}.get(state.loop_mode, "Off")
        autoplay_status = "On" if state.autoplay else "Off"
        details = (
            f"<:song:1584862719440461946> {linked_title}\n"
            f"🎤 {safe_author}\n"
            f"⌁ Requested by: **{requester}** <:by:1584862652558090341>\n"
            f"⏱️ **{format_duration(position)}**  `{bar} {duration}`\n"
            f"🔊 **Volume:** `{volume_text}`  •  🔁 Loop: `{loop_status}`  •  ✨ Autoplay: `{autoplay_status}`"
            f"{queue_line}\n\n"
            f"powered by [burgad](https://discord.gg/MwDERCgb7)"
        )

        embed = discord.Embed(
            title="<a:bjega:1584862758564794428> Now play",
            description=details,
            color=discord.Color.from_rgb(0, 0, 0),
        )

        artwork = state.current_artwork or await self.get_artwork(track)
        if artwork:
            # Discord's native embed API cannot place an image between the title
            # and description. A single image is used (never a second embed).
            embed.set_image(url=artwork)
            state.current_artwork = artwork

        return embed

    async def update_panel(self, guild, view=None):
        state = get_state(guild.id)
        if not state.current:
            return

        channel = state.text_channel
        if not channel:
            return

        vc = guild.voice_client
        paused = bool(getattr(vc, "paused", False)) if vc else False

        if view is None:
            view = MusicControls(self, guild.id, paused=paused)
        else:
            view.paused = paused
            view.sync_pause_button()

        embed = await self.make_embed(state.current, state, paused, vc)

        try:
            if state.panel_message:
                await state.panel_message.edit(embed=embed, view=view)
            else:
                state.panel_message = await channel.send(embed=embed, view=view)
        except (discord.NotFound, discord.HTTPException):
            try:
                state.panel_message = await channel.send(embed=embed, view=view)
            except discord.HTTPException:
                state.panel_message = None

    async def send_queue_added(self, channel, track, count=1):
        title = str(getattr(track, "title", "Unknown Track"))
        author = str(getattr(track, "author", "Unknown Artist") or "Unknown Artist")
        duration = format_duration(getattr(track, "length", 0))
        embed = discord.Embed(
            title="✦  ADDED TO QUEUE",
            description=(
                f"🎵  **{discord.utils.escape_markdown(title)}**\n"
                f"🎤  {discord.utils.escape_markdown(author)}\n"
                f"📍  Position: **{'Next' if count == 1 else 'Queue'}**  •  ⏱️ **{duration}**\n\n"
                f"🌸  {'Added successfully' if count == 1 else f'{count} tracks added successfully'}"
            ),
            color=discord.Color.from_rgb(174, 104, 230),
        )
        artwork = await self.get_artwork(track)
        if artwork:
            embed.set_image(url=artwork)
        embed.set_footer(text="GUN PARK  •  MUSIC PLAYER")
        try:
            message = await channel.send(embed=embed)
            await asyncio.sleep(3)
            await message.delete()
        except (discord.NotFound, discord.HTTPException):
            pass

    async def send_now_playing(self, channel, track, state):
        if channel is None:
            return

        vc = channel.guild.voice_client
        paused = bool(getattr(vc, "paused", False)) if vc else False
        embed = await self.make_embed(track, state, paused, vc)
        view = MusicControls(self, channel.guild.id, paused=paused)

        # A newly-started track gets a fresh panel message. The previous
        # track's panel is removed instead of being edited in place.
        if state.panel_message:
            try:
                await state.panel_message.delete()
            except (discord.NotFound, discord.HTTPException):
                pass
            state.panel_message = None
        try:
            state.panel_message = await channel.send(embed=embed, view=view)
        except discord.HTTPException as exc:
            state.panel_message = None
            print(f"[MUSIC PANEL] Could not send new now-playing panel: {type(exc).__name__}: {exc}")

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        # If the bot is disconnected/kicked outside the !leave command, preserve
        # a final record of the track that was playing and clear stale music state.
        if not self.bot.user or member.id != self.bot.user.id:
            return
        if before.channel is None or after.channel is not None:
            return

        state = get_state(member.guild.id)
        track = state.current or state.last_track
        channel = state.text_channel
        # !leave sends its own final-track embed before disconnecting; suppress
        # the gateway listener copy to avoid duplicate final embeds.
        if not state.manual_stop and track is not None and channel is not None:
            title = str(getattr(track, "title", "Unknown Track") or "Unknown Track")
            author = str(getattr(track, "author", "Unknown Artist") or "Unknown Artist")
            uri = getattr(track, "_display_uri", None) or getattr(track, "uri", None)
            safe_title = discord.utils.escape_markdown(title)
            safe_author = discord.utils.escape_markdown(author)
            linked_title = f"[{safe_title}]({uri})" if uri else safe_title
            embed = discord.Embed(
                title="📻  LEFT VOICE CHANNEL",
                description=(
                    f"The music session was disconnected.\n\n"
                    f"🎵 Last playing: **{linked_title}**\n"
                    f"🎤 Artist: {safe_author}"
                ),
                color=discord.Color.from_rgb(0, 0, 0),
            )
            artwork = await self.get_artwork(track)
            if artwork:
                embed.set_thumbnail(url=artwork)
            try:
                await channel.send(embed=embed)
            except discord.HTTPException as exc:
                print(f"[VOICE] Could not send disconnect embed: {type(exc).__name__}: {exc}")

        if state.panel_message:
            try:
                await state.panel_message.delete()
            except (discord.NotFound, discord.HTTPException):
                pass
        state.panel_message = None
        state.current = None
        state.current_artwork = None
        state.queue.clear()
        state.transitioning = False
        state.manual_stop = False

    async def ensure_player(self, ctx):
        if not ctx.author.voice:
            await send_music_notice(ctx, "VOICE CHANNEL REQUIRED", "Join a voice channel first.")
            return None

        target = ctx.author.voice.channel
        vc = ctx.guild.voice_client
        if vc and vc.channel is None:
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass
            vc = None

        if vc:
            if vc.channel != target:
                try:
                    await vc.move_to(target)
                except Exception as exc:
                    print(f"[VOICE] Move failed in guild {ctx.guild.id}: {type(exc).__name__}: {exc}")
                    await send_music_notice(ctx, "VOICE MOVE FAILED", "I could not move to your voice channel. Please check my Connect permission.")
                    return None
            return vc

        # Discord voice handshakes can occasionally take longer than discord.py's
        # default 30 seconds. Allow 60 seconds and retry once after cleaning up
        # any half-open voice client left by a timed-out handshake.
        last_error = None
        for attempt in range(1, 3):
            try:
                print(
                    f"[VOICE] Connecting to channel {target.id} ({target.name}) "
                    f"in guild {ctx.guild.id}, attempt {attempt}/2"
                )
                player = await target.connect(
                    cls=wavelink.Player,
                    self_deaf=True,
                    timeout=60.0,
                    reconnect=True,
                )
                print(f"[VOICE] Connected to {target.name} in guild {ctx.guild.id}")
                return player
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_error = exc
                print(
                    f"[VOICE] Connect attempt {attempt}/2 failed in guild {ctx.guild.id}: "
                    f"{type(exc).__name__}: {exc}"
                )
                stale = ctx.guild.voice_client
                if stale:
                    try:
                        await stale.disconnect(force=True)
                    except Exception as cleanup_exc:
                        print(f"[VOICE] Stale client cleanup failed: {cleanup_exc}")
                if attempt < 2:
                    await asyncio.sleep(2)

        await ctx.send(
            f"Join error: `{type(last_error).__name__}: {last_error}`\n"
            "Discord voice connection timed out twice. Check Render logs for `[VOICE]` details."
        )
        return None

    @commands.hybrid_command(name="join")
    async def join(self, ctx):
        vc = await self.ensure_player(ctx)
        if vc:
            await send_music_notice(ctx, "CONNECTED", f"Connected to **{discord.utils.escape_markdown(vc.channel.name)}**.")

    @commands.hybrid_command(name="leave", aliases=["disconnect", "dc"])
    async def leave(self, ctx):
        vc = ctx.guild.voice_client
        if not vc:
            return await send_music_notice(ctx, "NOT CONNECTED", "The music player is not connected to a voice channel.")

        state = get_state(ctx.guild.id)
        # Preserve the last track before clearing state. The voice-state listener
        # intentionally won't send a second embed after this state is cleared.
        last_track = (
            state.current
            or getattr(vc, "current", None)
            or state.last_track
        )
        text_channel = state.text_channel or ctx.channel
        if last_track is not None and text_channel is not None:
            title = str(getattr(last_track, "title", "Unknown Track") or "Unknown Track")
            artist = str(getattr(last_track, "author", "Unknown Artist") or "Unknown Artist")
            uri = getattr(last_track, "_display_uri", None) or getattr(last_track, "uri", None)
            safe_title = discord.utils.escape_markdown(title)
            safe_artist = discord.utils.escape_markdown(artist)
            linked_title = f"[{safe_title}]({uri})" if uri else safe_title
            requester = discord.utils.escape_markdown(
                str(getattr(state, "requester", "Unknown") or "Unknown")
            )
            embed = discord.Embed(
                title="LAST PLAYED TRACK",
                description=(
                    f"**{linked_title}**\n"
                    f"🎤 **Artist:** {safe_artist}\n\n"
                    f"The music player was stopped by **{discord.utils.escape_markdown(ctx.author.display_name)}**.\n"
                    f"👤 **Requested by:** {requester}\n"
                    f"🔊 **Voice channel:** {discord.utils.escape_markdown(vc.channel.name if vc.channel else 'Unknown')}\n\n"
                    f"*Thanks for listening.*"
                ),
                color=discord.Color.from_rgb(0, 0, 0),
                timestamp=discord.utils.utcnow(),
            )
            artwork = await self.get_artwork(last_track)
            if artwork:
                embed.set_image(url=artwork)
            embed.set_footer(text="GUN PARK  •  MUSIC PLAYER")
            try:
                await text_channel.send(embed=embed)
            except discord.HTTPException as exc:
                print(f"[VOICE] Could not send !leave embed: {type(exc).__name__}: {exc}")

        state.queue.clear()
        state.current = None
        state.manual_stop = True
        state.transitioning = False
        state.current_artwork = None
        state.playlist_sessions.clear()
        state.track_playlist.clear()
        state.loop_mode = "off"
        state.autoplay = False
        state.autoplay_history.clear()
        if state.panel_message:
            try:
                await state.panel_message.delete()
            except (discord.NotFound, discord.HTTPException):
                pass
        state.panel_message = None
        await vc.disconnect(force=True)
        await send_music_notice(ctx, "MUSIC SESSION ENDED", "Disconnected from the voice channel. The queue has been cleared.")

    @commands.hybrid_command(name="play", aliases=["p"])
    async def play(self, ctx: commands.Context, *, query: str):
        if not wavelink.Pool.nodes:
            self.schedule_lavalink_reconnect(delay=0.5)
            return await send_music_notice(ctx, "MUSIC SERVICE RECONNECTING", "The music service is reconnecting. Please try again shortly.")

        vc = await self.ensure_player(ctx)
        if not vc:
            return

        state = get_state(ctx.guild.id)
        state.text_channel = ctx.channel
        state.manual_stop = False
        cleaned = query.strip()
        try:
            spotify_result = await self.spotify.resolve_url(cleaned)
            if spotify_result:
                spotify_kind, pending_tracks = spotify_result
                if pending_tracks:
                    if spotify_kind in {"playlist", "album"}:
                        print(f"[SPOTIFY] Spotify supplied {len(pending_tracks)} playlist/album tracks.")
                    resolved_tracks = []
                    failed_tracks = []
                    for pending in pending_tracks:
                        found = None
                        # Lavalink search can occasionally return an empty result
                        # during a transient source/plugin response. Retry that
                        # exact Spotify track before deciding it is unavailable.
                        for attempt in range(3):
                            try:
                                result = await wavelink.Playable.search(pending.search_query)
                                if result:
                                    found = result
                                    break
                            except Exception as search_exc:
                                print(
                                    f"[SPOTIFY] Lavalink search attempt {attempt + 1}/3 "
                                    f"failed for '{pending.title}': "
                                    f"{type(search_exc).__name__}: {search_exc}"
                                )
                            if attempt < 2:
                                await asyncio.sleep(0.8 * (attempt + 1))

                        if not found:
                            failed_tracks.append(pending.title)
                            print(
                                f"[SPOTIFY] Could not resolve playlist track after 3 attempts: "
                                f"{pending.title} - {pending.author}"
                            )
                            continue

                        resolved = found[0]
                        if pending.artwork_url and not getattr(resolved, "artwork_url", None):
                            setattr(resolved, "_fallback_artwork", pending.artwork_url)
                        if pending.uri:
                            try:
                                setattr(resolved, "_display_uri", pending.uri)
                            except Exception:
                                pass
                        resolved_tracks.append(resolved)

                    if failed_tracks:
                        print(
                            f"[SPOTIFY] Playlist resolution: {len(resolved_tracks)}/"
                            f"{len(pending_tracks)} tracks resolved; missing: "
                            + ", ".join(failed_tracks)
                        )
                    if resolved_tracks:
                        if spotify_kind in {"playlist", "album"}:
                            class _SpotifyPlaylistInfo:
                                pass
                            playlist_info = _SpotifyPlaylistInfo()
                            playlist_info.tracks = resolved_tracks
                            playlist_info.name = "Spotify Playlist" if spotify_kind == "playlist" else "Spotify Album"
                            playlist_info.url = cleaned
                            playlist_info.artwork = getattr(resolved_tracks[0], "_fallback_artwork", None)
                            playlist_info.is_spotify_playlist = True
                            tracks = playlist_info
                        else:
                            tracks = resolved_tracks
                    else:
                        tracks = []
                else:
                    tracks = []
            else:
                print(
                    f"[PLAY] Search start guild={ctx.guild.id} query={cleaned!r} "
                    f"voice_connected={vc.channel is not None}"
                )
                tracks = await asyncio.wait_for(wavelink.Playable.search(cleaned), timeout=30.0)
                print(f"[PLAY] Search complete guild={ctx.guild.id} results={len(tracks) if tracks else 0}")
            if not tracks:
                print(f"[PLAY] No results for guild={ctx.guild.id} query={cleaned!r}")
                return await send_music_notice(ctx, "NO RESULTS", "No matching tracks were found.")
            print(f"[PLAY] Resolved query={cleaned!r} result_type={type(tracks).__name__}")

            if isinstance(tracks, wavelink.Playlist) or getattr(tracks, "is_spotify_playlist", False):
                track_list = list(tracks.tracks)
                if not track_list:
                    return await send_music_notice(ctx, "NO RESULTS", "No matching tracks were found.")

                playlist_name = str(getattr(tracks, "name", None) or "Playlist")
                playlist_url = getattr(tracks, "url", None) or cleaned
                playlist_artwork = (
                    getattr(tracks, "artwork", None)
                    or getattr(tracks, "artwork_url", None)
                    or getattr(tracks, "thumbnail", None)
                )
                playlist_id = f"{ctx.guild.id}:{time.monotonic_ns()}"
                session = {
                    "id": playlist_id,
                    "name": playlist_name,
                    "url": playlist_url,
                    "artwork": playlist_artwork,
                    "remaining": len(track_list),
                }
                state.playlist_sessions[playlist_id] = session
                for playlist_track in track_list:
                    state.track_playlist[id(playlist_track)] = playlist_id

                # A connected player can retain a stale `current` reference after
                # a track has ended. Only live playing/paused flags mean that a
                # track is actually occupying the player; connection/current alone
                # must never send a new request into the queue and leave it idle.
                player_active = bool(
                    getattr(vc, "playing", False)
                    or getattr(vc, "paused", False)
                )
                if not player_active:
                    if state.current is not None or state.transitioning:
                        print(
                            f"[PLAY] Clearing stale idle state guild={ctx.guild.id} "
                            f"state_current={bool(state.current)} "
                            f"player_current={bool(getattr(vc, 'current', None))}"
                        )
                    state.current = None
                    state.current_artwork = None
                    state.transitioning = False
                    state.manual_stop = False
                    track = track_list.pop(0)
                    state.requester = ctx.author.display_name
                    state.queue.extend(track_list)
                    await self._start_initial_track_with_retry(vc, track, state, ctx.channel)
                else:
                    state.queue.extend(track_list)
                    print(
                        f"[QUEUE] Added playlist with {len(track_list)} tracks "
                        f"to guild {ctx.guild.id}; queue size={len(state.queue)}"
                    )
                    await self.send_queue_added(ctx.channel, track_list[0], len(track_list))
                    await self.update_panel(ctx.guild)
                return

            track = tracks[0]
            # Wavelink's current-track reference can briefly be None while the
            # player is already streaming (or paused). Never start over the
            # active song in that state: use the live player flags as well.
            # Wavelink can briefly expose current=None during transitions.
            player_current = getattr(vc, "current", None)
            is_playing = bool(getattr(vc, "playing", False))
            is_paused = bool(getattr(vc, "paused", False))
            try:
                is_playing = is_playing or bool(vc.is_playing())
            except Exception:
                pass
            try:
                is_paused = is_paused or bool(vc.is_paused())
            except Exception:
                pass

            # Do not count stale MusicState.current or Player.current as active.
            # Wavelink may keep either reference briefly after playback has ended.
            # A genuinely paused track still counts as active, so new songs queue.
            player_active = bool(is_playing or is_paused)
            print(
                f"[PLAY] PLAYER_STATE guild={ctx.guild.id} connected={vc.channel is not None} "
                f"playing={is_playing} paused={is_paused} "
                f"state_current={bool(state.current)} player_current={bool(player_current)} "
                f"queue={len(state.queue)}"
            )
            state.requester = ctx.author.display_name
            if player_active:
                state.queue.append(track)
                print(
                    f"[QUEUE] ADD_OK guild={ctx.guild.id} "
                    f"title={getattr(track, 'title', 'Unknown Track')!r} "
                    f"size={len(state.queue)} playing={is_playing} paused={is_paused} "
                    f"state_current={bool(state.current)} player_current={bool(player_current)}"
                )
                try:
                    await self.send_queue_added(ctx.channel, track)
                except Exception as panel_exc:
                    print(f"[QUEUE] Confirmation failed after append: {type(panel_exc).__name__}: {panel_exc}")
                    await send_music_notice(ctx, "ADDED TO QUEUE", f"**{discord.utils.escape_markdown(str(getattr(track, 'title', 'Unknown Track')))}**")
                await self.update_panel(ctx.guild)
            else:
                # Connected-but-idle: discard stale player bookkeeping and start
                # this request immediately instead of incorrectly queueing it.
                if state.current is not None or state.transitioning:
                    print(
                        f"[PLAY] Clearing stale idle state guild={ctx.guild.id} "
                        f"state_current={bool(state.current)} "
                        f"player_current={bool(player_current)}"
                    )
                state.current = None
                state.current_artwork = None
                state.transitioning = False
                state.manual_stop = False
                await self._start_initial_track_with_retry(vc, track, state, ctx.channel)
        except asyncio.TimeoutError:
            print(f"[PLAY] SEARCH_TIMEOUT guild={getattr(ctx.guild, 'id', 'DM')} query={query!r}")
            await send_music_notice(ctx, "SEARCH TIMED OUT", "The song search took too long. Please try again.")
        except Exception as e:
            print(f"[PLAY] ERROR guild={getattr(ctx.guild, 'id', 'DM')} query={query!r}: {type(e).__name__}: {e}")
            await send_music_notice(ctx, "PLAYBACK ERROR", f"`{type(e).__name__}: {e}`")

    @commands.hybrid_command(name="resume")
    async def resume(self, ctx):
        if not await self.ensure_player(ctx):
            return
        await self.resume_track(ctx.guild)
        await self.update_panel(ctx.guild)
        await send_music_notice(ctx, "PLAYBACK RESUMED", "The current track has resumed.")

    @commands.hybrid_command(name="pause")
    async def pause(self, ctx):
        if not await self.ensure_player(ctx):
            return
        await self.pause_track(ctx.guild)
        await self.update_panel(ctx.guild)
        await send_music_notice(ctx, "PLAYBACK PAUSED", "The current track is paused.")

    @commands.hybrid_command(name="toggle")
    async def toggle(self, ctx):
        if not await self.ensure_player(ctx):
            return
        paused = await self.toggle_track(ctx.guild)
        await self.update_panel(ctx.guild)
        await send_music_notice(ctx, "PLAYBACK PAUSED" if paused else "PLAYBACK RESUMED", "The current track is paused." if paused else "The current track has resumed.")

    async def cycle_loop_mode(self, guild):
        state = get_state(guild.id)
        modes = ("off", "one", "all")
        current_index = modes.index(state.loop_mode) if state.loop_mode in modes else 0
        state.loop_mode = modes[(current_index + 1) % len(modes)]
        if state.loop_mode != "off":
            state.autoplay = False
        return state.loop_mode

    async def toggle_autoplay(self, guild):
        state = get_state(guild.id)
        state.autoplay = not state.autoplay
        if state.autoplay:
            state.loop_mode = "off"
            state.autoplay_history.clear()
            current = state.current
            if current is not None:
                identifier = str(getattr(current, "identifier", None) or getattr(current, "uri", None) or "")
                if identifier:
                    state.autoplay_history.add(identifier)
        return state.autoplay

    async def resume_track(self, guild):
        vc = guild.voice_client
        if vc:
            await vc.pause(False)

    async def pause_track(self, guild):
        vc = guild.voice_client
        if vc:
            await vc.pause(True)

    async def toggle_track(self, guild):
        vc = guild.voice_client
        if not vc:
            return False
        new_paused = not bool(vc.paused)
        await vc.pause(new_paused)
        return new_paused

    async def skip_track(self, guild, announce=True):
        vc = guild.voice_client
        if not vc:
            return

        state = get_state(guild.id)
        if state.transitioning:
            return

        old_track = state.current or getattr(vc, "current", None)
        next_track = None

        # Keep the current stream playing while Autoplay searches, so a slow
        # search never leaves the bot sitting in a stopped state.
        if state.queue:
            if state.loop_mode == "all" and old_track is not None:
                state.queue.append(old_track)
            next_track = state.queue.pop(0)
        elif state.autoplay and old_track is not None:
            next_track = await self._find_autoplay_track(state, old_track)
            if next_track is None:
                print("[AUTOPLAY] No related track found; keeping current track playing.")
                return
        elif state.loop_mode == "all" and old_track is not None:
            # With no queued songs, Loop ALL still has the current song to repeat.
            next_track = old_track
        else:
            if announce and old_track is not None:
                await self._send_song_skipped(state, old_track)
            state.transitioning = True
            state.manual_stop = True
            try:
                await vc.stop()
            except Exception as exc:
                print(f"[SKIP] Could not stop current track: {type(exc).__name__}: {exc}")
            state.current = None
            state.current_artwork = None
            if state.panel_message:
                try:
                    await state.panel_message.delete()
                except (discord.NotFound, discord.HTTPException):
                    pass
            state.panel_message = None
            state.transitioning = False
            # Leave manual_stop set until the corresponding TrackEnd event
            # consumes it. Clearing it here can make that event skip twice.
            return

        if announce and old_track is not None:
            await self._send_song_skipped(state, old_track)
        state.transitioning = True
        state.manual_stop = True
        try:
            await vc.stop()
            await self._start_track(
                vc, next_track, state,
                state.text_channel or guild.system_channel,
                allow_spotify_resolve=False,
            )
            await self.update_panel(guild)
        except Exception as exc:
            print(f"[SKIP] Could not start next track: {type(exc).__name__}: {exc}")
        finally:
            state.transitioning = False
            # Do not clear manual_stop here. Wavelink emits TrackEnd for the
            # stopped track asynchronously; the listener clears this flag.

    async def stop_track(self, guild):
        vc = guild.voice_client
        state = get_state(guild.id)

        state.manual_stop = True
        state.transitioning = False
        state.current = None
        state.current_artwork = None
        state.playlist_sessions.clear()
        state.track_playlist.clear()
        state.loop_mode = "off"
        state.autoplay = False
        state.autoplay_history.clear()

        if vc:
            try:
                await vc.stop()
            except Exception:
                pass

        if state.panel_message:
            try:
                await state.panel_message.delete()
            except (discord.NotFound, discord.HTTPException):
                pass
        state.panel_message = None

    async def change_volume(self, guild, amount):
        state = get_state(guild.id)
        state.volume = max(0, min(200, state.volume + amount))
        vc = guild.voice_client
        if vc:
            await vc.set_volume(min(100, state.volume))
        return state.volume

    async def seek_track(self, guild, seconds):
        vc = guild.voice_client
        if not vc:
            return
        position = max(0, int(getattr(vc, "position", 0) or 0) + seconds * 1000)
        duration = getattr(getattr(vc, "current", None), "length", 0) or 0
        if duration:
            position = min(position, int(duration))
        await vc.seek(position)

    @commands.hybrid_command(name="skip")
    async def skip(self, ctx):
        if not await self.ensure_player(ctx):
            return
        await self.skip_track(ctx.guild)

    @commands.hybrid_command(name="stop")
    async def stop(self, ctx):
        if not await self.ensure_player(ctx):
            return
        await self.stop_track(ctx.guild)

    @commands.hybrid_command(name="queue", aliases=["q"])
    async def queue_cmd(self, ctx):
        state = get_state(ctx.guild.id)
        if not state.queue:
            return await send_music_notice(ctx, "QUEUE EMPTY", "There are no upcoming tracks in the queue.")
        lines = [f"**{i}.** {track.title}" for i, track in enumerate(state.queue, 1)]
        await send_music_notice(ctx, "UP NEXT", "\n".join(f"{i}. {discord.utils.escape_markdown(track.title)}" for i, track in enumerate(state.queue[:25], 1)))

    @commands.hybrid_command(name="vol", aliases=["volume"])
    async def vol(self, ctx, amount: str = None):
        if not await self.ensure_player(ctx):
            return
        state = get_state(ctx.guild.id)
        if amount is None:
            return await send_music_notice(ctx, "VOLUME", f"Current volume: **{state.volume}%**")
        try:
            if amount.startswith(("+", "-")):
                change = int(amount)
                state.volume = max(0, min(200, state.volume + change))
            else:
                state.volume = max(0, min(200, int(amount)))
        except ValueError:
            return await send_music_notice(ctx, "INVALID VOLUME", "Use `!vol 100`, `!vol +10`, or `!vol -10`.")
        await ctx.guild.voice_client.set_volume(min(100, state.volume))
        await self.update_panel(ctx.guild)
        await send_music_notice(ctx, "VOLUME UPDATED", f"Volume: **{state.volume}%**")

    @commands.hybrid_command(name="back10", aliases=["back", "seekback"])
    async def back10(self, ctx):
        if not await self.ensure_player(ctx):
            return
        await self.seek_track(ctx.guild, -10)

    @commands.hybrid_command(name="forward10", aliases=["forward", "fwd10", "seekforward"])
    async def forward10(self, ctx):
        if not await self.ensure_player(ctx):
            return
        await self.seek_track(ctx.guild, 10)


async def setup(bot):
    await bot.add_cog(Music(bot))
