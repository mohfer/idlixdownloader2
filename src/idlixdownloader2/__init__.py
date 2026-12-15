"""idlixdownloader2 - Video downloader for IDLIX"""

__version__ = "2.0.0"

from . import config as _config

_config.init()  # .env must load before resolver reads $IDLIXDOWNLOADER_BASE_URL at import

from . import tui
from .downloader import MajorPlayDownloader

__all__ = ["MajorPlayDownloader", "tui"]
