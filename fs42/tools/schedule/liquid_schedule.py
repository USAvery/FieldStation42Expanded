#!/usr/bin/env python
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
Generate and extend station schedules by choosing catalog content, applying slot and exclusion
rules, and filling program and commercial time.
"""
import os
import sys
import sqlite3

from fs42.core import logger as project_logger
from fs42.tools.schedule._constants import MAX_BREAK_RATIO
from fs42.tools.schedule._constants import MIN_BREAK_RATIO

_logger = project_logger.setup('fs42.tools.schedule.liquid_schedule')

sys.path.append(os.getcwd())
import math
import logging
import datetime

from fs42.core import timings
from fs42.tools.media import path_query
from fs42.tools.catalog import catalog_api
from fs42.tools.schedule import liquid_api
from fs42.tools.schedule import slot_reader
from fs42.tools.sequence import sequence_api
from fs42.tools.catalog import autobump_agent
from fs42.tools.schedule import marathon_agent
from fs42.tools.catalog.catalog import ShowCatalog
from fs42.tools.schedule.liquid_io import LiquidIO
from fs42.core.station_manager import StationManager
from fs42.tools.schedule.liquid_blocks import LiquidBlock
from fs42.tools.schedule.liquid_blocks import LiquidWebBlock
from fs42.tools.schedule.liquid_blocks import LiquidClipBlock
from fs42.tools.schedule.liquid_blocks import LiquidLoopBlock
from fs42.tools.catalog.catalog import MatchingContentNotFound
from fs42.tools.schedule.liquid_blocks import LiquidOffAirBlock


def _get_block_tag(block):
    """
    Safely extract the content tag from a block, returning None for
    off-air, loop, or clip blocks where a single tag doesn't apply.
    """
    if isinstance(block, (LiquidOffAirBlock, LiquidLoopBlock)):
        return None
    if isinstance(block, LiquidClipBlock):
        # clip blocks have a list of content - use the block title which is set to the tag string
        return block.title if block.title else None
    if isinstance(block, LiquidBlock):
        if block.content and not isinstance(block.content, list):
            return block.content.tag
    return None


def _get_station_tags(station_conf):
    """
    Return the set of all content tags used in a station's schedule config
    Tags come from slot definitions, clip_shows keys, and fallback_tag.
    Used to determine whether two channels can ever schedule the same file.
    """
    tags = set()
    for day in timings.DAYS:
        for slot in station_conf.get(day, {}).values():
            if not isinstance(slot, dict):
                continue
            t = slot.get('tags')
            if isinstance(t, list):
                tags.update(t)
            elif t:
                tags.add(t)
    # clip_shows can be a dict {tag: config} or a legacy list [""] — handle both
    # filter out empty-string keys that result from legacy/unset clip_show entries
    cs = station_conf.get('clip_shows', {})
    if isinstance(cs, dict):
        tags.update(k for k in cs.keys() if k)
    ft = station_conf.get('fallback_tag')
    if ft:
        tags.add(ft)
    return tags


def _register_exclusion(exclusion_index, block):
    """
    Register a freshly scheduled block in the exclusion index so that
    subsequent picks within the same scheduling run respect it.
    Clip blocks (list content) and off-air blocks are skipped - only
    single-content feature blocks (i.e. movies) are tracked.
    """
    if block and block.content and not isinstance(block.content, list):
        rp = block.content.realpath
        if rp:
            if rp not in exclusion_index:
                exclusion_index[rp] = []
            exclusion_index[rp].append((block.start_time, block.end_time))


class ClipShowKickBack(Exception):
    """
    Carry a clip-show tag when ordinary program scheduling must switch to compilation handling
    """

    def __init__(self, message, clip_tag):
        """
        Attach the fallback clip-show tag to a scheduling exception

        :param message:  (str) explanation of why clip-show handling is required
        :param clip_tag: (str) compilation tag the caller should schedule
        """
        super(ClipShowKickBack, self).__init__(message)
        self.clip_tag = clip_tag


class LiquidSchedule(object):
    """
    Extend a station's saved schedule by selecting media and building timed playback blocks
    """

    def __init__(self, conf):
        """
        Load the station's catalog and existing schedule blocks

        :param conf: (dict) processed station configuration
        """
        self._l = logging.getLogger('Liquid')
        # self.conf = TagHintReader.smooth_tags(conf)
        self.conf = conf
        self.catalog = ShowCatalog(conf)
        self._load_blocks()

    def _calc_target_duration(self, duration, increment=None, break_info=None, break_strategy=None):
        """
        Round content and explicit bumpers to a schedule interval with room for breaks

        :param duration:       (float) content length in seconds
        :param increment:      (int) rounding interval in minutes, or None for station settings
        :param break_info:     (dict) optional start and end bump durations
        :param break_strategy: (str) break placement mode controlling extra commercial allowance
        :return:               (float) target block duration in seconds
        """
        # get the target duration for the show based on the schedule increment
        if increment is None:
            increment = self.conf['schedule_increment']

        # everything that has to play in the slot: content plus any start/end bumps
        required = duration
        if break_info:
            for key in ('start_bump', 'end_bump'):
                bump = break_info.get(key)
                if bump:
                    required += bump['duration']

        multiple = increment * 60
        if multiple == 0:
            return required
        target = multiple * math.ceil(required / multiple)

        # if there is too little room for commercials, try the next increment up
        # as long as that doesn't leave the slot mostly commercials
        if not self.conf.get('commercial_free') and break_strategy == 'standard':
            if (target - required) / target < MIN_BREAK_RATIO:
                bumped = target + multiple
                if (bumped - required) / bumped <= MAX_BREAK_RATIO:
                    target = bumped
        return target

    def _load_blocks(self):
        """
        Refresh this station's block list from the stored schedule
        """
        self._blocks = liquid_api.get_blocks(self.conf)

    def _end_time(self):
        """
        Return the last stored block's end time, or None for an empty schedule
        """
        # get the lastest time in the schedule
        if len(self._blocks) > 0:
            return self._blocks[-1].end_time
        else:
            return None

    def _flood(self, start_time, end_target):
        """
        Build and save daily looping-media blocks for the requested interval

        :param start_time: (datetime) start of the first loop block
        :param end_target: (datetime) end boundary; only complete days are added
        """
        # flood the schedule - this is used for loop channels
        diff = end_target - start_time
        content = self.catalog.get_all_by_tag('content')
        new_blocks = []
        shuffle = self.conf.get('shuffle_loop', False)

        programming_name = (self.conf['network_long_name']
                            if 'network_long_name' in self.conf else self.conf['network_name'])

        for i in range(diff.days):
            current_mark = start_time + datetime.timedelta(days=i)
            next_mark = start_time + datetime.timedelta(days=i + 1)
            block = LiquidLoopBlock(content, current_mark, next_mark, programming_name, shuffle=shuffle)
            new_blocks.append(block)

        self._l.info('Building plans for {} new schedule blocks'.format(len(new_blocks)))
        for block in new_blocks:
            block.make_plan(self.catalog)

        liquid_api.add_blocks(self.conf, new_blocks)
        self._load_blocks()

    def _fill(self, slot_config, tag_str, current_mark, tag_index=None, exclusion_index=None, first_in_slot=True):
        """
        Choose the next sequenced or eligible program and build its scheduled block

        :param slot_config:     (dict) active slot settings, including sequence and break options
        :param tag_str:         (str) selected content tag
        :param current_mark:    (datetime) proposed block start
        :param tag_index:       (int) selected tag's index for per-show sequences, or None
        :param exclusion_index: (dict) sibling-channel media occupancy windows, or None
        :param first_in_slot:   (bool) whether slot-opening bump rules should apply
        :return:                (tuple) new program block and the next scheduling time
        """
        seq_key = None
        candidate = None
        new_block = None
        next_mark = None
        # Use the existing sequence engine for playlists configured to play in order
        seq_name = slot_config.get('sequence')
        if not seq_name:
            for source in self.conf.get('youtube_playlists', []):
                if source.get('play_in_order') and source['tag'] == tag_str:
                    from fs42.tools.catalog.youtube_catalog import get_ordered_sequence_name
                    seq_name = get_ordered_sequence_name(tag_str)
                    break

        # see if this is a series with a sequence defined
        if seq_name:
            if slot_config.get('sequence_strategy') == 'random_show' and tag_index is not None:
                seq_ids = slot_config.get('sequence_id_array', [])

                if tag_index < len(seq_ids):
                    seq_name = '{0}|{1}'.format(seq_name, seq_ids[tag_index])

            next_seq = sequence_api.get_next_in_sequence(self.conf, seq_name, tag_str)
            if next_seq:
                candidate = self.catalog.entry_by_fpath(next_seq.fpath)

            seq_key = sequence_api.make_sequence_key(self.conf, seq_name, tag_str)
        else:
            try:
                candidate = self.catalog.find_candidate(tag_str, timings.HOUR * 23, current_mark,
                                                        exclusion_index=exclusion_index,
                                                        proposed_start=current_mark)
            except MatchingContentNotFound:
                if exclusion_index:
                    # Exclusion may have blocked everything - retry without it.
                    # If this also fails it is a genuine content shortage.
                    try:
                        candidate = self.catalog.find_candidate(tag_str, timings.HOUR * 23, current_mark)
                        self._l.warning(
                            '[{0}] Sibling exclusion blocked all candidates for tag={1} at {2} - scheduling without exclusion (overlap unavoidable for this slot)'
                            .format(self.conf['network_name'], tag_str, current_mark))
                    except MatchingContentNotFound:
                        self._l.error(
                            '[{0}] No content available for tag={1} at {2} even without exclusion - genuine content shortage'
                            .format(self.conf['network_name'], tag_str, current_mark))
                        raise
                else:
                    raise

        if candidate:

            the_match = path_query.match_any_from_base(candidate.path, self.conf['content_dir'],
                                                       self.conf['clip_shows'].keys())

            if the_match:
                raise ClipShowKickBack(the_match, the_match)

            # right here - figure out where we are in the hour so we know if we should use start_bump
            break_info, break_strategy, increment = self._break_info(slot_config, tag_str, candidate.path,
                                                                     first_in_slot)

            target_duration = self._calc_target_duration(candidate.duration, increment, break_info, break_strategy)
            next_mark = current_mark + datetime.timedelta(seconds=target_duration)
            new_block = LiquidBlock(candidate, current_mark, next_mark, candidate.title, break_strategy,
                                    break_info)
            # add sequence information
            if seq_key:
                new_block.sequence_key = seq_key
        else:
            # this should only happen on an error (have a tag, but no candidate)
            raise MatchingContentNotFound(
                'Could not find content for tag {} - please add content, check your configuration and retry'.
                format(tag_str))
        return (new_block, next_mark)

    def _clip_fill(self, tag_str, current_mark, slot_config):
        """
        Assemble a configured clip compilation and assign its scheduled start and end

        :param tag_str:      (str) clip-show configuration key
        :param current_mark: (datetime) compilation start
        :param slot_config:  (dict) active slot settings for break overrides
        :return:             (tuple) compilation block and its scheduled end time
        """
        new_block = None
        next_mark = None
        # handle clip show
        clip_config = self.conf['clip_shows'][tag_str]
        break_duration = clip_config.get('break_duration', self.conf.get('break_duration', None))
        break_strategy = clip_config.get('break_strategy', self.conf.get('break_strategy', None))
        clip_content = self.catalog.gather_clip_content(tag_str, clip_config.get('duration'), current_mark,
                                                        clip_config.get('start_clip', None),
                                                        clip_config.get('end_clip',
                                                                        None), break_duration=break_duration,
                                                        break_strategy=break_strategy)
        if len(clip_content) == 0:
            # this should only happen on an error (have a tag, but no candidate)
            raise MatchingContentNotFound(
                'Could not find content for tag {} - please add content, check your configuration and retry'.
                format(tag_str))
        else:
            break_info, break_strategy, schedule_increment = self._break_info(slot_config, tag_str,
                                                                              clip_content[0].path)
            clip_block = LiquidClipBlock(clip_content, current_mark, timings.HOUR, tag_str, break_strategy,
                                         break_info)
            next_mark = current_mark + datetime.timedelta(seconds=clip_config.get('total_duration'))
            clip_block.end_time = next_mark
            new_block = clip_block
        return (new_block, next_mark)

    def _break_info(self, slot_config, tag_str, candidate_path, first_in_slot=True):
        """
        Resolve slot and content-specific break settings against station defaults

        :param slot_config:    (dict) active hourly slot settings
        :param tag_str:        (str) selected content tag
        :param candidate_path: (str) media path used to match tag-directory overrides
        :param first_in_slot:  (bool) whether to include the slot's opening bumper
        :return:               (tuple) resolved break settings, placement strategy, and interval in minutes
        """
        break_info = {
            'start_bump': None,
            'end_bump': None,
            'bump_dir': None,
            'commercial_dir': None,
            'break_strategy': None,
            'increment': None
        }

        #first - extract slot level overrides
        # does this slot have a start bump?
        if 'start_bump' in slot_config and first_in_slot:
            break_info['start_bump'] = self.catalog.get_start_bump(slot_config['start_bump'])
        if 'end_bump' in slot_config:
            break_info['end_bump'] = self.catalog.get_end_bump(slot_config['end_bump'])

        break_info['bump_dir'] = slot_config.get('bump_dir', self.conf.get('bump_dir', None))
        break_info['commercial_dir'] = slot_config.get('commercial_dir', self.conf.get('commercial_dir', None))

        break_strategy = slot_config.get('break_strategy', self.conf['break_strategy'])
        increment = slot_config.get('schedule_increment', self.conf['schedule_increment'])

        #now determine if we have a tag level override
        if 'tag_overrides' in self.conf:
            match = path_query.match_any_from_base(candidate_path, self.conf['content_dir'],
                                                   self.conf['tag_overrides'].keys())
            override = None
            if match:
                override = self.conf['tag_overrides'][match]
            elif tag_str in self.conf['tag_overrides']:
                #direct match to tag string
                override = self.conf['tag_overrides'][tag_str]

            if override:
                if 'start_bump' in override:
                    break_info['start_bump'] = self.catalog.get_start_bump(override['start_bump'])
                if 'end_bump' in override:
                    break_info['end_bump'] = self.catalog.get_end_bump(override['end_bump'])
                break_info['bump_dir'] = override.get('bump_dir', break_info['bump_dir'])
                break_info['commercial_dir'] = override.get('commercial_dir', break_info['commercial_dir'])
                break_strategy = override.get('break_strategy', break_strategy)
                increment = override.get('schedule_increment', increment)

        return (break_info, break_strategy, increment)

    def _build_exclusion_index(self, start_time, end_target):
        """
        Build an in-memory exclusion index from sibling channels that share
        the same content_dir AND have overlapping tags (i.e. they can actually
        schedule the same files).  Returns {realpath: [(start_time, end_time), ...]}
        pre-populated from already-scheduled blocks so that the current channel
        will not pick a movie that is already playing (or about to play) on a
        sibling channel.

        Using both content_dir AND tag intersection means that channels which
        share a parent content_dir but use completely different subdirectory tags
        (e.g. Comedy and Drama both under catalog/movies) are correctly excluded
        from each other's sibling group — they can never pick the same file.

        The index is also updated in-memory as each new block is scheduled
        (see _register_exclusion) so sibling protection works even for slots
        being built in the same run, not just slots from previous runs.

        Sequences bypass find_candidate entirely and are therefore intentionally
        exempt from exclusion - they always take priority.
        """
        exclusion_index = {}
        try:
            my_content_dir = os.path.realpath(self.conf.get('content_dir', ''))
            if not my_content_dir:
                return exclusion_index

            # Pre-compute tags for every station once to avoid re-iterating
            # all schedule slots N times (once per station in the comparison).
            all_stations = StationManager().stations
            all_station_tags = {s.get('network_name'): _get_station_tags(s) for s in all_stations}
            my_tags = (all_station_tags.get(self.conf['network_name']) or _get_station_tags(self.conf))

            siblings = [
                s for s in all_stations
                if s.get('network_type') == 'standard' and s.get('network_name') != self.conf['network_name']
                and os.path.realpath(s.get('content_dir', '')) == my_content_dir
                and bool(my_tags & all_station_tags.get(s.get('network_name'), set()))
            ]

            if not siblings:
                return exclusion_index

            self._l.info(
                'Found {} sibling channel(s) sharing content_dir - building exclusion index for overlap protection'
                .format(len(siblings)))

            liquid_io = LiquidIO()
            for sibling in siblings:
                blocks = liquid_io.query_liquid_blocks(
                    sibling['network_name'],
                    str(start_time),
                    str(end_target),
                )
                for block in blocks:
                    if block.content and not isinstance(block.content, list):
                        rp = block.content.realpath
                        if rp:
                            if rp not in exclusion_index:
                                exclusion_index[rp] = []
                            exclusion_index[rp].append((block.start_time, block.end_time))

            total = sum(len(v) for v in exclusion_index.values())
            self._l.info('Exclusion index built: {0} window(s) across {1} unique title(s)'.format(
                total, len(exclusion_index)))
        except (sqlite3.Error, OSError) as e:
            self._l.warning(
                'Could not build exclusion index - sibling overlap protection disabled: {}'.format(e),
                exc_info=True,
            )
            exclusion_index = {}

        return exclusion_index

    def _fluid(self, start_time, end_target):
        """
        Build and persist standard programming across slots, marathons, and off-air periods

        :param start_time: (datetime) start of new programming, or None for the current time
        :param end_target: (datetime) boundary to extend the schedule through
        """
        # this is the core of the scheduler.
        new_blocks = []
        current_mark = start_time

        if current_mark is None:
            current_mark = datetime.datetime.now()

        forward_buffer = []

        # build exclusion index from sibling channels that share the same content_dir
        exclusion_index = self._build_exclusion_index(start_time, end_target)

        self._l.info('Starting to build blocks for {}'.format(self.conf['network_name']))
        slot_number = None
        while current_mark < end_target:
            self._l.debug('Making schedule for: {0} {1} {2}'.format(current_mark, current_mark.weekday(),
                                                                    current_mark.hour))

            first_in_slot = False
            this_slot_number = None

            if not len(forward_buffer):
                slot_config, this_slot_number = slot_reader.get_slot(self.conf, current_mark)
            else:
                slot_config = forward_buffer.pop(0)

            if this_slot_number != slot_number:
                first_in_slot = True
                slot_number = this_slot_number

            tag_str, tag_index = slot_reader.get_tag_from_slot(slot_config, current_mark)

            new_block = None
            onair_flag = True
            if tag_str is not None:
                onair_flag = True

                if marathon_agent.detect_marathon(slot_config, current_mark):
                    forward_buffer = marathon_agent.fill_marathon(slot_config)

                if tag_str not in self.conf['clip_shows']:
                    #print("not clip show")
                    try:
                        new_block, next_mark = self._fill(slot_config, tag_str, current_mark, tag_index=tag_index,
                                                          exclusion_index=exclusion_index,
                                                          first_in_slot=first_in_slot)
                    except ClipShowKickBack as e:
                        new_block, next_mark = self._clip_fill(e.clip_tag, current_mark, slot_config)
                    except MatchingContentNotFound as e:
                        if 'fallback_tag' in self.conf:
                            fb_config = {'tags': self.conf['fallback_tag']}
                            new_block, next_mark = self._fill(fb_config, fb_config['tags'], current_mark,
                                                              tag_index=tag_index, exclusion_index=exclusion_index,
                                                              first_in_slot=first_in_slot)
                        else:
                            self._l.warning('Content not found, but no fallback_tag specified.')
                            raise e
                else:
                    #print("is clip show")
                    new_block, next_mark = self._clip_fill(tag_str, current_mark, slot_config)

            else:
                # we are offair, but assume no sign_off video this slot
                sign_off = None

                # play the sign-off video if set and onair is still true
                if slot_config and 'event' in slot_config and slot_config['event'] == 'signoff' and onair_flag:
                    sign_off = self.catalog.get_signoff()

                candidate = self.catalog.get_offair()

                # we are offair, so set onair off
                onair_flag = False

                if candidate is None and 'off_air_autobump' in self.conf:
                    candidate = autobump_agent.fill_block(self.conf, timings.HOUR)
                if candidate is None:
                    self._l.error('Schedule logic error: no time slots configured for {}'.format(current_mark))
                    self._l.error(
                        'This indicates that the station is offair, but offair content is not configured')
                    self._l.error("Configure 'off_air_video' or 'off_air_image' for {}".format(
                        self.conf['network_name']))
                    sys.exit(-1)

                # make it for one hour.
                # TODO: handle when it starts at half hour - just go to next hour (not always one hour)
                next_mark = (current_mark + datetime.timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
                if candidate.tag == autobump_agent.tag_str:
                    new_block = LiquidWebBlock(candidate, current_mark, next_mark, 'Offair')
                else:
                    new_block = LiquidOffAirBlock(candidate, current_mark, next_mark, 'Offair', sign_off=sign_off)

            # here
            new_blocks.append(new_block)
            _register_exclusion(exclusion_index, new_block)
            current_mark = next_mark
        self._l.info('Content and reel schedules are completed')

        # now, make plans for all the blocks and make list to update play counts
        self._l.info('Building plans for {} new schedule blocks'.format(len(new_blocks)))
        play_counts = []

        for i, block in enumerate(new_blocks):
            # set lookahead tags for coming-up-next bump support
            n = new_blocks[i + 1] if i + 1 < len(new_blocks) else None
            nn = new_blocks[i + 2] if i + 2 < len(new_blocks) else None
            nnn = new_blocks[i + 3] if i + 3 < len(new_blocks) else None
            block.lookahead = [
                _get_block_tag(block),
                _get_block_tag(n) if n else None,
                _get_block_tag(nn) if nn else None,
                _get_block_tag(nnn) if nnn else None,
            ]

            block.make_plan(self.catalog)
            if block.content:
                # if the block has content, then we need to increment the play count
                play_counts.append(block.content)

        self._l.debug('Plans completed - updating play counts')
        catalog_api.update_play_counts(self.conf, play_counts)
        self._l.debug('Counts updated')
        self._blocks = new_blocks
        self._l.info('Saving blocks to disk')
        liquid_api.add_blocks(self.conf, new_blocks)
        self._load_blocks()

    def _increment(self, how_much):
        """
        Extend the saved schedule by a day or to the next broadcast week or month boundary

        :param how_much: (str) extension unit: day, week, or month
        """
        # add time to the existing schedule
        # firsst, get the current end-of-schedule
        current_end = self._end_time()
        start_building = None
        end_building = None
        if current_end:
            # then there is an existing schedule
            start_building = current_end
        else:
            # then there is no schedule, so start with today (but at midnight)
            now = datetime.datetime.now()
            start_building = now.replace(hour=0, minute=0, second=0, microsecond=0)

        if 'schedule_offset' in self.conf:
            # then we have an offset to apply
            start_building += datetime.timedelta(minutes=self.conf['schedule_offset'])

        match how_much:
            case 'day':
                end_building = start_building + datetime.timedelta(days=1)
            case 'week':
                end_building = timings.next_week(start_building)
            case 'month':
                end_building = timings.next_month(start_building)
        match self.conf['network_type']:
            case 'standard':
                self._fluid(start_building, end_building)
            case 'loop':
                self._flood(start_building, end_building)
            case 'guide':
                raise NotImplementedError('Guide channels are not yet supported for making schedules')
            case 'streaming':
                # just return for now
                return

    def add_days(self, day_count):
        """
        Append the requested number of daily schedule extensions
        """
        for i in range(day_count):
            self._increment('day')

    def add_week(self):
        """
        Extend programming to the next Monday broadcast-day boundary
        """
        self._increment('week')

    def add_month(self):
        """
        Extend programming to the first broadcast day of the next month
        """
        self._increment('month')

    def add_amount(self, amount):
        """
        Dispatch a day, week, or month schedule extension by its unit name
        """
        self._increment(amount)

    def print_schedule(self):
        """
        Log the loaded schedule blocks and each block's playback entries
        """
        for block in self._blocks:
            _logger.info('here: ' + block)
            for entry in block.plan:
                _logger.info(entry)
