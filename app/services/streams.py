"""FFmpeg camera ingest, previews and stream lifecycle."""
from __future__ import annotations
import asyncio, json, logging, re, shutil, signal, time
from collections import deque
from contextlib import suppress
from typing import Any
import app.core.config as config_store
from app.core.config import FFMPEG, FFPROBE, HLS_DIR, log
