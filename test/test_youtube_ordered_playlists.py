#!/usr/bin/env python
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
Verify ordered YouTube playlist persistence and integration with the standard scheduler.
"""
import logging
import datetime
from types import SimpleNamespace

import pytest

from fs42.tools.catalog import youtube_catalog
from fs42.tools.catalog.catalog_entry import CatalogEntry
from fs42.tools.sequence import sequence_io
from fs42.tools.sequence import sequence_api
from fs42.tools.sequence.sequence import NamedSequence
from fs42.tools.schedule.liquid_schedule import LiquidSchedule


PLAYLIST_URL = 'https://www.youtube.com/playlist?list=PLMxPYcr2zEkWInMyvvxmN22gjrRR0x__u'
ORDER_TAG = 'ordered_speedrun_series'


def get_url(video_id):
    """
    Build a canonical watch URL
    """
    return 'https://www.youtube.com/watch?v={}'.format(video_id)


def get_config():
    """
    Configure a distinct ordered playlist tag alongside ordinary channel sources
    """
    return {
        'network_name': 'Sequence Test',
        'youtube_channels': [{'url': 'https://www.youtube.com/@SummoningSalt', 'tag': 'summoning_salt'}],
        'youtube_playlists': [{'url': PLAYLIST_URL, 'tag': ORDER_TAG, 'play_in_order': True}]
    }


@pytest.fixture
def saved_sequences(monkeypatch, tmp_path):
    """
    Back the real native sequence API with an isolated SQLite database
    """
    path = str(tmp_path / 'sequences.db')
    monkeypatch.setattr(sequence_io, 'StationManager', lambda: SimpleNamespace(server_conf={'db_path': path}))
    return sequence_io.SequenceIO()


def test_ordered_sequence_preserves_playlist_order(saved_sequences):
    """
    Preserve YouTube playlist ordering while leaving normal episode sorting intact
    """
    paths = [get_url('bbbbbbbbbbb'), get_url('aaaaaaaaaaa'), get_url('ccccccccccc')]
    ordered = NamedSequence('Sequence Test', youtube_catalog.get_ordered_sequence_name(ORDER_TAG),
                            ORDER_TAG, 0, 1, 0, paths)
    regular = NamedSequence('Sequence Test', 'regular', 'episodes', 0, 1, 0, paths)

    saved_sequences.put_sequence('Sequence Test', ordered)
    restored = saved_sequences.get_sequence('Sequence Test', youtube_catalog.get_ordered_sequence_name(ORDER_TAG),
                                             ORDER_TAG)

    assert [entry.fpath for entry in restored.episodes] == paths
    assert [entry.fpath for entry in regular.episodes] == sorted(paths)


def test_playback_position_survives_refresh_and_reordering(saved_sequences):
    """
    Reuse native sequence positions and preserve the next item after reordering
    """
    config = get_config()
    catalog = youtube_catalog.YouTubeCatalog(config)
    source = config['youtube_playlists'][0]
    paths = [get_url('bbbbbbbbbbb'), get_url('aaaaaaaaaaa'), get_url('ccccccccccc')]
    catalog._sync_ordered_playlist(source, paths, set(paths))

    first = sequence_api.get_next_in_sequence(config, youtube_catalog.get_ordered_sequence_name(ORDER_TAG), ORDER_TAG)
    assert first.fpath == paths[0]

    # The second entry is the next item; after moving it to the end, it remains next.
    reordered = [paths[2], paths[0], paths[1]]
    catalog._sync_ordered_playlist(source, reordered, set(paths))
    second = sequence_api.get_next_in_sequence(config, youtube_catalog.get_ordered_sequence_name(ORDER_TAG), ORDER_TAG)
    third = sequence_api.get_next_in_sequence(config, youtube_catalog.get_ordered_sequence_name(ORDER_TAG), ORDER_TAG)
    wrapped = sequence_api.get_next_in_sequence(config, youtube_catalog.get_ordered_sequence_name(ORDER_TAG), ORDER_TAG)

    assert second.fpath == paths[1]
    assert third.fpath == reordered[0]
    assert wrapped.fpath == reordered[1]


def test_ordered_playlist_includes_videos_cataloged_under_channel_tag(monkeypatch, saved_sequences):
    """
    Sequence shared videos without duplicating existing catalog records
    """
    config = get_config()
    path_a = get_url('aaaaaaaaaaa')
    path_b = get_url('bbbbbbbbbbb')
    path_c = get_url('ccccccccccc')
    existing = CatalogEntry(path_a, 3600, 'summoning_salt')
    existing.title = 'Existing documentary'
    entries = [existing]
    written = []

    def get_info(url, limit):
        if '/videos' in url:
            return {'entries': [{'id': 'aaaaaaaaaaa', 'title': 'Existing documentary', 'duration': 3600}]}
        return {'entries': [
            {'id': 'bbbbbbbbbbb', 'title': 'Second documentary', 'duration': 3600},
            {'id': 'aaaaaaaaaaa', 'title': 'Existing documentary', 'duration': 3600},
            {'id': 'ccccccccccc', 'title': 'Third documentary', 'duration': 3600}
        ]}

    def save_entries(self, station, new_entries):
        written.extend(new_entries)
        entries.extend(new_entries)

    monkeypatch.setattr(youtube_catalog.YouTubeLibrary, '_extract', get_info)
    monkeypatch.setattr(youtube_catalog.catalog_api, 'get_entries', lambda config: entries)
    monkeypatch.setattr(youtube_catalog.CatalogIO, 'put_catalog_entries', save_entries)

    assert youtube_catalog.YouTubeCatalog(config).refresh() == 2
    assert [(entry.path, entry.tag) for entry in entries] == [
        (path_a, 'summoning_salt'),
        (path_b, ORDER_TAG),
        (path_c, ORDER_TAG)
    ]

    seq = saved_sequences.get_sequence('Sequence Test', youtube_catalog.get_ordered_sequence_name(ORDER_TAG), ORDER_TAG)
    assert [entry.fpath for entry in seq.episodes] == [path_b, path_a, path_c]


def test_scheduler_selects_next_ordered_playlist_video(saved_sequences):
    """
    Select consecutive playlist items when the playlist's tag is scheduled
    """
    config = get_config()
    paths = [get_url('bbbbbbbbbbb'), get_url('aaaaaaaaaaa')]
    youtube_catalog.YouTubeCatalog(config)._sync_ordered_playlist(config['youtube_playlists'][0],
                                                                   paths, set(paths))
    entries = {}
    for i, path in enumerate(paths):
        entry = CatalogEntry(path, 1200, ORDER_TAG)
        entry.title = 'Episode {}'.format(i + 1)
        entries[path] = entry

    class TestCatalog(object):
        def entry_by_fpath(self, path):
            return entries.get(path)

        def find_candidate(self, *args, **kwargs):
            pytest.fail('Ordered playlist must use the sequence engine')

    schedule = LiquidSchedule.__new__(LiquidSchedule)
    schedule.conf = dict(config, content_dir='catalog/speedruns', clip_shows={},
                         schedule_increment=0, break_strategy='end', commercial_free=True)
    schedule.catalog = TestCatalog()
    schedule._l = logging.getLogger('OrderedPlaylistTest')
    schedule._break_info = lambda *args, **kwargs: ({}, 'end', 0)

    now = datetime.datetime(2026, 12, 8, 10, 0)
    block_a, end_a = schedule._fill({'tags': ORDER_TAG}, ORDER_TAG, now)
    block_b, end_b = schedule._fill({'tags': ORDER_TAG}, ORDER_TAG, end_a)
    block_c, end_c = schedule._fill({'tags': ORDER_TAG}, ORDER_TAG, end_b)

    assert [block_a.content.path, block_b.content.path, block_c.content.path] == [
        paths[0], paths[1], paths[0]
    ]
    assert [block_a.title, block_b.title] == ['Episode 1', 'Episode 2']
    assert end_a - now == datetime.timedelta(minutes=20)
    assert end_c - end_b == datetime.timedelta(minutes=20)
    assert block_a.sequence_key['tag_path'] == ORDER_TAG


def test_ordered_tags_must_be_unique():
    """
    Prevent one scheduling tag from mixing ordered and unordered video selection
    """
    config = get_config()
    config['youtube_playlists'][0]['tag'] = 'summoning_salt'
    with pytest.raises(youtube_catalog.YouTubeCatalogError, match='unique'):
        youtube_catalog.YouTubeCatalog(config)

    config = get_config()
    config['youtube_playlists'].append({
        'url': PLAYLIST_URL, 'tag': ORDER_TAG, 'play_in_order': False
    })
    with pytest.raises(youtube_catalog.YouTubeCatalogError, match='unique'):
        youtube_catalog.YouTubeCatalog(config)


def test_invalid_ordered_flag_rejected():
    """
    Require explicit JSON booleans for the ordered-playlist setting
    """
    config = get_config()
    config['youtube_playlists'][0]['play_in_order'] = 'true'

    with pytest.raises(youtube_catalog.YouTubeCatalogError, match='play_in_order'):
        youtube_catalog.YouTubeCatalog(config)


def test_dry_run_does_not_write_sequence(monkeypatch, saved_sequences):
    """
    Inspect ordered playlist metadata without modifying catalog or sequence storage
    """
    config = get_config()
    monkeypatch.setattr(youtube_catalog.YouTubeLibrary, '_extract', lambda *args, **kwargs: {
        'entries': [{'id': 'aaaaaaaaaaa', 'title': 'Eligible documentary', 'duration': 3600}]
    })
    monkeypatch.setattr(youtube_catalog.catalog_api, 'get_entries', lambda conf: [])
    monkeypatch.setattr(youtube_catalog.CatalogIO, 'put_catalog_entries',
                        lambda *args: pytest.fail('Dry run must not save catalog entries'))

    assert youtube_catalog.YouTubeCatalog(config, dry=True).refresh() == 1
    assert saved_sequences.get_sequence('Sequence Test', youtube_catalog.get_ordered_sequence_name(ORDER_TAG),
                                         ORDER_TAG) is None


def test_empty_ordered_playlist_removes_stale_sequence(saved_sequences):
    """
    Stop scheduling removed playlist items after an explicit empty refresh
    """
    config = get_config()
    catalog = youtube_catalog.YouTubeCatalog(config)
    source = config['youtube_playlists'][0]
    paths = [get_url('aaaaaaaaaaa')]
    catalog._sync_ordered_playlist(source, paths, set(paths))
    assert saved_sequences.get_sequence('Sequence Test', youtube_catalog.get_ordered_sequence_name(ORDER_TAG), ORDER_TAG)

    catalog._sync_ordered_playlist(source, [], set(paths))

    assert saved_sequences.get_sequence('Sequence Test', youtube_catalog.get_ordered_sequence_name(ORDER_TAG),
                                         ORDER_TAG) is None


def test_nested_ordered_tags_use_independent_sequences(saved_sequences):
    """
    Keep parent and child tag sequences separate rather than rotating as a show group
    """
    config = get_config()
    config['youtube_channels'] = []
    config['youtube_playlists'] = [
        {'url': PLAYLIST_URL, 'tag': 'curated', 'play_in_order': True},
        {'url': PLAYLIST_URL, 'tag': 'curated/series', 'play_in_order': True}
    ]
    catalog = youtube_catalog.YouTubeCatalog(config)
    parent_path = get_url('aaaaaaaaaaa')
    child_path = get_url('bbbbbbbbbbb')

    catalog._sync_ordered_playlist(config['youtube_playlists'][0], [parent_path], {parent_path, child_path})
    catalog._sync_ordered_playlist(config['youtube_playlists'][1], [child_path], {parent_path, child_path})

    parent = sequence_api.get_next_in_sequence(config, youtube_catalog.get_ordered_sequence_name('curated'),
                                               'curated')
    child = sequence_api.get_next_in_sequence(config, youtube_catalog.get_ordered_sequence_name('curated/series'),
                                              'curated/series')

    assert parent.fpath == parent_path
    assert child.fpath == child_path
