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
DEFAULT_PLAYLIST_VIDEO_LIMIT = 500
ORDERED_PLAYLIST_SEQUENCE = 'youtube_playlist:'
DEFAULT_MIN_DURATION = 600
DEFAULT_SCHEDULE_DAYS = 7
EXCLUDED_TITLE_PATTERN = re.compile(r'\b(?:vod|livestream|full stream|stream archive)\b', re.I)


class YouTubeCatalogError(Exception):
    pass


def get_ordered_sequence_name(tag):
    """
    Give each ordered playlist its own sequence name, even when tags are nested
    """
    return '{}{}'.format(ORDERED_PLAYLIST_SEQUENCE, tag)


class YouTubeCatalog(object):
    """
    Import eligible videos from YouTube channels and playlists without replacing existing catalog IDs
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
        channels = self._config.get('youtube_channels', [])
        playlists = self._config.get('youtube_playlists', [])

        if not isinstance(channels, list) or not isinstance(playlists, list):
            raise YouTubeCatalogError('YouTube channels and playlists must be lists')
        if not channels and not playlists:
            raise YouTubeCatalogError('The station must define youtube_channels or youtube_playlists')

        tags = {}
        for source_type, sources in (('channel', channels), ('playlist', playlists)):
            for source in sources:
                if (not isinstance(source, dict)
                        or not isinstance(source.get('url'), str) or not source['url'].strip()
                        or not isinstance(source.get('tag'), str) or not source['tag'].strip()):
                    msg = 'Each YouTube {} requires a url and a tag'.format(source_type)
                    raise YouTubeCatalogError(msg)

                if source_type == 'playlist':
                    if not isinstance(source.get('play_in_order', False), bool):
                        raise YouTubeCatalogError('play_in_order must be true or false')
                    try:
                        YouTubeLibrary.playlist_url(source['url'])
                    except ValueError as err:
                        raise YouTubeCatalogError(str(err)) from err

                tag = source['tag']
                if source_type == 'playlist' and source.get('play_in_order'):
                    if tag in tags:
                        msg = 'Ordered YouTube playlist tag {} must be unique'.format(tag)
                        raise YouTubeCatalogError(msg)
                if tag in tags and tags[tag]:
                    msg = 'Ordered YouTube playlist tag {} must be unique'.format(tag)
                    raise YouTubeCatalogError(msg)
                tags[tag] = source_type == 'playlist' and source.get('play_in_order', False)

    def _get_sources(self):
        """
        Yield configured channels before playlists to preserve existing catalog tags
        """
        for source in self._config.get('youtube_channels', []):
            yield 'channel', source
        for source in self._config.get('youtube_playlists', []):
            yield 'playlist', source

    def _get_entries(self, source, existing_paths, seen, source_type='channel', ordered_paths=None):
        """
        Collect new eligible videos from a channel or playlist

        :param source:         (dict) YouTube URL and scheduling tag
        :param existing_paths: (set) already-cataloged watch URLs
        :param seen:           (set) watch URLs selected during this refresh
        :param source_type:    (str) whether the source is a channel or playlist
        :param ordered_paths:  (list) optional collection of eligible playlist URLs in source order
        :return:               (list) new CatalogEntry instances
        """
        if source_type == 'playlist':
            url = YouTubeLibrary.playlist_url(source['url'])
            limit = int(self._config.get('youtube_playlist_video_limit', DEFAULT_PLAYLIST_VIDEO_LIMIT))
        else:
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
            if ordered_paths is not None and path not in ordered_paths:
                ordered_paths.append(path)

            if path in existing_paths or path in seen:
                continue

            seen.add(path)
            entry = CatalogEntry(path, duration, source['tag'])
            entry.title = title
            entries.append(entry)

        return entries

    def _sync_ordered_playlist(self, source, ordered_paths, catalog_paths):
        """
        Keep an ordered playlist's native episode sequence in sync with its current video list

        :param source:        (dict) ordered playlist configuration
        :param ordered_paths: (list) eligible watch URLs in playlist order
        :param catalog_paths: (set) known catalog URLs, including newly imported entries
        """
        from fs42.tools.sequence.sequence import NamedSequence
        from fs42.tools.sequence.sequence_io import SequenceIO

        station = self._config['network_name']
        tag = source['tag']
        seq_name = get_ordered_sequence_name(tag)
        paths = [path for path in ordered_paths if path in catalog_paths]
        sequences = SequenceIO()
        existing = sequences.get_sequence(station, seq_name, tag)

        if not paths:
            if existing:
                sequences.delete_sequence(station, seq_name, tag)
            _logger.warning('Ordered YouTube playlist {0} contains no eligible catalog entries'.format(tag))
            return

        previous = [entry.fpath for entry in existing.episodes] if existing else []
        if previous == paths:
            return

        next_index = 0
        if existing:
            # Preserve the next video across edits and playlist reordering
            if existing.current_index < len(previous):
                next_path = previous[existing.current_index]
                if next_path in paths:
                    next_index = paths.index(next_path)
                else:
                    next_index = min(existing.current_index, len(paths) - 1)
            else:
                next_index = min(existing.current_index, len(paths))

        sequence = NamedSequence(station, seq_name, tag, 0, 1, next_index,
                                 paths, initialized=bool(existing))
        sequences.put_sequence(station, sequence)
        _logger.info('Updated ordered YouTube playlist {0}: {1} videos, next index {2}'.format(
            tag, len(paths), sequence.current_index))

    def refresh(self):
        """
        Add newly discovered videos while retaining IDs used by saved programming

        :return: (int) number of new catalog entries
        """
        station = self._config['network_name']
        existing_paths = set(entry.path for entry in catalog_api.get_entries(self._config))
        seen = set()
        entries = []
        ordered_playlists = []
        successful_sources = 0

        for source_type, source in self._get_sources():
            ordered_paths = [] if source_type == 'playlist' and source.get('play_in_order') else None
            try:
                new_entries = self._get_entries(source, existing_paths, seen, source_type=source_type,
                                                ordered_paths=ordered_paths)
                entries.extend(new_entries)
                successful_sources += 1
                if ordered_paths is not None:
                    ordered_playlists.append((source, ordered_paths))
                _logger.info('YouTube {0} {1}: found {2} new videos'.format(
                    source_type, source['url'], len(new_entries)))
            except Exception as err:
                _logger.warning('Could not refresh YouTube {0} {1}: {2}'.format(
                    source_type, source['url'], err))

        if not successful_sources and not existing_paths:
            msg = 'No YouTube sources could be loaded for {}'.format(station)
            raise YouTubeCatalogError(msg)

        if entries and not self._dry:
            # Insert only unseen videos; replacing old rows would invalidate stored schedule IDs
            CatalogIO().put_catalog_entries(station, entries)

        if ordered_playlists and not self._dry:
            catalog_paths = set(entry.path for entry in catalog_api.get_entries(self._config))
            for source, paths in ordered_playlists:
                self._sync_ordered_playlist(source, paths, catalog_paths)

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
        if not station.get('youtube_channels') and not station.get('youtube_playlists'):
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
