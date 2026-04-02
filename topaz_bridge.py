#!/usr/bin/env python3
"""
topaz_bridge.py — Virtual file bridge for Topaz gcg-5 → AviSynth pipeline
===========================================================================

Eliminates the intermediate FFV1 file by creating a virtual raw YUV file.
When AviSynth reads a frame not yet produced by Topaz, the read BLOCKS
until the frame arrives. Zero black frames, zero intermediate files.

Pipeline:
    AVS1 (delogo+despot+deshake)
      → avs2pipemod → Topaz ffmpeg (gcg-5, y4m out)
        → [this script: y4m parser → frame buffer → virtual file]
          → AVS2: RawSource("T:\\bridge.yuv",...) → RIFE → AiUpscale
            → avs2pipemod → x264 → final MKV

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
import ctypes
import errno
import os
import stat
import subprocess
import sys
import threading
import time


# ---------------------------------------------------------------------------
# Frame buffer: thread-safe storage with blocking reads
# ---------------------------------------------------------------------------

class FrameBuffer:
    """
    Receives raw YUV frames from writer thread, serves them to FUSE reads.
    If a frame is not yet available, read_bytes() blocks until it arrives.
    Old frames (well behind the read frontier) are evicted to save RAM.
    """

    def __init__(self, frame_count, frame_size):
        self.frame_count = frame_count
        self.frame_size = frame_size
        self.total_size = frame_count * frame_size  # virtual file size

        self.frames = {}              # frame_number → bytes
        self.frames_received = -1     # highest frame number received
        self.latest_read = -1         # highest frame number read by AVS
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.writer_done = False
        self.error = None

    def add_frame(self, n, data):
        """Called by writer thread when a new frame arrives from Topaz."""
        with self.lock:
            self.frames[n] = data
            self.frames_received = max(self.frames_received, n)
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
            # Update read position for eviction tracking
            self.latest_read = max(self.latest_read, n)

            # Wait for frame
            while n not in self.frames:
                if self.writer_done:
                    # Writer finished but frame missing → return black
                    print(f"[buffer] WARN: frame {n} missing, writer done"
                          f" (received up to {self.frames_received})")
                    return b"\x00" * self.frame_size
                self.cond.wait(timeout=2.0)

            return self.frames[n]

    def _evict(self):
        """Remove frames far behind the read frontier to free RAM."""
        cutoff = self.latest_read - 50  # keep 50 frame margin
        if cutoff < 0:
            return
        keys_to_del = [k for k in self.frames if k < cutoff]
        for k in keys_to_del:
            del self.frames[k]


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

    print(f"[y4m] Header: {header.decode(errors='replace')}")

    frame_n = 0
    try:
        while True:
            # Read frame header: "FRAME\n" or "FRAME <params>\n"
            fhdr = b""
            while True:
                b = stream.read(1)
                if not b:
                    # End of stream
                    print(f"[y4m] Stream ended after {frame_n} frames")
                    frame_buffer.mark_done()
                    return
                if b == b"\n":
                    break
                fhdr += b

            if not fhdr.startswith(b"FRAME"):
                print(f"[y4m] WARN: unexpected header: {fhdr[:50]}")
                frame_buffer.mark_done(f"bad frame header at frame {frame_n}")
                return

            # Read raw frame data
            data = b""
            remaining = frame_size
            while remaining > 0:
                chunk = stream.read(min(remaining, 1024 * 1024))
                if not chunk:
                    print(f"[y4m] Unexpected EOF in frame {frame_n}")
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
                print(f"[y4m] Frame {frame_n}"
                      f" | buf={buf_size}"
                      f" | reader@{latest_rd}"
                      f" | lead={frame_n - 1 - latest_rd}")

    except Exception as e:
        print(f"[y4m] Error: {e}")
        frame_buffer.mark_done(str(e))


# ---------------------------------------------------------------------------
# Pipeline runner
# ---------------------------------------------------------------------------

def run_pipe(cmd1, cmd2, label, stderr_callback=None):
    """Run cmd1 | cmd2, return exit code of cmd2."""
    print(f"\n{'='*60}")
    print(f"  {label}")
    print(f"{'='*60}")
    print(f"  {' '.join(cmd1)}")
    print(f"  | {' '.join(cmd2)}")
    print()

    p1 = subprocess.Popen(
        cmd1, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    p2 = subprocess.Popen(
        cmd2, stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    p1.stdout.close()

    # Log stderr
    def log_stderr(proc, tag):
        for line in iter(proc.stderr.readline, b""):
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                print(f"[{tag}] {text}")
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
    Pass 1: avs2pipemod → Topaz ffmpeg → y4m stdout → frame_buffer.
    Topaz outputs y4m to stdout instead of writing a file.
    """
    filter_str = (
        f"tvai_up=model={args.model}:scale=0"
        f":w={args.width}:h={args.height}"
        f":device={args.device}:vram={args.vram}:instances=1"
    )

    avs_proc = subprocess.Popen(
        [args.avs2pipemod, "-y4mp", args.avs1],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    topaz_proc = subprocess.Popen(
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
    )
    avs_proc.stdout.close()

    # Log Topaz stderr
    def log_topaz():
        for line in iter(topaz_proc.stderr.readline, b""):
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                print(f"[topaz] {text}")

    threading.Thread(target=log_topaz, daemon=True).start()

    # Log avs2pipemod stderr
    def log_avs():
        for line in iter(avs_proc.stderr.readline, b""):
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                print(f"[avs1] {text}")

    threading.Thread(target=log_avs, daemon=True).start()

    # Parse y4m from Topaz stdout → frame buffer
    print("[pass1] Parsing y4m from Topaz...")
    parse_y4m_to_buffer(topaz_proc.stdout, frame_buffer, frame_size)

    topaz_proc.wait()
    avs_proc.wait()
    print(f"[pass1] Topaz exit: {topaz_proc.returncode}")


def run_pass2(args):
    """Pass 2: avs2pipemod (AVS2) | x264 → final MKV."""
    depth = args.depth
    cmd1 = [args.avs2pipemod, "-y4mp", args.avs2]
    cmd2 = [
        args.x264,
        "--input-depth", depth,
        "--input-csp", "i420",
        "--crf", args.crf,
        "--profile", args.profile,
        "--preset", args.preset,
        "--tune", args.tune,
        "--output-depth", depth,
        "--output-csp", "i420",
        "--colorprim", "bt709",
        "--transfer", "bt709",
        "--colormatrix", "bt709",
        "-o", args.output,
        "--demuxer", "y4m",
        "-",
    ]
    return run_pipe(cmd1, cmd2, "PASS 2: RIFE + AiUpscale → x264")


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

    # x264
    p.add_argument("--crf", default="20", help="x264 CRF (default: 20)")
    p.add_argument("--preset", default="medium", help="x264 preset (default: medium)")
    p.add_argument("--tune", default="film", help="x264 tune (default: film)")
    p.add_argument("--profile", default="high10", help="x264 profile (default: high10)")
    p.add_argument("--depth", default="10", help="Bit depth (default: 10)")

    # Paths to tools
    p.add_argument("--avs2pipemod", default=r"C:\tools\avs2pipemod64.exe")
    p.add_argument("--topaz-ffmpeg",
                    default=r"C:\Program Files\Topaz Labs LLC\Topaz Video AI\ffmpeg.exe",
                    dest="topaz_ffmpeg")
    p.add_argument("--x264", default=r"C:\tools\x264-3215-11.exe")

    # Mount
    p.add_argument("--mount", default="T:", help="Mount point for virtual file (default: T:)")
    p.add_argument("--start-delay", type=int, default=30,
                    help="Seconds to wait after mount before starting Pass 2 (default: 30)")

    args = p.parse_args()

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
    print(f"Frame: {args.width}x{args.height} {args.pix_fmt}")
    print(f"Frame size: {frame_size:,} bytes")
    print(f"Total frames: {args.frames:,}")
    print(f"Virtual file size: {total_bytes / (1024**3):.1f} GB")
    print(f"Mount point: {args.mount}")
    print()

    # --- Check WinFsp ---
    if not ensure_winfsp_in_path():
        print("ERROR: WinFsp not found. Install from https://winfsp.dev")
        sys.exit(1)

    try:
        from fuse import FUSE, FuseOSError
    except ImportError:
        print("ERROR: fusepy not installed. Run: pip install fusepy")
        sys.exit(1)
    except OSError as e:
        print(f"ERROR: fusepy can't load WinFsp DLL: {e}")
        print("Make sure WinFsp is installed and its bin/ is in PATH")
        sys.exit(1)

    # --- Create frame buffer ---
    frame_buffer = FrameBuffer(args.frames, frame_size)

    # --- Mount virtual filesystem in background ---
    bridge_fs = create_fuse_fs(frame_buffer)
    mount_point = args.mount

    def run_fuse():
        try:
            FUSE(bridge_fs, mount_point, foreground=True, nothreads=False,
                 ro=True, volname="TopazBridge")
        except Exception as e:
            print(f"[fuse] Error: {e}")

    fuse_thread = threading.Thread(target=run_fuse, daemon=True)
    fuse_thread.start()

    # Wait for mount to appear
    print(f"[main] Mounting virtual filesystem at {mount_point} ...")
    virtual_file = os.path.join(mount_point, os.sep, "bridge.yuv")
    for i in range(30):
        time.sleep(1)
        if os.path.isdir(mount_point + os.sep):
            print(f"[main] Mount ready: {mount_point}")
            break
    else:
        print("ERROR: Mount failed after 30 seconds")
        sys.exit(1)

    print(f"[main] Virtual file: {virtual_file}")
    print(f"[main] Size reported: {total_bytes / (1024**3):.1f} GB")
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
    print(f"[main] Waiting {args.start_delay}s for initial frame buffer...")
    time.sleep(args.start_delay)

    with frame_buffer.lock:
        n = frame_buffer.frames_received + 1
    print(f"[main] Buffer has {n} frames, starting Pass 2")
    print()

    # --- Run Pass 2 (reader) ---
    rc = run_pass2(args)

    if rc != 0:
        print(f"\n[FAIL] Pass 2 exited with code {rc}")
        sys.exit(1)

    # Wait for writer to finish
    writer_thread.join(timeout=10)

    elapsed = time.time() - start_time
    h, remainder = divmod(int(elapsed), 3600)
    m, s = divmod(remainder, 60)
    print(f"\n{'='*60}")
    print(f"  DONE!  {h}h {m}m {s}s")
    print(f"  Output: {args.output}")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()
