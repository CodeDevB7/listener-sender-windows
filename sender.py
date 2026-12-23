import ctypes
import json
import os
import queue
import socket
import struct
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
from pathlib import Path
from tkinter import messagebox

import customtkinter as ctk
import i18n
import numpy as np
import pyaudiowpatch as pyaudio
from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

TARGET_RATE = 48000
TARGET_CHANNELS = 2
AUDIO_PORT = 50005
CONTROL_PORT = 50006
EQ_PRESETS = ["Flat", "Bass Boost", "Vocal", "Warm", "Treble"]


def get_config_path() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        cfg_dir = Path(appdata) / "ListenerSender"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        return cfg_dir / "config.json"
    return Path("config.json")


def apply_windows_dark_titlebar(window):
    """Applies native Windows 10/11 dark title bar (DWMWA_USE_IMMERSIVE_DARK_MODE) with zero resource cost."""
    if sys.platform != "win32":
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        val = ctypes.c_int(1)
        # 20 = Windows 10 20H1+/Windows 11, 19 = older Windows 10 builds
        for attr in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)
            )
    except Exception:
        pass


class StereoIMAAdpcmEncoder:
    """Fast Stereo IMA ADPCM encoder (4:1 compression: 1 byte = 1 stereo frame, low nibble L, high nibble R)."""

    INDEX_TABLE = (
        -1, -1, -1, -1, 2, 4, 6, 8,
        -1, -1, -1, -1, 2, 4, 6, 8,
    )
    STEP_TABLE = (
        7, 8, 9, 10, 11, 12, 13, 14, 16, 17,
        19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
        50, 55, 60, 66, 73, 80, 88, 97, 107, 118,
        130, 143, 157, 173, 190, 209, 230, 253, 279, 307,
        337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
        876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
        2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358,
        5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899,
        15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
    )

    def __init__(self):
        self.reset()

    def reset(self):
        self.pred_l = 0
        self.idx_l = 0
        self.pred_r = 0
        self.idx_r = 0

    def encode_bytes(self, pcm_bytes: bytes) -> bytes:
        frames = len(pcm_bytes) // 4
        if frames == 0:
            return b""

        step_table = self.STEP_TABLE
        index_table = self.INDEX_TABLE
        pred_l, idx_l = self.pred_l, self.idx_l
        pred_r, idx_r = self.pred_r, self.idx_r

        samples = struct.unpack(f"<{frames * 2}h", pcm_bytes[:frames * 4])
        out = bytearray(frames)

        for i in range(frames):
            # Left channel
            l_sample = samples[i * 2]
            step = step_table[idx_l]
            diff = l_sample - pred_l
            nl = 0
            if diff < 0:
                nl = 8
                diff = -diff
            delta = step >> 3
            if diff >= step:
                nl |= 4
                diff -= step
                delta += step
            step >>= 1
            if diff >= step:
                nl |= 2
                diff -= step
                delta += step
            step >>= 1
            if diff >= step:
                nl |= 1
                delta += step
            pred_l = pred_l - delta if (nl & 8) else pred_l + delta
            if pred_l > 32767:
                pred_l = 32767
            elif pred_l < -32768:
                pred_l = -32768
            idx_l += index_table[nl]
            if idx_l < 0:
                idx_l = 0
            elif idx_l > 88:
                idx_l = 88

            # Right channel
            r_sample = samples[i * 2 + 1]
            step = step_table[idx_r]
            diff = r_sample - pred_r
            nr = 0
            if diff < 0:
                nr = 8
                diff = -diff
            delta = step >> 3
            if diff >= step:
                nr |= 4
                diff -= step
                delta += step
            step >>= 1
            if diff >= step:
                nr |= 2
                diff -= step
                delta += step
            step >>= 1
            if diff >= step:
                nr |= 1
                delta += step
            pred_r = pred_r - delta if (nr & 8) else pred_r + delta
            if pred_r > 32767:
                pred_r = 32767
            elif pred_r < -32768:
                pred_r = -32768
            idx_r += index_table[nr]
            if idx_r < 0:
                idx_r = 0
            elif idx_r > 88:
                idx_r = 88

            out[i] = (nr << 4) | nl

        self.pred_l, self.idx_l = pred_l, idx_l
        self.pred_r, self.idx_r = pred_r, idx_r
        return bytes(out)


def resample_to_stereo_pcm_bytes(raw_bytes: bytes, src_rate: int, src_channels: int) -> bytes:
    """Safely converts WASAPI Int16 capture buffer to 48 kHz Stereo Int16 LE bytes (fast-path when already 48kHz 2ch)."""
    if src_channels <= 0:
        return b""
    frame_bytes = src_channels * 2
    usable_bytes = len(raw_bytes) - (len(raw_bytes) % frame_bytes)
    if usable_bytes == 0:
        return b""

    # Zero-copy fast path for standard Windows 48 kHz Stereo output
    if src_rate == TARGET_RATE and src_channels == 2:
        return raw_bytes[:usable_bytes]

    samples = np.frombuffer(raw_bytes[:usable_bytes], dtype=np.int16)
    if src_channels == 1:
        stereo = np.repeat(samples, 2).reshape(-1, 2)
    else:
        stereo = samples.reshape(-1, src_channels)[:, :2]

    if src_rate != TARGET_RATE and len(stereo) > 1:
        src_len = len(stereo)
        dst_len = int(round(src_len * TARGET_RATE / src_rate))
        if dst_len > 0:
            x_old = np.linspace(0, src_len - 1, src_len)
            x_new = np.linspace(0, src_len - 1, dst_len)
            left = np.interp(x_new, x_old, stereo[:, 0])
            right = np.interp(x_new, x_old, stereo[:, 1])
            stereo = np.column_stack((left, right)).astype(np.int16)

    return np.ascontiguousarray(stereo, dtype=np.int16).tobytes()


def list_wasapi_loopback_devices():
    """Returns (list_of_device_dicts, default_index_in_list)."""
    p = pyaudio.PyAudio()
    devices = []
    default_idx = 0
    try:
        wasapi_info = p.get_host_api_info_by_type(pyaudio.paWASAPI)
        default_out = p.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
        default_name = default_out.get("name", "")

        for dev in p.get_loopback_device_info_generator():
            entry = {
                "index": int(dev["index"]),
                "name": str(dev["name"]),
                "rate": int(dev["defaultSampleRate"]),
                "channels": int(dev["maxInputChannels"]),
            }
            if default_name and default_name in entry["name"]:
                default_idx = len(devices)
            devices.append(entry)
    except Exception:
        pass
    finally:
        p.terminate()
    return devices, default_idx


class TargetSenderWorker(threading.Thread):
    def __init__(self, ip: str, port: int, compressed: bool, stop_event: threading.Event, status_cb):
        super().__init__(daemon=True)
        self.ip = ip
        self.port = port
        self.compressed = compressed
        self.stop_event = stop_event
        self.status_cb = status_cb
        self.q: queue.Queue[bytes] = queue.Queue(maxsize=12)

    def push_pcm(self, pcm_bytes: bytes):
        if self.q.full():
            try:
                self.q.get_nowait()
            except queue.Empty:
                pass
        try:
            self.q.put_nowait(pcm_bytes)
        except queue.Full:
            pass

    def run(self):
        encoder = StereoIMAAdpcmEncoder()
        while not self.stop_event.is_set():
            sock = None
            try:
                self.status_cb(i18n.t("status_connecting", target=f"{self.ip}:{self.port}"), "#F59E0B")
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.settimeout(4.0)
                sock.connect((self.ip, self.port))
                sock.settimeout(5.0)

                encoder.reset()
                sock.sendall(b"ADP1" if self.compressed else b"PCM1")
                mode = "ADPCM 4:1" if self.compressed else "PCM Lossless"
                self.status_cb(i18n.t("status_connected", mode=mode, ip=self.ip), "#6CCB5F")

                while not self.stop_event.is_set():
                    try:
                        chunk = self.q.get(timeout=0.4)
                    except queue.Empty:
                        continue
                    payload = encoder.encode_bytes(chunk) if self.compressed else chunk
                    sock.sendall(payload)
            except Exception:
                if not self.stop_event.is_set():
                    self.status_cb(i18n.t("status_reconnecting", ip=self.ip), "#F59E0B")
                    self.stop_event.wait(2.0)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass


class DiscoveryListener(ServiceListener):
    def __init__(self, on_change):
        self.on_change = on_change
        self.devices = {}

    def add_service(self, zc, type_, name):
        info = zc.get_service_info(type_, name)
        if info and info.addresses:
            ip = socket.inet_ntoa(info.addresses[0])
            clean_name = name.replace("._listenerspeaker._tcp.local.", "")
            self.devices[ip] = (clean_name, ip, info.port)
            self.on_change(list(self.devices.values()))

    def remove_service(self, zc, type_, name):
        clean_name = name.replace("._listenerspeaker._tcp.local.", "")
        for ip in list(self.devices.keys()):
            if self.devices[ip][0] == clean_name:
                del self.devices[ip]
        self.on_change(list(self.devices.values()))

    def update_service(self, zc, type_, name):
        self.add_service(zc, type_, name)


class ListenerSenderWindowsApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("Listener Sender")
        self.geometry("500x700")
        self.minsize(460, 640)
        self.configure(fg_color="#202020")
        apply_windows_dark_titlebar(self)

        self.config = self.load_config()
        saved_lang = self.config.get("language")
        self._needs_lang_prompt = saved_lang not in i18n.VALID_CODES
        i18n.set_language(saved_lang if not self._needs_lang_prompt else "id")
        self._closing = False
        self._vol_debounce_id = None

        self.is_streaming = False
        self.stop_event = threading.Event()
        self.workers = []
        self.loopback_devices = []
        self.discovered = []
        self.zc = None
        self.remote_muted = False

        self._build_ui()
        self.refresh_audio_devices()
        self.start_discovery()
        self.protocol("WM_DELETE_WINDOW", self.on_close)

        saved_targets = self.parse_targets()
        if saved_targets:
            self.sync_remote_status(saved_targets[0][0])
        if self._needs_lang_prompt:
            self.after(140, lambda: self.open_language_picker(allow_close=False))

    def _ui_call(self, fn):
        if self._closing:
            return
        try:
            self.after(0, fn)
        except (RuntimeError, tk.TclError):
            pass

    def load_config(self):
        try:
            return json.loads(get_config_path().read_text(encoding="utf-8"))
        except Exception:
            return {}

    def save_config(self):
        try:
            data = {
                "ips": self.ent_ip.get().strip(),
                "port": int(self.ent_port.get().strip() or AUDIO_PORT),
                "compressed": bool(self.sw_comp.get()),
                "language": i18n.get_language(),
            }
            get_config_path().write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _fluent_card(self, parent):
        return ctk.CTkFrame(
            parent,
            fg_color="#2B2B2B",
            border_color="#383838",
            border_width=1,
            corner_radius=8,
        )

    def _build_ui(self):
        scroll = ctk.CTkScrollableFrame(self, fg_color="#202020")
        scroll.pack(fill="both", expand=True, padx=14, pady=12)

        # Windows 11 Fluent InfoBar Status + Language Button
        top_bar = ctk.CTkFrame(scroll, fg_color="transparent")
        top_bar.pack(fill="x", pady=(2, 10))

        header_bar = ctk.CTkFrame(top_bar, fg_color="#2B2B2B", border_color="#383838", border_width=1, corner_radius=6)
        header_bar.pack(side="left", fill="x", expand=True)
        self.lbl_status = ctk.CTkLabel(
            header_bar, text=f"●  {i18n.t('status_ready')}", text_color="#60CDFF",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"), anchor="w", padx=14, pady=7
        )
        self.lbl_status.pack(fill="x")

        self.btn_lang = ctk.CTkButton(
            top_bar, text=i18n.get_language().upper(), width=48, height=34, corner_radius=6,
            fg_color="#2B2B2B", hover_color="#3A3A3A", border_color="#383838", border_width=1,
            text_color="#FFFFFF", font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=lambda: self.open_language_picker(allow_close=True)
        )
        self.btn_lang.pack(side="right", padx=(8, 0))

        # 1. Auto-Discovery Card (Fluent)
        disc_card = self._fluent_card(scroll)
        disc_card.pack(fill="x", pady=6)

        disc_top = ctk.CTkFrame(disc_card, fg_color="transparent")
        disc_top.pack(fill="x", padx=16, pady=(14, 6))
        self.lbl_disc_hdr = ctk.CTkLabel(disc_top, text=i18n.t("disc_header"), text_color="#A0A0A0", font=ctk.CTkFont(size=11, weight="bold"))
        self.lbl_disc_hdr.pack(side="left")
        self.btn_rescan = ctk.CTkButton(
            disc_top, text=i18n.t("btn_rescan"), width=88, height=26, corner_radius=5,
            fg_color="#363636", hover_color="#444444", border_color="#454545", border_width=1,
            text_color="#FFFFFF", font=ctk.CTkFont(family="Segoe UI", size=11), command=self.restart_discovery
        )
        self.btn_rescan.pack(side="right")

        self.devices_frame = ctk.CTkFrame(disc_card, fg_color="transparent")
        self.devices_frame.pack(fill="x", padx=16, pady=(0, 12))
        ctk.CTkLabel(self.devices_frame, text=i18n.t("scanning"), text_color="#8A8A8A", font=ctk.CTkFont(size=12)).pack(anchor="w")

        # 2. Target & WASAPI Source Card (Fluent)
        spk_card = self._fluent_card(scroll)
        spk_card.pack(fill="x", pady=6)

        ip_row = ctk.CTkFrame(spk_card, fg_color="transparent")
        ip_row.pack(fill="x", padx=16, pady=(14, 8))

        ip_left = ctk.CTkFrame(ip_row, fg_color="transparent")
        ip_left.pack(side="left", fill="x", expand=True)
        self.lbl_ip = ctk.CTkLabel(ip_left, text=i18n.t("label_ip"), text_color="#A0A0A0", font=ctk.CTkFont(size=10, weight="bold"))
        self.lbl_ip.pack(anchor="w")
        self.ent_ip = ctk.CTkEntry(
            ip_left, height=38, corner_radius=6, fg_color="#202020", border_color="#454545",
            placeholder_text="192.168.1.15"
        )
        self.ent_ip.pack(fill="x", pady=(4, 0))
        if self.config.get("ips"):
            self.ent_ip.insert(0, self.config["ips"])

        ip_right = ctk.CTkFrame(ip_row, fg_color="transparent")
        ip_right.pack(side="right", padx=(10, 0))
        self.lbl_port = ctk.CTkLabel(ip_right, text=i18n.t("label_port"), text_color="#A0A0A0", font=ctk.CTkFont(size=10, weight="bold"))
        self.lbl_port.pack(anchor="w")
        self.ent_port = ctk.CTkEntry(ip_right, width=78, height=38, corner_radius=6, fg_color="#202020", border_color="#454545")
        self.ent_port.pack(pady=(4, 0))
        self.ent_port.insert(0, str(self.config.get("port", AUDIO_PORT)))

        src_hdr = ctk.CTkFrame(spk_card, fg_color="transparent")
        src_hdr.pack(fill="x", padx=16, pady=(6, 4))
        self.lbl_win_src = ctk.CTkLabel(src_hdr, text=i18n.t("label_win_src"), text_color="#A0A0A0", font=ctk.CTkFont(size=10, weight="bold"))
        self.lbl_win_src.pack(side="left")
        self.btn_refresh = ctk.CTkButton(
            src_hdr, text=i18n.t("btn_refresh"), width=90, height=24, corner_radius=5,
            fg_color="#363636", hover_color="#444444", border_color="#454545", border_width=1,
            text_color="#E0E0E0", font=ctk.CTkFont(family="Segoe UI", size=10), command=self.refresh_audio_devices
        )
        self.btn_refresh.pack(side="right")

        self.cmb_audio = ctk.CTkOptionMenu(
            spk_card, values=["Mencari perangkat audio..."], height=34, corner_radius=6,
            fg_color="#323232", button_color="#3D3D3D", button_hover_color="#4A4A4A",
            dropdown_fg_color="#2B2B2B", text_color="#FFFFFF",
            font=ctk.CTkFont(family="Segoe UI", size=12)
        )
        self.cmb_audio.pack(fill="x", padx=16, pady=(0, 10))

        self.sw_comp = ctk.CTkSwitch(
            spk_card, text=i18n.t("sw_adpcm"),
            progress_color="#60CDFF", button_color="#FFFFFF", font=ctk.CTkFont(size=12)
        )
        if self.config.get("compressed", True):
            self.sw_comp.select()
        self.sw_comp.pack(anchor="w", padx=16, pady=(2, 12))

        self.btn_toggle = ctk.CTkButton(
            spk_card, text=i18n.t("btn_start"), height=40, corner_radius=6,
            fg_color="#60CDFF", hover_color="#4CC2FF", text_color="#000000",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"), command=self.toggle_stream
        )
        self.btn_toggle.pack(fill="x", padx=16, pady=(0, 16))

        # 3. Remote Control iPad Card (Fluent)
        rem_card = self._fluent_card(scroll)
        rem_card.pack(fill="x", pady=6)

        self.lbl_rem_hdr = ctk.CTkLabel(rem_card, text=i18n.t("remote_header"), text_color="#A0A0A0", font=ctk.CTkFont(size=11, weight="bold"))
        self.lbl_rem_hdr.pack(anchor="w", padx=16, pady=(14, 10))

        vol_row = ctk.CTkFrame(rem_card, fg_color="transparent")
        vol_row.pack(fill="x", padx=16, pady=(0, 12))

        self.btn_mute = ctk.CTkButton(
            vol_row, text=i18n.t("btn_mute"), width=88, height=34, corner_radius=6,
            fg_color="#363636", hover_color="#444444", font=ctk.CTkFont(size=12, weight="bold"),
            command=self.toggle_remote_mute
        )
        self.btn_mute.pack(side="left")

        ctk.CTkButton(
            vol_row, text="-", width=36, height=34, corner_radius=6,
            fg_color="#363636", hover_color="#444444", font=ctk.CTkFont(size=15, weight="bold"),
            command=lambda: self.send_remote("delta=-0.06", sync_after=True)
        ).pack(side="left", padx=(6, 0))

        self.sl_vol = ctk.CTkSlider(
            vol_row, from_=0, to=100, number_of_steps=50,
            progress_color="#60CDFF", button_color="#FFFFFF", command=self.on_vol_slide
        )
        self.sl_vol.set(70)
        self.sl_vol.pack(side="left", fill="x", expand=True, padx=10)

        ctk.CTkButton(
            vol_row, text="+", width=36, height=34, corner_radius=6,
            fg_color="#363636", hover_color="#444444", font=ctk.CTkFont(size=15, weight="bold"),
            command=lambda: self.send_remote("delta=0.06", sync_after=True)
        ).pack(side="right")

        self.seg_eq = ctk.CTkSegmentedButton(
            rem_card, values=EQ_PRESETS, selected_color="#60CDFF",
            selected_hover_color="#4CC2FF", unselected_color="#363636",
            unselected_hover_color="#444444", text_color="#FFFFFF",
            corner_radius=6, command=self.set_remote_eq
        )
        self.seg_eq.set("Flat")
        self.seg_eq.pack(fill="x", padx=16, pady=(0, 16))

    def refresh_audio_devices(self):
        devices, def_idx = list_wasapi_loopback_devices()
        self.loopback_devices = devices
        if not devices:
            self.cmb_audio.configure(values=[i18n.t("no_wasapi")])
            self.cmb_audio.set(i18n.t("no_wasapi"))
            return
        labels = [f"{d['name']} ({d['rate']} Hz)" for d in devices]
        self.cmb_audio.configure(values=labels)
        self.cmb_audio.set(labels[min(def_idx, len(labels) - 1)])

    def _get_selected_device(self):
        if not self.loopback_devices:
            return None
        selected = self.cmb_audio.get()
        for d in self.loopback_devices:
            if f"{d['name']} ({d['rate']} Hz)" == selected:
                return d
        return self.loopback_devices[0]

    def open_language_picker(self, allow_close: bool = True):
        def _on_pick(_code):
            self._needs_lang_prompt = False
            self.apply_language()
            self.save_config()
        i18n.show_language_modal(self, _on_pick, allow_close=allow_close)

    def apply_language(self):
        self.btn_lang.configure(text=i18n.get_language().upper())
        self.lbl_disc_hdr.configure(text=i18n.t("disc_header"))
        self.btn_rescan.configure(text=i18n.t("btn_rescan"))
        self.lbl_ip.configure(text=i18n.t("label_ip"))
        self.lbl_port.configure(text=i18n.t("label_port"))
        self.lbl_win_src.configure(text=i18n.t("label_win_src"))
        self.btn_refresh.configure(text=i18n.t("btn_refresh"))
        self.sw_comp.configure(text=i18n.t("sw_adpcm"))
        self.btn_toggle.configure(text=i18n.t("btn_stop") if self.is_streaming else i18n.t("btn_start"))
        self.lbl_rem_hdr.configure(text=i18n.t("remote_header"))
        self.btn_mute.configure(text=i18n.t("btn_unmute") if self.remote_muted else i18n.t("btn_mute"))
        if not self.is_streaming:
            self.set_status(i18n.t("status_ready"), "#60CDFF")
        if not self.discovered:
            self._render_devices([])
        if not self.loopback_devices:
            self.cmb_audio.configure(values=[i18n.t("no_wasapi")])
            self.cmb_audio.set(i18n.t("no_wasapi"))

    def set_status(self, text, color="#60CDFF"):
        self._ui_call(lambda: self.lbl_status.configure(text=f"●  {text}", text_color=color))

    def start_discovery(self):
        self.stop_discovery()
        try:
            self.zc = Zeroconf()
            listener = DiscoveryListener(self._on_devices_updated)
            ServiceBrowser(self.zc, "_listenerspeaker._tcp.local.", listener)
        except Exception:
            pass

    def restart_discovery(self):
        self.discovered = []
        self._render_devices([])
        self.start_discovery()

    def stop_discovery(self):
        if self.zc is not None:
            try:
                self.zc.close()
            except Exception:
                pass
            self.zc = None

    def _on_devices_updated(self, devices):
        self._ui_call(lambda: self._render_devices(devices))

    def _render_devices(self, devices):
        self.discovered = devices
        for child in self.devices_frame.winfo_children():
            child.destroy()
        if not devices:
            ctk.CTkLabel(
                self.devices_frame, text=i18n.t("no_dev"),
                text_color="#8A8A8A", font=ctk.CTkFont(size=12)
            ).pack(anchor="w")
            return

        for name, ip, port in devices:
            btn = ctk.CTkButton(
                self.devices_frame,
                text=f"  {name}   ({ip}:{port})",
                anchor="w", height=36, corner_radius=6,
                fg_color="#323232", hover_color="#3E3E3E", text_color="#FFFFFF",
                font=ctk.CTkFont(size=12, weight="bold"),
                command=lambda i=ip, p=port: self.select_device(i, p)
            )
            btn.pack(fill="x", pady=3)

    def select_device(self, ip: str, port: int):
        if self.is_streaming:
            return
        self.ent_ip.delete(0, "end")
        self.ent_ip.insert(0, ip)
        self.ent_port.delete(0, "end")
        self.ent_port.insert(0, str(port))
        self.sync_remote_status(ip)

    def parse_targets(self):
        raw = self.ent_ip.get().strip()
        try:
            port = int(self.ent_port.get().strip() or AUDIO_PORT)
        except ValueError:
            port = AUDIO_PORT
        return [(ip.strip(), port) for ip in raw.split(",") if ip.strip()]

    def toggle_stream(self):
        if self.is_streaming:
            self.stop_stream()
        else:
            self.start_stream()

    def start_stream(self):
        targets = self.parse_targets()
        if not targets:
            messagebox.showwarning(i18n.t("warn_ip_title"), i18n.t("warn_ip_msg"))
            return
        device = self._get_selected_device()
        if device is None:
            messagebox.showerror(i18n.t("err_win_audio_title"), i18n.t("err_win_audio_msg"))
            return

        self.save_config()
        self.is_streaming = True
        self.stop_event.clear()
        self.ent_ip.configure(state="disabled")
        self.ent_port.configure(state="disabled")
        self.cmb_audio.configure(state="disabled")
        self.sw_comp.configure(state="disabled")
        self.btn_toggle.configure(text=i18n.t("btn_stop"), fg_color="#C42B1C", hover_color="#A62417", text_color="#FFFFFF")

        compressed = bool(self.sw_comp.get())
        self.workers = [
            TargetSenderWorker(ip, port, compressed, self.stop_event, self.set_status)
            for ip, port in targets
        ]
        for w in self.workers:
            w.start()

        threading.Thread(target=self._capture_loop, args=(device,), daemon=True).start()

    def _capture_loop(self, device: dict):
        p = pyaudio.PyAudio()
        stream = None
        try:
            src_rate = device["rate"]
            src_channels = device["channels"]
            frames_per_buffer = max(512, int(src_rate * 0.02))

            stream = p.open(
                format=pyaudio.paInt16,
                channels=src_channels,
                rate=src_rate,
                input=True,
                input_device_index=device["index"],
                frames_per_buffer=frames_per_buffer,
            )

            while not self.stop_event.is_set():
                raw_data = stream.read(frames_per_buffer, exception_on_overflow=False)
                pcm_bytes = resample_to_stereo_pcm_bytes(raw_data, src_rate, src_channels)
                if pcm_bytes:
                    for w in self.workers:
                        w.push_pcm(pcm_bytes)
        except Exception as exc:
            self.set_status(f"Error audio: {exc}", "#EF4444")
        finally:
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            p.terminate()
            if not self.stop_event.is_set():
                self._ui_call(self.stop_stream)

    def stop_stream(self):
        self.stop_event.set()
        self.is_streaming = False
        self.workers = []

        if not self._closing:
            self.ent_ip.configure(state="normal")
            self.ent_port.configure(state="normal")
            self.cmb_audio.configure(state="normal")
            self.sw_comp.configure(state="normal")
            self.btn_toggle.configure(text=i18n.t("btn_start"), fg_color="#60CDFF", hover_color="#4CC2FF", text_color="#000000")
            self.set_status(i18n.t("status_ready"), "#60CDFF")

    def sync_remote_status(self, ip: str):
        def _fetch():
            try:
                raw = urllib.request.urlopen(f"http://{ip}:{CONTROL_PORT}/status", timeout=1.2).read()
                data = json.loads(raw.decode("utf-8"))
                self._ui_call(lambda: self._apply_remote_status(data))
            except Exception:
                pass
        threading.Thread(target=_fetch, daemon=True).start()

    def _apply_remote_status(self, data: dict):
        if "volume" in data:
            try:
                self.sl_vol.set(max(0, min(100, float(data["volume"]) * 100.0)))
            except Exception:
                pass
        if "muted" in data:
            self.remote_muted = bool(data["muted"])
            self.btn_mute.configure(
                text=i18n.t("btn_unmute") if self.remote_muted else i18n.t("btn_mute"),
                fg_color="#C42B1C" if self.remote_muted else "#363636"
            )
        if "preset" in data and data["preset"] in EQ_PRESETS:
            self.seg_eq.set(data["preset"])

    def send_remote(self, query: str, sync_after: bool = False):
        targets = self.parse_targets()
        if not targets:
            return
        for idx, (ip, _) in enumerate(targets):
            def _req(target_ip=ip, do_sync=(sync_after and idx == 0)):
                try:
                    url = f"http://{target_ip}:{CONTROL_PORT}/set?{query}"
                    raw = urllib.request.urlopen(url, timeout=1.2).read()
                    if do_sync:
                        data = json.loads(raw.decode("utf-8"))
                        self._ui_call(lambda: self._apply_remote_status(data))
                except Exception:
                    pass
            threading.Thread(target=_req, daemon=True).start()

    def on_vol_slide(self, val):
        if self._vol_debounce_id is not None:
            try:
                self.after_cancel(self._vol_debounce_id)
            except Exception:
                pass
        vol_str = f"volume={float(val) / 100.0:.2f}"
        self._vol_debounce_id = self.after(60, lambda: self.send_remote(vol_str))

    def toggle_remote_mute(self):
        self.remote_muted = not self.remote_muted
        self.btn_mute.configure(
            text=i18n.t("btn_unmute") if self.remote_muted else i18n.t("btn_mute"),
            fg_color="#C42B1C" if self.remote_muted else "#363636"
        )
        self.send_remote(f"muted={1 if self.remote_muted else 0}")

    def set_remote_eq(self, preset: str):
        encoded = urllib.parse.quote(preset)
        self.send_remote(f"preset={encoded}")

    def on_close(self):
        if self._closing:
            return
        self._closing = True
        self.save_config()
        self.stop_stream()
        self.stop_discovery()
        try:
            self.destroy()
        except Exception:
            pass


if __name__ == "__main__":
    app = ListenerSenderWindowsApp()
    app.mainloop()
