# Scheduled YouTube channels and playlists

FieldStation42 can build standard station catalogs from public YouTube channels, public
playlists, or both. The existing LiquidSchedule engine selects videos by tag and
least-used count. Videos stream through MPV at airtime; catalog refreshes do not download
video files.

## Station configuration

Specify channel sources with `youtube_channels` and playlist sources with
`youtube_playlists`. Each source needs a `url` and a `tag`. Both lists are optional,
but a YouTube-backed station needs at least one nonempty list.

```json
{
    "youtube_video_limit": 150,
    "youtube_playlist_video_limit": 500,
    "youtube_min_duration": 600,
    "youtube_channels": [
        {
            "url": "https://www.youtube.com/@SummoningSalt",
            "tag": "summoning_salt"
        }
    ],
    "youtube_playlists": [
        {
            "url": "https://www.youtube.com/playlist?list=YOUR_PLAYLIST_ID",
            "tag": "summoning_salt"
        }
    ]
}
```

Place these settings inside the station's `station_conf` object. The playlist URL shown
above is a placeholder; substitute a real public playlist.

### How videos are mixed

Playlist entries are imported into the same catalog as channel uploads. The `tag`
controls how the existing hourly scheduler finds them.

- **Use an existing tag** (e.g. `summoning_salt`) to mix new playlist videos into
  that creator's existing pool without changing the hourly schedule.
- **Use a new tag** (e.g. `curated_speedruns`) to make the playlist a separate
  pool. Also include that tag in the desired `day_templates` or hourly `tags`
  arrays, or its videos will not be selected.
- `random_tags: true` chooses uniformly among configured tags on each selection.
  Within a tag, the scheduler selects among eligible videos with the lowest recorded
  play count. It does not follow playlist order.

The same video may appear in multiple sources. FS42 stores it once per station, keeping
its existing catalog ID and tag. Channel sources are processed before playlist sources;
among playlists the first source wins for newly discovered duplicates. This protects
existing scheduled programming. A duplicate video does not acquire multiple tags.

### Filtering and limits

Both source types use the same minimum duration (600 seconds by default), reject live
or unavailable videos where their metadata indicates this, and exclude titles matching
`VOD`, `livestream`, `full stream`, or `stream archive`. A playlist does not
override these filtering rules.

The importer reads up to 150 recent channel uploads per source by default, and up to
500 items per playlist by default. These limits can be changed with
`youtube_video_limit` and `youtube_playlist_video_limit`. For playlists, items
beyond the configured limit are not imported. Both extract metadata through the
existing `YouTubeLibrary._extract` method.

Only publicly accessible YouTube videos are supported. Deleted, private, or
region-restricted videos may be missing or fail at playback.

### Refresh and schedule coverage

The existing daily `fs42-youtube-refresh.timer` refreshes catalog entries. The live
schedule agent refreshes sources again before extending the saved schedule. New playlist
videos are eligible when additional programming is generated; existing schedule
airtimes remain unchanged.

To refresh immediately:

```bash
cd /home/aberg/FieldStation42
env/bin/python -m fs42.tools.catalog.youtube_catalog
```

If adding the first source to an otherwise empty station, initialize its schedule with
`--days 7`. Otherwise preserve the current schedule and let the schedule agent extend
it normally.

The `fs42-youtube-cache.timer` prepares direct playback URLs for upcoming programs
regardless of whether their catalog source was a channel or a playlist.

For a working station example, see `confs/examples/speedrun_history.json`.
