#!/usr/bin/env python
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
Collect YouTube video metadata as ordinary station catalog entries and maintain schedule coverage.
"""
import re
import argparse
import datetime

from fs42.core import logger
from fs42.core.station_manager import StationManager
from fs42.tools.catalog import catalog_api
from fs42.tools.catalog.catalog_io import CatalogIO
from fs42.tools.catalog.catalog_entry import CatalogEntry
from fs42.tools.on_demand.youtube import VIDEO_ID
from fs42.tools.on_demand.youtube import YouTubeLibrary


_logger = logger.setup('fs42.tools.catalog.youtube_catalog')


DEFAULT_VIDEO_LIMIT = 150
DEFAULT_MIN_DURATION = 600
DEFAULT_SCHEDULE_DAYS = 7
EXCLUDED_TITLE_PATTERN = re.compile(r'\b(?:vod|livestream|full stream|stream archive)\b', re.I)


class YouTubeCatalogError(Exception):
    pass


class YouTubeCatalog(object):
    """
    Import eligible uploads from configured creators without replacing existing catalog IDs
    """

    def __init__(self, config, dry=False):
        """
        Initialize the YouTube catalog

        :param config: (dict) processed station configuration
        :param dry:    (bool) whether to skip changes to the catalog or schedule
        """
        self._config = config
        self._dry = dry
        self._check_args()

    def _check_args(self):
        """
        Check that the station has usable YouTube source definitions
        """
        sources = self._config.get('youtube_channels')
        if not isinstance(sources, list) or not sources:
            raise YouTubeCatalogError('The station must define youtube_channels')

        for source in sources:
            if not isinstance(source, dict) or not source.get('url') or not source.get('tag'):
                raise YouTubeCatalogError('Each YouTube source requires a url and a tag')

    def _get_entries(self, source, existing_paths, seen):
        """
        Collect new eligible videos from one creator

        :param source:         (dict) YouTube channel URL and scheduling tag
        :param existing_paths: (set) already-cataloged watch URLs
        :param seen:           (set) watch URLs selected during this refresh
        :return:               (list) new CatalogEntry instances
        """
        url = YouTubeLibrary.channel_url(source['url']) + '/videos'
        limit = int(self._config.get('youtube_video_limit', DEFAULT_VIDEO_LIMIT))
        minimum = int(self._config.get('youtube_min_duration', DEFAULT_MIN_DURATION))
        info = YouTubeLibrary._extract(url, limit=limit) or {}
        entries = []

        for video in info.get('entries') or []:
            if not video:
                continue

            video_id = video.get('id') or ''
            title = (video.get('title') or '').strip()
            try:
                duration = float(video.get('duration') or 0)
            except (TypeError, ValueError):
                continue

            if not VIDEO_ID.fullmatch(video_id) or not title or duration < minimum:
                continue
            if video.get('live_status') in ('is_live', 'is_upcoming', 'post_live'):
                continue
            if video.get('availability') in ('private', 'premium_only', 'subscriber_only'):
                continue
            if EXCLUDED_TITLE_PATTERN.search(title):
                continue

            path = 'https://www.youtube.com/watch?v={}'.format(video_id)
            if path in existing_paths or path in seen:
                continue

            seen.add(path)
            entry = CatalogEntry(path, duration, source['tag'])
            entry.title = title
            entries.append(entry)

        return entries

    def refresh(self):
        """
        Add newly discovered videos while retaining IDs used by saved programming

        :return: (int) number of new catalog entries
        """
        station = self._config['network_name']
        existing_paths = set(entry.path for entry in catalog_api.get_entries(self._config))
        seen = set()
        entries = []
        successful_sources = 0

        for source in self._config['youtube_channels']:
            try:
                new_entries = self._get_entries(source, existing_paths, seen)
                entries.extend(new_entries)
                successful_sources += 1
                _logger.info('YouTube source {0}: found {1} new videos'.format(
                    source['url'], len(new_entries)))
            except Exception as err:
                _logger.warning('Could not refresh YouTube source {0}: {1}'.format(source['url'], err))

        if not successful_sources and not existing_paths:
            msg = 'No YouTube sources could be loaded for {}'.format(station)
            raise YouTubeCatalogError(msg)

        if entries and not self._dry:
            # Insert only unseen videos; replacing old rows would invalidate stored schedule IDs
            CatalogIO().put_catalog_entries(station, entries)

        _logger.info('YouTube catalog {0}: {1} new videos ({2} source(s) refreshed)'.format(
            station, len(entries), successful_sources))
        return len(entries)

    def ensure_schedule(self, days=DEFAULT_SCHEDULE_DAYS):
        """
        Extend scheduled programming until the requested number of days is covered

        :param days: (int) number of future calendar days to cover
        """
        if self._dry:
            _logger.info('Dry run: would ensure {} days of programming'.format(days))
            return

        from fs42.tools.schedule import liquid_api
        from fs42.tools.schedule.liquid_schedule import LiquidSchedule

        target = datetime.datetime.now() + datetime.timedelta(days=days)
        schedule = LiquidSchedule(self._config)
        for i in range(days + 2):
            blocks = liquid_api.get_blocks(self._config)
            if blocks and blocks[-1].end_time >= target:
                return
            _logger.info('Extending YouTube schedule for {}'.format(self._config['network_name']))
            schedule.add_days(1)

        msg = 'Could not extend schedule through {}'.format(target)
        raise YouTubeCatalogError(msg)

    def run(self, days=0):
        """
        Refresh videos and optionally fill a rolling schedule
        """
        self.refresh()
        if days:
            self.ensure_schedule(days=days)


def main(argv=None):
    """
    Refresh all configured YouTube catalogs and optionally initialize scheduling
    """
    logger.configure(rich=True)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--days', type=int, default=0, help='Also ensure this many days of future programming')
    parser.add_argument('--dry', action='store_true', help='Inspect sources without modifying the database')
    args = parser.parse_args(argv)

    if args.days < 0 or args.days > 30:
        parser.error('--days must be between 0 and 30')

    errors = []
    for station in StationManager().stations:
        if not station.get('youtube_channels'):
            continue
        try:
            YouTubeCatalog(station, dry=args.dry).run(days=args.days)
        except Exception as err:
            msg = 'YouTube station {} failed: {}'.format(station['network_name'], err)
            _logger.error(msg)
            errors.append(msg)

    if errors:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
