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


def test_playlist_only_station_imports_playlist_videos(monkeypatch):
    """
    Import a public playlist into a station without channel sources
    """
    calls = []
    writes = []
    config = {
        'network_name': 'Playlist TV',
        'youtube_playlists': [
            {'url': 'https://www.youtube.com/playlist?list=PLMxPYcr2zEkWInMyvvxmN22gjrRR0x__u',
             'tag': 'speedrun_documentaries'}
        ],
        'youtube_playlist_video_limit': 37
    }

    def get_info(url, limit):
        calls.append((url, limit))
        return {'entries': [make_video('bbbbbbbbbbb', title='History of Speedrunning')]}

    monkeypatch.setattr(youtube_catalog.catalog_api, 'get_entries', lambda conf: [])
    monkeypatch.setattr(youtube_catalog.YouTubeLibrary, '_extract', get_info)
    monkeypatch.setattr(youtube_catalog.CatalogIO, 'put_catalog_entries',
                        lambda self, station, entries: writes.append((station, entries)))

    assert youtube_catalog.YouTubeCatalog(config).refresh() == 1
    assert calls == [('https://www.youtube.com/playlist?list=PLMxPYcr2zEkWInMyvvxmN22gjrRR0x__u', 37)]
    assert writes[0][0] == 'Playlist TV'
    assert writes[0][1][0].tag == 'speedrun_documentaries'
    assert writes[0][1][0].title == 'History of Speedrunning'


def test_channel_and_playlist_videos_share_catalog_without_duplicates(monkeypatch):
    """
    Mix source types and retain the first source tag when they share a video
    """
    paths = []
    writes = []
    config = make_config()
    config['youtube_playlists'] = [
        {'url': 'https://www.youtube.com/playlist?list=PLMxPYcr2zEkWInMyvvxmN22gjrRR0x__u',
         'tag': 'curated'}
    ]
    existing_path = 'https://www.youtube.com/watch?v=aaaaaaaaaaa'
    existing = type('ExistingEntry', (object,), {'path': existing_path})()

    def get_info(url, limit):
        paths.append(url)
        if '/playlist?' in url:
            return {'entries': [
                make_video('ccccccccccc', title='Playlist exclusive'),
                make_video('bbbbbbbbbbb', title='Channel duplicate'),
                make_video('aaaaaaaaaaa', title='Already cataloged')
            ]}
        return {'entries': [
            make_video('aaaaaaaaaaa', title='Already cataloged'),
            make_video('bbbbbbbbbbb', title='Channel documentary')
        ]}

    monkeypatch.setattr(youtube_catalog.catalog_api, 'get_entries', lambda conf: [existing])
    monkeypatch.setattr(youtube_catalog.YouTubeLibrary, '_extract', get_info)
    monkeypatch.setattr(youtube_catalog.CatalogIO, 'put_catalog_entries',
                        lambda self, station, entries: writes.append(entries))

    assert youtube_catalog.YouTubeCatalog(config).refresh() == 2
    assert paths == [
        'https://www.youtube.com/@SummoningSalt/videos',
        'https://www.youtube.com/playlist?list=PLMxPYcr2zEkWInMyvvxmN22gjrRR0x__u'
    ]
    assert [(entry.path, entry.tag) for entry in writes[0]] == [
        ('https://www.youtube.com/watch?v=bbbbbbbbbbb', 'summoning_salt'),
        ('https://www.youtube.com/watch?v=ccccccccccc', 'curated')
    ]


def test_playlist_failure_does_not_block_other_sources(monkeypatch):
    """
    Continue importing valid sources when one playlist is unavailable
    """
    config = make_config()
    config['youtube_playlists'] = [
        {'url': 'https://www.youtube.com/playlist?list=PLMxPYcr2zEkWInMyvvxmN22gjrRR0x__u',
         'tag': 'curated'}
    ]
    writes = []

    def get_info(url, limit):
        if '/playlist?' in url:
            raise ValueError('Playlist is unavailable')
        return {'entries': [make_video('bbbbbbbbbbb')]}

    monkeypatch.setattr(youtube_catalog.catalog_api, 'get_entries', lambda conf: [])
    monkeypatch.setattr(youtube_catalog.YouTubeLibrary, '_extract', get_info)
    monkeypatch.setattr(youtube_catalog.CatalogIO, 'put_catalog_entries',
                        lambda self, station, entries: writes.append(entries))

    assert youtube_catalog.YouTubeCatalog(config).refresh() == 1
    assert len(writes[0]) == 1
    assert writes[0][0].tag == 'summoning_salt'


def test_playlist_sources_require_valid_configuration():
    """
    Reject missing, malformed, or incomplete playlist sources
    """
    invalid = [
        {'network_name': 'Missing Sources', 'youtube_channels': [], 'youtube_playlists': []},
        {'network_name': 'Wrong Type', 'youtube_playlists': 'playlist'},
        {'network_name': 'Missing Tag', 'youtube_playlists': [{'url': 'playlist'}]},
        {'network_name': 'Blank Tag', 'youtube_playlists': [{'url': 'playlist', 'tag': ' '}]}
    ]
    for config in invalid:
        with pytest.raises(youtube_catalog.YouTubeCatalogError):
            youtube_catalog.YouTubeCatalog(config)


def test_playlist_only_station_is_found_by_refresh_command(monkeypatch):
    """
    Run the existing refresh CLI for a station containing playlists alone
    """
    called = []
    playlist_station = {
        'network_name': 'Playlist TV',
        'youtube_playlists': [{'url': 'https://www.youtube.com/playlist?list=PLMxPYcr2zEkWInMyvvxmN22gjrRR0x__u',
                               'tag': 'curated'}]
    }
    monkeypatch.setattr(youtube_catalog, 'StationManager',
                        lambda: type('Manager', (object,), {'stations': [playlist_station]})())
    monkeypatch.setattr(youtube_catalog.YouTubeCatalog, 'run',
                        lambda self, days=0: called.append((self._config['network_name'], self._dry, days)))

    youtube_catalog.main(['--dry'])

    assert called == [('Playlist TV', True, 0)]
