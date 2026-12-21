# Changelog

## [NEXT_VERSION] - [UNRELEASED]
* FEA: Announcements - While `line-announcement.sh` plays an announcement (admin Announcements tab or a playlist), send the same file to listeners as voice packets, so phones play it over the music. It starts once the script player is running, stops when the announcement is stopped, and holds back the microphone while it plays.
* FEA: Microphone - Capture the mixer USB input with ffmpeg, detect speech with a level gate (threshold, 1.5 s hold, 300 ms pre-roll), encode it to Opus with the system libopus, and send it to the relay as binary packets stamped on the relay clock. Off until turned on in the plugin settings.
* ENH: Status page - Add a Microphone section with capture state, input level, sending state, packet counts and settings for device, threshold and gain.
* FEA: Sync - Send the FPP playback position from MultiSync to the Listen Sync relay over an outbound WebSocket, stamped on the relay clock with an NTP-style offset.
* FEA: Playlist - Send the audio files of the running playlist so listeners can download the next song early.
* FEA: Media - Upload new and changed audio files from the Music folder to the relay, checked on connect and every 15 minutes.
* FEA: Status page - Show the relay connection, round trip, current position and upload progress, and save the relay token to plugindata.
* BUG: Stability - Read playlist, media list and relay JSON with type checks, and catch errors on every plugin thread, so an unexpected response (an on-the-fly playlist, or `sizeBytes` sent as a string) no longer aborts fppd.
* BUG: Settings - Skip playlist lookups and uploads while the plugin is disabled.
* BUG: Stability - Move all networking (relay WebSocket, playlist lookups, uploads) out of fppd into a separate daemon process that restarts itself, so a network, TLS or HTTP error can no longer abort fppd. The part inside fppd only sends local UDP datagrams and starts no threads.
* BUG: Media - Send a plugin User-Agent on HTTP requests, since Cloudflare blocks the default Python one with a 403 (error 1010) and uploads failed.
* BUG: Daemon - Start the daemon after a reboot even when the saved pid now belongs to another process, and never signal a process that is not the Listen Sync runner.
