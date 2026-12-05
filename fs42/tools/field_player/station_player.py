#!/usr/bin/env python
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
Execute station schedules through MPV and coordinate guide, web-channel, and overlay processes.
Handle playback recovery, runtime commands, parental controls, and player status updates.
"""
import os
import sysconfig
import shutil
import glob
import json
import time
import random
import logging
import datetime
import tempfile
import multiprocessing
from queue import Empty
from urllib.parse import urlsplit
from urllib.parse import parse_qsl
from urllib.parse import urlencode
from urllib.parse import urlunsplit

from python_mpv_jsonipc import MPV

from fs42.tools.catalog import autobump_agent
from fs42.tools.on_demand._constants import YOUTUBE_FORMAT
from fs42.tools.on_demand.playback_controls import OnDemandPlaybackControls
from fs42.tools.on_demand.progress import PlaybackHistory
from fs42.core.controls import MPV_COMMANDS
from fs42.tools.field_player.runtime_controls import RuntimeControlRouter
from fs42.tools.guide.guide_tk import GuideCommands
from fs42.tools.field_player._constants import PlayerState
from fs42.tools.guide.guide_tk import guide_channel_runner
from fs42.tools.field_player.playback_state import PlaybackState
from fs42.tools.field_player.metadata_worker import MetadataWorker
from fs42.tools.field_player.guide_preview import apply_guide_preview
from fs42.tools.field_player.guide_preview import restore_guide_preview
from fs42.tools.field_player.display_refresh import match_display_refresh_rate
from fs42.tools.field_player.display_refresh import enforce_display_resolution_policy

# Try to import web_render_runner, but handle gracefully if PySide6 (with QtWebEngine)
# isn't available -- web rendering is an optional feature.
try:
    from fs42.tools.web_channel.web_render import web_render_runner
    WEB_RENDER_AVAILABLE = True
except ImportError as e:
    logging.getLogger('station_player').info('Web rendering disabled (PySide6 QtWebEngine not available): %s', e)
    WEB_RENDER_AVAILABLE = False
    web_render_runner = None

from fs42.tools.schedule import slot_reader
from fs42.core.station_manager import StationManager
from fs42.tools.schedule.liquid_manager import LiquidManager
from fs42.tools.field_player.reception import ReceptionStatus
from fs42.tools.schedule.liquid_schedule import LiquidSchedule
from fs42.tools.schedule.liquid_manager import ScheduleNotFound
from fs42.tools.field_player.reception import HLScrambledVideoFilter
from fs42.tools.schedule.liquid_manager import ScheduleQueryNotInBounds
from fs42.tools.field_player.reception import ChunkyScrambledVideoFilter
from fs42.tools.field_player.reception import DiagonalScrambledVideoFilter
from fs42.tools.field_player.reception import ColorInvertedScrambledVideoFilter

logging.basicConfig(format='%(asctime)s %(levelname)s:%(name)s:%(message)s', level=logging.INFO)


def update_status_socket(
    status,
    network_name,
    channel,
    title=None,
    timestamp='%Y-%m-%dT%H:%M:%S',
    duration=None,
    file_path=None,
    content_type=None,
    awaiting_pin=False,
    pin_digits_entered=0,
):
    """
    Replace the configured player status file with the current playback and PIN state

    :param status:             (str) playback state such as playing or stopped
    :param network_name:       (str) active station name
    :param channel:            (int) active channel number
    :param title:              (str) optional current program title
    :param timestamp:          (str) strftime format for the status update time
    :param duration:           (str) optional formatted playback progress and duration
    :param file_path:          (str) optional current media path
    :param content_type:       (str) optional explicit content category
    :param awaiting_pin:       (bool) whether playback is waiting for parental authorization
    :param pin_digits_entered: (int) number of masked PIN digits entered
    """
    status_socket = StationManager().server_conf['status_socket']
    try:
        with open(status_socket) as f_in:
            guide_visible = bool(json.load(f_in).get('guide_visible', False))
    except (OSError, ValueError, AttributeError):
        guide_visible = False
    status_obj = {
        'status': status,
        'network_name': network_name,
        'channel_number': channel,
        'timestamp': datetime.datetime.now().strftime(timestamp),
        'awaiting_pin': awaiting_pin,
        'pin_digits_entered': pin_digits_entered,
        'guide_visible': guide_visible if status != 'stopped' else False,
    }
    if title is not None:
        status_obj['title'] = title
    if duration is not None:
        status_obj['duration'] = duration
    if file_path is not None:
        status_obj['file_path'] = file_path
    if content_type is not None:
        status_obj['content_type'] = content_type
    as_str = json.dumps(status_obj)
    with open(status_socket, 'w') as fp:
        fp.write(as_str)




def is_non_interrupting(response):
    """
    Check whether a player outcome allows current playback to continue
    """
    return response.status == PlayerState.SUCCESS


class PlayerOutcome(object):
    """
    Carry a player-state transition and optional command or diagnostic payload
    """

    def __init__(self, status=PlayerState.SUCCESS, payload=None):
        """
        Store the playback result and any information needed by the main player loop

        :param status:  (PlayerState) outcome or requested player transition
        :param payload: (obj) optional command, channel, or diagnostic data
        """
        self.status = status
        self.payload = payload


class StationPlayer(object):
    """
    Play timed station plans and coordinate MPV, guide windows, overlays, and runtime input
    """
    MPV_RUNTIME_COMMANDS = MPV_COMMANDS

    scramble_effects = {
        'horizontal_line':
        "lavfi=[geq='if(mod(floor(Y/4),2),p(X,Y+20*sin(2*PI*X/50)),p(X,Y))']",
        'diagonal_lines':
        "lavfi=[geq='p(X+10*sin(2*PI*Y/30),Y)']",
        'static_overlay':
        "lavfi=[geq='if(gt(random(X+Y*W),0.85),128+127*random(X*Y),if(mod(floor(Y/4),2),p(X+20,Y),p(X,Y)))']",
        'pixel_block':
        "lavfi=[scale=160:120,scale=640:480:flags=neighbor,geq='if(gt(random(floor(X/40)*floor(Y/30)),0.7),128,p(X,Y))']",
        'color_inversion':
        "lavfi=[geq='if(mod(floor(Y/16),2),255-p(X,Y),p(X,Y))']",
        'severe_noise':
        "lavfi=[geq='if(gt(random(X*Y),0.7),random(255),p(X,Y))']",
        'wavy':
        "lavfi=[geq='p(X+15*sin(2*PI*Y/40),Y+10*cos(2*PI*X/60))']",
        'random_block':
        "lavfi=[geq='if(gt(random(floor(X/20)*floor(Y/20)),0.6),p(X+random(100)-20,Y+random(70)-20),p(X,Y))']",
        'chunky_scramble':
        "lavfi=[scale=320:240,split[base][aux];[aux]geq=r='p(X+floor((random(1000+floor(N*0.05)+floor(Y/16))-0.5)*W*0.4),Y)':g='p(X+floor((random(2000+floor(N*0.05)+floor(Y/16))-0.5)*W*0.4),Y)':b='p(X+floor((random(3000+floor(N*0.05)+floor(Y/16))-0.5)*W*0.4),Y)'[warped];[base][warped]overlay,scale=640:480]",
        'spicy': ('lavfi=['
                  'scale=720:480:flags=fast_bilinear,'
                  'noise=alls=12:allf=t,'
                  'eq=contrast=1.10:brightness=-0.04:saturation=2.4,'
                  'geq='
                  "r='p(X + 40*sin(2*PI*Y/60) + 12*sin(2*PI*N/10), Y)':"
                  "g='p(X + 32*sin(2*PI*Y/64) + 10*sin(2*PI*N/11), Y)':"
                  "b='p(X + 24*sin(2*PI*Y/68) +  8*sin(2*PI*N/12), Y)',"
                  'scale=640:480:flags=neighbor'
                  ']'),
        'special_sauce': ('lavfi=['
                          'scale=360:240:flags=fast_bilinear,'
                          'format=gbrp,'
                          'geq='
                          "r='p(mod(X + 80*sin(2*PI*Y/45 + N*0.4) + 20*sin(2*PI*Y/13 + N*0.7),W), Y)':"
                          "g='p(mod(X + 70*sin(2*PI*Y/48 + N*0.43) + 17*sin(2*PI*Y/14 + N*0.73),W), Y)':"
                          "b='p(mod(X + 60*sin(2*PI*Y/50 + N*0.46) + 13*sin(2*PI*Y/15 + N*0.76),W), Y)'"
                          ':interpolation=nearest,'
                          'noise=alls=15:allf=t,'
                          'eq=contrast=1.2:brightness=-0.05:saturation=1.2,'
                          'format=yuv420p,'
                          'scale=640:480:flags=neighbor'
                          ']'),
        'glitchtastic': ('lavfi=['
                         'scale=360:240:flags=fast_bilinear,'
                         'format=gbrp,'
                         'geq='
                         "r='if(gt(pow(abs(sin(N*0.08)*sin(N*0.11)),0.15),0.7),"
                         'p(mod(X+80*sin(2*PI*Y/45+N*0.4)+20*sin(2*PI*Y/13+N*0.7),W),Y),'
                         'if(gt(mod(Y+N*4,H),H-30),255-p(X,Y),'
                         "p(X+15*sin(2*PI*Y/45+N*0.4),Y)))':"
                         "g='if(gt(pow(abs(sin(N*0.08)*sin(N*0.11)),0.15),0.7),"
                         'p(mod(X+70*sin(2*PI*Y/48+N*0.43)+17*sin(2*PI*Y/14+N*0.73),W),Y),'
                         'if(gt(mod(Y+N*4,H),H-30),255-p(X,Y),'
                         "p(X+12*sin(2*PI*Y/48+N*0.43),Y)))':"
                         "b='if(gt(pow(abs(sin(N*0.08)*sin(N*0.11)),0.15),0.7),"
                         'p(mod(X+60*sin(2*PI*Y/50+N*0.46)+13*sin(2*PI*Y/15+N*0.76),W),Y),'
                         'if(gt(mod(Y+N*4,H),H-30),255-p(X,Y),'
                         "p(X+10*sin(2*PI*Y/50+N*0.46),Y)))'"
                         ':interpolation=nearest,'
                         'noise=alls=15:allf=t,'
                         'eq=contrast=1.2:brightness=-0.05:saturation=1.2,'
                         'format=yuv420p,'
                         'scale=640:480:flags=neighbor'
                         ']')
    }

    audio_scramble_effects = {
        'special_sauce':
        'lavfi=[afreqshift=shift=-2000,vibrato=f=2.5:d=0.4,volume=0.8]',
        'the_jitters':
        'lavfi=[afreqshift=shift=-3000,aecho=0.6:0.5:50|80:0.4|0.3,tremolo=f=8:d=0.9,volume=0.7]',
        'possessed':
        'lavfi=[chorus=0.3:0.3:40|60|80:0.4|0.3|0.2:0.8|1.2|1.6:3|4|5,afreqshift=shift=-1500,lowpass=f=2500,volume=0.8]',
        'demonic':
        'lavfi=[rubberband=pitch=0.5,chorus=0.3:0.3:40|60:0.4|0.3:1.0|1.4:3|4,volume=1.0]',
        'slightly_borked':
        'lavfi=[acrusher=bits=3:samples=12:lfo=true:lforange=50:lforate=0.3,vibrato=f=3:d=0.5,volume=0.25]'
    }

    def __init__(self, station_config, input_check_fn, mpv=None):
        """
        Initialize media playback and the state used to coordinate station display processes

        :param station_config: (dict) active station's playback settings
        :param input_check_fn: (callable) callback returning pending PlayerOutcome commands
        :param mpv:            (obj) optional existing MPV client; otherwise create a managed client
        """
        self._l = logging.getLogger('FieldPlayer')

        start_it = True

        if 'start_mpv' in StationManager().server_conf:
            start_it = StationManager().server_conf['start_mpv']

        self._start_mpv_managed = start_it
        self._using_dmabuf_wayland = False
        self._fallback_retry_active = False

        if not mpv:
            # Start on the compatible GPU path because FieldStation42 displays
            # standby PNGs before the first video. Video playback switches to
            # DMA-BUF on demand.
            self.mpv = self._create_mpv(prefer_dmabuf=False)
        else:
            self.mpv = mpv

        self._playback_state = PlaybackState(self.mpv)
        self._source_codec = None
        self.mpv.bind_event('client-message', self._on_output_selected)

        self.station_config = station_config
        # self.playlist = self.read_json(runtime_filepath)
        self.input_check_fn = input_check_fn
        self.index = 0
        self.reception = ReceptionStatus()
        self.current_playing_file_path = None
        self.skip_reception_check = False
        self.web_process = None
        self.web_queue = None
        self.guide_process = None
        self.guide_queue = None
        self._guide_reply = None
        self._preview_box = None
        self._presentation_ready = False
        self._transition_active = False
        self._transition_token = 0
        self._transition_ack = 0
        self._frame_dir = tempfile.TemporaryDirectory(prefix='fs42-presentation-')
        self.guide_visible = False
        self._active_menu_page = None
        self._guide_video_layout = None
        self.parental_controls_panel = None
        self.parental_unlocked_network = None
        self._on_demand_controls = None
        self.scrambler = None
        self.now_playing_panel = None
        self.schedule_lock = None
        self._active_afx = None
        self._audio_clock_sample = None
        self._next_audio_clock_check = 0.0
        self._last_audio_reload = 0.0
        self._pending_response = None
        self._metadata_worker = MetadataWorker(self._nfo_overlay_data, self._l)
        self._metadata_token = None
        self._metadata_deadline = None
        self._publish_guide_visibility()

    def _create_mpv(self, prefer_dmabuf=True):
        """
        Create MPV using the fast Wayland path with a compatible fallback
        """
        wayland_available = os.path.exists(os.path.join(
            os.environ.get('XDG_RUNTIME_DIR', '/run/user/{}'.format(getattr(os, 'getuid', lambda: 0)())),
            os.environ.get('WAYLAND_DISPLAY', 'wayland-0')))
        try:
            with open('/proc/device-tree/model', 'r') as model:
                pi4 = 'Raspberry Pi 4' in model.read()
        except OSError:
            pi4 = False
        common_options = {
            'start_mpv': self._start_mpv_managed,
            'ipc_socket': 'runtime/mpv.socket',
            'input_default_bindings': False,
            'fs': True,
            'idle': True,
            'force_window': 'immediate',
            'keep_open': 'always',
            'keep_open_pause': False,
            'background': '#000000',
            'gpu_context': 'wayland' if wayland_available else 'auto',
            'script': os.path.join(os.path.dirname(__file__), 'playback.lua'),
            'script_opts': 'osc-idlescreen=no,fs42-playback-direct={},fs42-playback-pi4={}'.format(
                'yes' if wayland_available else 'no', 'yes' if pi4 else 'no'),
            'hr_seek': 'no',
            'video_sync': 'display-resample',
            # Linear-TV playback never rewinds into a large back-cache. Keep
            # initial reads small so deep SMB seeks can produce a frame fast.
            'demuxer_readahead_secs': 0,
            'demuxer_max_bytes': 32 * 1024 * 1024,
            'demuxer_max_back_bytes': 0,
            'network_timeout': 8,
        }

        if not self._start_mpv_managed:
            self._l.info('Connecting to externally managed MPV instance')
            return MPV(**common_options)

        if prefer_dmabuf:
            try:
                self._l.info(
                    'Starting MPV with DMA-BUF Wayland output and direct hardware decoding'
                )
                player = MPV(
                    vo='dmabuf-wayland',
                    hwdec='auto',
                    **common_options
                )
                self._using_dmabuf_wayland = True
                return player
            except Exception as exc:
                self._l.warning(
                    'DMA-BUF Wayland MPV startup failed; using GPU copy-back fallback: {}'.format(
                        exc
                    )
                )

        self._l.info('Starting MPV with GPU output and copy-back hardware decoding')
        self._using_dmabuf_wayland = False
        return MPV(
            vo='gpu',
            hwdec='auto-copy',
            **common_options
        )


    def _switch_to_mpv_fallback(self):
        """
        Request compatible decoding for the next controlled load
        """
        if not self._start_mpv_managed or not self._using_dmabuf_wayland:
            return False

        self._l.warning(
            'DMA-BUF playback failed; switching in place to GPU/copy-back fallback'
        )

        # The preloaded hook applies GPU/copy-back on the next controlled load.
        return True

    def _retry_playback_with_fallback(
        self,
        file_path,
        file_duration,
        offset_seconds,
        is_stream,
        title,
        content_type,
        media_type,
    ):
        """
        Retry one failed playback attempt using the compatible MPV path
        """
        if self._fallback_retry_active or not self._switch_to_mpv_fallback():
            return False

        self._fallback_retry_active = True
        try:
            return self.play_file(
                file_path,
                file_duration=file_duration,
                offset_seconds=offset_seconds,
                is_stream=is_stream,
                title=title,
                content_type=content_type,
                media_type=media_type,
            )
        finally:
            self._fallback_retry_active = False

    def load_up(self):
        """
        Initialize the shared schedule manager and log its loading time
        """
        start_time = time.perf_counter()
        liquid = LiquidManager()
        liquid_init_time = time.perf_counter() - start_time
        self._l.info('LiquidManager() initialization took {0:.3f} seconds'.format(liquid_init_time))

    def show_text(self, text, duration=4):
        """
        Send a temporary text message to MPV's on-screen display

        :param text:     (str) message to render
        :param duration: (int) display duration passed directly to MPV in milliseconds
        """
        self.mpv.command('show-text', text, duration)

    def mpv_runtime_command(self, action):
        """
        Run a small set of user-facing mpv runtime commands
        """
        mpv_command = self.MPV_RUNTIME_COMMANDS.get(action)
        if not mpv_command:
            self._l.warning('Unknown mpv runtime command: {}'.format(action))
            return False

        try:
            self.mpv.command(*mpv_command)
            controls = getattr(self, '_on_demand_controls', None)
            if controls and action in ('play_pause', 'rewind', 'fast_forward'):
                controls.interact()
                self._tick_on_demand_controls(force=True)
            self._l.info('Ran mpv runtime command: {}'.format(action))
            return True
        except Exception as e:
            self._l.warning('Failed to run mpv runtime command {0}: {1}'.format(action, e))
            return False

    def handle_runtime_command_outcome(self, response):
        """Route runtime controls without coupling playback loops to their input protocol."""
        router = getattr(self, '_runtime_controls', None)
        if router is None:
            router = self._runtime_controls = RuntimeControlRouter(self)
        return router.dispatch(response)

    def _guide_overlay_config(self):
        """
        Prepare a web-guide configuration for persistent interactive display with live preview
        """
        guide_conf = StationManager().guide_config
        if not guide_conf or guide_conf.get('network_type') != 'web':
            return None

        conf = dict(guide_conf)
        url = conf.get('web_url') or conf.get('url')
        if not url:
            return None

        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        query['interactive'] = '1'

        # The guide is drawn as a transparent overlay over the still-running
        # MPV window. The preview rectangle is a hole in the web UI, not a
        # second media player.
        query['live_preview'] = '1'
        conf['transparent'] = True
        conf['persistent'] = True
        conf['start_hidden'] = True
        conf['playback_backdrop'] = True

        conf['web_url'] = urlunsplit((
            parts.scheme,
            parts.netloc,
            parts.path,
            urlencode(query),
            parts.fragment,
        ))
        return conf

    def _apply_guide_video_layout(self):
        """
        Move the existing MPV Wayland surface into the guide preview
        """
        if self._guide_video_layout is not None:
            return

        self._guide_video_layout = apply_guide_preview(
            self.mpv,
            logger=self._l,
            box=self._preview_box,
        )

    def _restore_guide_video_layout(self):
        """
        Restore the saved MPV layout after the interactive guide closes
        """
        if self._guide_video_layout is None:
            return

        try:
            restore_guide_preview(
                self.mpv,
                self._guide_video_layout,
                logger=self._l,
            )
        finally:
            self._guide_video_layout = None

    def _current_video_fps(self):
        """
        Return MPV's best available estimate of the current video FPS
        """
        try:
            fps = self.mpv.container_fps
        except Exception:
            fps = None

        if not fps:
            try:
                fps = self.mpv.estimated_vf_fps
            except Exception:
                fps = None

        return fps

    def preload_guide_overlay(self):
        """
        Start and load the interactive guide once, hidden, for instant opening
        """
        # Never initialize Qt WebEngine at an accidental 4K mode. If MPV has
        # not parsed a video FPS yet, the display helper still enforces the
        # resolution policy using a safe default refresh.
        match_display_refresh_rate(
            self._current_video_fps(),
            logger=self._l,
            on_mode_change=self._reload_audio_output,
        )

        if self.guide_process and self.guide_process.is_alive():
            return True

        if not WEB_RENDER_AVAILABLE:
            return False

        guide_conf = self._guide_overlay_config()
        if not guide_conf:
            return False

        ctx = multiprocessing.get_context('spawn')
        self.guide_queue = ctx.Queue()
        self._guide_reply = ctx.Queue()
        guide_conf['reply_queue'] = self._guide_reply
        self.guide_process = ctx.Process(
            target=web_render_runner,
            args=(guide_conf, self.guide_queue),
        )
        self.guide_process.start()
        self.guide_visible = False
        self._l.info('Preloading interactive guide renderer in background')
        return True

    def _open_guide_overlay(self, page='guide'):
        """
        Show the preloaded guide, arrange its video preview, and report whether it opened
        """
        controls = getattr(self, '_on_demand_controls', None)
        if controls:
            self._send_playback_state({'active': False, 'visible': False, 'menu_visible': True})
        # Re-apply the policy on every open in case HDMI renegotiated after the
        # renderer was preloaded (for example when a TV sleeps/wakes).
        match_display_refresh_rate(
            self._current_video_fps(),
            logger=self._l,
            on_mode_change=self._reload_audio_output,
        )

        if not self.preload_guide_overlay():
            self._l.warning('Interactive web guide is not configured')
            return False

        self._drain_guide_events()

        # Reuse the exact MPV instance that is already playing the channel.
        # Only its presentation changes; playback/audio continue uninterrupted.
        self._apply_guide_video_layout()

        if self.guide_queue:
            message = {'type': 'show_window', 'page': page}
            if self._guide_video_layout:
                message['preview_geometry'] = (
                    self._guide_video_layout.get('preview_geometry')
                )
            self.guide_queue.put(message)

        self.guide_visible = True
        self._active_menu_page = page
        self._publish_guide_visibility()
        network_name = self.station_config.get('network_name', 'unknown') if self.station_config else 'unknown'
        self._l.info('Opened preloaded guide overlay over station: {0}'.format(network_name))
        return True

    def _publish_guide_visibility(self):
        """
        Publish menu visibility without changing the tuned channel or restarting playback
        """
        try:
            path = StationManager().server_conf['status_socket']
            with open(path) as f_in:
                status = json.load(f_in)
            status['guide_visible'] = self.guide_visible
            status['on_demand_playing'] = getattr(self, '_on_demand_controls', None) is not None
            temporary = path + '.tmp'
            with open(temporary, 'w') as f_out:
                json.dump(status, f_out)
            os.replace(temporary, path)
        except (OSError, ValueError, TypeError) as error:
            self._l.debug('Could not publish guide visibility: {}'.format(error))

    def _close_guide_overlay(self):
        """
        Hide the persistent guide and restore normal video placement
        """
        if self.guide_visible and self.guide_queue:
            try:
                self.guide_queue.put('hide_window')
            except Exception:
                pass

        self.guide_visible = False
        self._active_menu_page = None
        self._publish_guide_visibility()
        self._restore_guide_video_layout()

    def _shutdown_guide_overlay(self):
        """
        Terminate the persistent guide renderer during application shutdown
        """
        self.guide_visible = False
        self._active_menu_page = None
        self._publish_guide_visibility()
        self._restore_guide_video_layout()

        if self.guide_queue:
            try:
                self.guide_queue.put('shutdown_window')
            except Exception:
                pass

        if self.guide_process and self.guide_process.is_alive():
            try:
                self.guide_process.join(timeout=2)
                if self.guide_process.is_alive():
                    self.guide_process.terminate()
                    self.guide_process.join(timeout=1)
                if self.guide_process.is_alive():
                    self.guide_process.kill()
                    self.guide_process.join(timeout=0.5)
            except Exception as e:
                self._l.warning('Error shutting down guide renderer: {}'.format(e))

        self.guide_process = None
        self.guide_queue = None

    def _toggle_guide_overlay(self):
        """
        Toggle the interactive guide and return whether it is now visible
        """
        if self.guide_visible and self._active_menu_page == 'guide':
            self._close_guide_overlay()
            self._l.info('Closed guide overlay')
            return False

        return self._open_guide_overlay(page='guide')

    def _toggle_on_demand_overlay(self):
        """Toggle On Demand, switching from Guide without changing playback."""
        if self.guide_visible and self._active_menu_page == 'on_demand':
            self._close_guide_overlay()
            self._l.info('Closed On Demand overlay')
            return False

        return self._open_guide_overlay(page='on_demand')

    def _start_parental_controls_overlay(self, network_name):
        """
        Replace any existing PIN prompt with a new prompt for the requested station
        """
        self._close_parental_controls_overlay()

        try:
            from fs42.tools.overlay import run_parental_controls

            self.parental_controls_panel = run_parental_controls(
                network_name,
                self._parental_controls_theme(),
            )
            self._update_parental_controls_overlay()
        except Exception as e:
            self._l.warning('Could not start parental controls overlay: {}'.format(e))
            self.parental_controls_panel = None

    def _update_parental_controls_overlay(self, digits=0, error=False):
        """
        Update the shared PIN prompt with the masked digit count and error flag
        """
        if self.parental_controls_panel:
            try:
                self.parental_controls_panel.update(digits=digits, error=error)
            except Exception as err:
                self._l.warning('Could not update the PIN prompt: {}'.format(err))
                self.parental_controls_panel = None

    def _close_parental_controls_overlay(self):
        """
        Hide the shared PIN prompt without stopping the display service
        """
        if self.parental_controls_panel is not None:
            self.parental_controls_panel.hide()
            self.parental_controls_panel = None

    def _parental_controls_pin(self):
        """
        Return a valid configured four-digit PIN, or None when absent or malformed
        """
        pin = str(StationManager().server_conf.get('parental_controls_pin', ''))
        if len(pin) == 4 and pin.isdigit():
            return pin

        if pin:
            self._l.warning('parental_controls_pin must be exactly 4 digits')
        return None

    def _parental_controls_theme(self):
        """
        Return the configured PIN-prompt theme, falling back to minimal for unknown names
        """
        theme = StationManager().server_conf.get('parental_controls_theme', 'minimal')
        if theme in ('classic', 'modern', 'minimal'):
            return theme

        self._l.warning('Unknown parental_controls_theme: {}'.format(theme))
        return 'minimal'

    def _parental_controls_required(self, network_name):
        """
        Check whether a station enables parental controls and a valid global PIN exists
        """
        if not self._parental_controls_pin():
            return False

        station_config = StationManager().station_by_name(network_name)
        if not station_config:
            return False

        station_conf = station_config.get('station_conf', {})
        return bool(station_config.get('parental_controls') or station_conf.get('parental_controls'))

    def prompt_parental_controls(self, station_config):
        """
        Pause playback and collect PIN digits until authorized or interrupted

        Update the prompt and public status after each digit, allowing runtime commands
        while waiting for input. Close the prompt when leaving the authorization loop.

        :param station_config: (dict) locked station's name and channel settings
        :return:               (PlayerOutcome) successful authorization or the interrupting player command
        """
        network_name = station_config['network_name']
        channel_number = station_config['channel_number']
        pin = self._parental_controls_pin()

        if not pin:
            return PlayerOutcome(PlayerState.SUCCESS)

        entered = ''
        self.stop_player()
        self._start_parental_controls_overlay(network_name)
        update_status_socket(
            'playing',
            network_name,
            channel_number,
            title='Parental Controls',
            awaiting_pin=True,
            pin_digits_entered=0,
        )

        try:
            while True:
                response = self.input_check_fn()
                if not response:
                    time.sleep(0.05)
                    continue

                if self.handle_runtime_command_outcome(response):
                    continue

                if response.status != PlayerState.SUCCESS:
                    return response

                command = RuntimeControlRouter.decode(response.payload)
                if command.get('command') == 'parental_digit':
                    digit = str(command.get('digit', ''))
                    if not digit.isdigit() or len(digit) != 1:
                        continue

                    entered += digit
                    self._update_parental_controls_overlay(len(entered), False)
                    update_status_socket(
                        'playing',
                        network_name,
                        channel_number,
                        title='Parental Controls',
                        awaiting_pin=True,
                        pin_digits_entered=len(entered),
                    )

                    if len(entered) >= len(pin):
                        if entered == pin:
                            self.parental_unlocked_network = network_name
                            return PlayerOutcome(PlayerState.SUCCESS)

                        entered = ''
                        self._update_parental_controls_overlay(0, True)
                        update_status_socket(
                            'playing',
                            network_name,
                            channel_number,
                            title='Parental Controls',
                            awaiting_pin=True,
                            pin_digits_entered=0,
                        )

                elif command.get('command') == 'parental_clear':
                    entered = ''
                    self._update_parental_controls_overlay(0, False)
                    update_status_socket(
                        'playing',
                        network_name,
                        channel_number,
                        title='Parental Controls',
                        awaiting_pin=True,
                        pin_digits_entered=0,
                    )
        finally:
            self._close_parental_controls_overlay()
            update_status_socket(
                'idle',
                network_name,
                channel_number,
                awaiting_pin=False,
                pin_digits_entered=0,
            )

    def _close_now_playing(self):
        """
        Hide the active media-information panel and clear its presentation handle
        """
        if self.now_playing_panel is not None:
            self.now_playing_panel.hide()
            self.now_playing_panel = None

    def _nfo_overlay_data(self, file_path):
        """
        Convert cached music or plaintext metadata into displayable overlay lines
        """

        from fs42.tools.media import metadata_io
        from fs42.tools.media import nfo_agent
        from fs42.tools.media.nfo_agent import NFOData

        meta = metadata_io.read(file_path)
        lines = nfo_agent.overlay_lines(meta)
        return NFOData(lines) if lines else None

    def _show_now_playing(self, file_path):
        """
        Replace the current now-playing panel with metadata for the requested media file
        """
        # show the Now Playing overlay for an audio file
        self._close_now_playing()

        # Start new overlay
        try:
            from fs42.tools.overlay import run_now_playing
            db_path = StationManager().server_conf['db_path']
            self.now_playing_panel = run_now_playing(file_path, db_path)
            self._l.info('Started Now Playing overlay for {}'.format(file_path))
        except Exception as e:
            self._l.error('Failed to start Now Playing overlay: {}'.format(e))

    def _show_stream_down(self):
        """
        Stop playback and display a stream-unavailable OSD message
        """
        message = 'TECHNICAL DIFFICULTIES'
        if self.station_config:
            message = self.station_config.get('stream_down_message', message)
        self._l.warning('Stream down â€” showing fallback: {}'.format(message))
        try:
            self.mpv.command('playlist-clear')
            self.mpv.stop()
        except Exception:
            pass
        try:
            self.mpv.command('show-text', message, 10000)
        except Exception as e:
            self._l.debug('Could not show stream down OSD: {}'.format(e))

    def shutdown(self):
        """
        Stop web and information overlays and terminate the MPV client
        """
        self.current_playing_file_path = None
        self._metadata_worker.stop()
        # Terminate any running web process
        if self.web_process and self.web_process.is_alive():
            self._l.info('Terminating web process')
            try:
                if self.web_queue:
                    self.web_queue.put('hide_window')
                self.web_process.join(timeout=2)
            except Exception:
                pass

            # Check if process is still alive and has valid _popen
            if self.web_process and hasattr(self.web_process, '_popen') and self.web_process._popen and self.web_process.is_alive():
                try:
                    self.web_process.terminate()
                    self.web_process.join(timeout=1)
                except Exception:
                    pass

        self.web_process = None
        self.web_queue = None

        self._close_parental_controls_overlay()

        # Terminate any running now playing overlay
        self._l.info('Terminating now playing overlay')
        self._close_now_playing()

        self.mpv.terminate()
        self._frame_dir.cleanup()

    def update_filters(self):
        """
        Apply the current simulated reception filter to MPV
        """
        self.mpv.vf = self.reception.filter()

    def update_reception(self):
        """
        Improve reception by one step and clear the video filter when reception becomes perfect
        """
        if not self.reception.is_perfect():
            self.reception.improve()
            # did that get us below threshhold?
            if self.reception.is_perfect():
                self.mpv.vf = ''
            else:
                self.mpv.vf = self.reception.filter()

    def play_file(self, file_path, file_duration=None, offset_seconds=None, is_stream=False,
                  title='Unknown', content_type=None, media_type=None):
        """
        Start a media file, stream, or generated browser bump and publish playback status

        :param file_path:      (str) media filename, stream URL, or prefixed autobump URL
        :param file_duration:  (float) planned playback duration in seconds, or None
        :param offset_seconds: (float) initial seek offset in seconds, or None
        :param is_stream:      (bool) whether to use stream startup handling
        :param title:          (str) program title for status displays
        :param content_type:   (str) explicit playback category, or None
        :param media_type:     (str) audio or video category, or None
        :return:               (bool) whether playback startup succeeded
        """
        try:
            is_youtube = is_stream and str(file_path).startswith('https://www.youtube.com/watch?v=')
            cached_youtube = None
            youtube_cache = None
            if is_youtube:
                from fs42.tools.schedule.youtube_cache import YouTubeStreamCache
                youtube_cache = YouTubeStreamCache()
                remaining = max(0, (file_duration or 0) - (offset_seconds or 0))
                try:
                    cached_youtube = youtube_cache.get(file_path, required_seconds=remaining + 300)
                except Exception as error:
                    self._l.warning('YouTube stream cache unavailable: {}'.format(error))

                if cached_youtube:
                    self._l.info('Using pre-resolved YouTube streams for {}'.format(file_path))
                else:
                    # Retain the existing yt-dlp hook for uncached or expired videos
                    from fs42.tools.on_demand._constants import YOUTUBE_FORMAT
                    executable = os.path.join(sysconfig.get_path('scripts'), 'yt-dlp')
                    executable = executable if os.path.isfile(executable) else shutil.which('yt-dlp')
                    if not executable:
                        self._l.error('YouTube playback requires yt-dlp')
                        return False
                    self.mpv.command('change-list', 'script-opts', 'append', 'ytdl_hook-ytdl_path=' + executable)
                    self.mpv.command('set_property', 'options/ytdl-raw-options', {'js-runtimes': 'node'})
                    self.mpv.ytdl_format = YOUTUBE_FORMAT
                self.mpv.video_sync = 'audio'
            is_autobump = autobump_agent.is_autobump_url(file_path)
            is_catalog_path = str(file_path).startswith('catalog/')

            # Catalog entries were already resolved when the schedule/catalog
            # was built. Re-statting them here follows NAS symlinks and can add
            # seconds of cold metadata latency to every channel change.
            path_available = (
                is_stream
                or is_autobump
                or is_catalog_path
                or os.path.exists(file_path)
            )

            if path_available:
                self._l.debug('%%%Attempting to play {0}'.format(file_path))
                self._audio_clock_sample = None
                self._metadata_token = None
                self.current_playing_file_path = file_path

                if self.station_config:
                    self._l.debug('Got station config, updating status socket')
                    if 'date_time_format' in StationManager().server_conf:
                        ts_format = StationManager().server_conf['date_time_format']
                    else:
                        ts_format = '%Y-%m-%dT%H:%M:%S'
                    duration = (
                        '{0}/{1}'.format(str(datetime.timedelta(seconds=int(offset_seconds or 0))),
                                        str(datetime.timedelta(seconds=int(file_duration))))
                        if file_duration
                        else 'n/a'
                    )
                    update_status_socket(
                        'playing',
                        self.station_config['network_name'],
                        self.station_config['channel_number'],
                        title,
                        timestamp=ts_format,
                        duration=duration,
                        file_path=file_path,
                        content_type=content_type,
                    )

                else:
                    self._l.warning(
                        'station_config not available in play_file, cannot update status socket with title.'
                    )

                # Route generated browser bumps outside native MPV playback

                if is_autobump:
                    from urllib.parse import urlparse
                    from urllib.parse import parse_qs
                    from urllib.parse import urlencode
                    from urllib.parse import urlunparse
                    web_url = autobump_agent.extract_url(file_path)
                    remaining = file_duration - (offset_seconds or 0) if file_duration else None
                    if remaining is not None:
                        parsed = urlparse(web_url)
                        params = parse_qs(parsed.query, keep_blank_values=True)
                        params['duration'] = [str(int(remaining * 1000))]
                        web_url = urlunparse(parsed._replace(query=urlencode({k: v[0] for k, v in params.items()})))
                    conf = {
                        'web_url': web_url
                    }
                    if remaining:
                        conf['duration'] = remaining
                    self.show_web(conf, blocking=False)
                    return True

                extension = os.path.splitext(str(file_path))[1].lower()
                is_video_playback = (
                    is_stream
                    or media_type == 'video'
                    or extension in {
                        '.avi',
                        '.m2ts',
                        '.m4v',
                        '.mkv',
                        '.mov',
                        '.mp4',
                        '.mpeg',
                        '.mpg',
                        '.ts',
                        '.webm',
                    }
                )

                # Flush decoder buffers before opening a different file or codec.
                # The transition image stays visible while MPV is idle.
                self._prepare_playback_load()

                if is_video_playback:
                    enforce_display_resolution_policy(
                        logger=self._l,
                        on_mode_change=self._reload_audio_output,
                    )

                # Stay behind the newest HLS segment and fill ahead in the background.
                # Local files retain small reads and immediate network seeks.
                self.mpv.command(
                    'set_property',
                    'options/demuxer-lavf-o',
                    {'live_start_index': '-3'} if is_stream else {},
                )

                self.mpv.command('set_property', 'options/demuxer-readahead-secs', 45 if is_youtube else (10 if is_stream else 0))
                self.mpv.command('set_property', 'options/demuxer-max-bytes', (64 if is_youtube else 32) * 1024 * 1024)
                self.mpv.command('set_property', 'options/cache-pause-wait',
                                 2 if cached_youtube else (5 if is_youtube else (3 if is_stream else 1)))
                self.mpv.command('set_property', 'options/cache-pause-initial', bool(is_stream))

                if 'panscan' in self.station_config:
                    self.mpv.panscan = self.station_config['panscan']
                else:
                    self.mpv.panscan = 0.0

                if 'video_keepaspect' in self.station_config:
                    self.mpv.keepaspect = self.station_config['video_keepaspect']
                else:
                    self.mpv.keepaspect = True

                self._apply_vfx(datetime.datetime.now())

                # self.mpv.vf = "lavfi=[]"
                self._l.info('playing {0}'.format(file_path))

                if cached_youtube:
                    # Load both signed streams without invoking yt-dlp in the playback process.
                    options = ['ytdl=no']
                    if offset_seconds is not None and offset_seconds > 0:
                        options.append('start={}'.format(offset_seconds))
                    if cached_youtube['audio_url']:
                        options.append('audio-file={}'.format(cached_youtube['audio_url']))
                    self.mpv.command('loadfile', cached_youtube['video_url'], 'replace', ','.join(options))
                elif (not is_stream or is_youtube) and offset_seconds is not None and offset_seconds > 0:
                    self.mpv.command(
                        'loadfile',
                        file_path,
                        'replace',
                        'start={}'.format(offset_seconds),
                    )
                else:
                    self.mpv.command(
                        'loadfile',
                        file_path,
                        'replace',
                    )

                # A previous keep-open/stop transition must never leave the new
                # channel paused. This is especially important when changing
                # between GPU and DMA-BUF outputs in the same MPV process.
                self.mpv.pause = False


                timeout_seconds = StationManager().server_conf.get(
                    'video_seek_timeout',
                    10,
                )
                buffered_start_timeout = timeout_seconds
                if is_stream:
                    timeout_seconds = min(
                        timeout_seconds,
                        StationManager().server_conf.get(
                            'stream_start_timeout',
                            5,
                        ),
                    )
                if is_youtube:
                    # Allow YouTube format extraction before MPV reports file-loaded.
                    timeout_seconds = max(timeout_seconds, 12 if cached_youtube else 45)
                    buffered_start_timeout = max(buffered_start_timeout, 12 if cached_youtube else 45)
                start_time = time.monotonic()

                while True:
                    try:
                        self._drain_guide_events()
                        if self._playback_state.ready and (not is_stream or not self.mpv.paused_for_cache):
                            break
                        startup_limit = buffered_start_timeout if is_stream and self._playback_state.loaded else timeout_seconds
                        if time.monotonic() - start_time > startup_limit:
                            self._l.error(
                                'Timeout waiting for playback to start on {}'.format(file_path)
                            )
                            self._refresh_output_state()
                            if self._using_dmabuf_wayland and (not is_stream or self._playback_state.loaded):
                                return self._retry_playback_with_fallback(
                                    file_path,
                                    file_duration,
                                    offset_seconds,
                                    is_stream,
                                    title,
                                    content_type,
                                    media_type,
                                )
                            if cached_youtube and youtube_cache is not None:
                                self._l.warning('Cached YouTube playback timed out, retrying yt-dlp')
                                youtube_cache.invalidate(file_path)
                                return self.play_file(file_path, file_duration, offset_seconds, is_stream,
                                                      title, content_type, media_type)
                            return False
                        response = self.input_check_fn()
                        if (
                            response
                            and not self.handle_runtime_command_outcome(response)
                            and not is_non_interrupting(response)
                        ):
                            self._pending_response = response
                            return False
                        time.sleep(0.05)
                    except Exception as e:
                        startup_limit = buffered_start_timeout if is_stream and self._playback_state.loaded else timeout_seconds
                        if time.monotonic() - start_time > startup_limit:
                            self._l.error('Error waiting for playback: {}'.format(e))
                            self._refresh_output_state()
                            if self._using_dmabuf_wayland and (not is_stream or self._playback_state.loaded):
                                return self._retry_playback_with_fallback(
                                    file_path,
                                    file_duration,
                                    offset_seconds,
                                    is_stream,
                                    title,
                                    content_type,
                                    media_type,
                                )
                            return False
                        time.sleep(0.05)

                self._refresh_output_state()
                if self._using_dmabuf_wayland:
                    try:
                        hwdec_current = self.mpv.hwdec_current
                    except Exception:
                        hwdec_current = None

                    if not hwdec_current or hwdec_current == 'no':
                        self._l.warning(
                            'DMA-BUF playback has no active hardware decoder; '
                            'retrying with GPU/copy-back'
                        )
                        return self._retry_playback_with_fallback(
                            file_path,
                            file_duration,
                            offset_seconds,
                            is_stream,
                            title,
                            content_type,
                            media_type,
                        )

                if is_video_playback and (
                    is_stream
                    or content_type in (None, 'feature')
                ):
                    match_display_refresh_rate(
                        self._current_video_fps(),
                        logger=self._l,
                        on_mode_change=self._reload_audio_output,
                    )

                if self.guide_queue is not None:
                    self.guide_queue.put({'type': 'source_fps', 'fps': self._current_video_fps()})
                self._release_transition()
                self._l.info('Playback ready in {:.3f}s: codec {}, direct output {}'.format(
                    time.monotonic() - start_time, self._source_codec, self._using_dmabuf_wayland))

                # Show Now Playing overlay for audio feature files
                self._l.info('Media type: {0}, Content type: {1}'.format(media_type, content_type))
                if media_type == 'audio' and content_type == 'feature':
                    self._show_now_playing(file_path)
                elif media_type == 'video':
                    self._close_now_playing()
                    self._metadata_deadline = (time.monotonic() + file_duration - (offset_seconds or 0)
                                               if file_duration else None)
                    self._metadata_token = self._metadata_worker.submit(file_path)

                return True
            else:
                self._l.error(
                    "Trying to play file {0} but it doesn't exist - check your configuration and try again.".format(file_path)
                )
                return False
        except Exception as e:
            self._l.exception(e)
            self._l.error(
                'Encountered unknown error attempting to play {} - please check your configurations.'.format(
                    file_path
                )
            )
            if self._using_dmabuf_wayland:
                return self._retry_playback_with_fallback(
                    file_path,
                    file_duration,
                    offset_seconds,
                    is_stream,
                    title,
                    content_type,
                    media_type,
                )
            return False

        finally:
            if not self._pending_response and not self._fallback_retry_active:
                self._release_transition()

    def _seek_with_verify(self, file_path, offset_seconds, timeout_seconds, tolerance=1.0, verify_window=2.0,
                          retry_delay=0.2):
        """
        Retry an absolute MPV seek until playback reaches the requested offset or time runs out

        :param file_path:       (str) media path included in diagnostic messages
        :param offset_seconds:  (float) target playback position in seconds
        :param timeout_seconds: (float) overall retry deadline in seconds
        :param tolerance:       (float) acceptable position error in seconds
        :param verify_window:   (float) idle verification interval before retrying a seek
        :param retry_delay:     (float) pause in seconds between attempts
        """

        def safe_prop(name, default=None):
            """
            Read an MPV property and use a fallback value if the client cannot provide it
            """
            try:
                return getattr(self.mpv, name)
            except Exception:
                return default

        deadline = time.time() + timeout_seconds
        attempt = 0

        while time.time() < deadline:
            attempt += 1

            try:
                self.mpv.command('seek', offset_seconds, 'absolute')
            except Exception as e:
                self._l.debug('Seek not accepted yet on {0}: {1} (attempt {2})'.format(file_path, e, attempt))
                time.sleep(retry_delay)
                continue

            patience = time.time() + verify_window
            while time.time() < deadline:
                pos = safe_prop('time_pos')
                if pos is not None and abs(pos - offset_seconds) <= tolerance:
                    self._l.info('Seek landed at {0:.2f} (target {1}, attempt {2})'.format(
                        pos, offset_seconds, attempt))
                    return
                if safe_prop('seeking'):
                    patience = time.time() + verify_window
                elif time.time() >= patience:
                    break  # idle and not landed -> dropped, re-issue
                time.sleep(0.05)

            self._l.debug('Seek to {0} on {1} did not land (attempt {2}); retrying'.format(
                offset_seconds, file_path, attempt))
            time.sleep(retry_delay)

        self._l.error(
            'Seek to {0} on {1} failed to land within {2}s; playback may be starting from the wrong position'.
            format(offset_seconds, file_path, timeout_seconds))

    def play_on_demand(self, entry_id):
        """
        Authorize a catalog title or saved YouTube upload and play it once

        :param entry_id: (int|dict) catalog record or saved YouTube channel/playlist video
        :return:         (PlayerOutcome) normal completion or a command interrupting playback
        """
        from fs42.tools.on_demand import OnDemand
        request = entry_id if isinstance(entry_id, dict) else {}
        try:
            youtube = isinstance(entry_id, dict) and entry_id.get('source') == 'youtube'
            if youtube:
                from fs42.tools.on_demand.youtube import YouTubeLibrary
                library = YouTubeLibrary()
                if 'playlist_id' in entry_id:
                    selection = library.get_playlist_selection(entry_id['playlist_id'], entry_id.get('video_id', ''))
                else:
                    selection = library.get_selection(entry_id.get('channel_id', ''), entry_id.get('video_id', ''))
            else:
                selection = OnDemand().get_selection(request.get('entry_id', entry_id))
        except (ValueError, RuntimeError) as error:
            self._l.warning('On Demand selection unavailable: {}'.format(error))
            return PlayerOutcome(PlayerState.SUCCESS)

        self._close_guide_overlay()
        network = selection['network_name']
        if network and self._parental_controls_required(network) and self.parental_unlocked_network != network:
            response = self.prompt_parental_controls(StationManager().station_by_name(network))
            if response.status != PlayerState.SUCCESS:
                return response

        history = PlaybackHistory()
        media_key = history.media_key(selection['file_path'], youtube=youtube)
        try:
            offset = 0 if request.get('start_over', False) else history.position(media_key)
        except Exception as error:
            self._l.warning('Could not read On Demand progress: {}'.format(error))
            offset = 0
        self._on_demand_controls = OnDemandPlaybackControls(
            self.mpv, self._send_playback_state, selection['title'],
            selection.get('source_label') or network or 'On Demand', history=history, media_key=media_key)
        previous_ytdl_format = self.mpv.ytdl_format if youtube else None
        previous_video_sync = self.mpv.video_sync if youtube else None
        try:
            if youtube:
                executable = os.path.join(sysconfig.get_path('scripts'), 'yt-dlp.exe' if os.name == 'nt' else 'yt-dlp')
                executable = executable if os.path.isfile(executable) else shutil.which('yt-dlp')
                if not executable:
                    raise RuntimeError('YouTube playback requires yt-dlp. Install the updated requirements.')
                self.mpv.command('change-list', 'script-opts', 'append', 'ytdl_hook-ytdl_path=' + executable)
                self.mpv.command('set_property', 'options/ytdl-raw-options', {'js-runtimes': 'node'})
                self.mpv.ytdl_format = YOUTUBE_FORMAT
                # Older Wayland presentation clocks jitter under display-resample;
                # keep YouTube at its native cadence against the audio clock.
                self.mpv.video_sync = 'audio'
                response = self.play_and_wait(selection['file_path'], loop=False, title=selection['title'], is_stream=True,
                                              offset_seconds=offset)
            else:
                response = self.play_and_wait(selection['file_path'], loop=False, title=selection['title'], offset_seconds=offset)
        except Exception as error:
            self._l.warning('On Demand playback failed: {}'.format(error))
            response = PlayerOutcome(PlayerState.FAILED)
        finally:
            controls = self._on_demand_controls
            self._on_demand_controls = None
            was_ready = controls.ready
            controls.stop(menu_visible=getattr(self, 'guide_visible', False), completed=response.status == PlayerState.SUCCESS)
            if was_ready:
                self._publish_guide_visibility()
            if youtube:
                self.mpv.ytdl_format = previous_ytdl_format
                self.mpv.video_sync = previous_video_sync
            self.parental_unlocked_network = None
        if response.status in (PlayerState.SUCCESS, PlayerState.FAILED):
            self._open_guide_overlay(page='on_demand')
        return response

    def play_and_wait(self, file_path, loop=True, title='Unknown', is_stream=False, offset_seconds=0):
        """
        Play a media file until interrupted, or until completion when looping is disabled

        :param file_path: (str) media file to play
        :param loop:      (bool) whether to repeat playback until interrupted
        :param title:     (str) title published to the playback status display
        :return:          (PlayerOutcome) command that interrupted playback
        """
        self._close_now_playing()
        self.mpv.loop_playlist = 'inf' if loop else 'no'
        self.mpv.vf = ''
        self.mpv.af = ''
        if not self.play_file(file_path, offset_seconds=offset_seconds, media_type='video', title=title, is_stream=is_stream):
            if self._pending_response:
                response = self._pending_response
                self._pending_response = None
                return response
            return PlayerOutcome(PlayerState.FAILED)

        controls = getattr(self, '_on_demand_controls', None)
        if controls:
            controls.ready = True
            controls.interact()
            self._tick_on_demand_controls(force=True)
            self._publish_guide_visibility()
        # Monitor playback until completion or an interrupting command
        while True:
            self._tick_on_demand_controls()
            self._poll_metadata_overlay()
            self._drain_guide_events()
            self._check_audio_clock()
            if not loop and self.mpv.eof_reached:
                self._close_now_playing()
                return PlayerOutcome(PlayerState.SUCCESS)
            time.sleep(0.05)
            response = self.input_check_fn()
            if response:
                if self.handle_runtime_command_outcome(response):
                    continue
                if is_non_interrupting(response):
                    self._l.debug('Ignoring non-interrupting command during playback: {0}'.format(response.payload))
                    continue
                self._close_now_playing()
                return response

    def _send_playback_state(self, state):
        """Reuse the retained browser surface without moving the full-screen video into a preview."""
        queue = getattr(self, 'guide_queue', None)
        if queue:
            try:
                queue.put({'type': 'playback_state', 'state': state})
            except (OSError, ValueError) as error:
                self._l.debug('Playback overlay is unavailable: {}'.format(error))

    def _tick_on_demand_controls(self, force=False):
        controls = getattr(self, '_on_demand_controls', None)
        if controls:
            try:
                controls.tick(menu_visible=getattr(self, 'guide_visible', False), force=force)
            except Exception as error:
                self._l.debug('Could not update playback controls: {}'.format(error))

    def play_file_list(self, file_list):
        """
        Shuffle existing media files into a looping MPV playlist

        :param file_list: (list) candidate media paths; missing files are omitted
        :return:          (bool) whether a nonempty playlist was started successfully
        """

        try:
            # Filter out any files that don't exist
            valid_files = [f for f in file_list if os.path.exists(f)]

            if not valid_files:
                self._l.error('No valid audio files found in playlist')
                return False

            random.shuffle(valid_files)

            self._l.info('Starting shuffle playlist with {} files'.format(len(valid_files)))

            # Clear any existing playlist and load the files
            self.current_playing_file_path = 'playlist'

            self.mpv.command('playlist-clear')

            # Load files using loadfile with 'append' flag
            for i, file_path in enumerate(valid_files):
                self._l.debug('Adding to playlist: {}'.format(file_path))
                if i == 0:
                    self.mpv.command('loadfile', file_path, 'replace')
                else:
                    self.mpv.command('loadfile', file_path, 'append')

            self.mpv.loop_playlist = 'inf'
            self._l.info('Starting playlist playback')

            return True

        except Exception as e:
            self._l.exception(e)
            self._l.error('Error starting playlist: {}'.format(e))
            return False

    def _apply_vfx(self, current_time):
        """
        Resolve station playback effects and update MPV video and audio filters
        """
        vfx = None
        if 'video_scramble_fx' in self.station_config:
            vfx = self.station_config['video_scramble_fx']
        elif 'station_fx' in self.station_config:
            vfx = 'station_fx'
            self.scramble_effects['station_fx'] = self.station_config['station_fx']

        # check if one is set on the slot and override if so
        slot = slot_reader.get_slot(self.station_config, current_time)
        if slot and 'video_scramble_fx' in slot:
            if slot['video_scramble_fx'] in self.scramble_effects:
                vfx = slot['video_scramble_fx']
            else:
                vfx = None

        if vfx:
            if vfx in self.scramble_effects:
                self.mpv.vf = self.scramble_effects[vfx]
                self.skip_reception_check = True
                if vfx == 'horizontal_line':
                    self.scrambler = HLScrambledVideoFilter()
                elif vfx == 'diagonal_lines':
                    self.scrambler = DiagonalScrambledVideoFilter()
                elif vfx == 'color_inversion':
                    self.scrambler = ColorInvertedScrambledVideoFilter()
                elif vfx == 'chunky_scramble':
                    self.scrambler = ChunkyScrambledVideoFilter()
            else:
                self._l.warning("Scrambler effect '{}' does not exist.".format(
                    self.station_config['video_scramble_fx']))
        else:
            self.skip_reception_check = False
            self.mpv.vf = ''
            self.scrambler = None

        # Apply audio scramble filter if configured
        afx = None
        if 'audio_scramble_fx' in self.station_config:
            afx = self.station_config['audio_scramble_fx']
        if slot and 'audio_scramble_fx' in slot:
            afx = slot['audio_scramble_fx']
        new_afx = self.audio_scramble_effects.get(afx) if afx else None
        if self._active_afx and self._active_afx != new_afx:
            self.mpv.command('af', 'remove', self._active_afx)
            self._active_afx = None
        if new_afx and new_afx != self._active_afx:
            self.mpv.command('af', 'add', new_afx)
            self._active_afx = new_afx
        elif afx and afx not in self.audio_scramble_effects:
            self._l.warning("Audio scramble effect '{}' does not exist.".format(afx))

    def play_image(self, duration):
        """
        Reserve the image-playback interface; the current implementation performs no action
        """
        pass

    def show_guide(self, guide_config):
        """
        Run the guide channel in a child process with optional background audio

        :param guide_config: (dict) guide appearance and audio settings
        :return:             (PlayerOutcome) input command that ends guide playback
        """
        # create the pipe to communicate with the guide channel
        queue = multiprocessing.Queue()
        guide_process = multiprocessing.Process(
            target=guide_channel_runner,
            args=(
                guide_config,
                queue,
            ),
        )
        guide_process.start()

        if 'play_sound' in guide_config and guide_config['play_sound']:
            sound_to_play = guide_config['sound_to_play']

            # Normalize sound_to_play to always be a list
            if isinstance(sound_to_play, str):
                # Check if it's a directory (with or without trailing slash)
                if os.path.isdir(sound_to_play):
                    # Find all mp3 files in the directory
                    mp3_files = glob.glob(os.path.join(sound_to_play, '*.mp3'))
                    if mp3_files:
                        sound_to_play = sorted(mp3_files)
                        self._l.info('Expanded directory {0} to {1} mp3 files'.format(
                            guide_config['sound_to_play'], len(sound_to_play)))
                    else:
                        self._l.error('Directory {} contains no mp3 files'.format(sound_to_play))
                        sound_to_play = []
                else:
                    # Single file - wrap in a list
                    sound_to_play = [sound_to_play]
            elif not isinstance(sound_to_play, list):
                self._l.error('Invalid sound_to_play configuration: {}'.format(type(sound_to_play)))
                sound_to_play = []

            # Now sound_to_play is always a list
            if len(sound_to_play) == 0:
                # No valid files
                self.mpv.stop()
                self.current_playing_file_path = None
            elif len(sound_to_play) == 1:
                # Single file - use the simple play_file method
                self._l.info('Playing guide audio from single file: {}'.format(sound_to_play[0]))
                playing = self.play_file(sound_to_play[0])
                if not playing:
                    self.mpv.stop()
                    self.current_playing_file_path = None
            else:
                # Multiple files - use shuffle playlist
                self._l.info('Playing guide audio as shuffle playlist with {} files'.format(len(sound_to_play)))
                playing = self.play_file_list(sound_to_play)
                if not playing:
                    self.mpv.stop()
                    self.current_playing_file_path = None
        else:
            self.mpv.stop()
            self.current_playing_file_path = None

        # update status
        update_status_socket(
            'playing',
            self.station_config['network_name'],
            self.station_config['channel_number'],
            self.station_config['network_name'],
            timestamp=StationManager().server_conf['date_time_format'],
            content_type='guide',
        )
        keep_going = True
        while keep_going:
            time.sleep(0.05)
            response = self.input_check_fn()
            if response:
                if self.handle_runtime_command_outcome(response):
                    continue
                if is_non_interrupting(response):
                    self._l.debug('Ignoring non-interrupting command on guide channel: {}'.format(
                        response.payload))
                    continue
                self._l.info('Sending the guide channel shutdown command')
                queue.put(GuideCommands.hide_window)
                guide_process.join()
                return response

        return PlayerOutcome(PlayerState.SUCCESS)

    def stop_player(self):
        """
        Stop MPV playback and clear the current media path
        """
        try:
            self.mpv.stop()
            self.current_playing_file_path = None
        except Exception:
            self._l.error('Failed to stop player - might not be running')

    def show_web(self, web_config, blocking=True):
        """
        Launch a browser channel and optionally wait for its duration or an interrupting command

        :param web_config: (dict) page URL, display options, and optional duration in seconds
        :param blocking:   (bool) whether to monitor the page until completion or interruption
        :return:           (PlayerOutcome) startup result or outcome ending the browser channel
        """
        if not WEB_RENDER_AVAILABLE:
            self._l.error('Web rendering not available - PySide6 not installed')
            msg = 'Web rendering requires PySide6 to be installed and configured. Please check documentation.'
            return PlayerOutcome(PlayerState.EXIT_COMMAND, msg)

        ctx = multiprocessing.get_context('spawn')

        # create the pipe to communicate with the web channel
        self.web_queue = ctx.Queue()
        self.web_process = ctx.Process(
            target=web_render_runner,
            args=(
                web_config,
                self.web_queue,
            ),
        )
        self.web_process.start()

        # Stop any currently playing content
        self.mpv.stop()
        self.current_playing_file_path = None

        # update status
        update_status_socket(
            'playing',
            self.station_config['network_name'],
            self.station_config['channel_number'],
            self.station_config['network_name'],
            timestamp=StationManager().server_conf['date_time_format'],
            content_type='web',
        )

        if not blocking:
            return PlayerOutcome(PlayerState.SUCCESS)

        # Check if duration is specified for auto-bumps
        duration = web_config.get('duration')
        stop_time = None
        if duration:
            stop_time = datetime.datetime.now() + datetime.timedelta(seconds=duration)
            self._l.info('Web content will auto-stop after {} seconds'.format(duration))

        keep_going = True
        while keep_going:
            time.sleep(0.05)

            # Check if duration has expired
            if stop_time and datetime.datetime.now() >= stop_time:
                self._l.info('Web content duration expired, shutting down')
                try:
                    self.web_queue.put('hide_window')
                    self._l.info('Sent hide_window message to web process')
                    self.web_process.join(timeout=3)  # Wait up to 3 seconds
                    if self.web_process.is_alive():
                        self._l.warning('Web process did not terminate gracefully, forcing termination')
                        self.web_process.terminate()
                        self.web_process.join(timeout=1)
                    self._l.info('Web process terminated successfully')
                except Exception as e:
                    self._l.error('Error shutting down web process: {}'.format(e))
                finally:
                    self.web_process = None
                    self.web_queue = None
                return PlayerOutcome(PlayerState.SUCCESS)

            response = self.input_check_fn()
            if response:
                # Check if this is a web_key command - forward to web process
                if self.handle_runtime_command_outcome(response):
                    continue
                if is_non_interrupting(response):
                    self._l.debug('Ignoring non-interrupting command on web channel: {}'.format(response.payload))
                else:
                    self._l.info('Sending the web channel shutdown command')
                    self.web_queue.put('hide_window')
                    self.web_process.join()
                    self.web_process = None
                    self.web_queue = None
                    return response
        return PlayerOutcome(PlayerState.SUCCESS)

    def schedule_panic(self, network_name):
        """
        Attempt a one-day schedule extension under the build lock after programming runs out
        """
        self._l.critical('*********************Schedule Panic*********************')
        self._l.critical(
            'Schedule not found for {} - attempting to generate a one-day extention'.format(network_name))
        if self.schedule_lock:
            self.schedule_lock.acquire()
        try:
            schedule = LiquidSchedule(StationManager().station_by_name(network_name))
            schedule.add_days(1)
            self._l.warning('Schedule extended for {} - reloading schedules now'.format(network_name))
            LiquidManager().reload_schedules()
        except Exception as e:
            self._l.error('Schedule panic failed for {0}: {1}'.format(network_name, e))
        finally:
            if self.schedule_lock:
                self.schedule_lock.release()

    def play_slot(self, network_name, when):
        """
        Resolve and play the current scheduled program, requesting PIN entry or schedule repair when needed

        :param network_name: (str) station to play
        :param when:         (datetime) broadcast time used to join the schedule
        :return:             (PlayerOutcome) playback result or requested player-state transition
        """
        liquid = LiquidManager()

        if self._parental_controls_required(network_name):
            if self.parental_unlocked_network != network_name:
                return PlayerOutcome(PlayerState.PARENTAL_CONTROLS, network_name)

        try:
            play_point = liquid.get_play_point(network_name, when)
            self._current_playing = play_point
        except (ScheduleNotFound, ScheduleQueryNotInBounds):
            self.schedule_panic(network_name)
            self._l.warning('Schedules reloaded - retrying play for: {}'.format(network_name))
            # fail so we can return and try again
            return PlayerOutcome(PlayerState.FAILED)

        if play_point is None:
            self.current_playing_file_path = None
            self.current_playing_block_title = None
            return PlayerOutcome(PlayerState.FAILED)

        return self._play_from_point(play_point)

    def _play_from_point(self, play_point):
        """
        Play the remaining timed plan while handling input, effects, overlays, and unavailable streams

        :param play_point: (PlayPoint) active plan entry and elapsed offset at tune-in
        :return:           (PlayerOutcome) completed playback or an interrupting command
        """
        # Fade to black duration before commercial breaks (in seconds)
        FADE_DURATION = 0.5
        fade_active = False

        # Close any existing now playing overlay when starting a new play point
        # This handles channel changes and ensures clean state
        self._close_now_playing()

        if len(play_point.plan):
            initial_skip = play_point.offset

            # iterate over the slice from index to end
            for entry in play_point.plan[play_point.index :]:
                self._l.info('Starting entry at {0}'.format(datetime.datetime.now().strftime('%H:%M:%S.%f')[:-3]))
                self._l.info('Playing entry {0}'.format(entry))
                self._l.info('Initial Skip: {0}'.format(initial_skip))
                total_skip = entry.skip + initial_skip

                is_stream = False

                if hasattr(entry, 'is_stream'):
                    is_stream = entry.is_stream

                title = play_point.block_title
                content_type = getattr(entry, 'content_type', 'feature')  # Get content_type from entry, default to 'feature'
                media_type = getattr(entry, 'media_type', 'video')  # Get media_type from entry, default to 'video'
                worked = self.play_file(entry.path, file_duration=entry.duration, offset_seconds=total_skip,
                                        is_stream=is_stream, title=title, content_type=content_type,
                                        media_type=media_type)
                if self._pending_response:
                    response = self._pending_response
                    self._pending_response = None
                    return response
                stream_is_down = False
                last_osd_refresh = 0.0
                next_stream_retry = time.monotonic() + 10.0
                if not worked:
                    if is_stream:
                        self._l.warning('Stream unavailable, activating fallback: {0}'.format(entry.path))
                        stream_is_down = True
                        last_osd_refresh = time.time()
                        self._show_stream_down()
                    else:
                        return PlayerOutcome(PlayerState.FAILED)
                # Seek now happens inside play_file() before overlay is shown

                # Querying MPV duration immediately after a load can block for
                # seconds while a network-backed file is still settling. Defer
                # clipping detection until just before the fade window so the
                # channel-change input loop becomes responsive immediately.
                is_clipped = False
                clip_checked = False

                if entry.duration:
                    self._l.info('Monitoring for: {0}'.format(entry.duration - initial_skip))

                    # Calculate target end time using wall clock
                    target_end_time = datetime.datetime.now() + datetime.timedelta(seconds=(entry.duration - initial_skip))
                    self._l.info('Target end time: {0}'.format(target_end_time.strftime('%H:%M:%S.%f')[:-3]))
                    stream_down_message = (self.station_config.get('stream_down_message', 'TECHNICAL DIFFICULTIES')
                                           if self.station_config else 'TECHNICAL DIFFICULTIES')

                    # this is our main event loop
                    keep_waiting = True
                    while keep_waiting:
                        self._poll_metadata_overlay()
                        self._drain_guide_events()
                        self._check_audio_clock()
                        if not self.skip_reception_check:
                            self.update_reception()
                        else:
                            if self.scrambler:
                                self.mpv.vf = self.scrambler.update_filter()

                        # Calculate time remaining based on wall clock
                        time_remaining = (target_end_time - datetime.datetime.now()).total_seconds()

                        # Recover a stalled decoder or connection without replacing MPV.
                        if worked and media_type == 'video' and time_remaining > 3.0:
                            action = self._playback_state.check_health(self.mpv, is_stream=is_stream)
                            if action:
                                self._l.warning('Recovering stalled playback: {} ({})'.format(entry.path, action))
                                if is_stream:
                                    worked = self.play_file(entry.path, file_duration=entry.duration,
                                                            offset_seconds=0, is_stream=True, title=title,
                                                            content_type=content_type, media_type=media_type)
                                else:
                                    elapsed = (entry.duration - initial_skip) - time_remaining
                                    worked = self._retry_playback_with_fallback(
                                        entry.path, entry.duration, total_skip + max(0.0, elapsed),
                                        False, title, content_type, media_type)
                                if self._pending_response:
                                    response = self._pending_response
                                    self._pending_response = None
                                    return response
                                if not worked:
                                    if not is_stream:
                                        return PlayerOutcome(PlayerState.FAILED)
                                    stream_is_down = True
                                    next_stream_retry = time.monotonic() + 10.0
                                    self._show_stream_down()

                        # Determine clipping shortly before it matters. At this
                        # point MPV has been playing long enough for duration to
                        # be available without stalling a channel change.
                        if (
                            not clip_checked
                            and 0 < time_remaining <= FADE_DURATION + 1.0
                        ):
                            clip_checked = True
                            try:
                                actual_file_duration = self.mpv.duration
                                stop_position = total_skip + (
                                    entry.duration - initial_skip
                                )
                                is_clipped = (
                                    stop_position < actual_file_duration - 0.5
                                )
                                self._l.info(
                                    'File duration: {:.2f}s, stop at: {:.2f}s, '
                                    'clipped: {}'.format(
                                        actual_file_duration,
                                        stop_position,
                                        is_clipped,
                                    )
                                )
                            except Exception as e:
                                self._l.debug(
                                    'Could not determine if clipped: {}'.format(e)
                                )
                                is_clipped = False

                        # Initiate fade-to-black effect when entering fade window.
                        if 0 < time_remaining <= FADE_DURATION and not fade_active and is_clipped:
                            self._l.info('Starting fade with {0:.2f}s remaining'.format(time_remaining))

                            # Use MPV's built-in fade filter with duration
                            # Fade video to black (only if not using scramble effects)
                            if not self.skip_reception_check:
                                try:
                                    # Use fade filter: fade out to black over remaining time
                                    self.mpv.vf = 'fade=t=out:st=0:d={0}'.format(time_remaining)
                                except Exception as e:
                                    self._l.debug('Could not set video fade filter: {0}'.format(e))

                            fade_active = True

                        # Detect stream drop mid-playback and show fallback
                        if is_stream and not stream_is_down:
                            try:
                                if self.mpv.time_pos is None:
                                    self._l.warning('Stream dropped mid-playback: {0}'.format(entry.path))
                                    stream_is_down = True
                                    last_osd_refresh = 0.0
                                    self._show_stream_down()
                            except Exception:
                                pass
                        elif is_stream and stream_is_down:
                            _now = time.time()
                            if _now - last_osd_refresh >= 8.0:
                                try:
                                    self.mpv.command('show-text', stream_down_message, 10000)
                                except Exception:
                                    pass
                                last_osd_refresh = _now

                        # Retry unavailable live sources while continuing to service input.
                        if (is_stream and stream_is_down and time_remaining > 3.0
                                and time.monotonic() >= next_stream_retry):
                            next_stream_retry = time.monotonic() + 10.0
                            worked = self.play_file(entry.path, file_duration=entry.duration, offset_seconds=0,
                                                    is_stream=True, title=title, content_type=content_type,
                                                    media_type=media_type)
                            if self._pending_response:
                                response = self._pending_response
                                self._pending_response = None
                                return response
                            if worked:
                                stream_is_down = False
                                self.mpv.command('show-text', '', 1)
                            else:
                                self._show_stream_down()

                        if time_remaining <= 0:
                            if self.web_process:
                                try:
                                    self.web_queue.put('hide_window')
                                    self.web_process.join(timeout=3)
                                    if self.web_process.is_alive():
                                        self._l.warning('Web process did not terminate gracefully, forcing termination')
                                        self.web_process.terminate()
                                        self.web_process.join(timeout=1)
                                except Exception as e:
                                    self._l.error('Error shutting down web process: {0}'.format(e))
                                finally:
                                    self.web_process = None
                                    self.web_queue = None
                            keep_waiting = False
                        else:
                            # debounce time
                            time.sleep(0.05)
                            response = self.input_check_fn()
                            if response:
                                if self.handle_runtime_command_outcome(response):
                                    continue
                                if is_non_interrupting(response):
                                    self._l.debug('Ignoring non-interrupting command during slot: {0}'.format(response.payload))
                                    continue
                                if response.status == PlayerState.CHANNEL_CHANGE:
                                    if stream_is_down:
                                        try:
                                            self.mpv.command('show-text', '', 1)
                                        except Exception:
                                            pass
                                    if self.web_process:
                                        try:
                                            self.web_queue.put('hide_window')
                                            self.web_process.join(timeout=2)
                                            if self.web_process.is_alive():
                                                self._l.warning('Web process did not terminate gracefully on channel change; '
                                                                'forcing termination')
                                                self.web_process.terminate()
                                                self.web_process.join(timeout=1)
                                        except Exception as e:
                                            self._l.error('Error shutting down web process on channel change: {0}'.format(e))
                                        finally:
                                            self.web_process = None
                                            self.web_queue = None
                                return response
                else:
                    return PlayerOutcome(PlayerState.FAILED)

                # Log timing for debugging inter-entry delays
                self._l.info('Segment ended at {0}'.format(datetime.datetime.now().strftime('%H:%M:%S.%f')[:-3]))

                # Reset fade state for next segment
                fade_active = False

                initial_skip = 0

            self._l.info('Done playing block')
            return PlayerOutcome(PlayerState.SUCCESS)
        else:
            self.current_playing_file_path = None
            return PlayerOutcome(PlayerState.FAILED, 'Failure getting index...')

    def get_current_path(self):
        """
        Return the current media filename without its extension, or None when nothing is playing
        """
        if self.current_playing_file_path:
            basename = os.path.basename(self.current_playing_file_path)
            title, _ = os.path.splitext(basename)
            return title
        return None


    def _poll_metadata_overlay(self):
        """
        Display completed metadata only if its source is still active
        """
        result = self._metadata_worker.poll()
        if result is None:
            return
        token, data = result
        if token != self._metadata_token or data is None:
            return
        duration = (self._metadata_deadline - time.monotonic()
                    if self._metadata_deadline is not None else None)
        if duration is not None and duration <= 0:
            return
        try:
            from fs42.tools.media import nfo_agent
            self.now_playing_panel = nfo_agent.show_overlay(data, play_duration=duration)
        except Exception as exc:
            self._l.debug('Could not show optional metadata: {}'.format(exc))

    def _drain_guide_events(self):
        """
        Consume renderer acknowledgements and output changes without blocking input
        """
        if self._guide_reply is None:
            return
        while True:
            try:
                message = self._guide_reply.get_nowait()
            except Empty:
                break
            kind = message.get('type')
            if kind == 'renderer_ready':
                self._presentation_ready = True
            elif kind == 'preview_box':
                box = message['box']
                if box != self._preview_box:
                    self._preview_box = box
                    self._l.info('Guide content bounds: {}'.format(box))
                    if self.guide_visible and self._guide_video_layout is not None:
                        apply_guide_preview(self.mpv, logger=self._l, box=box)
            elif kind == 'frame_ready':
                self._transition_ack = message['token']
            elif kind == 'frame_failed':
                self._transition_ack = message['token']
                self._transition_active = False
            elif kind == 'audio_reload':
                self._reload_audio_output()

    def _hold_previous_frame(self):
        """
        Retain the decoded picture above MPV before stopping the old decoder
        """
        self._drain_guide_events()
        if self._transition_active or not self._presentation_ready or self.guide_queue is None:
            return
        try:
            if not self.mpv.video_out_params:
                return
            self._transition_token += 1
            path = os.path.join(self._frame_dir.name, 'frame-{}.jpg'.format(self._transition_token % 2))
            self.mpv.command('screenshot-to-file', path, 'video')
            self._transition_active = True
            message = {'type': 'hold_frame', 'path': path, 'token': self._transition_token}
            if self.guide_visible:
                message['preview_box'] = self._preview_box
            self.guide_queue.put(message)
            deadline = time.monotonic() + 0.25
            while self._transition_ack != self._transition_token and time.monotonic() < deadline:
                self._drain_guide_events()
                time.sleep(0.005)
        except Exception as exc:
            self._l.debug('Could not retain previous frame: {}'.format(exc))

    def _release_transition(self):
        """
        Reveal the new native video after the first playback cycle is ready
        """
        if self._transition_active and self.guide_queue is not None:
            self.guide_queue.put({'type': 'release_frame'})
        self._transition_active = False

    def _on_output_selected(self, data):
        """
        Record the codec-aware output chosen by MPV before decoder creation
        """
        args = data.get('args', [])
        if len(args) == 3 and args[0] == 'fs42-output':
            self._using_dmabuf_wayland = args[1] == 'dmabuf-wayland'
            self._source_codec = args[2]

    def _refresh_output_state(self):
        """
        Synchronize recovery decisions with the actual MPV output
        """
        outputs = self.mpv.vo or []
        self._using_dmabuf_wayland = any(
            output.get('name') == 'dmabuf-wayland' for output in outputs)

    def _prepare_playback_load(self):
        """
        Enter idle before clearing readiness for the next file
        """
        self._hold_previous_frame()
        self.mpv.command('stop')
        deadline = time.monotonic() + 0.5
        while not self.mpv.idle_active and time.monotonic() < deadline:
            time.sleep(0.005)
        self._playback_state.begin()
        self.mpv.command('script-message-to', 'playback', 'force-fallback',
                         'yes' if self._fallback_retry_active else 'no')

    def _reload_audio_output(self):
        """
        Reopen audio after an HDMI mode change without reloading the media
        """
        try:
            if self.mpv.audio_params:
                self.mpv.command('ao-reload')
                self._last_audio_reload = time.monotonic()
                self._audio_clock_sample = None
                self._l.info('Reopened audio output after HDMI change or stalled audio clock')
        except Exception as exc:
            self._l.warning('Could not reopen audio output: {}'.format(exc))

    def _check_audio_clock(self):
        """
        Recover an audio device whose clock stops while playback remains active
        """
        now = time.monotonic()
        if now < self._next_audio_clock_check:
            return
        self._next_audio_clock_check = now + 1.0
        if now - self._last_audio_reload < 10.0:
            return
        sample = self._audio_clock_sample
        try:
            audio_pts = self.mpv.audio_pts
            if audio_pts is None or self.mpv.pause or self.mpv.paused_for_cache:
                self._audio_clock_sample = None
                return
            if sample and abs(audio_pts - sample[1]) < 0.001:
                if now - sample[0] >= 3.0:
                    self._l.warning('Audio clock stopped for %.1f seconds; reopening output',
                                    now - sample[0])
                    self._reload_audio_output()
            else:
                self._audio_clock_sample = (now, audio_pts)
        except Exception:
            self._audio_clock_sample = None
