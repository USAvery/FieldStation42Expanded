# Scheduled YouTube Channels

FieldStation42 can populate a standard scheduled station with video metadata from
YouTube and stream its scheduled programs through the existing MPV player. The guide
uses FS42's normal schedules, with actual program titles and times.

## Speedrun History

Copy `confs/examples/speedrun_history.json` to `confs/speedrun_history.json`.
The included configuration creates a channel on number **50** using these five
creator feeds:

- Summoning Salt
- Abyssoft
- Lowest Percent
- OneShortEye
- Bismuth

Change `channel_number` if 50 is already in use. The configuration uses a
weighted random rotation, with its selection frequencies set by the repeated
catalog tags in the `day_templates.all_day.6.tags` list.

This is a **standard** FS42 station with a YouTube-sourced catalog, not an FS42
`streaming` station. It uses the existing SQLite catalog, liquid schedule,
guide, and live schedule agent. Videos are **not downloaded**.

## Install

Install or update dependencies in the FS42 environment:

```bash
./env/bin/python3 -m pip install -r install/requirements.txt
```

The installed `yt-dlp` executable must be available to MPV. The player adds
the Python environment's executable directory to PATH when it creates MPV.

For an initial catalog and rolling schedule:

```bash
./env/bin/python3 -m fs42.youtube_update --station "Speedrun History" --days 7
```

If this is a new station, restart the FS42 server/player after installing its
configuration so its station list is reloaded.

### Daily refresh

The service templates `fs42-youtube-update.service` and
`fs42-youtube-update.timer` work with the existing
`install/install_services.sh` installer. On a machine already running user
services, reinstall the templates and activate the timer:

```bash
bash install/install_services.sh
systemctl --user enable --now fs42-youtube-update.timer
systemctl --user start fs42-youtube-update.service
journalctl --user -u fs42-youtube-update.service -n 60 --no-pager
```

The timer runs daily at approximately 2 AM, with a randomized delay and an
early run after boot. The updater maintains at least seven days of future
programming, extending from the existing end of the schedule. Existing
programs are not rescheduled each time the catalog refreshes. FS42's live
schedule agent, if enabled, continues to work independently.

## Playback

MPV uses its bundled ytdl hook and the installed `yt-dlp` executable to
resolve video watch URLs when each program starts. Videos are scheduled
using their actual durations. Joining a currently airing program seeks to
the expected elapsed position. YouTube network failures invoke the existing
stream-unavailable display and playback retry path, with retries seeking to
the current scheduled position.

Playback depends on YouTube availability and may require updating `yt-dlp`
when YouTube changes. A Pi 4 is configured to prefer H.264 streams up to 720p
for this channel.

## Configuration

- `youtube_channels`: list of `{ "tag": "...", "url": "..." }` feed mappings.
- `youtube_max_videos`: maximum recent uploads inspected per creator.
- `youtube_min_duration`: minimum video duration in seconds.
- `youtube_duration_probes`: extra duration lookups when a listing omits them.
- `youtube_exclude_titles`: case-insensitive title text to skip.
- `youtube_cookies_file`: optional local cookie file, not committed to Git.

The updater skips unavailable and short uploads and live content when metadata
identifies it. It preserves previously discovered videos when a source refresh
fails; catalog entries are updated without replacing their SQLite IDs because
scheduled blocks reference those IDs. A removed or restricted YouTube video
can still fail at playback time. The local FS42 guide remains available while
YouTube is unavailable.

The `--dry` option previews a refresh without changing the catalog or
schedule. The refresh updates only stations with `youtube_channels`.
