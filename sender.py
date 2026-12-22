import os
import socket
import sys
import time
from pathlib import Path
import numpy as np
import pyaudiowpatch as pyaudio

TARGET_RATE = 48000
TARGET_CHANNELS = 2
PORT = 50005


def get_config_path():
    appdata = os.environ.get("APPDATA")
    if appdata:
        cfg_dir = Path(appdata) / "ListenerSender"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        return cfg_dir / "last_ip.txt"
    return Path("last_ip.txt")


def load_last_ip():
    try:
        return get_config_path().read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def save_last_ip(ip):
    try:
        get_config_path().write_text(ip.strip(), encoding="utf-8")
    except Exception:
        pass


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


def resample_and_format(raw_bytes, src_rate, src_channels):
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

    return np.ascontiguousarray(stereo, dtype=np.int16).tobytes()


def stream_to_ipad(ipad_ip, port=PORT):
    p = pyaudio.PyAudio()
    try:
        device = get_default_loopback_device(p)
        src_rate = int(device["defaultSampleRate"])
        src_channels = int(device["maxInputChannels"])
        frames_per_buffer = max(512, int(src_rate * 0.02))  # ~20 ms chunk

        print(f"Windows Audio Source : {device['name']} ({src_rate} Hz, {src_channels} ch)")
        print(f"iPad Listener Target : {ipad_ip}:{port}")
        print("Press Ctrl+C or close this window to stop.\n")

        while True:
            sock = None
            stream = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.settimeout(5.0)
                print(f"Connecting to {ipad_ip}:{port}...")
                sock.connect((ipad_ip, port))
                sock.settimeout(None)
                print("Connected! Streaming Windows audio to iPad.")

                stream = p.open(
                    format=pyaudio.paInt16,
                    channels=src_channels,
                    rate=src_rate,
                    input=True,
                    input_device_index=device["index"],
                    frames_per_buffer=frames_per_buffer,
                )

                while True:
                    raw_data = stream.read(frames_per_buffer, exception_on_overflow=False)
                    payload = resample_and_format(raw_data, src_rate, src_channels)
                    sock.sendall(payload)

            except KeyboardInterrupt:
                print("\nStopped by user.")
                return
            except Exception as exc:
                print(f"Disconnected ({exc}). Reconnecting in 2 seconds...")
                time.sleep(2)
            finally:
                if stream is not None:
                    stream.stop_stream()
                    stream.close()
                if sock is not None:
                    sock.close()
    finally:
        p.terminate()


if __name__ == "__main__":
    try:
        if len(sys.argv) >= 2:
            ip = sys.argv[1].strip()
        else:
            last_ip = load_last_ip()
            if last_ip:
                entered = input(f"Enter iPad IP [Enter to use {last_ip}]: ").strip()
                ip = entered if entered else last_ip
            else:
                ip = input("Enter iPad IP (shown in Listener app): ").strip()

        if not ip:
            print("iPad IP cannot be empty.")
            input("Press Enter to exit...")
            sys.exit(1)

        save_last_ip(ip)
        stream_to_ipad(ip, PORT)
    except Exception as err:
        print(f"Error: {err}")
        input("Press Enter to exit...")
        sys.exit(1)
