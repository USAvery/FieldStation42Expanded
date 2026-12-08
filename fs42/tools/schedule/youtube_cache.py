#!/usr/bin/env python
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
Resolve upcoming YouTube programs before airtime and cache expiring audio and video URLs.
"""
import re
import time
import sqlite3
import datetime
from contextlib import contextmanager
from urllib.parse import urlsplit
from urllib.parse import parse_qs

from fs42.core import logger
from fs42.core.station_manager import StationManager
from fs42.tools.on_demand._constants import YOUTUBE_FORMAT
from fs42.tools.schedule.liquid_io import LiquidIO


_l = logger.setup('fs42.tools.schedule.youtube_cache')

VIDEO_PATTERN = re.compile(r'^https://www\.youtube\.com/watch\?v=([A-Za-z0-9_-]{11})$')
REFRESH_MARGIN = 30 * 60
MAX_CACHE_AGE = 5 * 60 * 60
LOOKAHEAD_MINUTES = 60
MAX_UPCOMING = 3


class YouTubeStreamCache(object):
    """
    Store expiring playback URLs in the same database used by existing FS42 schedules
    """

    def __init__(self, db_path=None):
        """
        Initialize the stream cache

        :param db_path: (str) optional SQLite database path
        """
        self._db_path = db_path or StationManager().server_conf['db_path']
        self._check_args()

    def _check_args(self):
        """
        Require a configured database
        """
        if not self._db_path:
            raise ValueError('YouTube stream cache requires a database path')

    @contextmanager
    def _connect(self):
        """
        Open a short-lived database transaction and initialize its cache table
        """
        connection = sqlite3.connect(self._db_path, timeout=15)
        try:
            connection.execute(
                'CREATE TABLE IF NOT EXISTS youtube_stream_cache ('
                'video_id TEXT PRIMARY KEY, video_url TEXT NOT NULL, audio_url TEXT, '
                'expires_at REAL NOT NULL, fetched_at REAL NOT NULL)')
            yield connection
            connection.commit()
        finally:
            connection.close()

    def get(self, watch_url, required_seconds=REFRESH_MARGIN):
        """
        Return cached media URLs only while their signed links can cover playback

        :param watch_url:        (str) canonical YouTube watch URL
        :param required_seconds: (float) time needed until the expected end of playback
        :return:                 (dict) cached video and optional audio URLs, or None
        """
        match = VIDEO_PATTERN.fullmatch(str(watch_url))
        if not match:
            return None

        now = time.time()
        with self._connect() as connection:
            row = connection.execute(
                'SELECT video_url, audio_url, expires_at, fetched_at FROM youtube_stream_cache '
                'WHERE video_id = ?', (match.group(1),)).fetchone()

        if not row:
            return None
        if row[2] <= now + max(REFRESH_MARGIN, required_seconds):
            return None
        if row[3] + MAX_CACHE_AGE <= now:
            return None
        return {'video_url': row[0], 'audio_url': row[1], 'expires_at': row[2]}

    def invalidate(self, watch_url):
        """
        Discard an unusable cached source so the player falls back to yt-dlp
        """
        match = VIDEO_PATTERN.fullmatch(str(watch_url))
        if match:
            with self._connect() as connection:
                connection.execute('DELETE FROM youtube_stream_cache WHERE video_id = ?', (match.group(1),))

    def _extract(self, watch_url):
        """
        Resolve the configured AVC video and AAC audio streams without downloading video
        """
        from yt_dlp import YoutubeDL

        options = {
            'format': YOUTUBE_FORMAT,
            'quiet': True,
            'no_warnings': True,
            'skip_download': True,
            'noplaylist': True,
            'socket_timeout': 15,
            'retries': 1,
            'extractor_retries': 1,
            'js_runtimes': {'node': {}},
        }
        with YoutubeDL(options) as extractor:
            info = extractor.extract_info(watch_url, download=False) or {}

        formats = info.get('requested_formats') or [info]
        video = next((item for item in formats if item.get('vcodec') != 'none' and item.get('url')), None)
        audio = next((item for item in formats if item.get('vcodec') == 'none'
                      and item.get('acodec') != 'none' and item.get('url')), None)
        if video is None:
            raise ValueError('No usable YouTube video format was found')

        urls = [video['url']]
        if audio:
            urls.append(audio['url'])

        expires = []
        for url in urls:
            parsed = urlsplit(url)
            if parsed.scheme != 'https' or not (parsed.hostname or '').endswith('.googlevideo.com'):
                raise ValueError('Unexpected YouTube playback URL')
            try:
                expires.append(float(parse_qs(parsed.query)['expire'][0]))
            except (KeyError, IndexError, TypeError, ValueError) as error:
                raise ValueError('YouTube playback URL has no usable expiry') from error

        return video['url'], audio['url'] if audio else None, min(expires)

    def refresh(self, watch_url, required_seconds=REFRESH_MARGIN):
        """
        Reuse a valid entry or resolve and store a replacement with its real expiry

        :param watch_url:        (str) canonical YouTube watch URL
        :param required_seconds: (float) time remaining until this broadcast finishes
        :return:                 (bool) whether a sufficiently valid cached URL is available
        """
        if self.get(watch_url, required_seconds=required_seconds):
            return True

        match = VIDEO_PATTERN.fullmatch(str(watch_url))
        if not match:
            return False

        video_url, audio_url, expires = self._extract(watch_url)
        now = time.time()
        if expires <= now + max(REFRESH_MARGIN, required_seconds):
            _l.warning('Resolved YouTube link expires before the program can finish: {}'.format(match.group(1)))
            return False

        with self._connect() as connection:
            connection.execute(
                'INSERT OR REPLACE INTO youtube_stream_cache '
                '(video_id, video_url, audio_url, expires_at, fetched_at) VALUES (?, ?, ?, ?, ?)',
                (match.group(1), video_url, audio_url, expires, now))
            connection.execute('DELETE FROM youtube_stream_cache WHERE expires_at <= ?', (now,))

        _l.info('Cached YouTube program {0} until {1}'.format(
            match.group(1), datetime.datetime.fromtimestamp(expires).strftime('%Y-%m-%d %H:%M')))
        return True


class YouTubeCacheAgent(object):
    """
    Prepare only the programs about to air on configured YouTube-based networks
    """

    def __init__(self, cache=None):
        """
        Initialize the background cache agent

        :param cache: (YouTubeStreamCache) optional injected cache for testing
        """
        self._cache = cache or YouTubeStreamCache()

    def run(self):
        """
        Refresh current and near-future schedule entries without modifying playback
        """
        now = datetime.datetime.now()
        end = now + datetime.timedelta(minutes=LOOKAHEAD_MINUTES)
        queued = set()

        for station in StationManager().stations:
            if not station.get('youtube_channels') and not station.get('youtube_playlists'):
                continue

            blocks = LiquidIO().query_liquid_blocks(station['network_name'], now, end)
            for block in blocks[:MAX_UPCOMING]:
                if not block.content or not VIDEO_PATTERN.fullmatch(str(block.content.path)):
                    continue
                if block.content.path in queued:
                    continue
                queued.add(block.content.path)

                required = max(0, (block.end_time - now).total_seconds()) + REFRESH_MARGIN
                try:
                    self._cache.refresh(block.content.path, required_seconds=required)
                except Exception as error:
                    _l.warning('Could not prepare YouTube program {0}: {1}'.format(block.title, error))


def main():
    """
    Run a single cache refresh for the configured scheduled YouTube networks
    """
    YouTubeCacheAgent().run()


if __name__ == '__main__':
    main()
