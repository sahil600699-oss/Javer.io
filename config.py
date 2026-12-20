
import os

BOT_TOKEN = os.getenv("BOT_TOKEN")

OWNER_ID = 1302619411529732136

# Lavalink node configuration
LAVALINK_NODE = {
    "host": "qa-01.cratehost.in",
    "port": 19144,
    "password": "burgad7",
    "secure": False,  # SSL support confirmation pending
}

# Backward-compatible settings used by music.py
LAVALINK_HOST = LAVALINK_NODE["host"]
LAVALINK_PORT = LAVALINK_NODE["port"]
LAVALINK_PASSWORD = LAVALINK_NODE["password"]
LAVALINK_SECURE = LAVALINK_NODE["secure"]
