#!/usr/bin/env python
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
Check YouTube catalog filtering, insertion, and preservation of scheduled media IDs.
"""
import pytest

from fs42.tools.catalog import youtube_catalog


def make_config():
    """
    Build a minimal configured YouTube station
    """
    return {
        'network_name': 'Speedrun History',
        'youtube_channels': [
            {'url': 'https://www.youtube.com/@SummoningSalt', 'tag': 'summoning_salt'}
        ]
    }


def make_video(video_id, title='Record History', duration=3600, **kwargs):
    """
    Build a flat-playlist entry for catalog testing
    """
    entry = {'id': video_id, 'title': title, 'duration': duration}
    entry.update(kwargs)
    return entry


def test_refresh_preserves_existing_catalog_ids(monkeypatch):
    """
    Insert only new videos without replacing previously scheduled catalog entries
    """
    old_path = 'https://www.youtube.com/watch?v=aaaaaaaaaaa'
    existing = type('ExistingEntry', (object,), {'path': old_path})()
    writes = []

    monkeypatch.setattr(youtube_catalog.catalog_api, 'get_entries', lambda config: [existing])
    monkeypatch.setattr(youtube_catalog.YouTubeLibrary, '_extract', lambda *args, **kwargs: {
        'entries': [
            make_video('aaaaaaaaaaa'),
            make_video('bbbbbbbbbbb', title='New Record'),
            make_video('bbbbbbbbbbb', title='Duplicate'),
            make_video('ccccccccccc', duration=35),
            make_video('ddddddddddd', live_status='is_live'),
            make_video('eeeeeeeeeee', title='Livestream Archive'),
            make_video('fffffffffff', duration=None)
        ]
    })
    monkeypatch.setattr(youtube_catalog.CatalogIO, 'put_catalog_entries',
                        lambda self, station, entries: writes.append((station, entries)))

    count = youtube_catalog.YouTubeCatalog(make_config()).refresh()

    assert count == 1
    assert len(writes) == 1
    assert writes[0][0] == 'Speedrun History'
    assert writes[0][1][0].path == 'https://www.youtube.com/watch?v=bbbbbbbbbbb'
    assert writes[0][1][0].title == 'New Record'
    assert writes[0][1][0].tag == 'summoning_salt'


def test_dry_run_never_writes_catalog(monkeypatch):
    """
    Report eligible videos without modifying persisted catalog entries
    """
    monkeypatch.setattr(youtube_catalog.catalog_api, 'get_entries', lambda config: [])
    monkeypatch.setattr(youtube_catalog.YouTubeLibrary, '_extract', lambda *args, **kwargs: {
        'entries': [make_video('bbbbbbbbbbb')]
    })
    monkeypatch.setattr(youtube_catalog.CatalogIO, 'put_catalog_entries',
                        lambda *args: pytest.fail('Dry run must not write the catalog'))

    assert youtube_catalog.YouTubeCatalog(make_config(), dry=True).refresh() == 1


def test_unavailable_source_keeps_existing_catalog(monkeypatch):
    """
    Continue when remote metadata fails but usable stored entries already exist
    """
    existing = type('ExistingEntry', (object,), {'path': 'https://www.youtube.com/watch?v=aaaaaaaaaaa'})()
    monkeypatch.setattr(youtube_catalog.catalog_api, 'get_entries', lambda config: [existing])

    def fail_extract(*args, **kwargs):
        raise youtube_catalog.YouTubeCatalogError('Offline')

    monkeypatch.setattr(youtube_catalog.YouTubeLibrary, '_extract', fail_extract)

    assert youtube_catalog.YouTubeCatalog(make_config()).refresh() == 0


def test_missing_sources_rejected():
    """
    Require at least one valid configured creator
    """
    with pytest.raises(youtube_catalog.YouTubeCatalogError):
        youtube_catalog.YouTubeCatalog({'network_name': 'Speedrun History'})
