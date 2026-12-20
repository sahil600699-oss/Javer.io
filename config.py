
import os

BOT_TOKEN = os.getenv("BOT_TOKEN")

OWNER_ID = 1302619411529732136

# Lavalink Node Configuration
LAVALINK_NODE = {
    "host": "qa-01.cratehost.in",
    "port": 19144,
    "password": "YOUR_LAVALINK_PASSWORD",
    "secure": False,
}

# Backward-compatible settings
LAVALINK_HOST = LAVALINK_NODE["host"]
LAVALINK_PORT = LAVALINK_NODE["port"]
LAVALINK_PASSWORD = LAVALINK_NODE["password"]
LAVALINK_SECURE = LAVALINK_NODE["secure"]
