#!/usr/bin/env python
# Copyright (c) 2026 FieldStation42 contributors. All rights reserved.
"""
Refresh YouTube catalogs and extend their FS42 broadcast schedules.
"""
import argparse
import datetime
import logging
import sys

from fs42.catalog import ShowCatalog
from fs42.liquid_schedule import LiquidSchedule
from fs42.station_manager import StationManager


class YouTubeUpdateError(Exception):
    pass


class YouTubeUpdate(object):
    def __init__(self, days=7, station_name=None, dry=False):
        """
        Initialize the YouTube schedule updater

        :param days:         (int)  number of days to schedule ahead
        :param station_name: (str)  optional station name to update
        :param dry:          (bool) whether to skip changes
        """
        self._days = days
        self._station_name = station_name
        self._dry = dry
        self._l = logging.getLogger('YouTubeUpdate')
        self._check_args()

    def _check_args(self):
        """
        Validate the update arguments
        """
        if self._days < 1 or self._days > 30:
            raise YouTubeUpdateError('Schedule coverage must be between 1 and 30 days')

    def _update_station(self, station):
        """
        Refresh one source catalog and extend its broadcast schedule
        """
        name = station['network_name']
        self._l.info('Refreshing YouTube catalog for {}'.format(name))

        if self._dry:
            from fs42.youtube_catalog import YouTubeCatalog

            entries = YouTubeCatalog(station, dry=True).refresh()
            self._l.info('Would refresh {} entries for {}'.format(len(entries), name))
            return

        # Use the existing FS42 catalog builder for catalog maintenance
        ShowCatalog(station, rebuild_catalog=True)

        # Use the existing schedule builder for continuous playback and guide listings
        schedule = LiquidSchedule(station)
        target = datetime.datetime.now() + datetime.timedelta(days=self._days)
        while schedule._end_time() is None or schedule._end_time() < target:
            previous_end = schedule._end_time()
            schedule.add_days(1)
            if schedule._end_time() == previous_end:
                raise YouTubeUpdateError('Schedule failed to advance for {}'.format(name))

        self._l.info('Scheduled {} through {}'.format(name, schedule._end_time()))

    def run(self):
        """
        Refresh the configured YouTube stations

        :return: (int) number of stations successfully updated
        """
        stations = StationManager().stations
        successes = 0
        attempted = 0

        for station in stations:
            if not station.get('youtube_channels'):
                continue
            if self._station_name and station['network_name'] != self._station_name:
                continue

            attempted += 1
            try:
                self._update_station(station)
                successes += 1
            except Exception as err:
                self._l.exception('Failed to update {}: {}'.format(station['network_name'], err))

        if attempted and successes != attempted:
            raise YouTubeUpdateError('Updated {} of {} YouTube stations'.format(successes, attempted))

        return successes


def main():
    """
    Refresh YouTube programming from a command-line invocation
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--station', help='Update only the named FS42 station')
    parser.add_argument('--days', type=int, default=7, help='Days of future programming to maintain')
    parser.add_argument('--dry', action='store_true', help='Inspect updates without writing the database')
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)
    try:
        updated = YouTubeUpdate(args.days, args.station, args.dry).run()
        logging.getLogger('YouTubeUpdate').info('Updated {} station(s)'.format(updated))
    except YouTubeUpdateError as err:
        logging.getLogger('YouTubeUpdate').error('Update failed: {}'.format(err))
        return 1

    return 0


if __name__ == '__main__':
    sys.exit(main())
