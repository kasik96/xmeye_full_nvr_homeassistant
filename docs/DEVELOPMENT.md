# Development notes

## DVRIP (port 34567)

* 20-byte little-endian header `<BB2xIIBBHI>`: `0xFF`, version 1, 2 reserved bytes, session id,
  sequence, total / current packet, message id, body length. JSON body ends with `\n\0`.
  The reply id is the request id + 1. After login every request carries `"SessionID": "0x%08X"`.
* Login 1000: `{EncryptType:"MD5", LoginType:"DVRIP-Web", UserName, PassWord:<sofia hash>}`. The Sofia hash is
  MD5 of the password folded into 8 characters: `chars[(d[2i] + d[2i+1]) % 62]` over `0-9A-Za-z`.
  Ret 203 = wrong password. Keep-alive 1006 every `AliveInterval` seconds.
* 1020 `SystemInfo`, 1048 `ChannelTitle`, 1042 `NetWork.ChnStatus` (`Status: "NoConfig"` = no camera).
* 1446 `OPSCalendar {Year, Month, Event:"*", FileType:"h264", Rev:""}` → `Mask`, bit (day − 1). Not per channel.
* 1440 `OPFileQuery {BeginTime, EndTime, Channel (0-based), DriverTypeMask:"0x0000FFFF", Event:"*", Type:"h264",
  StreamType:"0x00000000"}` → at most 64 files. Next page: `BeginTime` = latest `EndTime` of the page. Ret 119 = none.
  File names look like `/idea0/2026-10-28/009/21.59.26-21.59.42[M][@2f0f][0].h264`: `[M]` motion, `[R]` regular,
  `[H]` manual, `[A]` alarm. `FileLength` is in KB (hex string).
* Download: log in on a fresh control connection. On a second connection set the header session id to the
  control session and send 1424 `OPPlayBack {Action:"Claim", StartTime, EndTime, Parameter:{PlayMode:"ByName",
  FileName, StreamType:0, Value:0, TransMode:"TCP"}}`. Then send 1420 with `Action:"DownloadStart"` on the
  control connection. Data arrives as 1426 packets on the second connection, and an empty packet ends it.
  Stop with `DownloadStop`. A `StartTime` inside the file seeks there. `PlayMode:"ByTime"` ignores the channel.
* Media frames (little endian):

  | Start | Header | Fields |
  |---|---|---|
  | `00 00 01 FC` / `FE` | 16 | I-frame: [4] low nibble codec (2 H.264, 3 H.265 — both verified), [5] fps, [6]/[7] size / 8, [8..11] packed date, [12..15] length |
  | `00 00 01 FD` | 8 | P-frame: [4..7] length |
  | `00 00 01 FA` | 8 | Audio: [4] codec (0x0E A-law, 0x0A µ-law), [6..7] length |
  | `00 00 01 F9` | 8 | Info: [6..7] length |

  The payload is Annex-B. On garbage, resync on the next `00 00 01 F9..FE`.

* Alarms: on a separate logged-in connection send 1500 `{Name:""}`. Messages 1504 then arrive:
  `{"AlarmInfo":{"Channel":<0-based>,"Event":"VideoMotion"|"appEventHumanDetectAlarm","Status":"Start"|"Stop",
  "StartTime":…}}`, plus the current state right after subscribing. Keep-alive as usual. Verified: the channel
  matches `WorkState.AlarmState.VideoMotion` bit n.
* Config: 1042 get / 1040 set. Use `Record.[i]` (`RecordMode` `ConfigRecord|ManualRecord|ClosedRecord`, `Mask[day][0]`
  bit 1 regular, 2 motion, 4 alarm, `TimeSection[day][0]` `"1 00:00:00-24:00:00"`) and `Detect.MotionDetect.[i]`
  (`Enable`, `Level` 1–6). 1020 `StorageInfo` (`TotalSpace`/`RemainSpace` MB hex, `OldStartTime`), `WorkState`
  (`ChannelState[i].Bitrate` kbit/s).
* `OPPlayBack` `Start` is paced in real time. `Fast` with `Value` did not speed it up reliably. `OPFileQuery`
  `StreamType` 1 (sub stream) found nothing: this NVR records the main stream only.

## Live

RTSP `rtsp://<host>:554/user=<u>&password=<p>&channel=<1-based>&stream=<0 main|1 sub>.sdp?`.
That is the camera's `stream_source`; Home Assistant's go2rtc adds it by itself. The integration does not touch
HA's go2rtc, so WebRTC, HLS, HomeKit and snapshots each open their own RTSP connection. A snapshot is one ffmpeg
run on the sub stream.

**Fast start.** Measured on the test NVR: the first RTSP session of a stream gets a key frame at once
(0.1–0.5 s), but every later one, also on a connection of its own, waits for the camera's next key frame
(up to 6 s with a 71-frame GOP). Starting a DVRIP live session (1413 `OPMonitor` `Claim` on a second
connection, 1410 `Start`) makes the camera send a key frame to all viewers within 0.14–0.4 s. So the panel
calls `xmeye_full_nvr/keyframe {entry_id, channel, sub}` when WebRTC is connected without a picture;
`DVRIPClient.request_keyframe` starts such a session and stops it at the first key frame. Some cameras
(Tapo C310) ignore it and keep their 2 s.
The panel keeps the grid's sub streams connected (`subStream`) and shows the sub stream in the player until
the main stream has a picture; away from the local network only what is on screen stays connected. Live
never waits for `xmeye_full_nvr/day`. Nothing in `alarm.py` may parse the whole event history per request: it runs
in the event loop, and once froze Home Assistant for 10 s and more on every panel refresh.

## Playback pipeline (`playback.py`)

1. `DVRIPClient.download()` from the requested second to the end of the file. The video clock is built from the
   I-frames' 1-second time stamps (frame rate measured over ≥ 6 s; gaps > 10 s jump the clock). From 4× only
   I-frames are passed, with PTS divided by the speed.
2. `FrameParser` splits the frames. The first 50 video frames are buffered to learn fps, codec and whether
   there is audio.
3. Video → `tsmux.TsMuxer` (MPEG-TS, PTS = frame × 90000 / fps) → ffmpeg stdin. Audio (raw G.711) goes to
   ffmpeg's second input over a loopback TCP connection (`tcp://127.0.0.1:<port>`; Windows has no inherited
   pipe fds), and gaps are padded with silence up to the video clock. Raw H.264 on a pipe has no
   timestamps. ffmpeg then stops reading the other input, and the pipeline stalls.
4. ffmpeg → HLS (fMP4, 4 s segments, EVENT playlist) in a temp dir. `/api/xmeye_full_nvr/hls/<token>/…` serves it
   without HA auth: the random token is the authorization, like HA's own stream URLs. The playlist is
   returned once two segments exist, with `#EXT-X-START:TIME-OFFSET=0` so players start at the beginning.

## HomeKit (`homekit.py`)

A second go2rtc (`shutil.which("go2rtc")`) runs with `.storage/xmeye_full_nvr_homekit_go2rtc.yaml`: modules `api`, `homekit`,
`rtsp`, `srtp`. `api.listen` is `:51830` with `allow_paths` limited to the HAP endpoints, the RTSP server is off,
SRTP is on `:51831` (HA's go2rtc has 8443). Streams are `hk_<serial>_<ch>` reading the NVR's RTSP. The URLs carry the NVR's password: they are passed as environment variables
(`${XMEYE_HK_…}` in the config, go2rtc replaces them and hides them in its log) and stored nowhere. go2rtc writes
the pairings back into that file; the integration keeps them when it rewrites it. Per-camera on/off and PIN live in
`.storage/xmeye_full_nvr.homekit`. go2rtc's mDNS only answers queries (no announcements).

Each HomeKit stream has `[NVR RTSP, ffmpeg:<name>#video=h264#width=1920#raw=-g 24, ffmpeg:<name>#audio=opus]`:
go2rtc takes the first source whose codecs HomeKit accepts, so H.264 is passed through and H.265 is transcoded on
demand (`exec` allowed for `ffmpeg` only, ffmpeg reads the stream back over go2rtc's RTSP server on
`127.0.0.1:51832`). go2rtc encodes H.264 level 4.1 (max 1920×1080). A 2560×1440 picture at that level only showed
its key frames on the iPhone (one frame every ~4 s with the default `-g 50` at 12 fps), hence the 1080p scale and
2 s GOP. Measured on the test box: 1080p transcode of a 12 fps H.265 stream runs at 1.15× real time. VAAPI is not
available inside the HA core container. The per-camera `stream: sub` option uses the sub stream (often H.264) instead. `preload: {<name>: "video=h264&audio=opus"}` (go2rtc
config) keeps a camera's HomeKit stream and transcoding running ("Fast start"); measured +~28 % core CPU for one
2560×1440 H.265 camera. The test camera's H.265 GOP was irregular (27 and 71 frames at 12 fps). go2rtc patches pairings into its YAML in place and breaks on PyYAML's default style
(lists at the key's indent, long lines wrapped), so the file is written with indented lists and no wrapping, and
only rewritten (and go2rtc restarted) when it changes. Without a system go2rtc, the pinned 1.9.14 release is
downloaded and checked against SHA-256 (amd64, arm64, arm).

## Panel API

| WebSocket | Returns |
|---|---|
| `xmeye_full_nvr/cameras` | cameras with `entry_id`, `channel`, `name`, `entity_id`, `sub_entity_id` |
| `xmeye_full_nvr/day {entry_id, channel, date?}` | `recordings`, `events` (merged motion), `days` with footage |
| `xmeye_full_nvr/events {hours, limit}` | recent events of all cameras |
| `xmeye_full_nvr/play {entry_id, channel, time, speed, hevc}` (`hevc`: the browser decodes H.265, so no transcoding) | HLS `url`, `begin`, `end`, `file_begin`, `speed` the server applied (1 or ≥ 4) |
| `xmeye_full_nvr/download {entry_id, channel, begin, end}` (at most 24 h) | one-time `url` of an MP4, file `name`, the `begin` / `end` it covers; `null` if nothing was recorded |
| `xmeye_full_nvr/nvr {entry_id}` (admin) | system, storage, work state, record and motion config, titles |
| `xmeye_full_nvr/settings_set {entry_id, channel, record?, motion_enabled?, motion_level?}` (admin) | writes to the NVR |
| `xmeye_full_nvr/homekit`, `xmeye_full_nvr/homekit_set {key, enabled?, reset?}` (admin) | HomeKit status / switch / unpair |
| `xmeye_full_nvr/probe {entry_id, channel, time, seconds}` (admin) | diagnostics: real frame rate and download speed |

`GET /api/xmeye_full_nvr/thumb/<entry_id>/<channel>/<YYYYmmddHHMMSS>.jpg` (HA auth) returns an event thumbnail.

Downloads (`ExportSession` in `playback.py`): the same pipeline as playback, run over every file in the
range one after the other, stopped at the first key frame at or after `end` (by the I-frames' NVR time
stamps). ffmpeg copies the video (H.265 stays H.265, tagged `hvc1`), makes AAC from the audio and writes a
fragmented MP4 to stdout, which `GET /api/xmeye_full_nvr/download/<token>/<name>` streams as an attachment. The
token from `xmeye_full_nvr/download` is the authorization (a plain link carries no HA token), works once and
for 5 minutes. Two downloads run at a time, more wait. If the NVR breaks off, the response is left
unfinished so the browser reports a failed download.

The panel (`frontend/xmeye-full-nvr-panel.js`) is a plain web component without a build step. Live video uses HA's
`camera/webrtc/*` WebSocket API, falling back to `camera/stream` HLS. Recordings play through hls.js
(native HLS on Safari).

## Testing

`tools/mock_nvr.py` serves login, system info, titles, channel status, calendar, file queries and downloads.
Run it with a capture in the NVR frame format. A local HA dev install with this repo's `custom_components`
covers the config flow, the panel, thumbnails and playback.

## Code layout and the standalone app

The integration's HA-free modules are shared with the standalone app in `standalone/`:
`dvrip`, `tsmux`, `nvr` (one NVR: file lists, events), `commands` (the panel's WebSocket commands),
`playback`, `thumbnails`, `alarm`, `homekit`, `go2rtc`, `util`, `const`. None of them imports
`homeassistant` at run time (`build.py` checks). They take what HA used to provide as arguments:
a `Store`-like object (`async_load`, `async_save`, `async_delay_save`), file paths and an aiohttp
session. The HA side is `__init__.py`, `api.py` (registers `commands.COMMANDS` on HA's WebSocket API),
`camera.py`, `binary_sensor.py`, `config_flow.py` and `panel.py`.

The app (`standalone/xmeye_app`) loads those modules as the package `xmeye_core`: from a checkout
straight from `custom_components/xmeye_full_nvr` without running its `__init__.py` (`core.py`), in the built app
from a copy `build.py` makes. It serves the same `xmeye-full-nvr-panel.js` with a stand-in for HA's `hass`
object (`web/main.js`, `web/connection.js`): its WebSocket speaks HA's `{id, type}` / `result` / `event`
messages, runs the shared commands, and relays `camera/webrtc/*` to its own go2rtc's WebSocket API
(`live.py`: API and RTSP on localhost, WebRTC on `:18556`; the NVR's RTSP URLs are passed
as environment variables, like HomeKit's, so the password is never written to disk). `/api/snapshot/<entity>` is go2rtc's `frame.jpeg`.

Access (`server.py`): only requests to `localhost` from this computer skip the login. With LAN access on,
everyone else needs the web password (PBKDF2, session cookie). WebSockets and POSTs must come from the
same origin. Settings are in `settings.json` in the data dir, the NVR password in the keychain
(`keyring`), or a 0600 file without one. `XMEYE_DATA_DIR` and `XMEYE_NO_KEYRING=1` are for tests.

Remote access (`tunnel.py`): cloudflared (`--url http://127.0.0.1:<port>` for a quick tunnel, or
`tunnel run` with `TUNNEL_TOKEN` in its environment for the user's own) forwards to the app on localhost.
Requests carrying `Cf-Connecting-IP`/`Cf-Ray`/`Cf-Visitor` are never local, whatever their Host says,
and are let in only while a tunnel is on and they come from loopback; the login is limited to 10 wrong
passwords per client address in 15 minutes, and the cookie is `Secure`. A WebSocket opened through the
tunnel answers `camera/webrtc/offer` with an error, which makes the panel fall back to `camera/stream`:
`/api/live/<stream>/stream.m3u8` proxies go2rtc's fMP4 HLS (`hls` module, only known streams and HLS
file names).

Builds: `python standalone/build.py` (PyInstaller; a one-file `.exe` on Windows, an `.app` in a zip on
macOS, a one-file binary on Linux). The `Standalone app` workflow builds all four on every push, starts
each one for a smoke test, and attaches them to a published release.

## NVR settings (`nvrconfig.py`, `frontend/xmeye-full-nvr-settings.js`)

`xmeye_full_nvr/config` reads config names (1042), `xmeye_full_nvr/config_set` writes one (1040) if it matches `WRITABLE`.
Values pass through `hide_secrets` (any string under a key ending in `pass`/`password`/`key` becomes
`SECRET`) and back through `keep_secrets`, so stored passwords never leave the server. Per-channel configs
use `Name.[i]`. Other messages: 1046 `ChannelTitle` (set), 1452 `OPTimeQuery`, 1450 `OPTimeSetting` /
`OPMachine {Action: Reboot}`, 1460 `OPStorageManager {Action: Clear, SerialNo, PartNo, Type: Data}`,
1470/1472/1474 authority list / users / groups, 1482/1484/1486 add / modify / delete user, 1488
`ModifyPassword`. Users are returned without their password hashes (`Password`, `PasswordV2`, …).
IPv4 addresses in the configs are little-endian hex (`0x6401A8C0` = 192.168.1.100). `network_set`
writes `NetWork.NetCommon` (and DHCP) and then calls `Services.credentials_changed`, which moves the
config entry (HA) or the app's settings to the new address; `user_password` on our own user does the
same with the password. Verified on the test NVR: reading everything, writing and reading back
(recording, detection, overlay, channel names, e-mail with its stored password kept), setting the
clock. Not tried on it: formatting, reboot, network changes and the user commands.
