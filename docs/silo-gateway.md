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
  - Recently watched: real plays only, like Plex. For an admin, plays finished on Silo by
    everyone, merged with the profile's own history (imported plays included); otherwise
    the profile's own. "Mark as watched" entries are left out, and so are Silo plays where
    less than half the runtime actually played (seeking to the end is not a view).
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

## HolyArrs: requests credited to the person

With HolyArrs as the request backend (`REQUESTS_BACKEND=holyarrs`), each person's asks are
made with a HolyArrs session of their own, so HolyArrs shows who asked. Whenever that is
not possible the ask is made with the owner key, so requests always work.

- **Silo users:** `/silo/auth/login` signs them in to HolyArrs with the same name and
  password (HolyArrs' "Sign in with Silo"). The password is not kept, so when that session
  ends their asks use the owner key until they next sign in in the app. One Silo account is
  one HolyArrs person; link an existing person's Silo account in HolyArrs (user card,
  media link) so the sign-in lands on them instead of making a new member.
- **Plex users:** through HolyArrs' trusted-proxy sign-in, only with
  `HOLYARRS_FORWARD_AUTH=on` here. The backend calls `POST /api/v1/auth/forward/login` with
  `Remote-User: plex:<Plex account id>` and `Remote-Name: <Plex username>`. HolyArrs matches
  that name only to a person who has a trusted-proxy link for it, or makes a new member when
  joining is on. It does not match people by their Plex link.

HolyArrs settings for trusted-proxy sign-in (environment only; the HolyArrs container must
be recreated):

| Variable | Value |
|---|---|
| `HOLYARRS_FORWARD_AUTH_ENABLED` | `true` |
| `HOLYARRS_FORWARD_AUTH_ISSUER` | a stable https name for this backend, e.g. `https://watch2.benja.fun/poptonium` (a new value counts as a new source) |
| `HOLYARRS_FORWARD_AUTH_TRUSTED_PEERS` | this backend container's own address only, e.g. `172.21.0.250/32`. Never a network: every container on it could then sign in as anyone |
| `HOLYARRS_FORWARD_AUTH_ALLOW_JOIN` | `true` makes a new member per Plex person on first ask; `false` refuses anyone without a trusted-proxy link (their asks use the owner key) |

The header names (`Remote-User`, `Remote-Name`) are fixed. HolyArrs checks the direct peer,
so `HOLYARRS_URL` here must reach HolyArrs directly on the Docker network
(`http://holyarrs:6262`), not through a published port or a proxy. Never register HolyArrs
as a Poptonium plugin: the plugin proxy forwards the caller's headers.
