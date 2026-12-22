# Listener Sender v2.0 — Windows Wi-Fi Audio Sender (Multi-Room & Remote)

## What It Does
**Listener Sender v2.0 for Windows** captures all Windows system audio (WASAPI Loopback) and streams it wirelessly to one or multiple iPad **Listener** docks simultaneously—with Bonjour auto-discovery, 4:1 ADPCM bandwidth saver mode, and live keyboard remote controls for iPad volume, mute, and EQ presets.

## How It Works
1. **Bonjour / mDNS Auto-Discovery (`zeroconf`):** Scans local Wi-Fi for `_listenerspeaker._tcp.local.` on startup so you can pick your iPad from a numbered list (or press `A` for Multi-Room sync).
2. **Multi-Room Parallel Streaming:** Runs a dedicated non-blocking sender thread per target IP so you can broadcast audio to multiple iPads at once without one device stalling the others.
3. **Dual-Mode Audio:** Choose **ADPCM 4:1** (`ADP1`, ~384 kbps) for rock-solid Wi-Fi performance or **Lossless PCM** (`PCM1`, ~1.5 Mbps, 48 kHz Stereo 16-bit).
4. **Live Keyboard Remote Control:** While streaming, press `+`/`-` (volume), `M` (mute), or `1`–`5` (EQ presets: Flat, Bass Boost, Vocal, Warm, Treble) to control connected iPads via port `50006`.

## Build & Release via GitHub CLI (`gh`)
Push to `main` to build an artifact, or push a version tag (`v2.0.0`) to automatically publish `ListenerSender.exe` to **GitHub Releases**:
```bash
git add .
git commit -m "Upgrade Listener Sender Windows to v2.0"
git push
git tag v2.0.0
git push origin v2.0.0
gh run watch
```
