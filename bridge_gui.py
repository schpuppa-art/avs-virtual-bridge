#!/usr/bin/env python3
"""
bridge_gui.py — GUI for Topaz Virtual Bridge Pipeline
Four panels: AVS1 | Topaz | AVS2 | x264
Drag-and-drop AVS files. Dual GPU support.
Runs topaz_bridge.py under the hood.
"""

import tkinter as tk
from tkinter import ttk, filedialog, scrolledtext, messagebox
import subprocess
import threading
import json
import os
import sys
import re

# Optional drag-and-drop
try:
    import windnd
    HAS_DND = True
except ImportError:
    HAS_DND = False

CONFIG_FILE = os.path.join(os.path.expanduser("~"), ".bridge_gui.json")

DEFAULTS = {
    "avs2pipemod1": r"C:\avs2\avs2pipemod64-1.exe",
    "avs2pipemod2": r"C:\avs2\avs2pipemod64-2.exe",
    "topaz_ffmpeg": r"C:\Program Files\Topaz Labs LLC\Topaz Video AI\ffmpeg.exe",
    "x264_exe": r"C:\avs2\x264-3215-11.exe",
    "bridge_py": r"C:\avs2\topaz_bridge.py",
    "python_exe": "",  # empty = use current sys.executable; set path to override (e.g. for winfspy on py310)
    "avs1_path": "", "avs1_frames": "75000",
    "topaz_model": "gcg-5", "topaz_w": "1440", "topaz_h": "1152",
    "topaz_gpu": "0", "topaz_vram": "1", "topaz_instances": "1",
    "topaz_pix_fmt": "yuv420p", "topaz_prefilter": "",
    "dvd_mode": False,
    "rgb48_input": False, "src_fps": "25",
    "src_width": "0", "src_height": "0",
    "avs2_path": "", "avs2_gpu": "1",
    "mount_drive": "T:", "start_delay": "15",
    "use_shmem": False,
    "x264_crf": "20", "x264_preset": "medium", "x264_tune": "film",
    "x264_profile": "high10", "x264_depth": "10", "x264_keyint": "500",
    "x264_extra": "--output-csp i420 --colorprim bt709 --transfer bt709 --colormatrix bt709 --subme 6 --rc-lookahead 25 --merange 12",
    "x264_mono": False,
    # Remote encode (stream y4m over TCP to PC running x264)
    "remote_enabled": False,
    "remote_host": "10.0.0.2",
    "remote_port": "9999",
    "remote_x264_path": "",
    "remote_python_path": "python",
    "remote_recv_script": r"C:\avs2\recv_to_stdout.py",
    "remote_output_unc": "",
    # Disk-backed ring buffer on receiver (decouples TCP from x264 freezes)
    "remote_disk_buffer": False,
    "remote_disk_buffer_path": r"C:\temp\ring.bin",
    "remote_disk_buffer_gb": "8",
    "output_path": "",
}


def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            cfg = DEFAULTS.copy()
            cfg.update(saved)
            return cfg
        except Exception:
            pass
    return DEFAULTS.copy()


def save_config(cfg):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


class BridgeGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("AviSynth Virtual Bridge")
        self.root.geometry("920x850")
        self.root.minsize(820, 700)
        self.cfg = load_config()
        self.process = None
        self.running = False
        self.vars = {}

        self._init_style()
        self._build_ui()
        # Hidden vars not in any panel — created here so they exist before _load_fields
        self.vars["src_width"] = tk.StringVar()
        self.vars["src_height"] = tk.StringVar()
        self._load_fields()
        self._setup_dnd()
        self._setup_clipboard_bindings()

    def _setup_clipboard_bindings(self):
        """Ctrl+C/V/A/X for Entry widgets — works on Cyrillic layout via VK keycodes."""
        def _on_ctrl_key(e):
            if not (e.state & 0x4):
                return
            w = e.widget
            kc = e.keycode
            if kc == 67:  # C
                try:
                    self.root.clipboard_clear()
                    self.root.clipboard_append(w.selection_get())
                except tk.TclError:
                    pass
                return "break"
            elif kc == 86:  # V
                try:
                    text = self.root.clipboard_get()
                    if w.selection_present():
                        w.delete("sel.first", "sel.last")
                    w.insert("insert", text)
                except tk.TclError:
                    pass
                return "break"
            elif kc == 65:  # A
                w.select_range(0, "end")
                w.icursor("end")
                return "break"
            elif kc == 88:  # X
                try:
                    sel = w.selection_get()
                    self.root.clipboard_clear()
                    self.root.clipboard_append(sel)
                    w.delete("sel.first", "sel.last")
                except tk.TclError:
                    pass
                return "break"

        # Bind only to Entry widgets, not globally
        def _bind_entries(parent):
            for child in parent.winfo_children():
                if isinstance(child, (tk.Entry, ttk.Entry)):
                    child.bind("<KeyPress>", _on_ctrl_key, add="+")
                _bind_entries(child)

        self.root.after(100, lambda: _bind_entries(self.root))

    def _init_style(self):
        style = ttk.Style()
        try:
            if "clam" in style.theme_names():
                style.theme_use("clam")
        except Exception:
            pass
        style.configure("GPU.TLabel", foreground="#2266aa", font=("Segoe UI", 9, "bold"))
        style.configure("Hint.TLabel", foreground="gray", font=("Segoe UI", 8))

    # ================================================================ UI
    def _build_ui(self):
        panels = ttk.Frame(self.root, padding=6)
        panels.pack(fill=tk.BOTH, expand=False)
        panels.columnconfigure(0, weight=1)
        panels.columnconfigure(1, weight=1)

        self._build_avs1_panel(panels, 0, 0)
        self._build_topaz_panel(panels, 0, 1)
        self._build_avs2_panel(panels, 1, 0)
        self._build_x264_panel(panels, 1, 1)

        # Remote encode panel (full width, below 2x2 grid)
        self._build_remote_panel(self.root)

        # GPU summary
        gpu_frame = ttk.Frame(self.root, padding=(6, 2))
        gpu_frame.pack(fill=tk.X)
        self.gpu_summary = tk.StringVar()
        ttk.Label(gpu_frame, textvariable=self.gpu_summary, style="GPU.TLabel").pack(side=tk.LEFT)

        # Buttons
        btn_frame = ttk.Frame(self.root, padding=(6, 2))
        btn_frame.pack(fill=tk.X)

        self.run_btn = ttk.Button(btn_frame, text="\u25b6  \u0417\u0430\u043f\u0443\u0441\u0442\u0438\u0442\u044c", command=self._run)
        self.run_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.stop_btn = ttk.Button(btn_frame, text="\u25a0  \u0421\u0442\u043e\u043f", command=self._stop, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 6))

        ttk.Button(btn_frame, text="\u041f\u043e\u043a\u0430\u0437\u0430\u0442\u044c \u043a\u043e\u043c\u0430\u043d\u0434\u0443", command=self._show_cmd).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btn_frame, text="\u041f\u0443\u0442\u0438 \u043a \u043f\u0440\u043e\u0433\u0440\u0430\u043c\u043c\u0430\u043c...", command=self._paths_dialog).pack(side=tk.RIGHT)

        self.status_var = tk.StringVar(value="\u0413\u043e\u0442\u043e\u0432")
        ttk.Label(btn_frame, textvariable=self.status_var, foreground="gray").pack(side=tk.RIGHT, padx=8)

        # DnD hint
        if HAS_DND:
            ttk.Label(self.root, text="  Drag files to Source / AVS2 fields",
                      style="Hint.TLabel").pack(anchor="w", padx=6)

        # Log
        log_frame = ttk.LabelFrame(self.root, text="  \u041b\u043e\u0433  ", padding=4)
        log_frame.pack(fill=tk.BOTH, expand=True, padx=6, pady=(2, 6))
        self.log = scrolledtext.ScrolledText(
            log_frame, height=12, font=("Consolas", 9),
            wrap=tk.WORD
        )
        self.log.pack(fill=tk.BOTH, expand=True)
        # Read-only but selectable: block typing, allow Ctrl+C and Ctrl+A
        def _block_keys(e):
            # Allow Ctrl+C, Ctrl+A, Ctrl+Insert, navigation keys
            if e.state & 0x4:  # Ctrl pressed
                return None  # let Ctrl+anything pass
            if e.keysym in ("Left", "Right", "Up", "Down", "Home", "End",
                            "Prior", "Next", "Shift_L", "Shift_R",
                            "Control_L", "Control_R"):
                return None
            return "break"  # block all other keys
        self.log.bind("<Key>", _block_keys)
        # Right-click menu
        self._log_menu = tk.Menu(self.log, tearoff=0)
        self._log_menu.add_command(label="\u041a\u043e\u043f\u0438\u0440\u043e\u0432\u0430\u0442\u044c", command=self._copy_selection)
        self._log_menu.add_command(label="\u041a\u043e\u043f\u0438\u0440\u043e\u0432\u0430\u0442\u044c \u0432\u0441\u0451", command=self._copy_all_log)
        self.log.bind("<Button-3>", lambda e: self._log_menu.post(e.x_root, e.y_root))

        self.progress = ttk.Progressbar(self.root, mode="indeterminate")
        self.progress.pack(fill=tk.X, padx=6, pady=(0, 6))

    # -------------------------------------------------------- Panel 1: AVS1
    def _build_avs1_panel(self, parent, row, col):
        f = ttk.LabelFrame(parent, text="  1. Source (AVS / video)  ", padding=6)
        f.grid(row=row, column=col, sticky="nsew", padx=(0, 3), pady=(0, 3))

        ttk.Label(f, text="File:").grid(row=0, column=0, sticky="w")
        self.vars["avs1_path"] = tk.StringVar()
        self.avs1_entry = ttk.Entry(f, textvariable=self.vars["avs1_path"], width=38)
        self.avs1_entry.grid(row=0, column=1, sticky="ew", padx=2)
        ttk.Button(f, text="...", width=3, command=lambda: self._browse_open(
            self.vars["avs1_path"],
            [("AviSynth", "*.avs"), ("Video", "*.avi;*.mkv;*.mp4;*.ts;*.m2ts;*.vob")]
        )).grid(row=0, column=2)

        ttk.Label(f, text="\u041a\u0430\u0434\u0440\u043e\u0432:").grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.vars["avs1_frames"] = tk.StringVar()
        frames_row = ttk.Frame(f)
        frames_row.grid(row=1, column=1, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Entry(frames_row, textvariable=self.vars["avs1_frames"], width=10).pack(side=tk.LEFT, padx=(2, 4))
        ttk.Button(frames_row, text="Авто", width=5, command=self._detect_frames).pack(side=tk.LEFT)

        ttk.Label(f, text="delogo \u2192 despot \u2192 deshake", style="Hint.TLabel").grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(8, 0)
        )
        f.columnconfigure(1, weight=1)

        # Auto-detect frames when AVS1 path changes
        self.vars["avs1_path"].trace_add("write", lambda *a: self._auto_detect_frames())
        # Auto-fill output path from AVS1 (same dir, same name, .mkv)
        self.vars["avs1_path"].trace_add("write", lambda *a: self._auto_fill_output())

    # -------------------------------------------------------- Panel 2: Topaz
    def _build_topaz_panel(self, parent, row, col):
        f = ttk.LabelFrame(parent, text="  2. Topaz  ", padding=6)
        f.grid(row=row, column=col, sticky="nsew", padx=(3, 0), pady=(0, 3))

        # Model as combobox
        ttk.Label(f, text="\u041c\u043e\u0434\u0435\u043b\u044c:").grid(row=0, column=0, sticky="w", pady=1)
        self.vars["topaz_model"] = tk.StringVar()
        ttk.Combobox(f, textvariable=self.vars["topaz_model"],
                     values=["gcg-5", "ghq-5", "aaa-9"], width=8).grid(
            row=0, column=1, sticky="w", padx=2, pady=1
        )

        fields = [
            ("w:", "topaz_w", 7),
            ("h:", "topaz_h", 7),
        ]
        for i, (label, key, width) in enumerate(fields, start=1):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=1)
            self.vars[key] = tk.StringVar()
            ttk.Entry(f, textvariable=self.vars[key], width=width).grid(
                row=i, column=1, sticky="w", padx=2, pady=1
            )

        r = 1 + len(fields)
        ttk.Label(f, text="GPU:", style="GPU.TLabel").grid(row=r, column=0, sticky="w", pady=1)
        self.vars["topaz_gpu"] = tk.StringVar()
        gpu_combo = ttk.Combobox(f, textvariable=self.vars["topaz_gpu"],
                                  values=["0", "1", "2", "3"], width=4)
        gpu_combo.grid(row=r, column=1, sticky="w", padx=2, pady=1)
        gpu_combo.bind("<<ComboboxSelected>>", lambda e: self._update_gpu_summary())

        for label, key, w in [("VRAM:", "topaz_vram", 4), ("Instances:", "topaz_instances", 4)]:
            r += 1
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=1)
            self.vars[key] = tk.StringVar()
            ttk.Entry(f, textvariable=self.vars[key], width=w).grid(
                row=r, column=1, sticky="w", padx=2, pady=1
            )

        r += 1
        ttk.Label(f, text="Pix fmt:").grid(row=r, column=0, sticky="w", pady=1)
        self.vars["topaz_pix_fmt"] = tk.StringVar()
        ttk.Combobox(f, textvariable=self.vars["topaz_pix_fmt"],
                     values=["yuv420p", "yuv420p10le", "yuv422p", "yuv444p"],
                     width=12).grid(row=r, column=1, sticky="w", padx=2, pady=1)

        r += 1
        self.vars["dvd_mode"] = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="DVD (square pixels + 2x)",
                        variable=self.vars["dvd_mode"],
                        command=self._on_dvd_toggle).grid(
            row=r, column=0, columnspan=2, sticky="w", pady=(4, 1)
        )

        r += 1
        ttk.Label(f, text="Pre-filter:").grid(row=r, column=0, sticky="w", pady=1)
        self.vars["topaz_prefilter"] = tk.StringVar()
        ttk.Entry(f, textvariable=self.vars["topaz_prefilter"], width=30).grid(
            row=r, column=1, sticky="ew", padx=2, pady=1
        )

        r += 1
        self.vars["rgb48_input"] = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="RGB48 native (avoid swscale)",
                        variable=self.vars["rgb48_input"]).grid(
            row=r, column=0, columnspan=2, sticky="w", pady=(4, 1)
        )

        r += 1
        ttk.Label(f, text="Src FPS:").grid(row=r, column=0, sticky="w", pady=1)
        self.vars["src_fps"] = tk.StringVar()
        ttk.Entry(f, textvariable=self.vars["src_fps"], width=8).grid(
            row=r, column=1, sticky="w", padx=2, pady=1
        )

        f.columnconfigure(1, weight=1)

    # -------------------------------------------------------- Panel 3: AVS2
    def _build_avs2_panel(self, parent, row, col):
        f = ttk.LabelFrame(parent, text="  3. AVS2 \u2014 RIFE + AiUpscale  ", padding=6)
        f.grid(row=row, column=col, sticky="nsew", padx=(0, 3), pady=(3, 0))

        ttk.Label(f, text="AVS \u0444\u0430\u0439\u043b:").grid(row=0, column=0, sticky="w")
        self.vars["avs2_path"] = tk.StringVar()
        self.avs2_entry = ttk.Entry(f, textvariable=self.vars["avs2_path"], width=38)
        self.avs2_entry.grid(row=0, column=1, sticky="ew", padx=2)
        ttk.Button(f, text="...", width=3, command=lambda: self._browse_open(
            self.vars["avs2_path"], [("AviSynth", "*.avs")]
        )).grid(row=0, column=2)

        ttk.Label(f, text="RIFE GPU:", style="GPU.TLabel").grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.vars["avs2_gpu"] = tk.StringVar()
        gpu2 = ttk.Combobox(f, textvariable=self.vars["avs2_gpu"],
                             values=["0", "1", "2", "3"], width=4)
        gpu2.grid(row=1, column=1, sticky="w", padx=2, pady=(4, 0))
        gpu2.bind("<<ComboboxSelected>>", lambda e: self._update_gpu_summary())

        ttk.Label(f, text="\u0414\u0438\u0441\u043a:").grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.vars["mount_drive"] = tk.StringVar()
        ttk.Combobox(f, textvariable=self.vars["mount_drive"],
                     values=["T:", "V:", "X:", "Y:", "Z:"], width=5).grid(
            row=2, column=1, sticky="w", padx=2, pady=(4, 0)
        )

        ttk.Label(f, text="\u0417\u0430\u0434\u0435\u0440\u0436\u043a\u0430 (\u0441\u0435\u043a):").grid(row=3, column=0, sticky="w", pady=(4, 0))
        self.vars["start_delay"] = tk.StringVar()
        ttk.Entry(f, textvariable=self.vars["start_delay"], width=5).grid(
            row=3, column=1, sticky="w", padx=2, pady=(4, 0)
        )

        self.vars["use_shmem"] = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="Shared Memory (no FUSE)",
                        variable=self.vars["use_shmem"],
                        command=self._update_avs2_hint).grid(
            row=4, column=0, columnspan=3, sticky="w", pady=(4, 0)
        )

        # Dynamic hint
        self.avs2_hint_var = tk.StringVar()
        ttk.Label(f, textvariable=self.avs2_hint_var,
                  font=("Consolas", 7), foreground="gray").grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(6, 0)
        )
        self._update_avs2_hint()

        # Trace changes to update hint
        for key in ("avs2_gpu", "topaz_w", "topaz_h", "mount_drive", "use_shmem"):
            if key in self.vars:
                self.vars[key].trace_add("write", lambda *a: self._update_avs2_hint())

        f.columnconfigure(1, weight=1)

    # -------------------------------------------------------- Panel 4: x264
    def _build_x264_panel(self, parent, row, col):
        f = ttk.LabelFrame(parent, text="  4. x264 \u2014 \u043a\u043e\u0434\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435  ", padding=6)
        f.grid(row=row, column=col, sticky="nsew", padx=(3, 0), pady=(3, 0))

        rows = [
            ("CRF:", "x264_crf", "Entry", 5),
            ("Preset:", "x264_preset", "Combo",
             ["ultrafast", "superfast", "veryfast", "faster", "fast",
              "medium", "slow", "slower", "veryslow", "placebo"]),
            ("Tune:", "x264_tune", "Combo", ["film", "animation", "grain", "stillimage"]),
            ("Profile:", "x264_profile", "Combo", ["high", "high10", "high422", "high444"]),
            ("Depth:", "x264_depth", "Combo", ["8", "10"]),
            ("Keyint:", "x264_keyint", "Combo", ["500", "250", "240"]),
            ("\u0414\u043e\u043f.:", "x264_extra", "Entry", 35),
        ]

        for i, item in enumerate(rows):
            label, key, wtype = item[0], item[1], item[2]
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=1)
            self.vars[key] = tk.StringVar()
            if wtype == "Entry":
                ttk.Entry(f, textvariable=self.vars[key], width=item[3]).grid(
                    row=i, column=1, sticky="w", padx=2, pady=1)
            else:
                ttk.Combobox(f, textvariable=self.vars[key], values=item[3],
                             width=12).grid(row=i, column=1, sticky="w", padx=2, pady=1)

        r = len(rows)
        self.vars["x264_mono"] = tk.BooleanVar()
        ttk.Checkbutton(f, text="Ч/Б (--no-chroma-me)",
                        variable=self.vars["x264_mono"]).grid(
            row=r, column=0, columnspan=2, sticky="w", pady=1)

        r += 1
        ttk.Label(f, text="\u0412\u044b\u0445\u043e\u0434:").grid(row=r, column=0, sticky="w", pady=(6, 0))
        self.vars["output_path"] = tk.StringVar()
        ttk.Entry(f, textvariable=self.vars["output_path"], width=28).grid(
            row=r, column=1, sticky="ew", padx=2, pady=(6, 0))
        ttk.Button(f, text="...", width=3, command=lambda: self._browse_save(
            self.vars["output_path"], [("MKV", "*.mkv")]
        )).grid(row=r, column=2, pady=(6, 0))

        f.columnconfigure(1, weight=1)

    # -------------------------------------------------------- Panel 5: Remote
    def _build_remote_panel(self, parent):
        f = ttk.LabelFrame(parent, text="  5. Remote encode (\u0432\u044b\u043d\u043e\u0441 x264 \u043d\u0430 \u0434\u0440\u0443\u0433\u0443\u044e \u043c\u0430\u0448\u0438\u043d\u0443)  ", padding=6)
        f.pack(fill=tk.X, padx=6, pady=(0, 3))

        self.vars["remote_enabled"] = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="\u0412\u043a\u043b\u044e\u0447\u0438\u0442\u044c \u0443\u0434\u0430\u043b\u0451\u043d\u043d\u043e\u0435 \u043a\u043e\u0434\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435 (\u043f\u043e\u0442\u043e\u043a y4m \u0438\u0434\u0451\u0442 \u043f\u043e \u0441\u0435\u0442\u0438 \u043d\u0430 PC-\u043f\u0440\u0438\u0451\u043c\u043d\u0438\u043a)",
                        variable=self.vars["remote_enabled"]).grid(
            row=0, column=0, columnspan=6, sticky="w", pady=(0, 4))

        ttk.Label(f, text="Host:").grid(row=1, column=0, sticky="w")
        self.vars["remote_host"] = tk.StringVar()
        ttk.Entry(f, textvariable=self.vars["remote_host"], width=18).grid(
            row=1, column=1, sticky="w", padx=(2, 12))

        ttk.Label(f, text="Port:").grid(row=1, column=2, sticky="w")
        self.vars["remote_port"] = tk.StringVar()
        ttk.Entry(f, textvariable=self.vars["remote_port"], width=8).grid(
            row=1, column=3, sticky="w", padx=(2, 12))

        ttk.Button(f, text="Bat \u0434\u043b\u044f PC-\u043f\u0440\u0438\u0451\u043c\u043d\u0438\u043a\u0430...",
                   command=self._save_recv_bat).grid(row=1, column=4, padx=(0, 4))

        for col in range(6):
            f.columnconfigure(col, weight=1 if col == 5 else 0)

    @staticmethod
    def _local_to_unc(local_path):
        """Convert local Windows path to UNC by querying `net share`.
        Returns '\\\\HOSTNAME\\share\\subpath' or None if no share matches.
        """
        if not local_path:
            return None
        try:
            import socket as _sk
            host = _sk.gethostname()
            output = None
            try:
                result = subprocess.run(
                    ["net", "share"],
                    capture_output=True, timeout=5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if result.returncode != 0:
                    return None
                # `net share` outputs in OEM cp866 on ru-Windows; try fallback chain
                for enc in ("cp866", "cp1251", "utf-8", "mbcs"):
                    try:
                        output = result.stdout.decode(enc)
                        break
                    except UnicodeDecodeError:
                        continue
                if output is None:
                    output = result.stdout.decode("cp866", errors="replace")
            except Exception:
                return None

            local_norm = os.path.normpath(local_path).rstrip("\\/")
            best_share_name = None
            best_share_path = None
            best_match_len = 0
            for line in output.splitlines():
                line = line.rstrip()
                if not line or line.lstrip().startswith("-"):
                    continue
                parts = re.split(r"\s{2,}", line.strip(), maxsplit=2)
                if len(parts) < 2:
                    continue
                share_name = parts[0].strip()
                share_path = parts[1].strip()
                if share_name.endswith("$"):
                    continue
                if len(share_path) < 3 or share_path[1] != ":":
                    continue
                share_path_norm = os.path.normpath(share_path).rstrip("\\/")
                ln = local_norm.lower()
                sp = share_path_norm.lower()
                if ln == sp or ln.startswith(sp + "\\"):
                    if len(share_path_norm) > best_match_len:
                        best_match_len = len(share_path_norm)
                        best_share_name = share_name
                        best_share_path = share_path_norm
            if best_share_name is None:
                return None
            rest = local_norm[len(best_share_path):].lstrip("\\/")
            if rest:
                return f"\\\\{host}\\{best_share_name}\\{rest}"
            return f"\\\\{host}\\{best_share_name}"
        except Exception:
            return None

    def _save_recv_bat(self):
        """Generate a .bat for the receiving PC.

        Bat starts: python recv_to_stdout.py PORT | x264 ... --output UNC\\file.mkv
        Output goes via UNC back to the sender PC's shared folder.
        """
        try:
            self._save_fields()
        except Exception:
            pass

        v = {k: var.get() for k, var in self.vars.items()}
        port = v.get("remote_port", "9999") or "9999"

        out_basename = os.path.basename(v.get("output_path", "")) or "video.mkv"
        if not out_basename.lower().endswith(".mkv"):
            out_basename += ".mkv"

        local_dir = os.path.dirname(v.get("output_path", "")) or ""
        saved_unc = self.cfg.get("remote_output_unc", "")
        auto_unc = self._local_to_unc(local_dir) if local_dir else None
        default_unc = auto_unc or saved_unc or local_dir

        dlg = tk.Toplevel(self.root)
        dlg.title("Bat \u0434\u043b\u044f \u0443\u0434\u0430\u043b\u0451\u043d\u043d\u043e\u0433\u043e PC")
        dlg.geometry("740x430")
        dlg.transient(self.root)
        dlg.grab_set()

        fr = ttk.Frame(dlg, padding=12)
        fr.pack(fill=tk.BOTH, expand=True)

        ttk.Label(fr, text=f"\u041a\u043e\u0434\u0435\u043a: x264   \u041f\u043e\u0440\u0442: {port}",
                  font=("Segoe UI", 9, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))

        ttk.Label(fr, text="python (\u043d\u0430 \u0443\u0434\u0430\u043b\u0451\u043d\u043d\u043e\u043c PC):").grid(row=1, column=0, sticky="w", pady=2)
        py_var = tk.StringVar(value=self.cfg.get("remote_python_path", "python"))
        ttk.Entry(fr, textvariable=py_var, width=58).grid(row=1, column=1, sticky="ew", padx=4, pady=2)

        ttk.Label(fr, text="recv_to_stdout.py (\u043d\u0430 \u0443\u0434\u0430\u043b\u0451\u043d\u043d\u043e\u043c PC):").grid(row=2, column=0, sticky="w", pady=2)
        recv_var = tk.StringVar(value=self.cfg.get("remote_recv_script", DEFAULTS["remote_recv_script"]))
        ttk.Entry(fr, textvariable=recv_var, width=58).grid(row=2, column=1, sticky="ew", padx=4, pady=2)

        local_x264 = self.cfg.get("x264_exe", DEFAULTS["x264_exe"])
        saved_remote = self.cfg.get("remote_x264_path", "")
        ttk.Label(fr, text="x264.exe (\u043d\u0430 \u0443\u0434\u0430\u043b\u0451\u043d\u043d\u043e\u043c PC):").grid(row=3, column=0, sticky="w", pady=2)
        x264_var = tk.StringVar(value=saved_remote or local_x264)
        ttk.Entry(fr, textvariable=x264_var, width=58).grid(row=3, column=1, sticky="ew", padx=4, pady=2)

        ttk.Label(fr, text="UNC \u043f\u0430\u043f\u043a\u0430 \u0432\u044b\u0432\u043e\u0434\u0430\n(\u0432\u0438\u0434\u0438\u043c\u044b\u0439 \u0441 \u043f\u0440\u0438\u0451\u043c\u043d\u0438\u043a\u0430):").grid(row=4, column=0, sticky="w", pady=2)
        unc_var = tk.StringVar(value=default_unc)
        ttk.Entry(fr, textvariable=unc_var, width=58).grid(row=4, column=1, sticky="ew", padx=4, pady=2)

        ttk.Label(fr, text="\u0418\u043c\u044f \u0444\u0430\u0439\u043b\u0430:").grid(row=5, column=0, sticky="w", pady=2)
        name_var = tk.StringVar(value=out_basename)
        ttk.Entry(fr, textvariable=name_var, width=58).grid(row=5, column=1, sticky="ew", padx=4, pady=2)

        # Disk-backed ring buffer (optional) — decouples TCP from x264 freezes
        disk_var = tk.BooleanVar(value=self.cfg.get("remote_disk_buffer", False))
        ttk.Checkbutton(
            fr,
            text="Disk-backed \u0431\u0443\u0444\u0435\u0440 \u043d\u0430 \u043f\u0440\u0438\u0451\u043c\u043d\u0438\u043a\u0435 (\u0440\u0430\u0437\u0432\u044f\u0437\u044b\u0432\u0430\u0435\u0442 TCP \u043e\u0442 freeze x264)",
            variable=disk_var,
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(8, 2))

        ttk.Label(fr, text="Path (\u043d\u0430 PC3, NVMe):").grid(row=7, column=0, sticky="w", pady=2)
        disk_path_var = tk.StringVar(value=self.cfg.get("remote_disk_buffer_path", r"C:\temp\ring.bin"))
        ttk.Entry(fr, textvariable=disk_path_var, width=58).grid(row=7, column=1, sticky="ew", padx=4, pady=2)

        ttk.Label(fr, text="\u0420\u0430\u0437\u043c\u0435\u0440 (GB):").grid(row=8, column=0, sticky="w", pady=2)
        disk_gb_var = tk.StringVar(value=str(self.cfg.get("remote_disk_buffer_gb", "8")))
        ttk.Entry(fr, textvariable=disk_gb_var, width=10).grid(row=8, column=1, sticky="w", padx=4, pady=2)

        fr.columnconfigure(1, weight=1)

        def _generate():
            py_path = py_var.get().strip() or "python"
            recv_path = recv_var.get().strip()
            x264_path = x264_var.get().strip()
            unc = unc_var.get().strip().rstrip("\\/")
            fname = name_var.get().strip()
            if not (recv_path and x264_path and unc and fname):
                messagebox.showerror("\u041e\u0448\u0438\u0431\u043a\u0430", "\u0412\u0441\u0435 \u043f\u043e\u043b\u044f \u0434\u043e\u043b\u0436\u043d\u044b \u0431\u044b\u0442\u044c \u0437\u0430\u043f\u043e\u043b\u043d\u0435\u043d\u044b")
                return

            if not unc.startswith("\\\\"):
                if not messagebox.askyesno(
                    "\u041f\u0443\u0442\u044c \u043d\u0435 UNC",
                    f"\u041f\u0443\u0442\u044c\n  {unc}\n\u043d\u0435 \u044f\u0432\u043b\u044f\u0435\u0442\u0441\u044f UNC. \u041f\u0440\u0438\u0451\u043c\u043d\u0438\u043a \u043d\u0435 \u0441\u043c\u043e\u0436\u0435\u0442 \u043f\u0438\u0441\u0430\u0442\u044c \u0432 \u043b\u043e\u043a\u0430\u043b\u044c\u043d\u044b\u0439 \u043f\u0443\u0442\u044c \u043e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u0435\u043b\u044f.\n\n\u041f\u0440\u043e\u0434\u043e\u043b\u0436\u0438\u0442\u044c?"
                ):
                    return

            self.cfg["remote_x264_path"] = x264_path
            self.cfg["remote_python_path"] = py_path
            self.cfg["remote_recv_script"] = recv_path
            self.cfg["remote_output_unc"] = unc
            self.cfg["remote_disk_buffer"] = bool(disk_var.get())
            self.cfg["remote_disk_buffer_path"] = disk_path_var.get().strip()
            self.cfg["remote_disk_buffer_gb"] = disk_gb_var.get().strip() or "8"
            save_config(self.cfg)

            # Build receiver invocation. If disk-buffer is enabled, append
            # --disk-buffer / --disk-buffer-gb flags so recv_to_stdout.py
            # uses the on-SSD ring instead of in-memory queue.
            recv_extra = ""
            disk_path = disk_path_var.get().strip()
            disk_gb = disk_gb_var.get().strip() or "8"
            if disk_var.get() and disk_path:
                recv_extra = f' --disk-buffer "{disk_path}" --disk-buffer-gb {disk_gb}'

            depth   = v.get("x264_depth", "10")
            crf     = v.get("x264_crf", "20")
            preset  = v.get("x264_preset", "medium")
            tune    = v.get("x264_tune", "film")
            profile = v.get("x264_profile", "high10")
            keyint  = v.get("x264_keyint", "500")
            extra   = v.get("x264_extra", "").strip()
            if v.get("x264_mono") and "--no-chroma-me" not in extra:
                extra = (extra + " --no-chroma-me").strip()

            output_full = f"{unc}\\{fname}"
            enc_args = (
                f'--input-depth {depth} --input-csp i420 '
                f'--crf {crf} --profile {profile} --preset {preset} '
                f'--tune {tune} --output-depth {depth} '
                f'--keyint {keyint}'
            )
            if extra:
                enc_args += f' {extra}'
            enc_args += f' --demuxer y4m -o "{output_full}" -'

            bat = (
                f'@echo off\r\n'
                f'rem === Receiver bat for remote x264 encode ===\r\n'
                f'rem Generated by bridge_gui. Listens on port {port}.\r\n'
                f'rem Output is written via UNC back to the sender PC.\r\n'
                f'rem Run this BEFORE pressing "Start" on the sender PC.\r\n'
                f'\r\n'
                f'set "PY={py_path}"\r\n'
                f'set "RECV={recv_path}"\r\n'
                f'set "X264={x264_path}"\r\n'
                f'set "OUT={output_full}"\r\n'
                f'\r\n'
                f'if not exist "%RECV%" goto :err_recv\r\n'
                f'if not exist "%X264%" goto :err_x264\r\n'
                f'\r\n'
                f'echo. > "{unc}\\.bridge_test" 2>nul\r\n'
                f'if errorlevel 1 goto :err_share\r\n'
                f'del "{unc}\\.bridge_test" 2>nul\r\n'
                f'\r\n'
                f'echo Listening on port {port} for incoming y4m stream...\r\n'
                f'echo Output: %OUT%\r\n'
                f'echo.\r\n'
                f'\r\n'
                f'"%PY%" "%RECV%" {port}{recv_extra} | "%X264%" {enc_args}\r\n'
                f'\r\n'
                f'echo.\r\n'
                f'echo Done. Exit code: %errorlevel%\r\n'
                f'pause\r\n'
                f'exit /b 0\r\n'
                f'\r\n'
                f':err_recv\r\n'
                f'echo ERROR: receiver script not found at "%RECV%"\r\n'
                f'pause\r\n'
                f'exit /b 1\r\n'
                f'\r\n'
                f':err_x264\r\n'
                f'echo ERROR: x264 not found at "%X264%"\r\n'
                f'pause\r\n'
                f'exit /b 1\r\n'
                f'\r\n'
                f':err_share\r\n'
                f'echo ERROR: cannot write to {unc}\r\n'
                f'echo Check share permissions and credentials.\r\n'
                f'pause\r\n'
                f'exit /b 1\r\n'
            )

            default_name = f"recv_x264_{port}.bat"
            save_path = filedialog.asksaveasfilename(
                title="\u0421\u043e\u0445\u0440\u0430\u043d\u0438\u0442\u044c bat",
                defaultextension=".bat",
                initialfile=default_name,
                filetypes=[("Batch", "*.bat"), ("All", "*.*")],
            )
            if not save_path:
                return
            try:
                # cp866 = OEM на ru-Windows; cmd читает без chcp. Без BOM (BOM ломает @echo off).
                with open(save_path, "w", encoding="cp866", errors="replace", newline="") as f_out:
                    f_out.write(bat)
                messagebox.showinfo("OK", f"Bat \u0441\u043e\u0445\u0440\u0430\u043d\u0451\u043d:\n{save_path}\n\n"
                                          f"\u041d\u0430 PC-\u043f\u0440\u0438\u0451\u043c\u043d\u0438\u043a\u0435 \u0434\u043e\u043b\u0436\u043d\u044b \u0431\u044b\u0442\u044c:\n"
                                          f"  - python (3.x)\n"
                                          f"  - {recv_path}\n"
                                          f"  - {x264_path}\n\n"
                                          f"\u0421\u043a\u043e\u043f\u0438\u0440\u0443\u0439 bat \u0438 recv_to_stdout.py \u043d\u0430 \u043f\u0440\u0438\u0451\u043c\u043d\u0438\u043a, \u0437\u0430\u043f\u0443\u0441\u0442\u0438 bat \u0414\u041e \u043d\u0430\u0436\u0430\u0442\u0438\u044f \u00ab\u0417\u0430\u043f\u0443\u0441\u0442\u0438\u0442\u044c\u00bb \u0437\u0434\u0435\u0441\u044c.")
                dlg.destroy()
            except Exception as e:
                messagebox.showerror("\u041e\u0448\u0438\u0431\u043a\u0430", str(e))

        btn_row = ttk.Frame(fr)
        btn_row.grid(row=9, column=0, columnspan=3, pady=(12, 0))
        ttk.Button(btn_row, text="\u0421\u043e\u0445\u0440\u0430\u043d\u0438\u0442\u044c bat...", command=_generate).pack(side=tk.LEFT, padx=4)
        ttk.Button(btn_row, text="\u041e\u0442\u043c\u0435\u043d\u0430", command=dlg.destroy).pack(side=tk.LEFT, padx=4)

    # ================================================================ DnD
    def _setup_dnd(self):
        if not HAS_DND:
            return

        def make_handler(var):
            _accept = (".avs", ".avi", ".mkv", ".mp4", ".ts", ".m2ts", ".vob")
            def handler(files):
                for fp in files:
                    if isinstance(fp, bytes):
                        import ctypes
                        _acp = f"cp{ctypes.windll.kernel32.GetACP()}"
                        fp = fp.decode(_acp, errors="replace")
                    fp = fp.strip().strip('"')
                    if fp.lower().endswith(_accept):
                        var.set(fp)
                        if var is self.vars["avs1_path"] and not self.vars["output_path"].get():
                            self.vars["output_path"].set(os.path.splitext(fp)[0] + "_final.mkv")
                        break
            return handler

        windnd.hook_dropfiles(self.avs1_entry, func=make_handler(self.vars["avs1_path"]))
        windnd.hook_dropfiles(self.avs2_entry, func=make_handler(self.vars["avs2_path"]))

    # ================================================================ GPU
    # ================================================================ GPU & DVD
    def _on_dvd_toggle(self):
        """When DVD checkbox toggled, recalculate w/h and prefilter."""
        if self.vars["dvd_mode"].get():
            # DVD: calculate square pixel width, then 2x
            try:
                src_w = int(self.vars["topaz_w"].get())
                src_h = int(self.vars["topaz_h"].get())
            except ValueError:
                return

            # Common DVD → square pixel mappings
            # PAL 4:3:  720×576 → 768×576, PAL 16:9: 720×576 → 1024×576
            # NTSC 4:3: 720×480 → 640×480, NTSC 16:9: 720×480 → 854×480
            sq_w = src_w
            if src_w == 720 and src_h == 576:
                sq_w = 768   # PAL 4:3
            elif src_w == 720 and src_h == 480:
                sq_w = 640   # NTSC 4:3

            topaz_w = sq_w * 2
            topaz_h = src_h * 2
            self.vars["topaz_w"].set(str(topaz_w))
            self.vars["topaz_h"].set(str(topaz_h))
            self.vars["topaz_prefilter"].set(
                f"scale=w={sq_w}:h={src_h},setsar=1,"
            )
        else:
            self.vars["topaz_prefilter"].set("")

    def _update_gpu_summary(self):
        try:
            g1 = self.vars["topaz_gpu"].get()
            g2 = self.vars["avs2_gpu"].get()
            self.gpu_summary.set(
                f"Pass1 ({os.path.basename(self.cfg.get('avs2pipemod1', ''))}): GPU {g1}  "
                f"|  Pass2 ({os.path.basename(self.cfg.get('avs2pipemod2', ''))}): GPU {g2}"
            )
        except Exception:
            pass

    def _update_avs2_hint(self):
        try:
            w = self.vars.get("topaz_w", tk.StringVar()).get() or "1440"
            h = self.vars.get("topaz_h", tk.StringVar()).get() or "1152"
            g = self.vars.get("avs2_gpu", tk.StringVar()).get() or "1"
            shmem = self.vars.get("use_shmem", tk.BooleanVar()).get()
            if shmem:
                self.avs2_hint_var.set(
                    f'SharedMemSource({w}, {h}, "I420", FRAMES, "TopazBridge")\n'
                    f'Rife(gpu_id={g}, ...)'
                )
            else:
                d = self.vars.get("mount_drive", tk.StringVar()).get() or "T:"
                self.avs2_hint_var.set(
                    f'RawSourcePlus("{d}\\bridge.yuv", {w}, {h}, "I420")\n'
                    f'Rife(gpu_id={g}, ...)'
                )
        except Exception:
            pass

    # ================================================================ Auto-detect
    _detect_timer = None

    def _auto_detect_frames(self):
        """Called when AVS1 path changes — auto-detect after short delay."""
        if self._detect_timer:
            self.root.after_cancel(self._detect_timer)
        self._detect_timer = self.root.after(500, lambda: self._detect_frames(silent=True))

    def _auto_fill_output(self):
        """Set output path = AVS1 path with .mkv extension."""
        src = self.vars["avs1_path"].get()
        if not src:
            return
        base, _ = os.path.splitext(src)
        out = base + ".mkv"
        # Always update — user wants output to follow AVS1
        self.vars["output_path"].set(out)

    def _probe_avs(self, exe, avs_path, timeout=5):
        """Run avs2pipemod -info with given timeout. Returns (frames, w, h, fps) or (None,None,None,None)."""
        try:
            result = subprocess.run(
                [exe, "-info", avs_path],
                capture_output=True, timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            output = result.stderr.decode("utf-8", errors="replace")
            output += result.stdout.decode("utf-8", errors="replace")

            m_frames = re.search(r"v:frames\s+(\d+)", output)
            if not m_frames:
                m_frames = re.search(r"(\d+)\s+frames", output)
            m_w = re.search(r"v:width\s+(\d+)", output)
            m_h = re.search(r"v:height\s+(\d+)", output)
            # fps as fraction: "v:fps 25/1" or "v:fps 24000/1001"
            m_fps = re.search(r"v:fps\s+(\d+)/(\d+)", output)
            if not m_fps:
                m_fps_flat = re.search(r"(\d+(?:\.\d+)?)\s+fps", output)

            frames = m_frames.group(1) if m_frames else None
            src_w = int(m_w.group(1)) if m_w else None
            src_h = int(m_h.group(1)) if m_h else None
            if m_fps:
                num, den = int(m_fps.group(1)), int(m_fps.group(2))
                fps = round(num / den, 3) if den > 0 else None
            elif m_fps_flat:
                fps = float(m_fps_flat.group(1))
            else:
                fps = None
            return frames, src_w, src_h, fps
        except (subprocess.TimeoutExpired, Exception):
            return None, None, None, None

    def _probe_avs_via_source(self, exe, avs_path):
        """Parse AVS to find source file + lightweight filters (Crop, AddBorders, Resize),
        create minimal probe script, detect final output dimensions."""
        try:
            # Try multiple encodings
            text = None
            for enc in ("utf-8", "cp1251", "latin-1"):
                try:
                    with open(avs_path, "r", encoding=enc) as f:
                        text = f.read()
                    break
                except (UnicodeDecodeError, UnicodeError):
                    continue
            if not text:
                return None, None, None, None

            # Find source line (entire line, preserving chained filters like .Crop)
            source_line = None
            source_file = None
            source_patterns = [
                (r'LWLibavVideoSource', r'LWLibavVideoSource\s*\(\s*["\']([^"\']+)["\']'),
                (r'FFVideoSource',      r'FFVideoSource\s*\(\s*["\']([^"\']+)["\']'),
                (r'DirectShowSource',   r'DirectShowSource\s*\(\s*["\']([^"\']+)["\']'),
                (r'LSMASHVideoSource',  r'LSMASHVideoSource\s*\(\s*["\']([^"\']+)["\']'),
                (r'AVISource',          r'AVISource\s*\(\s*["\']([^"\']+)["\']'),
            ]

            for line in text.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith('#'):
                    continue
                for func_name, file_pat in source_patterns:
                    if re.search(func_name, stripped, re.IGNORECASE):
                        m = re.search(file_pat, stripped, re.IGNORECASE)
                        if m:
                            source_file = m.group(1)
                            # Strip variable assignment: "src = ..." -> "..."
                            source_line = re.sub(r'^\s*\w+\s*=\s*', '', stripped)
                            break
                if source_line:
                    break

            if not source_file or not os.path.isfile(source_file):
                if source_file:
                    return self._probe_media_file(source_file)
                return None, None, None, None
            if not source_line:
                return self._probe_media_file(source_file)

            # Collect lightweight filter lines that affect dimensions
            # These are safe to include in probe script (instant, no preanalyze)
            safe_filters = []
            safe_pattern = re.compile(
                r'(?:^\s*\.?\s*|^\s*\w+\s*=\s*\w+\.\s*|^\s*\w+\.\s*)'
                r'(Crop|CropAbs|AddBorders|Letterbox|'
                r'Spline(?:16|36|64)Resize|BilinearResize|BicubicResize|PointResize|LanczosResize|Lanczos4Resize|'
                r'ConvertToYV12|ConvertToYUV420P10|ConvertToRGB24|ConvertToRGB32|ConvertToRGB48|'
                r'ConvertTo8bit|ConvertTo16bit|ConvertBits|'
                r'AssumeFPS|AssumeFrameBased|SetFieldBased|'
                r'FlipVertical|FlipHorizontal'
                r')\s*\(',
                re.IGNORECASE
            )
            for line in text.splitlines():
                stripped = line.strip()
                # Skip comments, empty, and the source line itself
                if not stripped or stripped.startswith('#') or stripped.startswith('~'):
                    continue
                if any(re.search(fn, stripped, re.IGNORECASE) for fn, _ in source_patterns):
                    continue
                # Skip lines with heavy filters
                heavy = re.search(
                    r'SCDetectEOD|SmartDecimateEOD|SmartCropPad|AutoLevelsEOD|'
                    r'HDRAGCEOD|SixAxis|Stab|Rife|AiUpscale|InpaintDelogo|'
                    r'DualDelogo|ScriptClip|Prefetch|global\s+',
                    stripped, re.IGNORECASE
                )
                if heavy:
                    continue
                if safe_pattern.search(stripped):
                    safe_filters.append(stripped)

            # Create probe AVS with source line + safe filters
            import tempfile
            probe_avs = os.path.join(tempfile.gettempdir(), "_bridge_probe.avs")
            with open(probe_avs, "w", encoding="utf-8") as f:
                f.write(f'{source_line}\n')
                for filt in safe_filters:
                    # Strip: "src = src.Crop(...)" -> "Crop(...)"
                    #         "src.Crop(...)" -> "Crop(...)"
                    #         ".Crop(...)" -> "Crop(...)"
                    clean = re.sub(r'^\s*\w+\s*=\s*\w+\.\s*', '', filt)
                    clean = re.sub(r'^\s*\w+\.\s*', '', clean)
                    clean = re.sub(r'^\s*\.', '', clean)
                    f.write(f'{clean}\n')

            frames, src_w, src_h, fps = self._probe_avs(exe, probe_avs, timeout=15)

            try:
                os.remove(probe_avs)
            except OSError:
                pass

            return frames, src_w, src_h, fps
        except Exception:
            return None, None, None, None

    def _probe_media_file(self, media_path):
        """Probe media file directly via Topaz ffmpeg -i."""
        ffmpeg = self.cfg.get("topaz_ffmpeg", "")
        if not ffmpeg or not os.path.isfile(ffmpeg):
            return None, None, None, None
        try:
            result = subprocess.run(
                [ffmpeg, "-hide_banner", "-i", media_path],
                capture_output=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            output = result.stderr.decode("utf-8", errors="replace")
            m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+)\.(\d+)", output)
            m_res = re.search(r"(\d{2,5})x(\d{2,5})", output)
            m_fps = re.search(r"(\d+(?:\.\d+)?)\s+fps", output)

            src_w = int(m_res.group(1)) if m_res else None
            src_h = int(m_res.group(2)) if m_res else None

            frames = None
            fps = float(m_fps.group(1)) if m_fps else None
            if m_dur and fps:
                hh, mm, ss, cs = int(m_dur.group(1)), int(m_dur.group(2)), int(m_dur.group(3)), int(m_dur.group(4))
                total_sec = hh * 3600 + mm * 60 + ss + cs / 100.0
                frames = str(int(total_sec * fps))

            return frames, src_w, src_h, fps
        except Exception:
            return None, None, None, None

    def _detect_frames(self, silent=False):
        src_path = self.vars["avs1_path"].get()
        if not src_path or not os.path.isfile(src_path):
            if not silent:
                messagebox.showerror("Error", "Source file not found")
            return

        is_avs = src_path.lower().endswith(".avs")

        if is_avs:
            exe = self.cfg.get("avs2pipemod1", "")
            if not os.path.isfile(exe):
                if not silent:
                    messagebox.showerror("Error", "avs2pipemod not found")
                return
        else:
            exe = self.cfg.get("topaz_ffmpeg", "")
            if not os.path.isfile(exe):
                if not silent:
                    messagebox.showerror("Error", "Topaz ffmpeg not found")
                return

        self.status_var.set("Detecting...")
        self.root.update()

        def _worker():
            try:
                fps = None
                if is_avs:
                    # Try fast probe first (5s timeout)
                    frames, src_w, src_h, fps = self._probe_avs(exe, src_path, timeout=5)

                    # If fast probe failed, try probe-script approach
                    if frames is None and src_w is None:
                        frames, src_w, src_h, fps = self._probe_avs_via_source(exe, src_path)

                    # Last resort: longer timeout on original
                    if frames is None and src_w is None:
                        frames, src_w, src_h, fps = self._probe_avs(exe, src_path, timeout=120)
                else:
                    result = subprocess.run(
                        [exe, "-hide_banner", "-i", src_path],
                        capture_output=True, timeout=30,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    output = result.stderr.decode("utf-8", errors="replace")

                    m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+)\.(\d+)", output)
                    m_res = re.search(r"(\d{2,5})x(\d{2,5})", output)
                    m_fps = re.search(r"(\d+(?:\.\d+)?)\s+fps", output)

                    src_w = int(m_res.group(1)) if m_res else None
                    src_h = int(m_res.group(2)) if m_res else None

                    fps = float(m_fps.group(1)) if m_fps else None
                    if m_dur and fps:
                        hh, mm, ss, cs = int(m_dur.group(1)), int(m_dur.group(2)), int(m_dur.group(3)), int(m_dur.group(4))
                        total_sec = hh * 3600 + mm * 60 + ss + cs / 100.0
                        frames = str(int(total_sec * fps))
                    else:
                        frames = None

                if frames:
                    self.root.after(0, lambda: self.vars["avs1_frames"].set(frames))
                if src_w and src_h:
                    def _apply_resolution(w=src_w, h=src_h):
                        # Set source resolution into topaz_w/h and src_width/height.
                        # If DVD mode is on, immediately re-run _on_dvd_toggle so the
                        # square-pixel scale and 2x are re-applied — otherwise the user
                        # has to manually toggle the DVD checkbox after every drop.
                        self.vars["topaz_w"].set(str(w))
                        self.vars["topaz_h"].set(str(h))
                        self.vars["src_width"].set(str(w))
                        self.vars["src_height"].set(str(h))
                        if self.vars.get("dvd_mode") and self.vars["dvd_mode"].get():
                            try:
                                self._on_dvd_toggle()
                            except Exception:
                                pass
                    self.root.after(0, _apply_resolution)
                fps_str = None
                if fps:
                    fps_str = str(int(fps)) if fps == int(fps) else f"{fps:.3f}".rstrip('0').rstrip('.')
                    self.root.after(0, lambda: self.vars["src_fps"].set(fps_str))

                if frames and src_w and src_h:
                    mode = "AVS" if is_avs else "Direct"
                    fps_part = f" @ {fps_str} fps" if fps else ""
                    info = f"[{mode}] {frames} frames, {src_w}x{src_h}{fps_part}"
                elif frames:
                    info = f"{frames} frames"
                else:
                    info = "Could not detect"
                    self.root.after(0, lambda: self._log(f"[info] output:\n{output}"))

                self.root.after(0, lambda: self.status_var.set(info))
            except subprocess.TimeoutExpired:
                self.root.after(0, lambda: self.status_var.set("Timeout (30s)"))
            except Exception as e:
                self.root.after(0, lambda: self.status_var.set(f"Error: {e}"))

        threading.Thread(target=_worker, daemon=True).start()

    # ================================================================ Dialogs
    def _browse_open(self, var, filetypes):
        p = filedialog.askopenfilename(filetypes=filetypes + [("All", "*.*")])
        if p:
            var.set(p)
            if var is self.vars["avs1_path"] and not self.vars["output_path"].get():
                self.vars["output_path"].set(os.path.splitext(p)[0] + "_final.mkv")

    def _browse_save(self, var, filetypes):
        p = filedialog.asksaveasfilename(defaultextension=".mkv",
                                          filetypes=filetypes + [("All", "*.*")])
        if p:
            var.set(p)

    def _paths_dialog(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("\u041f\u0443\u0442\u0438 \u043a \u043f\u0440\u043e\u0433\u0440\u0430\u043c\u043c\u0430\u043c")
        dlg.geometry("660x270")
        dlg.transient(self.root)
        dlg.grab_set()

        frame = ttk.Frame(dlg, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        paths = [("topaz_bridge.py:", "bridge_py"),
                 ("avs2pipemod Pass1 (GPU1):", "avs2pipemod1"),
                 ("avs2pipemod Pass2 (GPU2):", "avs2pipemod2"),
                 ("Topaz ffmpeg:", "topaz_ffmpeg"), ("x264:", "x264_exe")]
        path_vars = {}

        for i, (label, key) in enumerate(paths):
            ttk.Label(frame, text=label).grid(row=i, column=0, sticky="w", pady=2)
            var = tk.StringVar(value=self.cfg.get(key, ""))
            path_vars[key] = var
            ttk.Entry(frame, textvariable=var, width=55).grid(
                row=i, column=1, sticky="ew", padx=4, pady=2)
            ttk.Button(frame, text="...", width=3,
                       command=lambda v=var: v.set(
                           filedialog.askopenfilename(filetypes=[("All", "*.*")]) or v.get()
                       )).grid(row=i, column=2, pady=2)

        frame.columnconfigure(1, weight=1)

        def _save():
            for key, var in path_vars.items():
                self.cfg[key] = var.get()
            save_config(self.cfg)
            dlg.destroy()

        ttk.Button(frame, text="OK", command=_save).grid(row=len(paths), column=1, pady=(12, 0))

    # ================================================================ Config
    def _load_fields(self):
        for key, var in self.vars.items():
            var.set(self.cfg.get(key, DEFAULTS.get(key, "")))
        self._update_gpu_summary()
        self._update_avs2_hint()

    def _save_fields(self):
        for key, var in self.vars.items():
            self.cfg[key] = var.get()
        save_config(self.cfg)

    # ================================================================ Command
    def _build_cmd(self):
        v = {k: var.get() for k, var in self.vars.items()}
        py_exe = self.cfg.get("python_exe", "").strip() or sys.executable
        cmd = [
            py_exe, self.cfg["bridge_py"],
            "--avs1", v["avs1_path"],
            "--avs2", v["avs2_path"],
            "--output", v["output_path"],
            "--width", v["topaz_w"],
            "--height", v["topaz_h"],
            "--frames", v["avs1_frames"],
            "--pix-fmt", v["topaz_pix_fmt"],
            "--model", v["topaz_model"],
            "--device", v["topaz_gpu"],
            "--vram", v["topaz_vram"],
            "--instances", v["topaz_instances"],
            "--src-fps", v.get("src_fps", "25"),
            "--src-width", v.get("src_width", "0"),
            "--src-height", v.get("src_height", "0"),
            "--topaz-prefilter", v.get("topaz_prefilter", ""),
            "--crf", v["x264_crf"],
            "--preset", v["x264_preset"],
            "--tune", v["x264_tune"],
            "--profile", v["x264_profile"],
            "--depth", v["x264_depth"],
            "--keyint", v.get("x264_keyint", "500"),
            "--avs2pipemod", self.cfg["avs2pipemod1"],
            "--avs2pipemod2", self.cfg["avs2pipemod2"],
            "--topaz-ffmpeg", self.cfg["topaz_ffmpeg"],
            "--x264", self.cfg["x264_exe"],
            "--mount", v["mount_drive"],
            "--start-delay", v["start_delay"],
        ]
        # Build x264 extra args
        x264_extra = v.get("x264_extra", "")
        if v.get("x264_mono") and "--no-chroma-me" not in x264_extra:
            x264_extra += " --no-chroma-me"
        cmd.extend(["--x264-extra", x264_extra])
        if v.get("rgb48_input"):
            cmd.append("--rgb48-input")
        if v.get("use_shmem"):
            cmd.append("--shmem")
        if v.get("remote_enabled"):
            cmd.extend([
                "--remote",
                "--remote-host", v.get("remote_host", "10.0.0.2") or "10.0.0.2",
                "--remote-port", v.get("remote_port", "9999") or "9999",
            ])
        return cmd

    def _show_cmd(self):
        try:
            cmd = self._build_cmd()
        except Exception as e:
            messagebox.showerror("\u041e\u0448\u0438\u0431\u043a\u0430", str(e))
            return
        text = " ^\n    ".join(f'"{c}"' if " " in c else c for c in cmd)
        win = tk.Toplevel(self.root)
        win.title("\u041a\u043e\u043c\u0430\u043d\u0434\u0430")
        win.geometry("700x400")
        txt = scrolledtext.ScrolledText(win, font=("Consolas", 9), wrap=tk.WORD)
        txt.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        txt.insert(tk.END, text)
        ttk.Button(win, text="\u041a\u043e\u043f\u0438\u0440\u043e\u0432\u0430\u0442\u044c", command=lambda: (
            win.clipboard_clear(), win.clipboard_append(text)
        )).pack(pady=(0, 8))

    # ================================================================ Log
    _log_buffer = []
    _log_timer = None
    _pending_status = None

    def _copy_selection(self):
        try:
            text = self.log.get(tk.SEL_FIRST, tk.SEL_LAST)
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
        except tk.TclError:
            pass

    def _copy_all_log(self):
        text = self.log.get("1.0", tk.END).strip()
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    def _log(self, text):
        """Queue log line — flushed to widget max 5 times/sec."""
        self._log_buffer.append(text)
        if self._log_timer is None:
            self._log_timer = self.root.after(200, self._flush_log)

    def _flush_log(self):
        """Write all buffered lines to log widget at once."""
        self._log_timer = None
        if self._log_buffer:
            lines = "\n".join(self._log_buffer) + "\n"
            self._log_buffer.clear()
            self.log.insert(tk.END, lines)
            self.log.see(tk.END)
        if self._pending_status:
            self.status_var.set(self._pending_status)
            self._pending_status = None

    # ================================================================ Run
    def _validate(self):
        v = {k: var.get() for k, var in self.vars.items()}
        for cond, msg in [
            (not v["avs1_path"] or not os.path.isfile(v["avs1_path"]), "Source file not found"),
            (not v["avs2_path"] or not os.path.isfile(v["avs2_path"]), "AVS2 file not found"),
            (not v["output_path"], "Output not specified"),
            (not v["avs1_frames"].isdigit(), "Frames must be a number"),
        ]:
            if cond:
                messagebox.showerror("\u041e\u0448\u0438\u0431\u043a\u0430", msg)
                return False
        is_remote = bool(v.get("remote_enabled"))
        required = [("bridge_py", "topaz_bridge.py"),
                    ("avs2pipemod1", "avs2pipemod Pass1"),
                    ("avs2pipemod2", "avs2pipemod Pass2"),
                    ("topaz_ffmpeg", "Topaz ffmpeg")]
        if not is_remote:
            required.append(("x264_exe", "x264"))
        for key, name in required:
            if not os.path.isfile(self.cfg.get(key, "")):
                messagebox.showerror("\u041e\u0448\u0438\u0431\u043a\u0430",
                    f"{name} \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d: {self.cfg.get(key, '')}\n\n\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u0442\u0435 \u0447\u0435\u0440\u0435\u0437 \u00ab\u041f\u0443\u0442\u0438 \u043a \u043f\u0440\u043e\u0433\u0440\u0430\u043c\u043c\u0430\u043c\u00bb")
                return False
        return True

    def _get_unique_output(self, path):
        """If path exists, add _2, _3, ... before extension."""
        if not path or not os.path.exists(path):
            return path
        base, ext = os.path.splitext(path)
        # Strip existing _N suffix if present
        import re as _re
        m = _re.match(r"^(.*)_(\d+)$", base)
        if m:
            base = m.group(1)
        n = 2
        while True:
            candidate = f"{base}_{n}{ext}"
            if not os.path.exists(candidate):
                return candidate
            n += 1

    def _run(self):
        if not self._validate():
            return

        # Sanity check: if DVD mode + prefilter has scale=w=XXX, ensure topaz_w/h match
        if self.vars.get("dvd_mode", tk.BooleanVar()).get():
            prefilter = self.vars.get("topaz_prefilter", tk.StringVar()).get()
            m = re.search(r"scale=w=(\d+):h=(\d+)", prefilter)
            if m:
                pre_w, pre_h = int(m.group(1)), int(m.group(2))
                cur_w = int(self.vars["topaz_w"].get() or 0)
                cur_h = int(self.vars["topaz_h"].get() or 0)
                # In DVD mode, Topaz output = prefilter output * 2 (gcg-5 2x)
                expected_w = pre_w * 2
                expected_h = pre_h * 2
                if cur_w != expected_w or cur_h != expected_h:
                    self._log(f"[dvd-fix] topaz w/h {cur_w}x{cur_h} inconsistent "
                              f"with prefilter {pre_w}x{pre_h} -> setting to {expected_w}x{expected_h}")
                    self.vars["topaz_w"].set(str(expected_w))
                    self.vars["topaz_h"].set(str(expected_h))

        # Auto-rename output if file already exists
        current_out = self.vars["output_path"].get()
        new_out = self._get_unique_output(current_out)
        if new_out != current_out:
            self.vars["output_path"].set(new_out)
            self._log(f"[auto-rename] Output exists, using: {os.path.basename(new_out)}")

        self._save_fields()

        self.log.delete("1.0", tk.END)

        self.run_btn.config(state=tk.DISABLED)
        self.stop_btn.config(state=tk.NORMAL)
        self.progress.start(15)
        self.status_var.set("\u0420\u0430\u0431\u043e\u0442\u0430\u044e...")
        self.running = True

        cmd = self._build_cmd()
        self._log("\u0417\u0430\u043f\u0443\u0441\u043a bridge...\n")

        def _worker():
            try:
                env = os.environ.copy()
                env["PYTHONIOENCODING"] = "utf-8"
                env["PYTHONUNBUFFERED"] = "1"
                self.process = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    bufsize=0, env=env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                for line in iter(self.process.stdout.readline, b""):
                    if not self.running:
                        break
                    text = line.decode("utf-8", errors="replace").rstrip()
                    if text:
                        self._log(text)
                        # Update status (cheap string check, no after needed)
                        if "PASS 1" in text:
                            model = self.vars.get("topaz_model", tk.StringVar()).get() or "Topaz"
                            self._pending_status = f"Pass 1: Topaz {model}..."
                        elif "PASS 2" in text:
                            self._pending_status = "Pass 2: RIFE + AiUpscale..."
                        elif "DONE!" in text:
                            self._pending_status = "Done!"

                self.process.wait()
                rc = self.process.returncode
                if rc == 0:
                    self._log("\nOK!")
                else:
                    self._log(f"\nError, code: {rc}")
            except Exception as e:
                self._log(f"\n[ERROR] {e}")
            finally:
                self.running = False
                self.process = None
                self.root.after(100, self._ui_idle)

        threading.Thread(target=_worker, daemon=True).start()

    def _stop(self):
        self.running = False
        if self.process:
            try:
                # Kill entire process tree (avs2pipemod, topaz, x264, etc.)
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(self.process.pid)],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    timeout=10,
                )
                self._log("\n[STOP] Process tree killed")
            except Exception:
                try:
                    self.process.kill()
                except Exception:
                    pass

    def _ui_idle(self):
        # Flush remaining log
        self._flush_log()
        self.run_btn.config(state=tk.NORMAL)
        self.stop_btn.config(state=tk.DISABLED)
        self.progress.stop()
        self.status_var.set("Done!")
        # Restore window — schedule with delay to ensure tkinter processes it
        def _restore():
            try:
                self.root.state("normal")
                self.root.deiconify()
                self.root.lift()
                self.root.attributes("-topmost", True)
                self.root.after(300, lambda: self.root.attributes("-topmost", False))
            except Exception:
                pass
        self.root.after(200, _restore)


def main():
    root = tk.Tk()
    app = BridgeGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
