#!/usr/bin/env python
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
Check signed YouTube stream expiration, cache reuse, and scheduled refresh selection.
"""
import time
import datetime
from types import SimpleNamespace

import pytest

from fs42.tools.schedule import youtube_cache


WATCH_URL = 'https://www.youtube.com/watch?v=aaaaaaaaaaa'
VIDEO_URL = 'https://r1.googlevideo.com/videoplayback?expire=9999999999'
AUDIO_URL = 'https://r2.googlevideo.com/videoplayback?expire=9999999999'


def test_cache_reuses_resolved_urls(tmp_path, monkeypatch):
    """
    Reuse a valid saved stream without invoking YouTube extraction again
    """
    cache = youtube_cache.YouTubeStreamCache(str(tmp_path / 'test.db'))
    attempts = []
    expires = time.time() + 6 * 60 * 60

    def extract(watch_url):
        attempts.append(watch_url)
        return VIDEO_URL, AUDIO_URL, expires

    monkeypatch.setattr(cache, '_extract', extract)

    assert cache.refresh(WATCH_URL, required_seconds=3600)
    assert cache.refresh(WATCH_URL, required_seconds=3600)
    assert attempts == [WATCH_URL]
    assert cache.get(WATCH_URL, required_seconds=3600)['audio_url'] == AUDIO_URL


def test_expiring_or_aged_urls_are_rejected(tmp_path, monkeypatch):
    """
    Discard records before they can expire during the scheduled program
    """
    cache = youtube_cache.YouTubeStreamCache(str(tmp_path / 'test.db'))
    expires = time.time() + 6 * 60 * 60
    monkeypatch.setattr(cache, '_extract', lambda url: (VIDEO_URL, AUDIO_URL, expires))
    assert cache.refresh(WATCH_URL)

    assert cache.get(WATCH_URL, required_seconds=6 * 60 * 60) is None
    with cache._connect() as connection:
        connection.execute('UPDATE youtube_stream_cache SET fetched_at = fetched_at - 19000')
    assert cache.get(WATCH_URL) is None


def test_invalidation_forces_new_extraction(tmp_path, monkeypatch):
    """
    Remove a failed cached source so yt-dlp can resolve it during playback
    """
    cache = youtube_cache.YouTubeStreamCache(str(tmp_path / 'test.db'))
    expires = time.time() + 6 * 60 * 60
    monkeypatch.setattr(cache, '_extract', lambda url: (VIDEO_URL, AUDIO_URL, expires))

    assert cache.refresh(WATCH_URL)
    cache.invalidate(WATCH_URL)
    assert cache.get(WATCH_URL) is None


def test_rejects_unexpected_source_urls(tmp_path, monkeypatch):
    """
    Ignore non-YouTube identifiers and prevent external cache record selection
    """
    cache = youtube_cache.YouTubeStreamCache(str(tmp_path / 'test.db'))
    monkeypatch.setattr(cache, '_extract', lambda url: pytest.fail('Invalid URL must not be extracted'))

    assert cache.get('https://example.com/watch?v=aaaaaaaaaaa') is None
    assert cache.refresh('https://example.com/watch?v=aaaaaaaaaaa') is False


def test_agent_prepares_only_nearby_programs(monkeypatch):
    """
    Queue the current and imminent programs once, excluding unrelated stations
    """
    now = datetime.datetime.now()
    prepared = []
    station = {'network_name': 'Speedrun History', 'youtube_channels': [{'url': 'sample'}]}
    blocks = [
        SimpleNamespace(content=SimpleNamespace(path=WATCH_URL),
                        start_time=now - datetime.timedelta(minutes=10),
                        end_time=now + datetime.timedelta(minutes=20), title='Current'),
        SimpleNamespace(content=SimpleNamespace(path=WATCH_URL),
                        start_time=now + datetime.timedelta(minutes=20),
                        end_time=now + datetime.timedelta(minutes=40), title='Repeat'),
        SimpleNamespace(content=SimpleNamespace(path='https://www.youtube.com/watch?v=bbbbbbbbbbb'),
                        start_time=now + datetime.timedelta(minutes=40),
                        end_time=now + datetime.timedelta(minutes=75), title='Next'),
    ]

    class FakeSchedule(object):
        def query_liquid_blocks(self, name, start, end):
            assert name == 'Speedrun History'
            assert start < end
            return blocks

    class FakeCache(object):
        def refresh(self, path, required_seconds=0):
            prepared.append((path, required_seconds))

    monkeypatch.setattr(youtube_cache, 'StationManager',
                        lambda: SimpleNamespace(stations=[station, {'network_name': 'Local'}]))
    monkeypatch.setattr(youtube_cache, 'LiquidIO', lambda: FakeSchedule())
    youtube_cache.YouTubeCacheAgent(FakeCache()).run()

    assert [path for path, duration in prepared] == [
        WATCH_URL, 'https://www.youtube.com/watch?v=bbbbbbbbbbb'
    ]
    assert all(duration > 0 for path, duration in prepared)


def test_cache_rejects_links_without_expiry(tmp_path, monkeypatch):
    """
    Reject unbounded or unsupported link formats instead of persisting them
    """
    cache = youtube_cache.YouTubeStreamCache(str(tmp_path / 'test.db'))

    class FakeExtractor(object):
        def __init__(self, options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            return {'requested_formats': [
                {'vcodec': 'avc1', 'acodec': 'none', 'url': 'https://r1.googlevideo.com/path'},
                {'vcodec': 'none', 'acodec': 'mp4a', 'url': AUDIO_URL},
            ]}

    import yt_dlp
    monkeypatch.setattr(yt_dlp, 'YoutubeDL', FakeExtractor)
    with pytest.raises(ValueError, match='expiry'):
        cache._extract(WATCH_URL)


def test_cache_agent_includes_playlist_only_stations(monkeypatch):
    """
    Pre-resolve playlist-only programming using the existing cache agent
    """
    now = datetime.datetime.now()
    watch_url = 'https://www.youtube.com/watch?v=bbbbbbbbbbb'
    station = {
        'network_name': 'Playlist TV',
        'youtube_playlists': [{'url': 'https://www.youtube.com/playlist?list=PLMxPYcr2zEkWInMyvvxmN22gjrRR0x__u',
                               'tag': 'curated'}]
    }
    block = SimpleNamespace(
        content=SimpleNamespace(path=watch_url),
        start_time=now,
        end_time=now + datetime.timedelta(minutes=30),
        title='Playlist documentary'
    )
    refreshed = []

    class FakeSchedule(object):
        def query_liquid_blocks(self, name, start, end):
            assert name == 'Playlist TV'
            return [block]

    class FakeCache(object):
        def refresh(self, path, required_seconds=0):
            refreshed.append(path)

    monkeypatch.setattr(youtube_cache, 'StationManager',
                        lambda: SimpleNamespace(stations=[station]))
    monkeypatch.setattr(youtube_cache, 'LiquidIO', lambda: FakeSchedule())

    youtube_cache.YouTubeCacheAgent(FakeCache()).run()

    assert refreshed == [watch_url]
