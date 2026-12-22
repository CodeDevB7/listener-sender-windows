import os
import queue
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
import numpy as np
import pyaudiowpatch as pyaudio
from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

try:
    import msvcrt
except ImportError:
    msvcrt = None

TARGET_RATE = 48000
TARGET_CHANNELS = 2
AUDIO_PORT = 50005
CONTROL_PORT = 50006
EQ_PRESETS = ["Flat", "Bass Boost", "Vocal", "Warm", "Treble"]


class StereoIMAAdpcmEncoder:
    INDEX_TABLE = [
        -1, -1, -1, -1, 2, 4, 6, 8,
        -1, -1, -1, -1, 2, 4, 6, 8,
    ]
    STEP_TABLE = [
        7, 8, 9, 10, 11, 12, 13, 14, 16, 17,
        19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
        50, 55, 60, 66, 73, 80, 88, 97, 107, 118,
        130, 143, 157, 173, 190, 209, 230, 253, 279, 307,
        337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
        876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
        2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358,
        5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899,
        15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
    ]

    def __init__(self):
        self.reset()

    def reset(self):
        self.pred_l = 0
        self.idx_l = 0
        self.pred_r = 0
        self.idx_r = 0

    def _encode_sample(self, sample, pred, idx):
        step = self.STEP_TABLE[idx]
        diff = sample - pred
        nibble = 0
        if diff < 0:
            nibble = 8
            diff = -diff

        delta = step >> 3
        if diff >= step:
            nibble |= 4
            diff -= step
            delta += step
        step >>= 1
        if diff >= step:
            nibble |= 2
            diff -= step
            delta += step
        step >>= 1
        if diff >= step:
            nibble |= 1
            delta += step

        pred = pred - delta if (nibble & 8) else pred + delta
        if pred > 32767:
            pred = 32767
        elif pred < -32768:
            pred = -32768

        idx += self.INDEX_TABLE[nibble & 0x0F]
        if idx < 0:
            idx = 0
        elif idx > 88:
            idx = 88
        return nibble & 0x0F, pred, idx

    def encode(self, stereo_int16: np.ndarray) -> bytes:
        n = len(stereo_int16)
        out = bytearray(n)
        pred_l, idx_l = self.pred_l, self.idx_l
        pred_r, idx_r = self.pred_r, self.idx_r
        left_arr = stereo_int16[:, 0].tolist()
        right_arr = stereo_int16[:, 1].tolist()

        for i in range(n):
            nl, pred_l, idx_l = self._encode_sample(left_arr[i], pred_l, idx_l)
            nr, pred_r, idx_r = self._encode_sample(right_arr[i], pred_r, idx_r)
            out[i] = (nr << 4) | nl

        self.pred_l, self.idx_l = pred_l, idx_l
        self.pred_r, self.idx_r = pred_r, idx_r
        return bytes(out)


class _DiscoveryCollector(ServiceListener):
    def __init__(self):
        self.devices = {}

    def add_service(self, zc, type_, name):
        info = zc.get_service_info(type_, name)
        if info and info.addresses:
            ip = socket.inet_ntoa(info.addresses[0])
            clean_name = name.replace("._listenerspeaker._tcp.local.", "")
            self.devices[ip] = (clean_name, ip, info.port)

    def remove_service(self, zc, type_, name):
        pass

    def update_service(self, zc, type_, name):
        self.add_service(zc, type_, name)


def discover_ipads(timeout=2.5):
    print("Scanning local Wi-Fi for iPad Listener docks...")
    zc = Zeroconf()
    collector = _DiscoveryCollector()
    try:
        ServiceBrowser(zc, "_listenerspeaker._tcp.local.", collector)
        time.sleep(timeout)
    except Exception:
        pass
    finally:
        zc.close()
    return list(collector.devices.values())


def get_config_path():
    appdata = os.environ.get("APPDATA")
    if appdata:
        cfg_dir = Path(appdata) / "ListenerSender"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        return cfg_dir / "last_targets.txt"
    return Path("last_targets.txt")


def load_last_targets():
    try:
        return get_config_path().read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def save_last_targets(text):
    try:
        get_config_path().write_text(text.strip(), encoding="utf-8")
    except Exception:
        pass


def send_remote_command(targets, query):
    def _worker(ip):
        try:
            url = f"http://{ip}:{CONTROL_PORT}/set?{query}"
            urllib.request.urlopen(url, timeout=1.5).read()
        except Exception:
            pass

    for ip, _ in targets:
        threading.Thread(target=_worker, args=(ip,), daemon=True).start()


def get_default_loopback_device(p):
    wasapi_info = p.get_host_api_info_by_type(pyaudio.paWASAPI)
    default_speakers = p.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
    if not default_speakers.get("isLoopbackDevice", False):
        for loopback in p.get_loopback_device_info_generator():
            if default_speakers["name"] in loopback["name"]:
                return loopback
        raise RuntimeError(
            "WASAPI loopback device not found. Make sure Windows audio output is active."
        )
    return default_speakers


def resample_to_stereo_int16(raw_bytes, src_rate, src_channels):
    samples = np.frombuffer(raw_bytes, dtype=np.int16)
    if src_channels == 1:
        stereo = np.repeat(samples, 2).reshape(-1, 2)
    else:
        stereo = samples.reshape(-1, src_channels)[:, :2]

    if src_rate != TARGET_RATE and len(stereo) > 0:
        src_len = len(stereo)
        dst_len = int(round(src_len * TARGET_RATE / src_rate))
        if dst_len > 0:
            x_old = np.linspace(0, src_len - 1, src_len)
            x_new = np.linspace(0, src_len - 1, dst_len)
            left = np.interp(x_new, x_old, stereo[:, 0])
            right = np.interp(x_new, x_old, stereo[:, 1])
            stereo = np.column_stack((left, right)).astype(np.int16)

    return np.ascontiguousarray(stereo, dtype=np.int16)


class TargetSenderWorker(threading.Thread):
    def __init__(self, ip, port, compressed, stop_event):
        super().__init__(daemon=True)
        self.ip = ip
        self.port = port
        self.compressed = compressed
        self.stop_event = stop_event
        self.q = queue.Queue(maxsize=12)

    def push_frame(self, stereo_int16):
        if self.q.full():
            try:
                self.q.get_nowait()
            except queue.Empty:
                pass
        try:
            self.q.put_nowait(stereo_int16)
        except queue.Full:
            pass

    def run(self):
        encoder = StereoIMAAdpcmEncoder()
        while not self.stop_event.is_set():
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.settimeout(4.0)
                sock.connect((self.ip, self.port))
                sock.settimeout(None)

                encoder.reset()
                sock.sendall(b"ADP1" if self.compressed else b"PCM1")
                print(f"[Connected] {self.ip}:{self.port}")

                while not self.stop_event.is_set():
                    try:
                        stereo = self.q.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    payload = encoder.encode(stereo) if self.compressed else stereo.tobytes()
                    sock.sendall(payload)
            except Exception as exc:
                if not self.stop_event.is_set():
                    print(f"[Disconnected] {self.ip}:{self.port} ({exc}) — retrying in 2s...")
                    time.sleep(2.0)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass


def remote_keyboard_loop(targets, stop_event):
    if msvcrt is None:
        return
    volume = 1.0
    muted = False
    while not stop_event.is_set():
        if msvcrt.kbhit():
            ch = msvcrt.getwch()
            if ch in ("+", "="):
                volume = min(1.0, round(volume + 0.1, 2))
                send_remote_command(targets, f"volume={volume}")
                print(f"[Remote] Volume -> {int(volume * 100)}%")
            elif ch in ("-", "_"):
                volume = max(0.0, round(volume - 0.1, 2))
                send_remote_command(targets, f"volume={volume}")
                print(f"[Remote] Volume -> {int(volume * 100)}%")
            elif ch.lower() == "m":
                muted = not muted
                send_remote_command(targets, f"muted={1 if muted else 0}")
                print(f"[Remote] {'Muted' if muted else 'Unmuted'}")
            elif ch in ("1", "2", "3", "4", "5"):
                preset = EQ_PRESETS[int(ch) - 1]
                encoded = urllib.parse.quote(preset)
                send_remote_command(targets, f"preset={encoded}")
                print(f"[Remote] EQ Preset -> {preset}")
            elif ch.lower() == "q":
                stop_event.set()
                break
        time.sleep(0.05)


def select_targets():
    if len(sys.argv) >= 2:
        raw = sys.argv[1].strip()
        return [(ip.strip(), AUDIO_PORT) for ip in raw.split(",") if ip.strip()]

    found = discover_ipads()
    if found:
        print("\nFound iPad Listener Dock(s):")
        for idx, (name, ip, port) in enumerate(found, start=1):
            print(f"  [{idx}] {name} ({ip}:{port})")
        if len(found) > 1:
            print("  [A] Connect to ALL (Multi-Room Sync)")
        choice = input("\nSelect number, [A] for all, or type IP(s) separated by comma: ").strip()
        if choice.lower() == "a":
            return [(ip, port) for _, ip, port in found]
        if choice.isdigit() and 1 <= int(choice) <= len(found):
            _, ip, port = found[int(choice) - 1]
            return [(ip, port)]
        if choice:
            return [(ip.strip(), AUDIO_PORT) for ip in choice.split(",") if ip.strip()]
        _, ip, port = found[0]
        return [(ip, port)]

    last = load_last_targets()
    if last:
        entered = input(f"No iPad auto-discovered. Enter IP(s) [Enter to use {last}]: ").strip()
        raw = entered if entered else last
    else:
        raw = input("No iPad auto-discovered. Enter iPad IP(s) (comma-separated for Multi-Room): ").strip()
    return [(ip.strip(), AUDIO_PORT) for ip in raw.split(",") if ip.strip()]


def main():
    print("=== Listener Sender v2.0 (Windows) ===\n")
    targets = select_targets()
    if not targets:
        print("No target IP specified.")
        input("Press Enter to exit...")
        sys.exit(1)

    save_last_targets(",".join(ip for ip, _ in targets))

    mode_in = input("Audio Mode: [1] ADPCM 4:1 Bandwidth Saver (recommended)  [2] Lossless PCM  [Enter=1]: ").strip()
    compressed = (mode_in != "2")

    stop_event = threading.Event()
    workers = [TargetSenderWorker(ip, port, compressed, stop_event) for ip, port in targets]
    for w in workers:
        w.start()

    kb_thread = threading.Thread(target=remote_keyboard_loop, args=(targets, stop_event), daemon=True)
    kb_thread.start()

    p = pyaudio.PyAudio()
    stream = None
    try:
        device = get_default_loopback_device(p)
        src_rate = int(device["defaultSampleRate"])
        src_channels = int(device["maxInputChannels"])
        frames_per_buffer = max(512, int(src_rate * 0.02))

        print(f"\nWindows Source : {device['name']} ({src_rate} Hz, {src_channels} ch)")
        print(f"Mode           : {'ADPCM 4:1 (~384 kbps)' if compressed else 'PCM Lossless (~1.5 Mbps)'}")
        print(f"Targets ({len(targets)})    : {', '.join(f'{ip}:{port}' for ip, port in targets)}")
        print("Remote Keys    : [+/-] Volume | [M] Mute | [1-5] EQ (Flat/Bass/Vocal/Warm/Treble) | [Q] Quit\n")

        stream = p.open(
            format=pyaudio.paInt16,
            channels=src_channels,
            rate=src_rate,
            input=True,
            input_device_index=device["index"],
            frames_per_buffer=frames_per_buffer,
        )

        while not stop_event.is_set():
            raw_data = stream.read(frames_per_buffer, exception_on_overflow=False)
            stereo = resample_to_stereo_int16(raw_data, src_rate, src_channels)
            for w in workers:
                w.push_frame(stereo)
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        stop_event.set()
        if stream is not None:
            stream.stop_stream()
            stream.close()
        p.terminate()


if __name__ == "__main__":
    try:
        main()
    except Exception as err:
        print(f"Error: {err}")
        input("Press Enter to exit...")
        sys.exit(1)
