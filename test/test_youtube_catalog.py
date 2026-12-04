#!/usr/bin/env python
# Copyright (c) 2026 FieldStation42 contributors. All rights reserved.
"""
Verify YouTube metadata filtering and non-destructive catalog updates.
"""
import os
import sys
import tempfile
import unittest

from types import ModuleType
from types import SimpleNamespace
from unittest.mock import patch

from fs42.catalog_io import CatalogIO
from fs42.catalog_entry import CatalogEntry
from fs42.youtube_catalog import YouTubeCatalog
from fs42.youtube_catalog import YouTubeCatalogError


VIDEO_ID = 'aBcDeFgHiJ1'
SECOND_ID = 'aBcDeFgHiJ2'
THIRD_ID = 'aBcDeFgHiJ3'


class FakeDownloader(object):
    def __init__(self, options):
        self._options = options

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, trace):
        return False

    def extract_info(self, url, download=False):
        if '/videos' in url:
            return {
                'entries': [
                    {'id': VIDEO_ID, 'title': 'World Record Progression', 'duration': 2400},
                    {'id': SECOND_ID, 'title': 'Live Stream', 'duration': 3600},
                    {'id': THIRD_ID, 'title': 'Speedrun Explained', 'duration': None},
                    {'id': 'not-an-id', 'title': 'Wrong ID', 'duration': 1400}
                ]
            }
        return {'duration': 1800}


class YouTubeCatalogTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            'network_name': 'Speedrun History',
            'youtube_channels': [
                {'tag': 'history', 'url': 'https://www.youtube.com/@Test'}
            ]
        }
        fake_module = ModuleType('yt_dlp')
        fake_module.YoutubeDL = FakeDownloader
        self._module_patch = patch.dict(sys.modules, {'yt_dlp': fake_module})
        self._module_patch.start()

    def tearDown(self):
        self._module_patch.stop()

    def test_collects_videos_and_skips_livestreams(self):
        catalog = YouTubeCatalog(self.config)
        results = catalog._get_channel_entries(self.config['youtube_channels'][0], {})
        self.assertEqual(2, len(results))
        self.assertEqual(['World Record Progression', 'Speedrun Explained'],
                         [entry.title for entry in results])
        self.assertEqual([2400, 1800], [entry.duration for entry in results])
        self.assertTrue(all(entry.path.startswith('https://www.youtube.com/watch?v=')
                            for entry in results))

    def test_retains_play_count_for_existing_video(self):
        previous = CatalogEntry('https://www.youtube.com/watch?v=' + VIDEO_ID, 2500, 'history',
                                count=14)
        catalog = YouTubeCatalog(self.config)
        results = catalog._get_channel_entries(self.config['youtube_channels'][0],
                                                {('history', previous.path): previous})
        self.assertEqual(14, results[0].count)

    def test_all_failed_sources_preserve_stored_catalog(self):
        existing = CatalogEntry('https://www.youtube.com/watch?v=' + VIDEO_ID, 2500, 'history')
        with patch('fs42.youtube_catalog.CatalogAPI.get_entries', return_value=[existing]):
            with patch.object(YouTubeCatalog, '_get_channel_entries', side_effect=RuntimeError('offline')):
                results = YouTubeCatalog(self.config).refresh()
        self.assertEqual([existing], results)

    def test_no_catalog_and_no_sources_raises(self):
        with patch('fs42.youtube_catalog.CatalogAPI.get_entries', return_value=[]):
            with patch.object(YouTubeCatalog, '_get_channel_entries', side_effect=RuntimeError('offline')):
                with self.assertRaises(YouTubeCatalogError):
                    YouTubeCatalog(self.config).refresh()

    def test_upsert_preserves_database_id_and_play_count(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = os.path.join(directory, 'catalog.sqlite')
            manager = SimpleNamespace(server_conf={'db_path': db_path})
            with patch('fs42.catalog_io.StationManager', return_value=manager):
                catalog = CatalogIO()
                entry = CatalogEntry('https://www.youtube.com/watch?v=' + VIDEO_ID,
                                     1200, 'history', count=9)
                entry.title = 'Old title'
                entry.realpath = entry.path
                catalog.upsert_catalog_entries('Speedrun History', [entry])
                original = catalog.get_catalog_entries('Speedrun History')[0]

                updated = CatalogEntry(entry.path, 1300, 'history', count=0)
                updated.title = 'New title'
                updated.realpath = updated.path
                catalog.upsert_catalog_entries('Speedrun History', [updated])
                after = catalog.get_catalog_entries('Speedrun History')[0]

                self.assertEqual(original.dbid, after.dbid)
                self.assertEqual(9, after.count)
                self.assertEqual('New title', after.title)
                self.assertEqual(1300, after.duration)


if __name__ == '__main__':
    unittest.main()
