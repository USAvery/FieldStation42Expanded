#!/usr/bin/env python
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
Test that original YouTube program titles survive catalog and schedule restoration.
"""
import json
import datetime

from fs42.tools.catalog.catalog_entry import CatalogEntry
from fs42.tools.catalog.catalog_entry import from_db_row
from fs42.tools.schedule import liquid_io


WATCH_URL = 'https://www.youtube.com/watch?v=_4iuMoJVChg'
VIDEO_TITLE = 'Minecraft: The Human Limit'


def test_catalog_entry_preserves_stored_title():
    """
    Restore the title from the database instead of deriving it from a watch URL
    """
    row = (229, 'Speedrun History', WATCH_URL, VIDEO_TITLE, 4422, 'summoning_salt',
           0, None, None, None, None, 'feature', 'video')

    entry = from_db_row(row)

    assert entry.title == VIDEO_TITLE
    assert entry.path == WATCH_URL


def test_catalog_entry_preserves_local_media_title():
    """
    Preserve custom titles for local media as well as YouTube catalog entries
    """
    row = (15, 'Movies', 'catalog/movies/movie_file.mp4', 'Original Movie Title',
           5400, 'movies', 1, None, None, None, None, 'feature', 'video')

    assert from_db_row(row).title == 'Original Movie Title'


def test_existing_youtube_schedule_uses_catalog_title(monkeypatch):
    """
    Correct old saved schedules without changing their timestamps or playback plans
    """
    entry = CatalogEntry(WATCH_URL, 4422, 'summoning_salt')
    entry.dbid = 229
    entry.title = VIDEO_TITLE

    class FakeStationManager(object):
        def __init__(self):
            self.server_conf = {'normalize_titles': True}

    monkeypatch.setattr(liquid_io, 'StationManager', FakeStationManager)

    start = datetime.datetime(2026, 12, 7, 0, 0)
    end = start + datetime.timedelta(seconds=4422)
    plan = [{
        'path': WATCH_URL,
        'skip': 0,
        'duration': 4422,
        'is_stream': True,
        'content_type': 'feature',
        'media_type': 'video',
    }]
    row = (1, 'Speedrun History', 'LiquidBlock', start.isoformat(), end.isoformat(),
           'end', 'watch?v=_4iuMoJVChg', None, None, '229', json.dumps(plan))

    block = liquid_io._build_block_from_row(row, {229: entry})

    assert block.title == VIDEO_TITLE
    assert block.start_time == start
    assert block.end_time == end
    assert block.plan[0].path == WATCH_URL
    assert block.plan[0].is_stream


def test_local_schedule_keeps_title_normalization(monkeypatch):
    """
    Continue normal filename-based formatting for non-YouTube programs
    """
    entry = CatalogEntry('catalog/movies/movie_file.mp4', 5400, 'movies')
    entry.dbid = 15

    class FakeStationManager(object):
        def __init__(self):
            self.server_conf = {'normalize_titles': True}

    monkeypatch.setattr(liquid_io, 'StationManager', FakeStationManager)

    start = datetime.datetime(2026, 12, 7, 0, 0)
    end = start + datetime.timedelta(seconds=5400)
    row = (2, 'Movies', 'LiquidBlock', start.isoformat(), end.isoformat(),
           'end', 'my_movie_title', None, None, '15', '[]')

    block = liquid_io._build_block_from_row(row, {15: entry})

    assert block.title == 'My Movie Title'
