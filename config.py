import os

BOT_TOKEN = os.getenv("BOT_TOKEN")

OWNER_ID = 1302619411529732136

# Lavalink node configuration
LAVALINK_NODE = {
    "host": "lava-v4.millohost.my.id",
    "port": 443,
    "password": "https://discord.gg/mjS5J2K3ep",
    "secure": True,
}

# Backward-compatible settings used by music.py
LAVALINK_HOST = LAVALINK_NODE["host"]
LAVALINK_PORT = LAVALINK_NODE["port"]
LAVALINK_PASSWORD = LAVALINK_NODE["password"]
LAVALINK_SECURE = LAVALINK_NODE["secure"]
