# Silo gateway

Poptonium can serve [Silo](https://github.com/Silo-Server/silo-server) as a second media
server next to Plex. Set `SILO_URL` (admin: Integrations, Silo) to the Silo address this
service can reach, e.g. `http://silo:8080`. Empty means no Silo; Plex is unaffected either
way.

The apps keep their Plex code: they point their server URL at `<backend>/silo`, and the
gateway answers the Plex Media Server calls they make from Silo's `/api/v2`.

## Sign-in

`POST /silo/auth/login {username, password, profile_id?, pin?, device_name?, device_id?}`

- Several profiles and none chosen (or a PIN-locked one without `pin`):
  `{needs_profile: true, profiles: [{id, name, has_pin, avatar_url}]}`. Ask again with
  `profile_id` (and `pin`).
- Otherwise: `{token, user, profile, server}`. Send `token` (`psg_...`) as `X-Plex-Token`
  everywhere, like a Plex token. It never expires on its own.

Silo only lets admins create API keys and none of the user scopes cover playback, so the
gateway keeps the Silo login session itself: the SQLite row holds the refresh token, the
profile and its PIN proof, keyed by the SHA-256 of the gateway token. Access tokens are
refreshed ahead of expiry and on a 401; when Silo refuses the refresh the token stops
working (401) and the app signs in again. `POST /silo/auth/logout` ends the Silo session.

Other account endpoints: `GET /silo/account`, `GET|PUT /silo/account/profile`
(plex.tv profile shape: `defaultSubtitleLanguage`, `autoSelectSubtitle`), `GET /silo/watchlist`,
`PUT|DELETE /silo/watchlist/{ratingKey}`.

Silo tokens pass every gated backend endpoint; per-user stores key them as
`silo:<user>:<profile>`.

## Ids

- `ratingKey` is the Silo content id (a string such as `movie-tmdb-438631`).
- `Media.id` and `Part.id` are the Silo media file id.
- `Stream.id` packs file and track: `file_id * 1000 + n` (video 0, audio 10 + ordinal,
  subtitles 200 + Silo's combined subtitle ordinal). Ids that would pass 2^30 are folded
  into 31 bits and kept in a lookup table.
- `playQueueID`, `playQueueItemID` and search tag ids are small integers.

## Playback

`/video/:/transcode/universal/decision` starts a Silo playback session (protocol v3) and
answers a Plex decision:

| Silo delivery | Plex answer | Play |
|---|---|---|
| `original_http` | 1000, `Part.decision=directplay` | `Part.key` (byte ranges) |
| `server_remux_progressive` | 1001, `Media.protocol=http` | `.../start` |
| `server_remux_hls`, `server_transcode_hls` | 1001, `Media.protocol=hls` | `.../start.m3u8` |
| refused | 3000 and Silo's reason | |

`Media.timelineOffset` and `Media.playerStart` say where the stream sits on the media
timeline. Silo has no progressive transcode: a re-encode is always HLS. The `session` id
(and `X-Plex-Session-Identifier`) name the Silo session; a `start` with the same query
reuses it.

Client capabilities come from `clientCapabilities` (Silo's ClientCodecCapabilitiesV3 JSON,
passed through) or are derived from `X-Plex-Client-Profile-Extra`, `X-Plex-Platform`,
`directPlay`, `directStream`, `directStreamAudio`, `maxVideoBitrate` and
`videoResolution`. Stream choices come from `PUT /library/parts/{id}`; `subtitles=burn`
burns image subtitles in.

All media flows through the gateway. Playlists are rewritten so every URI is a gateway
URL carrying `X-Plex-Token`. Whole subtitle tracks: `GET /library/streams/{id}` with
`.srt`/`.vtt`/`.ass` or `format=`. `/:/timeline` reports progress and stops the session on
`state=stopped`; sessions also stop on `.../stop`, when a new decision replaces them, and
after 5 idle minutes.

## Backend features

- `/sections/resolved` and `/cast/screen?server=silo` resolve sections through the gateway
  as the caller's profile. Section library keys written for Plex map to the Silo library of
  the same media type. Plex-only sections (sessions, history, Plex collections) come back
  empty, as do tag filters by Plex id; genre filters match by name.
- Share links work for Silo items; the page reads the item through the sharer's session.
- Ratings, Discover and requests work unchanged.
- Not on Silo (listed in `capabilities.silo.unsupported`): split audio, backend subtitle
  extraction (`/library/streams` replaces it), OpenSubtitles upload, poster changes,
  collection edits, Plex Home users.
