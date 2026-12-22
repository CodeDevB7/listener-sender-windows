# Listener Sender — Windows Wi-Fi Audio Sender for iPad

## What It Does
**Listener Sender for Windows** captures all Windows system audio (YouTube, Spotify, browsers, media players, games) and streams it wirelessly over local Wi-Fi to the **Listener** app on your iPad. It includes a GitHub Actions workflow that compiles a standalone **`ListenerSender.exe`** so you can run it by double-clicking—no Python installation needed on the target PC.

## How It Works
1. **WASAPI Loopback Capture (`pyaudiowpatch`):** Automatically detects your active default Windows output device (speakers/headphones) and opens its WASAPI loopback stream—no virtual audio cables or extra drivers required.
2. **Real-Time Format Matching (`numpy`):** Converts mono or multi-channel input to Stereo and automatically resamples to **48 kHz, 16-bit Little-Endian PCM** if your Windows device uses a different sample rate (such as 44.1 kHz).
3. **Low-Latency TCP Streaming:** Streams ~20 ms audio chunks over TCP (`TCP_NODELAY`) to your iPad's IP address on port `50005`. Your last used IP is saved automatically, and if Wi-Fi drops, the sender reconnects every 2 seconds.
4. **Automated `.exe` Build:** `.github/workflows/build-exe.yml` runs PyInstaller on `windows-latest` to produce a single standalone `ListenerSender.exe`.

## Build `.exe` via GitHub CLI (`gh`)
Extract this archive to a local folder (make sure `sender.py`, `requirements.txt`, and `.github/` are at the root), then run:
```bash
git init
git add .
git commit -m "Initial commit Listener Sender Windows"
git branch -M main
gh repo create listener-sender-windows --public --source=. --remote=origin --push
gh run watch
gh run download --name ListenerSender-Windows-EXE
```

## Usage
1. Connect your Windows PC and iPad to the **same Wi-Fi network**.
2. Open **Listener** on your iPad and note the IP address shown on screen (e.g., `192.168.1.15`).
3. Double-click **`ListenerSender.exe`**, enter the iPad IP (next time you can just press **Enter** to reuse the saved IP).
4. Play any audio on Windows—it will immediately play through your iPad's speakers. Close the window or press `Ctrl + C` to stop.

*(Optional: you can also run it directly with Python via `pip install -r requirements.txt` and `python sender.py 192.168.1.15`.)*
