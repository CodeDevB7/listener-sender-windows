# Listener Sender for Windows (v2.2)

Sleek, lightweight macOS/iOS Dark Glass GUI (CustomTkinter + native Windows 10/11 Dark Title Bar) to stream Windows WASAPI loopback audio to an iPad running Listener Dock.

## Highlights (v2.2)
- Modern Dark Glass GUI with native Windows dark title bar (`DwmSetWindowAttribute`) and zero console window
- Ultra-lightweight: event-driven UI, zero polling timers, zero-copy 48 kHz Stereo fast-path
- Bonjour Auto-Discovery + Multi-Room comma-separated IP support + WASAPI output selector
- Fast bit-exact IMA ADPCM 4:1 bandwidth saver or Lossless PCM
- Remote iPad Control Center Volume (60 ms debounced), Mute, and 5-band EQ preset sync
