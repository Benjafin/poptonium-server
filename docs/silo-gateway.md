# Silo gateway

Poptonium can serve [Silo](https://github.com/Silo-Server/silo-server) as a second media
server next to Plex. Set `SILO_URL` (admin: Integrations, Silo) to the Silo address this
service can reach, e.g. `http://silo:8080`. Empty means no Silo; Plex is unaffected either
way.

The apps keep their Plex code: they point their server URL at `<backend>/silo`, and the
gateway answers the Plex Media Server calls they make from Silo's `/api/v2`.

## Which sign-in the apps use

The admin decides whether the apps sign in with Plex, Silo or both: admin page,
**Integrations**, **Silo** card, **The apps sign in with**, then **Save**. The same setting
is `AUTH_PROVIDER` (`plex`, `silo` or `both`; empty means both), which the environment seeds
on first start like the other keys. Silo only can't be saved without a Silo URL (and the
Silo URL can't be cleared while Silo is the only sign-in).

- `GET /capabilities` reports it as `"auth_provider": "plex" | "silo" | "both"`, so the apps
  offer only the allowed sign-in.
- **Silo only:** any call carrying a Plex token (gated endpoints and the `/plex` proxy)
  answers 403 `{"error": "auth_provider_mismatch", "required": "silo"}`.
- **Plex only:** any call carrying a Silo token (`/silo/*` including media, and gated
  endpoints) and `POST /silo/auth/login` answer 403
  `{"error": "auth_provider_mismatch", "required": "plex"}`.
- Never affected: open endpoints (`/capabilities`, `/health`, `/silo/identity`, public share
  pages), `POST /silo/auth/logout` (signing out always works), and the admin page.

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

## Audio and subtitle defaults

The apps and the receiver start from the streams the server marks `selected`, so the gateway
applies the profile's preferences as Plex does. The same choice is in item metadata, play
queues and the decision:

1. The viewer's own choice for that file (`PUT /library/parts/{id}`), "off" included.
2. Otherwise audio is Silo's pick for the profile's audio language, and the subtitle follows
   the profile's subtitle language and mode:

| Silo `subtitle_mode` | Plex | Subtitle |
|---|---|---|
| `always` | Always enabled | the first track in the language |
| `auto` (or unset) | Shown with foreign audio | the same when the audio is in another language, otherwise only a forced track |
| `off` | Manually selected | none |

Ordinary tracks go before SDH and those before forced ones, tracks in the file before sidecar
files. Without a subtitle language nothing is selected. Silo has no counterpart for Plex's
"prefer SDH" and "prefer forced".

- Tracks are listed in Plex's order and with its language codes (`nld`, `zho`), because the
  apps compare those exactly. `/silo/account/profile` answers two-letter codes, like plex.tv.
- **Per-series subtitle preferences** set on Plex count on Silo too: the background job of
  Recently Watched finds the Silo series of each show, so this needs `SILO_ADMIN_API_KEY`.
  When a series has one from both sides, the newest wins.
- Before this, nothing was selected and the apps saved that as "off" for every episode they
  cast. Those saved "off" choices are dropped once, at the first start; an "off" someone chose
  for a single file goes with them.

## People photos

The apps load cast and crew photos with a plain GET on the `thumb` they get, as they do with
Plex's public ones: no server prefix, no token. So `Role`, `Director`, `Writer` and the people
in search carry a full address:

`{address the caller used}/silo/people/{person}/{revision}/{viewer}.{signature}`

- The address follows the request: `X-Forwarded-Host` and `X-Forwarded-Proto` from the proxy
  when present, otherwise the host and port called, plus `/poptonium` when that was used.
- The signature uses a secret kept in the database. An address opens that one person's photo
  and nothing else, and contains no token. Anyone who has the address can open the photo.
- When Silo's own signed link has run out or is refused, the gateway reads the person again
  with a session of the same Silo profile. The address stops working (404) once that profile
  is signed out everywhere.
- A person without a photo has no `thumb`. Photos are Silo's 500 px size; Silo offers no
  other width when a person is read on their own.
- Silo lists no directors or writers for some shows (only producers and creators); those
  fields are then absent.
- Share pages use the same photos under `/s/people/...`, so a proxy that only opens `/s/` to
  the public shows them.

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
passed through; when Silo refuses it the gateway logs that and uses derived ones) or are
derived from `X-Plex-Client-Profile-Extra`, `X-Plex-Platform` (query and header),
`directPlay`, `directStream`, `directStreamAudio`, `maxVideoBitrate` and
`videoResolution`. A platform the gateway can't tell (only `Generic`) gets a conservative
default: H.264, AAC, mp4/ts/hls. Stream choices come from `PUT /library/parts/{id}`; `subtitles=burn`
burns image subtitles in.

A Chromecast plays AAC, MP3, Opus, Vorbis and FLAC in stereo only and passes AC3 and E-AC3
through up to 5.1. For the receiver every delivery therefore carries `max_channels_by_codec`:
Silo converts only the audio (to stereo AAC) and copies the video. The receiver's fallbacks
really change the stream:

- `directStream=0`: HLS with H.264 and stereo AAC. Anything but 8-bit H.264 is re-encoded.
- `directStream=0&directStreamAudio=0` (its last try): H.264 is re-encoded as well. Silo does
  that only for a reason, so the gateway asks for 80% of the source bitrate, which can lower
  the resolution.
- `directStreamAudio=0` alone: the audio becomes stereo AAC. Stereo AAC is still copied, as
  Silo has no way to re-encode only that.

All media flows through the gateway. Playlists are rewritten so every URI is a gateway
URL carrying `X-Plex-Token`. Live sessions are kept in SQLite, so a backend restart does not
break a running stream. Media of a session that no longer runs answers **410** with
`{"error": "playback_session_ended"}`: segments, `start`, `start.m3u8` (also when Silo
ended the session itself) and the start URL of a stopped session. A new session takes a new
decision at the current position.

Whole subtitle tracks: `GET /library/streams/{id}` with `.srt`/`.vtt`/`.ass` or `format=`
(`srt`, `webvtt`, `ass`), labelled with the matching content type. Silo extracts an
embedded track the first time it is asked for: when that takes more than a few seconds the
gateway answers **503** with `Retry-After` while the fetch continues, and keeps the finished
track for 10 minutes so the retry is instant. `/:/timeline` reports progress and stops the session on
`state=stopped`; sessions also stop on `.../stop`, when a new decision replaces them, and
after 5 idle minutes.

## Backend features

- `/sections/resolved` and `/cast/screen?server=silo` resolve every section type through
  the gateway as the caller's profile. Library keys written for Plex map to the Silo library
  of the same media type.
  - Filters: genre, director, actor and country tags go to Silo by name (Silo rule groups);
    a genre also matches TMDB's combined TV genres (Science Fiction matches Sci-Fi &
    Fantasy), and countries map to the ISO codes Silo stores. Silo matches any country,
    not only the first. Shows "released in the last N days" use Silo's last air date.
  - Plex collections: the Silo server collection with the same title (Silo imports them).
  - Who's watching: Silo's live sessions the profile may see (every account for an admin,
    the household for its manager).
  - Recently watched: everyone's plays, like Plex (see "Recently Watched for everyone").
  - Silo's "added" dates are when Silo scanned the files, so "added in the last N days"
    matches everything right after an import.
- Per-user settings (per-series subtitle prefs): a Silo account's primary profile shares the
  store of the Plex person with the same email (else username, when exactly one matches),
  so settings follow the person across both. Other profiles keep their own.
- Share links work for Silo items; the page reads the item through the sharer's session.
- Ratings, Discover and requests work unchanged.
- Not on Silo (listed in `capabilities.silo.unsupported`): split audio, backend subtitle
  extraction (`/library/streams` replaces it), OpenSubtitles upload, poster changes,
  collection edits, Plex Home users.

## Recently Watched for everyone

On Silo the shelf shows the plays of the whole server, as it does on Plex. Set
`SILO_ADMIN_API_KEY` (admin: Integrations, Silo) to a Silo admin's API key; without it the
shelf is empty on Silo.

A background job (`app/silo_history.py`) runs at startup and every 12 minutes. It never runs
as part of a home-screen request. It merges:

- **Plex's server-wide history** (the last 400 plays). Each title is mapped to its Silo movie
  or series by TMDB, TVDB or IMDb id, TMDB first. Titles Silo doesn't have are left out until
  Silo has them. The Plex account id is kept, so names and avatars match the Plex shelf.
- **Silo's playback history** (`GET /api/v2/admin/playback-history`, all accounts), completed
  plays where at least half the runtime played. "Mark as watched" and imported entries are not
  in it. These carry `silo:<profile>` and the profile name.

The list (newest first, at most 400 plays) is saved in SQLite, so it survives a restart. When
Plex is down, emptied or no longer configured, its saved rows stay and age out as new plays
arrive. With no Plex from the start it holds Silo plays only. When Silo can't be read the
saved list stays as it is.

Showing the shelf only reads that list. Every title is opened with the viewer's own Silo
session: one their profile can't open is left out, and watched state is the viewer's own. The
shelf names who watched a title, like the Plex shelf, and nothing more.

The job only reads from Silo. It doesn't sign in as anyone and keeps no Silo admin login. Its
one side effect: Silo updates "last active" (`last_active_at`) of the account that **owns the
API key** each time the key is used, so that admin always looks recently active. Other
accounts, their "last active" and their login sessions are not touched.

## HolyArrs: requests credited to the person

With HolyArrs as the request backend (`REQUESTS_BACKEND=holyarrs`), each person's asks are
made with a HolyArrs session of their own, so HolyArrs shows who asked. Whenever that is
not possible the ask is made with the owner key, so requests always work.

- **Silo users:** `/silo/auth/login` signs them in to HolyArrs with the same name and
  password (HolyArrs' "Sign in with Silo"). The password is not kept, so when that session
  ends their asks use the owner key until they next sign in in the app. One Silo account is
  one HolyArrs person; link an existing person's Silo account in HolyArrs (user card,
  media link) so the sign-in lands on them instead of making a new member.
  At that first sign-in their Silo email address is also filled in for HolyArrs' alerts
  ("your request is ready") when they have none there. A set address is never changed, and
  it is done once per person: clearing it in HolyArrs keeps it cleared.
- **Plex users:** their asks use the owner key, so HolyArrs shows the owner as the asker.

## Copied Plex preferences: one refresh at the first sign-in

People's Plex audio and subtitle preferences can be copied into their Silo profiles by hand
before they start using Silo. The first time such a person signs in to Silo through the app,
the gateway takes their Plex preferences over once more, so changes made on Plex since then
are not lost. It does so in the background with their own Silo session, and only while audio
language, subtitle language and subtitle mode are all still what was copied. Anything a person
changed in Silo stays, and nobody is notified.

The gateway has to know what was copied. One-time import, for every installation (each has its
own database, so also after moving to another container):

1. Put the file next to the database, as `/data/silo-prefs-copied.json`:
   `{"people": [{"user_id": "2", "profile_id": "...", "copied": {"language": "en",
   "subtitle_language": "en", "subtitle_mode": "auto"}}]}` (Silo's ids; empty = no language).
2. Restart. The log says `Copied Silo preferences: N people imported`. The file may stay or be
   removed; reading it again changes nothing for people already known.

Per person it ends with one of: refreshed from Plex, still the same on Plex, or left alone
because of a change in Silo. After that it never runs again for them. When Plex can't be read
or the write fails, the next sign-in tries again. People without a record, other profiles of a
household and people matching no Plex account are left alone. The Plex values come from the
Plex server's account list (`/accounts`).
