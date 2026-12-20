import os


def _get_bool_env(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on", "https", "wss"}:
        return True
    if normalized in {"0", "false", "no", "off", "http", "ws", ""}:
        return False
    return default


def _get_int_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _get_str_env(name: str, default: str = "") -> str:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip()


BOT_TOKEN = os.getenv("BOT_TOKEN")

OWNER_ID = 1302619411529732136

# Lavalink Node Configuration (Render Environment Variables se read hoga)
LAVALINK_NODE = {
    "host": _get_str_env("LAVALINK_HOST", "qa-01.cratehost.in"),
    "port": _get_int_env("LAVALINK_PORT", 19144),
    "password": _get_str_env("LAVALINK_PASSWORD", ""),
    "secure": _get_bool_env("LAVALINK_SECURE", False),
}

# Backward-compatible settings
LAVALINK_HOST = LAVALINK_NODE["host"]
LAVALINK_PORT = LAVALINK_NODE["port"]
LAVALINK_PASSWORD = LAVALINK_NODE["password"]
LAVALINK_SECURE = LAVALINK_NODE["secure"]

# Spotify Configuration (Render Environment Variables se read hoga)
SPOTIFY_CLIENT_ID = _get_str_env("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = _get_str_env("SPOTIFY_CLIENT_SECRET", "")
SPOTIFY_PLAYLIST_LIMIT = _get_int_env("SPOTIFY_PLAYLIST_LIMIT", 100)
