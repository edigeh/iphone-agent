# Changelog

All notable changes are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Unified declarative action registry (`iphone_agent/actions.py`) driving parameter validation, usage hints, HTTP routes, JSON-RPC methods, GET query coercion, and phone-free action discovery (`iphone_actions`, `GET /actions`, `iphone-agent call --list`)
- Compact `iphone_state` view (default) with snapshot refs and precomputed tap points, typed `iphone_tap_element` tool (`ref`, `label`, `identifier`, `nth`), optional post-action `observe` read-back, and structured JSON MCP error payloads
- Cooperative phone handoff via `--wait-for-phone SECONDS` and cancelable in-flight connects via `iphone_disconnect`
- `doctor --udid` prerequisite checks (exit code 3 when not ready), enriched `devices` output, `--version`, full CLI `--help` defaults, and `scripts/install-tool.sh`

### Changed

- Replaced the single controller mutex with a reconnect gate plus separate UI, device-service, and media lanes; native mode falls back to WDA for tap and swipe when no owned media lease is present
- Cached paired-network CoreDevice binding validation for 5 seconds with coalesced in-flight queries and transport-error invalidation, unified USB and paired-network recovery, and added runner exit and keep-awake link-loss recovery triggers
- Cached live-control screen geometry, coalesced queued move/scroll packets, kept connected WebRTC peers alive on data-channel activity, applied WDA PNG settings once per session, and rotated the audit journal during append
- `setup` defaults `--source` to `<home>/WebDriverAgent` (printing clone instructions when missing), derives a team-scoped default `--bundle-id`, checks lock state before building, and reports targeted xcodebuild failure hints
- `--home` is now accepted before or after every subcommand

## [0.1.0]

First public release.

- MCP server with tap, swipe, type, buttons, open, state, screenshot, any action and disconnect tools
- Authenticated HTTP, JSON-RPC and WebSocket API on `127.0.0.1`
- USB and Apple paired-network transports, with USB-first network fallback
- WebDriverAgent setup that builds and signs from a private source copy
- Keep-awake by F13 key events, with no phone settings changed
- One controller per phone; hash-chained audit journal
- Video, app audio, WebRTC, MP4 recording, files, install, clipboard, location, SOCKS proxy and read-only Messages snapshots
- Experimental native adapter for iOS 27+
