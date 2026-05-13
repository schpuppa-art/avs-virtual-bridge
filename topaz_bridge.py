#!/usr/bin/env python3
"""
topaz_bridge.py -- Virtual file bridge for Topaz gcg-5 -> AviSynth pipeline
===========================================================================

Eliminates the intermediate FFV1 file by creating a virtual raw YUV file.
When AviSynth reads a frame not yet produced by Topaz, the read BLOCKS
until the frame arrives. Zero black frames, zero intermediate files.

Pipeline:
    AVS1 (delogo+despot+deshake)
      -> avs2pipemod -> Topaz ffmpeg (gcg-5, y4m out)
        -> [this script: y4m parser -> frame buffer -> virtual file]
          -> AVS2: RawSource("T:\\bridge.yuv",...) -> RIFE -> AiUpscale
            -> avs2pipemod -> x264 -> final MKV

Requirements:
    - WinFsp installed (https://winfsp.dev)
    - pip install fusepy

Usage:
    python topaz_bridge.py ^
        --avs1 "D:\\vto\\01.avs" ^
        --avs2 "D:\\vto\\01_pass2.avs" ^
        --output "D:\\vto\\01_final.mkv" ^
        --width 1440 --height 1152 --frames 75000

    In AVS2, use this as source:
        RawSource("T:\\bridge.yuv", 1440, 1152, "YV12", framecount=75000)
"""

import argparse
import atexit
import ctypes
import errno
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time


# ---------------------------------------------------------------------------
# Process tracker: kill all children on exit
# ---------------------------------------------------------------------------

_child_processes = []

def _track(proc):
    """Register a child process for cleanup."""
    _child_processes.append(proc)
    return proc

def _cleanup_all():
    """Kill all tracked child processes."""
    for proc in _child_processes:
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass

atexit.register(_cleanup_all)


# ---------------------------------------------------------------------------
# Frame buffer: thread-safe storage with blocking reads
# ---------------------------------------------------------------------------

class FrameBuffer:
    """
    Receives raw YUV frames from writer thread, serves them to FUSE reads.
    If a frame is not yet available, read_bytes() blocks until it arrives.
    Old frames (well behind the read frontier) are evicted to save RAM.
    """

    def __init__(self, frame_count, frame_size, max_lead=300, history_size=200):
        self.frame_count = frame_count
        self.frame_size = frame_size
        self.total_size = frame_count * frame_size  # virtual file size
        self.max_lead = max_lead  # max frames writer can be ahead of reader
        self.history_size = history_size  # frames kept behind reader for re-reads

        self.frames = {}              # frame_number -> bytes
        self.frames_received = -1     # highest frame number received
        self.latest_read = -1         # highest frame number read by AVS
        self._min_frame = 0           # lowest frame number still in buffer
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.writer_done = False
        self.error = None
        # Watchdog tracking: when did writer last add a frame
        self.last_write_ts = time.time()
        self._last_warn_ts = 0.0      # to avoid spamming warns

    def add_frame(self, n, data):
        """Called by writer thread when a new frame arrives from Topaz.
        BLOCKS if writer is too far ahead of reader (backpressure)."""
        with self.lock:
            # Wait if buffer lead is too large
            while (n - self.latest_read) > self.max_lead:
                self.cond.wait(timeout=1.0)
            self.frames[n] = data
            self.frames_received = max(self.frames_received, n)
            self.last_write_ts = time.time()
            self.cond.notify_all()
            self._evict()

    def mark_done(self, error=None):
        """Called when writer finishes (normally or with error)."""
        with self.lock:
            self.writer_done = True
            self.error = error
            self.cond.notify_all()

    def read_bytes(self, offset, length):
        """
        Read arbitrary byte range from the virtual file.
        BLOCKS if requested frames haven't arrived yet.
        """
        if offset >= self.total_size:
            return b""
        length = min(length, self.total_size - offset)

        # Fast path: aligned full-frame read (most common with max_read=8MB)
        if length == self.frame_size and offset % self.frame_size == 0:
            return self._get_frame(offset // self.frame_size)

        # Fast path: aligned read starting at frame boundary
        if offset % self.frame_size == 0 and length <= self.frame_size:
            return memoryview(self._get_frame(offset // self.frame_size))[:length].tobytes()

        # General path: arbitrary unaligned read
        result = bytearray(length)
        pos = 0
        while pos < length:
            frame_n = (offset + pos) // self.frame_size
            frame_off = (offset + pos) % self.frame_size
            chunk_len = min(self.frame_size - frame_off, length - pos)
            frame_data = self._get_frame(frame_n)
            result[pos:pos + chunk_len] = frame_data[frame_off:frame_off + chunk_len]
            pos += chunk_len
        return bytes(result)

    def _get_frame(self, n):
        """Get frame data, blocking if not yet available."""
        with self.lock:
            # Defense against deadlock: if frame is already evicted (n < _min_frame
            # except for frame 0 which is preserved), we cannot get it back.
            # Without this check, _get_frame would wait on cond forever, because
            # the writer will never re-add an evicted frame.
            if n != 0 and n < self._min_frame:
                print(f"[buffer] WARN: frame {n} already evicted "
                      f"(min={self._min_frame}, latest_read={self.latest_read}); "
                      f"returning black to prevent deadlock", flush=True)
                # Bump latest_read so subsequent reads of this n don't re-trigger
                self.latest_read = max(self.latest_read, n)
                self.cond.notify_all()
                return b"\x00" * self.frame_size

            # Update read position for eviction tracking
            prev_read = self.latest_read
            self.latest_read = max(self.latest_read, n)
            # Wake up writer if it was waiting (backpressure)
            if self.latest_read > prev_read:
                self.cond.notify_all()

            # Wait for frame
            while n not in self.frames:
                if self.writer_done:
                    # Writer finished but frame missing -> return black
                    print(f"[buffer] WARN: frame {n} missing, writer done"
                          f" (received up to {self.frames_received})",
                          flush=True)
                    return b"\x00" * self.frame_size
                self.cond.wait(timeout=2.0)

            return self.frames[n]

    def _evict(self):
        """Remove frames far behind the read frontier to free RAM.
        Optimized: tracks min frame to avoid full dict scan."""
        cutoff = self.latest_read - self.history_size
        if cutoff < 1:  # always keep frame 0
            return
        # Sequential delete from min_frame up to cutoff
        while self._min_frame < cutoff:
            if self._min_frame != 0:  # always keep frame 0
                self.frames.pop(self._min_frame, None)
            self._min_frame += 1


# ---------------------------------------------------------------------------
# FUSE filesystem: virtual raw YUV file
# ---------------------------------------------------------------------------

def create_fuse_fs(frame_buffer):
    """Create a FUSE Operations class backed by the frame buffer."""
    from fuse import Operations, FuseOSError

    class BridgeFS(Operations):
        """
        Read-only filesystem with a single file: /bridge.yuv
        Reads block until frame data is available from Topaz.
        """

        def getattr(self, path, fh=None):
            now = time.time()
            if path == "/":
                return {
                    "st_mode": stat.S_IFDIR | 0o555,
                    "st_nlink": 2,
                    "st_ctime": now,
                    "st_mtime": now,
                    "st_atime": now,
                }
            elif path == "/bridge.yuv":
                return {
                    "st_mode": stat.S_IFREG | 0o444,
                    "st_nlink": 1,
                    "st_size": frame_buffer.total_size,
                    "st_ctime": now,
                    "st_mtime": now,
                    "st_atime": now,
                }
            else:
                raise FuseOSError(errno.ENOENT)

        def readdir(self, path, fh):
            return [".", "..", "bridge.yuv"]

        def open(self, path, flags):
            if path != "/bridge.yuv":
                raise FuseOSError(errno.ENOENT)
            return 0

        def read(self, path, size, offset, fh):
            if path != "/bridge.yuv":
                raise FuseOSError(errno.ENOENT)
            return frame_buffer.read_bytes(offset, size)

        # Required no-ops for read-only FS
        def statfs(self, path):
            return {
                "f_bsize": 4096,
                "f_blocks": frame_buffer.total_size // 4096,
                "f_bavail": 0,
                "f_bfree": 0,
                "f_files": 1,
            }

    return BridgeFS()


# ---------------------------------------------------------------------------
# Y4M parser: extracts raw frames from y4m stream
# ---------------------------------------------------------------------------

def parse_y4m_to_buffer(stream, frame_buffer, frame_size):
    """
    Reads y4m stream from Topaz stdout, parses frames,
    stores raw YUV data in frame_buffer.
    """
    _start_time = time.time()
    _last_metric_time = _start_time
    _last_metric_frame = 0
    _last_reader = 0
    # Read global header: "YUV4MPEG2 W... H... F... ...\n"
    header = b""
    while True:
        b = stream.read(1)
        if not b:
            frame_buffer.mark_done("y4m: empty stream")
            return
        if b == b"\n":
            break
        header += b

    header_str = header.decode(errors='replace')
    print(f"[y4m] Header: {header_str}", flush=True)

    # Sanity check: verify W/H from y4m matches expected frame_size
    m_w = re.search(r"\sW(\d+)", header_str)
    m_h = re.search(r"\sH(\d+)", header_str)
    if m_w and m_h:
        actual_w = int(m_w.group(1))
        actual_h = int(m_h.group(1))
        if "C444" in header_str:
            actual_frame_size = actual_w * actual_h * 3
        elif "C422" in header_str:
            actual_frame_size = actual_w * actual_h * 2
        else:
            actual_frame_size = actual_w * actual_h * 3 // 2

        if actual_frame_size != frame_size:
            print(f"[y4m] ERROR: frame size mismatch!", flush=True)
            print(f"[y4m]   Expected: {frame_size} bytes", flush=True)
            print(f"[y4m]   Actual:   {actual_frame_size} bytes ({actual_w}x{actual_h})", flush=True)
            print(f"[y4m]   Fix: set Topaz w/h to {actual_w}/{actual_h} in GUI", flush=True)
            frame_buffer.mark_done("frame size mismatch")
            return

    frame_n = 0
    try:
        while True:
            # Read frame header: "FRAME\n" or "FRAME <params>\n"
            fhdr = b""
            while True:
                b = stream.read(1)
                if not b:
                    # End of stream
                    print(f"[y4m] Stream ended after {frame_n} frames", flush=True)
                    frame_buffer.mark_done()
                    return
                if b == b"\n":
                    break
                fhdr += b

            if not fhdr.startswith(b"FRAME"):
                print(f"[y4m] WARN: unexpected header: {fhdr[:50]}", flush=True)
                frame_buffer.mark_done(f"bad frame header at frame {frame_n}")
                return

            # Read raw frame data
            data = b""
            remaining = frame_size
            while remaining > 0:
                chunk = stream.read(min(remaining, 1024 * 1024))
                if not chunk:
                    print(f"[y4m] Unexpected EOF in frame {frame_n}", flush=True)
                    frame_buffer.mark_done(f"EOF in frame {frame_n}")
                    return
                data += chunk
                remaining -= len(chunk)

            frame_buffer.add_frame(frame_n, data)
            frame_n += 1

            if frame_n % 200 == 0:
                with frame_buffer.lock:
                    buf_size = len(frame_buffer.frames)
                    latest_rd = frame_buffer.latest_read
                now = time.time()
                dt = now - _last_metric_time
                writer_fps = (frame_n - _last_metric_frame) / dt if dt > 0 else 0
                reader_fps = (latest_rd - _last_reader) / dt if dt > 0 else 0
                avg_fps = frame_n / (now - _start_time) if now > _start_time else 0
                _last_metric_time = now
                _last_metric_frame = frame_n
                _last_reader = latest_rd
                print(f"[y4m] Frame {frame_n}"
                      f" | buf={buf_size}"
                      f" | lead={frame_n - 1 - latest_rd}"
                      f" | writer={writer_fps:.1f} fps"
                      f" | reader={reader_fps:.1f} fps"
                      f" | avg={avg_fps:.1f} fps",
                      flush=True)

    except Exception as e:
        print(f"[y4m] Error: {e}", flush=True)
        frame_buffer.mark_done(str(e))


# ---------------------------------------------------------------------------
# Pipeline runner
# ---------------------------------------------------------------------------

def run_pipe(cmd1, cmd2, label, stderr_callback=None):
    """Run cmd1 | cmd2, return exit code of cmd2."""
    print(f"\n{'='*60}", flush=True)
    print(f"  {label}", flush=True)
    print(f"{'='*60}", flush=True)
    print(f"  {' '.join(cmd1)}", flush=True)
    print(f"  | {' '.join(cmd2)}", flush=True)
    print()

    p1 = _track(subprocess.Popen(
        cmd1, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ))
    p2 = _track(subprocess.Popen(
        cmd2, stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ))
    p1.stdout.close()

    # Log stderr
    def log_stderr(proc, tag):
        _last_frame = [0]
        for line in iter(proc.stderr.readline, b""):
            text = line.decode("utf-8", errors="replace").rstrip()
            if not text:
                continue
            # Throttle x264 per-frame progress: "NNN Frames @ ..."
            if tag == "enc" and "Frames @" in text:
                m = re.match(r"(\d+)\s+Frames", text)
                if m:
                    fn = int(m.group(1))
                    if fn - _last_frame[0] < 500 and fn > 0:
                        continue
                    _last_frame[0] = fn
            print(f"[{tag}] {text}", flush=True)
            if stderr_callback:
                stderr_callback(text)

    t1 = threading.Thread(target=log_stderr, args=(p1, "src"), daemon=True)
    t2 = threading.Thread(target=log_stderr, args=(p2, "enc"), daemon=True)
    t1.start()
    t2.start()

    p2.wait()
    p1.wait()
    t1.join(timeout=3)
    t2.join(timeout=3)
    return p2.returncode


def run_pass1_to_buffer(args, frame_buffer, frame_size):
    """
    Pass 1: source -> Topaz ffmpeg -> y4m stdout -> frame_buffer.
    Two modes:
      - AVS mode (.avs): avs2pipemod -> pipe -> Topaz (yuv4mpegpipe input)
      - Direct mode: Topaz reads file directly with -i "file"
    """
    filter_str = (
        f"{args.topaz_prefilter}"
        f"tvai_up=model={args.model}:scale=0"
        f":w={args.width}:h={args.height}"
        f":device={args.device}:vram={args.vram}:instances={args.instances}"
    )

    is_avs = args.avs1.lower().endswith(".avs")

    if is_avs and args.rgb48_input:
        # === Native RGB48 path ===
        # AVS1 must end with ConvertToRGB48() or z_ConvertFormat to RGB48
        # avs2pipemod -rawvideo writes raw bytes (no header)
        # Topaz reads as -f rawvideo -pixel_format rgb48le
        avs_proc = _track(subprocess.Popen(
            [args.avs2pipemod, "-rawvideo", args.avs1],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ))

        # Source dimensions for raw input (BEFORE Topaz upscale)
        # These come from --src-width/--src-height
        topaz_proc = _track(subprocess.Popen(
            [
                args.topaz_ffmpeg,
                "-hide_banner", "-nostdin", "-y",
                "-f", "rawvideo",
                "-pixel_format", "bgr48le",
                "-video_size", f"{args.src_width}x{args.src_height}",
                "-framerate", str(args.src_fps),
                "-i", "pipe:0",
                "-sws_flags", "spline+accurate_rnd+full_chroma_int",
                "-filter_complex", filter_str,
                "-f", "yuv4mpegpipe",
                "-pix_fmt", args.pix_fmt,
                "pipe:1",
            ],
            stdin=avs_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ))
        avs_proc.stdout.close()
        print(f"[pass1] RGB48 native mode: {args.src_width}x{args.src_height} @ {args.src_fps} fps", flush=True)

        def log_avs():
            for line in iter(avs_proc.stderr.readline, b""):
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    print(f"[avs1] {text}", flush=True)
        threading.Thread(target=log_avs, daemon=True).start()

    elif is_avs:
        # AVS mode: avs2pipemod | topaz
        avs_proc = _track(subprocess.Popen(
            [args.avs2pipemod, "-y4mp", args.avs1],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ))

        topaz_proc = _track(subprocess.Popen(
            [
                args.topaz_ffmpeg,
                "-hide_banner", "-nostdin", "-y",
                "-f", "yuv4mpegpipe", "-i", "pipe:0",
                "-sws_flags", "spline+accurate_rnd+full_chroma_int",
                "-filter_complex", filter_str,
                "-f", "yuv4mpegpipe",
                "-pix_fmt", args.pix_fmt,
                "pipe:1",
            ],
            stdin=avs_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ))
        avs_proc.stdout.close()

        # Log avs2pipemod stderr
        def log_avs():
            for line in iter(avs_proc.stderr.readline, b""):
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    print(f"[avs1] {text}", flush=True)
        threading.Thread(target=log_avs, daemon=True).start()

    else:
        # Direct mode: topaz reads file
        avs_proc = None
        topaz_proc = _track(subprocess.Popen(
            [
                args.topaz_ffmpeg,
                "-hide_banner", "-nostdin", "-y",
                "-i", args.avs1,
                "-sws_flags", "spline+accurate_rnd+full_chroma_int",
                "-filter_complex", filter_str,
                "-f", "yuv4mpegpipe",
                "-pix_fmt", args.pix_fmt,
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ))
        print(f"[pass1] Direct mode: {args.avs1}", flush=True)

    # Log Topaz stderr (filter progress spam)
    def log_topaz():
        _last_progress = [0]
        for line in iter(topaz_proc.stderr.readline, b""):
            text = line.decode("utf-8", errors="replace").rstrip()
            if not text:
                continue
            # Throttle "frame=NNNN" progress lines
            if text.startswith("frame=") or text[:1].isdigit() and "fps=" in text:
                m = re.search(r"frame=\s*(\d+)", text)
                if m:
                    fn = int(m.group(1))
                    if fn - _last_progress[0] < 500 and fn > 0:
                        continue
                    _last_progress[0] = fn
            print(f"[topaz] {text}", flush=True)
    threading.Thread(target=log_topaz, daemon=True).start()

    # Parse y4m from Topaz stdout -> frame buffer
    print("[pass1] Parsing y4m from Topaz...", flush=True)
    parse_y4m_to_buffer(topaz_proc.stdout, frame_buffer, frame_size)

    topaz_proc.wait()
    if avs_proc:
        avs_proc.wait()
    print(f"[pass1] Topaz exit: {topaz_proc.returncode}", flush=True)


def run_pass2_to_tcp(args):
    """Pass 2 in remote mode: avs2pipemod stdout streamed over TCP from Python.

    Two threads:
      - producer reads avs2pipemod stdout in 4 MB blocks into a queue (256 MB ring)
      - consumer pulls from the queue and sendall()s to the socket

    Socket configured with:
      - SO_SNDBUF = 32 MB (vs Windows default ~64 KB)
      - TCP_NODELAY = 1   (kills Nagle's small-packet coalescing)

    Avoids the throughput collapse that happens with `avs2pipemod | ncat`
    on 4K material, where ack-bound small writes drop bandwidth to <2 MB/s.
    """
    import socket
    import queue

    cmd1 = [args.avs2pipemod2, "-y4mp", args.avs2]
    label = f"PASS 2 [REMOTE]: AVS2 -> TCP {args.remote_host}:{args.remote_port}"

    print(f"\n{'='*60}", flush=True)
    print(f"  {label}", flush=True)
    print(f"{'='*60}", flush=True)
    print(f"  {' '.join(cmd1)}", flush=True)
    print(f"  | direct TCP -> {args.remote_host}:{args.remote_port}", flush=True)
    print()

    # Connect to remote with retries — receiver bat may not be running yet
    sock = None
    deadline = time.time() + 300
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32 * 1024 * 1024)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            s.settimeout(10)
            s.connect((args.remote_host, int(args.remote_port)))
            # After successful connect, set a long timeout for sendall().
            # Without this, sendall blocks forever if TCP gets stuck (lost RST,
            # zombie peer, network glitch) — and the pipeline above us
            # (avs2pipemod -> Pass2 -> bridge.yuv -> Topaz) all backpressure
            # to a complete stop, with Topaz hanging silently.
            # 60s is generous: a healthy pipeline pushes data continuously
            # at ~150-200 MB/s, so even a 10-second pause is unusual.
            s.settimeout(60.0)

            # Enable TCP keepalive with aggressive timing.
            # Without this, when x264 on the receiving side hiccups for a few
            # seconds (lookahead refill, antivirus scan, GPU stall), the
            # connection enters TCP zero-window state. Some Windows network
            # drivers/firewalls/AV interpret long zero-window state as "dead
            # connection" and silently send RST, killing the pipe even though
            # both peers are healthy.
            # Keepalive probes reset the idle timer of all such middleware.
            #   idle    = 30s (start probing after 30s of silence)
            #   interval = 5s (between probes)
            # Windows fixes probe count at 10 — so dead detection takes ~50s,
            # plenty of time for x264 to recover from a normal hiccup.
            s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            try:
                if hasattr(socket, "SIO_KEEPALIVE_VALS"):  # Windows
                    s.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 30000, 5000))
                else:  # Linux/macOS via per-socket options
                    if hasattr(socket, "TCP_KEEPIDLE"):
                        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
                    if hasattr(socket, "TCP_KEEPINTVL"):
                        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
                    if hasattr(socket, "TCP_KEEPCNT"):
                        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 10)
            except OSError:
                pass
            actual = s.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
            print(f"[tcp] Connected to {args.remote_host}:{args.remote_port} "
                  f"(SO_SNDBUF={actual} bytes, attempt {attempt})", flush=True)
            sock = s
            break
        except (socket.timeout, ConnectionRefusedError, OSError) as e:
            try:
                s.close()
            except Exception:
                pass
            if attempt == 1:
                print(f"[tcp] Receiver not ready ({e}); retrying every 3s "
                      f"for up to 5 minutes...", flush=True)
            time.sleep(3)

    if sock is None:
        print(f"[tcp] FAILED to connect after 5 minutes", flush=True)
        return 1

    # Start avs2pipemod (Pass 2)
    p1 = _track(subprocess.Popen(
        cmd1,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ))

    # stderr logger with fallback decode
    def log_stderr(proc, tag):
        for line in iter(proc.stderr.readline, b""):
            text = None
            for enc in ("utf-8", "cp866", "cp1251"):
                try:
                    text = line.decode(enc).rstrip()
                    break
                except UnicodeDecodeError:
                    continue
            if text is None:
                text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                print(f"[{tag}] {text}", flush=True)

    t_err = threading.Thread(target=log_stderr, args=(p1, "src"), daemon=True)
    t_err.start()

    BLOCK = 4 * 1024 * 1024
    QUEUE_BLOCKS = 64
    SENTINEL = b""
    q = queue.Queue(maxsize=QUEUE_BLOCKS)

    producer_err = [None]
    consumer_err = [None]

    def producer():
        try:
            while True:
                data = p1.stdout.read(BLOCK)
                if not data:
                    break
                q.put(data)
        except Exception as e:
            producer_err[0] = e
        finally:
            q.put(SENTINEL)

    total = [0]
    t_start = time.time()
    t_report = [t_start]
    bytes_at_report = [0]
    qmax = [0]

    def consumer():
        try:
            while True:
                data = q.get()
                if data is SENTINEL:
                    break
                try:
                    sock.sendall(data)
                except socket.timeout:
                    # TCP send blocked >60s — receiver is hung or the connection
                    # is silently dead. Without this catch, the entire pipeline
                    # (Topaz -> bridge -> Pass2 -> here) would freeze forever,
                    # and Topaz would appear to "hang" with GPU at 0%.
                    consumer_err[0] = TimeoutError(
                        f"sock.sendall blocked >60s (sent so far: "
                        f"{total[0] / (1024**3):.2f} GB). "
                        f"Receiver likely hung or network is dead. "
                        f"Aborting pipeline to free upstream Topaz."
                    )
                    return
                total[0] += len(data)
                qd = q.qsize()
                if qd > qmax[0]:
                    qmax[0] = qd
                now = time.time()
                if now - t_report[0] >= 20.0:
                    dt = now - t_report[0]
                    inst = (total[0] - bytes_at_report[0]) / dt / (1024 * 1024)
                    avg = total[0] / (now - t_start) / (1024 * 1024)
                    print(f"[tcp] sent {total[0] / (1024**3):.2f} GB | "
                          f"now {inst:.1f} MB/s | avg {avg:.1f} MB/s | "
                          f"queue={qd}/{QUEUE_BLOCKS} (peak {qmax[0]})",
                          flush=True)
                    t_report[0] = now
                    bytes_at_report[0] = total[0]
        except Exception as e:
            consumer_err[0] = e

    t_prod = threading.Thread(target=producer, daemon=True)
    t_cons = threading.Thread(target=consumer, daemon=True)
    t_prod.start()
    t_cons.start()

    # Wait for consumer first — if it exits early on socket timeout, we need to
    # tear down the upstream pipe (avs2pipemod -> producer) so the producer
    # thread doesn't hang forever on q.put() into a queue nobody drains.
    t_cons.join()
    if consumer_err[0] is not None:
        # Consumer aborted (timeout or error). Kill avs2pipemod so producer
        # gets EOF on stdout.read() and exits cleanly.
        try:
            p1.terminate()
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass
    t_prod.join(timeout=10)

    try:
        sock.shutdown(socket.SHUT_WR)
    except Exception:
        pass
    try:
        sock.close()
    except Exception:
        pass

    p1.wait()
    t_err.join(timeout=3)

    elapsed = time.time() - t_start
    avg = total[0] / elapsed / (1024 * 1024) if elapsed > 0 else 0
    print(f"[tcp] DONE: {total[0] / (1024**3):.2f} GB in {elapsed:.1f}s "
          f"(avg {avg:.1f} MB/s, peak queue {qmax[0]}/{QUEUE_BLOCKS})",
          flush=True)

    if producer_err[0]:
        print(f"[tcp] producer error: {producer_err[0]}", flush=True)
        return 1
    if consumer_err[0]:
        print(f"[tcp] consumer error: {consumer_err[0]}", flush=True)
        return 1
    return p1.returncode


def run_pass2(args):
    """Pass 2: avs2pipemod2 (AVS2) | x264 -> final MKV (or TCP in remote mode)."""
    if getattr(args, "remote", False):
        return run_pass2_to_tcp(args)

    depth = args.depth
    cmd1 = [args.avs2pipemod2, "-y4mp", args.avs2]
    cmd2 = [
        args.x264,
        "--input-depth", depth,
        "--input-csp", "i420",
        "--crf", args.crf,
        "--profile", args.profile,
        "--preset", args.preset,
        "--tune", args.tune,
        "--output-depth", depth,
        "-o", args.output,
        "--demuxer", "y4m",
        "--keyint", args.keyint,
    ]
    # Append extra args (e.g. --output-csp i420 --colorprim bt709 ...)
    if args.x264_extra:
        cmd2.extend(args.x264_extra.split())
    cmd2.append("-")
    return run_pipe(cmd1, cmd2, "PASS 2: RIFE + AiUpscale -> x264")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def ensure_winfsp_in_path():
    """Add WinFsp bin directory to PATH for fusepy to find the DLL."""
    candidates = [
        r"C:\Program Files (x86)\WinFsp\bin",
        r"C:\Program Files\WinFsp\bin",
    ]
    for d in candidates:
        if os.path.isdir(d):
            os.environ["PATH"] = d + ";" + os.environ.get("PATH", "")
            return True
    return False


def main():
    # Force UTF-8 output for Windows console (Cyrillic paths)
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:
            pass

    p = argparse.ArgumentParser(
        description="Topaz gcg-5 bridge: virtual file eliminates intermediate FFV1",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Example:
  python topaz_bridge.py ^
      --avs1 "D:\\vto\\01.avs" ^
      --avs2 "D:\\vto\\01_pass2.avs" ^
      --output "D:\\vto\\01_final.mkv" ^
      --width 1440 --height 1152 --frames 75000

In AVS2, use:
  RawSource("T:\\bridge.yuv", 1440, 1152, "YV12", framecount=75000)
        """,
    )

    # Files
    p.add_argument("--avs1", required=True, help="AVS script 1 (delogo+despot+deshake)")
    p.add_argument("--avs2", required=True, help="AVS script 2 (RIFE+AiUpscale)")
    p.add_argument("--output", required=True, help="Final output MKV")

    # Frame geometry
    p.add_argument("--width", type=int, required=True, help="Topaz output width")
    p.add_argument("--height", type=int, required=True, help="Topaz output height")
    p.add_argument("--frames", type=int, required=True, help="Total frame count")
    p.add_argument("--pix-fmt", default="yuv420p", help="Pixel format (default: yuv420p)")

    # Topaz
    p.add_argument("--model", default="gcg-5", help="Topaz model (default: gcg-5)")
    p.add_argument("--device", default="0", help="GPU device (default: 0)")
    p.add_argument("--vram", default="1", help="VRAM setting (default: 1)")
    p.add_argument("--instances", default="1", help="Topaz parallel instances (default: 1)")
    p.add_argument("--rgb48-input", action="store_true",
                    help="Use RGB48 native input (AVS1 must end with ConvertToRGB48())")
    p.add_argument("--src-width", type=int, default=0,
                    help="Source width before Topaz (required with --rgb48-input)")
    p.add_argument("--src-height", type=int, default=0,
                    help="Source height before Topaz (required with --rgb48-input)")
    p.add_argument("--src-fps", default="25",
                    help="Source FPS before Topaz (default: 25)")
    p.add_argument("--topaz-prefilter", default="", dest="topaz_prefilter",
                    help="Filters before tvai_up, e.g. 'scale=w=768:h=576,setsar=1,' for DVD")

    # x264
    p.add_argument("--crf", default="20", help="x264 CRF (default: 20)")
    p.add_argument("--preset", default="medium", help="x264 preset (default: medium)")
    p.add_argument("--tune", default="film", help="x264 tune (default: film)")
    p.add_argument("--profile", default="high10", help="x264 profile (default: high10)")
    p.add_argument("--depth", default="10", help="Bit depth (default: 10)")
    p.add_argument("--keyint", default="500", help="x264 keyint (default: 500)")
    p.add_argument("--x264-extra", default="", dest="x264_extra",
                    help="Extra x264 args, e.g. '--output-csp i420 --colorprim bt709'")

    # Remote encoding: stream y4m over TCP to a receiver running x264 elsewhere
    p.add_argument("--remote", action="store_true",
                    help="Stream Pass 2 output over TCP to remote PC instead of local x264")
    p.add_argument("--remote-host", default="10.0.0.2", dest="remote_host",
                    help="Remote receiver IP (default: 10.0.0.2)")
    p.add_argument("--remote-port", default="9999", dest="remote_port",
                    help="Remote receiver TCP port (default: 9999)")

    # Paths to tools
    p.add_argument("--avs2pipemod", default=r"C:\avs2\avs2pipemod64-1.exe",
                    help="avs2pipemod for Pass 1 / GPU 1")
    p.add_argument("--avs2pipemod2", default=None,
                    help="avs2pipemod for Pass 2 / GPU 2 (default: same as --avs2pipemod)")
    p.add_argument("--topaz-ffmpeg",
                    default=r"C:\Program Files\Topaz Labs LLC\Topaz Video AI\ffmpeg.exe",
                    dest="topaz_ffmpeg")
    p.add_argument("--x264", default=r"C:\avs2\x264-3215-11.exe")

    # Mount
    p.add_argument("--mount", default="T:", help="Mount point for virtual file (default: T:)")
    p.add_argument("--start-delay", type=int, default=30,
                    help="Seconds to wait after mount before starting Pass 2 (default: 30)")
    p.add_argument("--max-lead", type=int, default=300,
                    help="Max frames writer can be ahead of reader (default: 300). "
                         "Limits RAM: max_lead * frame_size.")
    p.add_argument("--history-size", type=int, default=500,
                    help="Frames kept behind reader for filter re-reads (default: 200)")
    p.add_argument("--shmem", action="store_true",
                    help="Use shared memory instead of FUSE (requires SharedMemSource.dll)")
    p.add_argument("--shmem-name", default="TopazBridge",
                    help="Shared memory name (default: TopazBridge)")

    args = p.parse_args()

    # Default avs2pipemod2 to avs2pipemod if not specified
    if args.avs2pipemod2 is None:
        args.avs2pipemod2 = args.avs2pipemod

    # --- Calculate frame size ---
    if args.pix_fmt == "yuv420p":
        frame_size = args.width * args.height * 3 // 2
    elif args.pix_fmt in ("yuv422p",):
        frame_size = args.width * args.height * 2
    elif args.pix_fmt in ("yuv444p",):
        frame_size = args.width * args.height * 3
    else:
        frame_size = args.width * args.height * 3 // 2

    total_bytes = frame_size * args.frames
    print(f"Frame: {args.width}x{args.height} {args.pix_fmt}", flush=True)
    print(f"Frame size: {frame_size:,} bytes", flush=True)
    print(f"Total frames: {args.frames:,}", flush=True)
    print(f"Virtual file size: {total_bytes / (1024**3):.1f} GB", flush=True)
    print(f"Mount point: {args.mount}", flush=True)
    if args.avs2pipemod != args.avs2pipemod2:
        print(f"Pass 1 avs2pipemod: {os.path.basename(args.avs2pipemod)}", flush=True)
        print(f"Pass 2 avs2pipemod: {os.path.basename(args.avs2pipemod2)}", flush=True)
    print()

    # --- Setup: FUSE or Shared Memory ---
    if args.shmem:
        from shmem_writer import SharedMemWriter
        frame_buffer = SharedMemWriter(
            args.shmem_name, args.frames, frame_size,
            max_lead=args.max_lead, history_size=args.history_size,
        )
        total_ram = frame_buffer.ring_capacity * frame_size
        print(f"[shmem] Shared memory: {args.shmem_name}", flush=True)
        print(f"[shmem] Ring: {frame_buffer.ring_capacity} frames, "
              f"max RAM {total_ram / (1024**2):.0f} MB", flush=True)
        print(f"[shmem] AVS2 should use:", flush=True)
        print(f'  SharedMemSource({args.width}, {args.height}, "I420", '
              f'{args.frames}, "{args.shmem_name}")', flush=True)
        print()
    else:
        if not ensure_winfsp_in_path():
            print("ERROR: WinFsp not found. Install from https://winfsp.dev")
            sys.exit(1)

        # Prefer winfspy (CFFI, native WinFsp API) over fusepy (ctypes, FUSE compat)
        # winfspy is significantly faster: bypasses FUSE compatibility layer
        use_winfspy = False
        try:
            from bridge_winfspy import create_bridge_fs
            use_winfspy = True
            print("[main] Using winfspy (native WinFsp API)", flush=True)
        except ImportError as e:
            print(f"[main] winfspy not available ({e}), falling back to fusepy", flush=True)
            try:
                from fuse import FUSE, FuseOSError
            except ImportError:
                print("ERROR: neither winfspy nor fusepy installed.")
                print("Run: pip install winfspy   (faster, recommended)")
                print("  or: pip install fusepy   (legacy)")
                sys.exit(1)
            except OSError as e:
                print(f"ERROR: fusepy can't load WinFsp DLL: {e}", flush=True)
                sys.exit(1)

        frame_buffer = FrameBuffer(args.frames, frame_size,
                                    max_lead=args.max_lead,
                                    history_size=args.history_size)
        total_ram = (args.max_lead + args.history_size) * frame_size
        print(f"Buffer: lead={args.max_lead}, history={args.history_size}"
              f" -> max RAM {total_ram / (1024**2):.0f} MB", flush=True)

        mount_point = args.mount

        if use_winfspy:
            # Native WinFsp API path
            fs = create_bridge_fs(mount_point, frame_buffer, "TopazBridge")
            def run_fs():
                try:
                    fs.start()
                    # winfspy runs the FS in its own thread; this thread just waits
                    while True:
                        time.sleep(3600)
                except Exception as e:
                    print(f"[winfspy] Error: {e}", flush=True)
            fs_thread = threading.Thread(target=run_fs, daemon=True)
            fs_thread.start()
        else:
            # Legacy fusepy path
            bridge_fs = create_fuse_fs(frame_buffer)
            def run_fs():
                try:
                    FUSE(bridge_fs, mount_point, foreground=True, nothreads=False,
                         ro=True, volname="TopazBridge",
                         max_read=8*1024*1024)
                except Exception as e:
                    print(f"[fuse] Error: {e}", flush=True)
            fs_thread = threading.Thread(target=run_fs, daemon=True)
            fs_thread.start()

        print(f"[main] Mounting virtual filesystem at {mount_point} ...", flush=True)
        virtual_file = os.path.join(mount_point, os.sep, "bridge.yuv")
        for i in range(30):
            time.sleep(1)
            if os.path.isdir(mount_point + os.sep):
                print(f"[main] Mount ready: {mount_point}", flush=True)
                break
        else:
            print("ERROR: Mount failed after 30 seconds")
            sys.exit(1)

        print(f"[main] Virtual file: {virtual_file}", flush=True)
        print(f"[main] Size reported: {total_bytes / (1024**3):.1f} GB", flush=True)
        print()

    # --- Start Pass 1 (writer) in background ---
    start_time = time.time()

    writer_thread = threading.Thread(
        target=run_pass1_to_buffer,
        args=(args, frame_buffer, frame_size),
        daemon=True,
    )
    writer_thread.start()

    # Wait for initial buffer to fill
    print(f"[main] Waiting {args.start_delay}s for initial frame buffer...", flush=True)
    time.sleep(args.start_delay)

    if args.shmem:
        n = frame_buffer._latest_written + 1
    else:
        with frame_buffer.lock:
            n = frame_buffer.frames_received + 1
    print(f"[main] Buffer has {n} frames, starting Pass 2", flush=True)
    print()

    # --- Run Pass 2 (reader) ---
    rc = run_pass2(args)

    if rc != 0:
        print(f"\n[FAIL] Pass 2 exited with code {rc}", flush=True)
        if args.shmem:
            frame_buffer.close()
        sys.exit(1)

    # Wait for writer to finish
    writer_thread.join(timeout=10)

    if args.shmem:
        frame_buffer.close()

    elapsed = time.time() - start_time
    h, remainder = divmod(int(elapsed), 3600)
    m, s = divmod(remainder, 60)
    print(f"\n{'='*60}", flush=True)
    print(f"  DONE!  {h}h {m}m {s}s", flush=True)
    print(f"  Output: {args.output}", flush=True)
    print(f"{'='*60}", flush=True)


if __name__ == "__main__":
    main()
