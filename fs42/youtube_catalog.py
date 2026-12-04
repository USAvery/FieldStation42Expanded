#!/usr/bin/env python
# Copyright (c) 2026 FieldStation42 contributors. All rights reserved.
"""
Populate an FS42 catalog from selected YouTube channels.
"""
import logging
import re

from fs42.catalog_api import CatalogAPI
from fs42.catalog_entry import CatalogEntry


YOUTUBE_ID_PATTERN = re.compile(r'^[A-Za-z0-9_-]{11}$')
YOUTUBE_VIDEO_URL = 'https://www.youtube.com/watch?v={}'
DEFAULT_EXCLUDED_TITLES = ['#shorts', 'livestream', 'live stream']
DEFAULT_MIN_DURATION = 600
DEFAULT_MAX_VIDEOS = 150
DEFAULT_DURATION_PROBES = 15


class YouTubeCatalogError(Exception):
    pass


class YouTubeCatalog(object):
    def __init__(self, config, dry=False):
        """
        Initialize the YouTube catalog provider

        :param config: (dict) station configuration
        :param dry:    (bool) whether to skip database changes
        """
        self._config = config
        self._dry = dry
        self._l = logging.getLogger('YouTubeCatalog')
        self._entries = []
        self._check_args()

    def _check_args(self):
        """
        Validate the YouTube source configuration
        """
        channels = self._config.get('youtube_channels')
        if not isinstance(channels, list) or not channels:
            raise YouTubeCatalogError('Must configure at least one YouTube channel')

        for channel in channels:
            if not isinstance(channel, dict) or not channel.get('url') or not channel.get('tag'):
                raise YouTubeCatalogError('Each YouTube channel requires a url and tag')

    def _get_options(self, flat=True):
        """
        Get the yt-dlp extraction settings
        """
        options = {
            'quiet': True,
            'no_warnings': True,
            'skip_download': True,
            'ignoreerrors': True,
            'socket_timeout': 20,
            'retries': 2
        }
        if flat:
            options['extract_flat'] = 'in_playlist'
            options['playlistend'] = self._config.get('youtube_max_videos', DEFAULT_MAX_VIDEOS)

        cookie_file = self._config.get('youtube_cookies_file')
        if cookie_file:
            options['cookiefile'] = cookie_file

        return options

    def _get_duration(self, video_id, video, previous, downloader, probes_left):
        """
        Get a video duration, using stored metadata before making extra requests
        """
        duration = video.get('duration')
        if duration:
            return duration, probes_left

        if previous and previous.duration:
            return previous.duration, probes_left

        if probes_left <= 0:
            return None, probes_left

        try:
            full = downloader.extract_info(YOUTUBE_VIDEO_URL.format(video_id), download=False)
            return (full or {}).get('duration'), probes_left - 1
        except Exception as err:
            self._l.warning('Could not probe video {}: {}'.format(video_id, err))
            return None, probes_left - 1

    def _get_channel_entries(self, channel, existing):
        """
        Extract an upload catalog for one YouTube channel
        """
        try:
            from yt_dlp import YoutubeDL
        except ImportError:
            raise YouTubeCatalogError('yt-dlp is required for YouTube catalog updates')

        url = channel['url'].rstrip('/')
        if not url.endswith('/videos'):
            url += '/videos'

        with YoutubeDL(self._get_options(flat=True)) as downloader:
            result = downloader.extract_info(url, download=False)

        if not result or not isinstance(result.get('entries'), (list, tuple)):
            raise YouTubeCatalogError('No upload listing returned for {}'.format(url))

        minimum = int(self._config.get('youtube_min_duration', DEFAULT_MIN_DURATION))
        exclude = self._config.get('youtube_exclude_titles', DEFAULT_EXCLUDED_TITLES)
        probes_left = int(self._config.get('youtube_duration_probes', DEFAULT_DURATION_PROBES))
        results = []
        seen = set()

        with YoutubeDL(self._get_options(flat=False)) as downloader:
            for video in result['entries']:
                if not isinstance(video, dict):
                    continue

                video_id = video.get('id')
                if not isinstance(video_id, str) or not YOUTUBE_ID_PATTERN.match(video_id):
                    continue
                if video_id in seen:
                    continue
                seen.add(video_id)

                if video.get('live_status') in ('is_live', 'is_upcoming', 'post_live', 'was_live'):
                    continue
                if video.get('availability') in ('private', 'premium_only', 'subscriber_only'):
                    continue

                path = YOUTUBE_VIDEO_URL.format(video_id)
                previous = existing.get((channel['tag'], path))
                title = video.get('title') or (previous.title if previous else video_id)
                if any(term.lower() in title.lower() for term in exclude):
                    continue

                duration, probes_left = self._get_duration(video_id, video, previous,
                                                           downloader, probes_left)
                try:
                    duration = float(duration)
                except (ValueError, TypeError):
                    continue
                if duration < minimum:
                    continue

                entry = CatalogEntry(path, duration, channel['tag'], count=previous.count if previous else 0)
                entry.title = title
                entry.realpath = path
                results.append(entry)

        return results

    def refresh(self):
        """
        Refresh available YouTube videos without invalidating scheduled catalog IDs

        :return: (list) updated catalog entries
        """
        existing_entries = CatalogAPI.get_entries(self._config)
        existing = {(entry.tag, entry.path): entry for entry in existing_entries}
        collected = []
        successful = 0

        # Refresh each source independently so a temporary failure retains older entries
        for channel in self._config['youtube_channels']:
            try:
                new_entries = self._get_channel_entries(channel, existing)
                if not new_entries:
                    self._l.warning('No eligible videos returned for {}'.format(channel['url']))
                    continue
                collected.extend(new_entries)
                successful += 1
                self._l.info('Found {} eligible videos for {}'.format(len(new_entries), channel['tag']))
            except Exception as err:
                self._l.warning('Failed to refresh {}: {}'.format(channel['url'], err))

        if not successful:
            if existing_entries:
                self._l.warning('All YouTube sources failed; retaining existing catalog')
                return existing_entries
            raise YouTubeCatalogError('No YouTube videos were available to populate the catalog')

        if self._dry:
            return collected

        # Upsert entries without deleting catalog rows referenced by existing schedules
        CatalogAPI.upsert_entries(self._config, collected)
        return CatalogAPI.get_entries(self._config)
