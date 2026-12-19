"""Constants of the Creative Tonie plugin."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "creative_tonie"
# the namespace of the texts of this provider, for errors raised outside the provider instance
OWNER: Final = f"provider.{DOMAIN}"

# bit rate of the MP3 files that are uploaded; the Tonie Cloud transcodes them anyway
UPLOAD_BIT_RATE: Final = "192k"
# a chapter title longer than this is cut (the mytonies app allows about 100 characters)
MAX_TITLE_LENGTH: Final = 100
# new tracks can be played faster to fit (ffmpeg atempo keeps the pitch); above this it gets
# noticeable even for spoken word
MAX_TEMPO: Final = 1.15
