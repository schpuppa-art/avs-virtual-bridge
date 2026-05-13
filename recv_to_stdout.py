#!/usr/bin/env python3
"""recv_to_stdout.py — buffered TCP receiver for the bridge_gui remote pipeline.

Runs on the receiving PC. Listens on a TCP port, accepts one connection,
streams everything to stdout — meant to be piped into x264 via the .bat
that bridge_gui generates.

Two buffer modes:

  RAM mode (default): in-process queue of 4MB blocks (256MB total).
    Fast, simple. Adequate when x264 is consistently faster than the
    incoming stream. If x264 freezes longer than ~1.3 seconds at 200 MB/s,
    the queue fills and TCP enters zero-window state, which can lead to
    middleware-induced disconnects (firewall/AV idle killers).

  DISK mode (--disk-buffer): pre-allocated ring file on SSD.
    --disk-buffer-gb N  uses an N GB file as a circular buffer between
    TCP and the encoder. Decouples receiver from encoder: TCP keeps
    flowing as long as the file isn't full. Default 8 GB at 200 MB/s
    absorbs ~40-second x264 freezes — enough for VRM throttle cycles,
    AV scans, lookahead refills, and other normal stalls.

Usage (default RAM):
    python recv_to_stdout.py 9999 | x264 ... -o OUT.mkv -

Usage (disk-backed):
    python recv_to_stdout.py 9999 --disk-buffer C:\\temp\\ring.bin --disk-buffer-gb 8 | x264 ... -o OUT.mkv -
"""

import argparse
import atexit
import os
import queue
import socket
import sys
import threading
import time


def log(msg):
    print(f"[recv] {msg}", file=sys.stderr, flush=True)


# =========================================================================
# Disk-backed ring buffer
# =========================================================================

class DiskRingBuffer:
    """Single-producer / single-consumer ring buffer backed by a pre-allocated file.

    Producer thread calls write(data); consumer thread calls read(n).
    write blocks if buffer is full; read blocks if buffer is empty.
    close_write() signals end-of-stream so consumer drains and exits.
    """

    def __init__(self, path, size_bytes):
        self.path = path
        self.size = size_bytes
        self.write_pos = 0
        self.read_pos = 0
        self.bytes_available = 0   # bytes written but not yet read
        self.eof = False
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.peak_used = 0
        self.total_written = 0
        self.total_read = 0

        # Pre-allocate file by writing one byte at the end.
        # Disk space reserved up front, no fragmentation under load.
        log(f"Pre-allocating ring buffer file {path} ({size_bytes / (1024**3):.1f} GB)...")
        t0 = time.time()
        with open(path, "wb") as f:
            if size_bytes > 0:
                f.seek(size_bytes - 1)
                f.write(b"\0")
        log(f"Pre-allocated in {time.time() - t0:.1f}s")

        # Two file handles: separate for writer and reader.
        self.fp_write = open(path, "r+b", buffering=0)
        self.fp_read = open(path, "rb", buffering=0)

        atexit.register(self._cleanup)

    def write(self, data):
        """Write all bytes in data, blocking if ring is full.
        Handles wrap-around at buffer end."""
        n = len(data)
        if n == 0:
            return
        offset = 0
        while offset < n:
            with self.cond:
                while self.bytes_available >= self.size and not self.eof:
                    self.cond.wait(timeout=1.0)
                if self.eof:
                    return
                free = self.size - self.bytes_available
                until_end = self.size - self.write_pos
                chunk = min(n - offset, free, until_end)
                pos = self.write_pos
            # Disk write outside lock so consumer can read in parallel
            self.fp_write.seek(pos)
            self.fp_write.write(data[offset:offset + chunk])
            with self.cond:
                self.write_pos = (self.write_pos + chunk) % self.size
                self.bytes_available += chunk
                self.total_written += chunk
                if self.bytes_available > self.peak_used:
                    self.peak_used = self.bytes_available
                self.cond.notify_all()
            offset += chunk

    def read(self, max_n):
        """Read up to max_n bytes. Returns b"" only on EOF when buffer is empty.
        Handles wrap-around at buffer end."""
        with self.cond:
            while self.bytes_available == 0 and not self.eof:
                self.cond.wait(timeout=1.0)
            if self.bytes_available == 0 and self.eof:
                return b""
            until_end = self.size - self.read_pos
            chunk = min(max_n, self.bytes_available, until_end)
            pos = self.read_pos
        self.fp_read.seek(pos)
        data = self.fp_read.read(chunk)
        with self.cond:
            self.read_pos = (self.read_pos + chunk) % self.size
            self.bytes_available -= chunk
            self.total_read += chunk
            self.cond.notify_all()
        return data

    def close_write(self):
        with self.cond:
            self.eof = True
            self.cond.notify_all()

    def fill_pct(self):
        with self.lock:
            return self.bytes_available / self.size if self.size else 0.0

    def _cleanup(self):
        try:
            self.fp_write.close()
        except Exception:
            pass
        try:
            self.fp_read.close()
        except Exception:
            pass
        try:
            os.remove(self.path)
            log(f"Removed ring buffer file {self.path}")
        except Exception:
            pass


# =========================================================================
# Main
# =========================================================================

def main():
    ap = argparse.ArgumentParser(description="Buffered TCP receiver -> stdout")
    ap.add_argument("port", type=int, help="TCP port to listen on")
    ap.add_argument("--bind", default="10.0.0.2",
                    help="Bind address (default: 10.0.0.2 — direct cable interface only)")
    ap.add_argument("--recv-buf", type=int, default=32 * 1024 * 1024,
                    help="SO_RCVBUF in bytes (default: 32 MB)")
    ap.add_argument("--block", type=int, default=4 * 1024 * 1024,
                    help="recv()/write() block size (default: 4 MB)")

    # RAM-mode parameters
    ap.add_argument("--queue-blocks", type=int, default=64,
                    help="RAM mode: max blocks queued (default: 64 = 256 MB)")

    # DISK-mode parameters
    ap.add_argument("--disk-buffer", default=None,
                    help="DISK mode: path to ring buffer file. "
                         "If set, switches to disk-backed buffering.")
    ap.add_argument("--disk-buffer-gb", type=float, default=8.0,
                    help="DISK mode: ring buffer size in GB (default: 8). "
                         "At 200 MB/s, 8 GB absorbs ~40s of x264 freeze.")

    args = ap.parse_args()

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((args.bind, args.port))
    listener.listen(1)
    if args.disk_buffer:
        mode = f"DISK ({args.disk_buffer_gb:.1f} GB ring at {args.disk_buffer})"
    else:
        mode = f"RAM ({args.queue_blocks * args.block / (1024**2):.0f} MB queue)"
    log(f"Listening on {args.bind}:{args.port}, "
        f"recv-buf={args.recv_buf} bytes, block={args.block} bytes, mode={mode}")

    conn, addr = listener.accept()
    listener.close()
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, args.recv_buf)

    # TCP keepalive
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    try:
        if hasattr(socket, "SIO_KEEPALIVE_VALS"):
            conn.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 30000, 5000))
        else:
            if hasattr(socket, "TCP_KEEPIDLE"):
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
            if hasattr(socket, "TCP_KEEPINTVL"):
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
            if hasattr(socket, "TCP_KEEPCNT"):
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 10)
    except OSError:
        pass

    actual_rcvbuf = conn.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
    log(f"Connection from {addr}, actual SO_RCVBUF={actual_rcvbuf} bytes, "
        f"keepalive=on (idle=30s, interval=5s)")

    if args.disk_buffer:
        ring = DiskRingBuffer(args.disk_buffer, int(args.disk_buffer_gb * 1024**3))
        return _run_disk(conn, ring, args.block)
    else:
        return _run_ram(conn, args.block, args.queue_blocks)


def _run_ram(conn, block, queue_blocks):
    SENTINEL = b""
    q = queue.Queue(maxsize=queue_blocks)
    producer_err = [None]

    def producer():
        try:
            while True:
                data = conn.recv(block)
                if not data:
                    break
                q.put(data)
        except Exception as e:
            producer_err[0] = e
        finally:
            q.put(SENTINEL)
            try:
                conn.close()
            except Exception:
                pass

    out = sys.stdout.buffer
    total = 0
    t = threading.Thread(target=producer, daemon=True)
    t.start()

    try:
        while True:
            data = q.get()
            if data is SENTINEL:
                break
            out.write(data)
            total += len(data)
    except BrokenPipeError:
        log("BrokenPipe: encoder closed stdin")
    except Exception as e:
        log(f"write error: {e}")
    finally:
        try:
            out.flush()
        except Exception:
            pass

    t.join(timeout=3)
    if producer_err[0]:
        log(f"producer error: {producer_err[0]}")
    log(f"Done. Bytes received: {total / (1024**3):.2f} GB")
    return 0


def _run_disk(conn, ring, block):
    """Producer: TCP -> disk ring. Consumer: disk ring -> stdout."""
    producer_err = [None]
    consumer_err = [None]

    def producer():
        try:
            while True:
                data = conn.recv(block)
                if not data:
                    break
                ring.write(data)
        except Exception as e:
            producer_err[0] = e
        finally:
            ring.close_write()
            try:
                conn.close()
            except Exception:
                pass

    out = sys.stdout.buffer

    def consumer():
        try:
            while True:
                data = ring.read(block)
                if not data:
                    break
                try:
                    out.write(data)
                except BrokenPipeError:
                    log("BrokenPipe: encoder closed stdin")
                    break
        except Exception as e:
            consumer_err[0] = e
        finally:
            try:
                out.flush()
            except Exception:
                pass

    stop_stats = threading.Event()
    def stats():
        while not stop_stats.wait(30.0):
            pct = ring.fill_pct() * 100.0
            log(f"ring fill: {pct:.1f}% | "
                f"written: {ring.total_written / (1024**3):.2f} GB | "
                f"read: {ring.total_read / (1024**3):.2f} GB | "
                f"peak: {ring.peak_used / (1024**3):.2f} GB")

    t_prod = threading.Thread(target=producer, daemon=True)
    t_cons = threading.Thread(target=consumer, daemon=True)
    t_stats = threading.Thread(target=stats, daemon=True)
    t_prod.start()
    t_cons.start()
    t_stats.start()

    t_prod.join()
    t_cons.join()
    stop_stats.set()
    t_stats.join(timeout=2)

    if producer_err[0]:
        log(f"producer error: {producer_err[0]}")
    if consumer_err[0]:
        log(f"consumer error: {consumer_err[0]}")
    log(f"Done. Bytes received: {ring.total_written / (1024**3):.2f} GB | "
        f"peak ring fill: {ring.peak_used / (1024**3):.2f} GB / "
        f"{ring.size / (1024**3):.2f} GB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
