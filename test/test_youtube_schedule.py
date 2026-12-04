#!/usr/bin/env python
# Copyright (c) 2026 FieldStation42 contributors. All rights reserved.
"""
Verify YouTube catalog entries work with the standard FS42 schedule engine.
"""
import datetime
import json
import os
import tempfile
import unittest

from fs42.station_manager import StationManager
from fs42.station_io import StationIO
from fs42.slot_reader import SlotReader
from fs42.catalog_entry import CatalogEntry
from fs42.catalog_api import CatalogAPI
from fs42.liquid_schedule import LiquidSchedule
from fs42.liquid_manager import LiquidManager


class YouTubeScheduleTests(unittest.TestCase):
    def test_schedule_and_join_in_progress_documentary(self):
        with tempfile.TemporaryDirectory() as directory:
            station_path = os.path.join('confs', 'examples', 'speedrun_history.json')
            with open(station_path) as f_in:
                station = StationIO()._process_single_config(json.load(f_in), station_path)
            station = SlotReader.smooth_tags(station)

            manager = StationManager()
            original_db = manager.server_conf['db_path']
            original_stations = manager.stations
            original_names = manager._name_index

            try:
                manager.server_conf['db_path'] = os.path.join(directory, 'fs42.sqlite')
                manager.stations = [station]
                manager._name_index = {station['network_name']: station}

                entries = []
                for i, channel in enumerate(station['youtube_channels']):
                    entry = CatalogEntry('https://www.youtube.com/watch?v=aBcDeFgHiJ{}'.format(i),
                                         1800, channel['tag'])
                    entry.title = '{} World Record History'.format(channel['tag'])
                    entry.realpath = entry.path
                    entries.append(entry)

                CatalogAPI.upsert_entries(station, entries)
                schedule = LiquidSchedule(station)
                schedule.add_days(1)

                blocks = schedule._blocks
                self.assertTrue(len(blocks) > 10)
                self.assertTrue(all(block.title.endswith('World Record History') for block in blocks))

                liquid = LiquidManager()
                liquid.reload_schedules()
                start = blocks[0].start_time
                point = liquid.get_play_point(station['network_name'],
                                              start + datetime.timedelta(minutes=10))
                self.assertEqual(600, point.offset)
                self.assertEqual(1, len(point.plan))
                self.assertTrue(point.plan[0].path.startswith('https://www.youtube.com/watch?v='))
                self.assertEqual(1800, point.plan[0].duration)

                first_entry = CatalogAPI.get_entries(station)[0]
                old_id = first_entry.dbid
                newer = CatalogEntry(first_entry.path, 1900, first_entry.tag)
                newer.title = first_entry.title
                newer.realpath = newer.path
                CatalogAPI.upsert_entries(station, [newer])

                # Stored liquid block content IDs must survive metadata refreshes
                liquid.reload_schedules()
                self.assertEqual(old_id, CatalogAPI.get_by_path(station, first_entry.path).dbid)
                self.assertTrue(liquid.get_programming_block(station['network_name'], start))
            finally:
                manager.server_conf['db_path'] = original_db
                manager.stations = original_stations
                manager._name_index = original_names


if __name__ == '__main__':
    unittest.main()
