# CHANGELOG

## [Unreleased] — Remote encode + Disk-backed ring buffer

### Added

- **Remote encode mode**: Pass 2 streams y4m over TCP to a receiver PC running x264.
  - Sender: Python producer/consumer thread pair in `run_pass2_to_tcp()`. Read 4 MB blocks from avs2pipemod stdout into a 256 MB in-process queue, sendall() from another thread. Decoupling avoids the syscall-per-frame stalls of `avs2pipemod | ncat`.
  - Socket options: SO_SNDBUF=32 MB, TCP_NODELAY=1, SO_KEEPALIVE (Windows: SIO_KEEPALIVE_VALS idle=30s/interval=5s).
  - Sender retries connect every 3s for up to 5 min while waiting for the receiver bat to start.
  - `--remote` / `--remote-host` / `--remote-port` flags in topaz_bridge.py.

- **`recv_to_stdout.py`**: new TCP receiver for the receiving PC. Buffered receive into stdout (= x264 stdin). Two modes:
  - **RAM mode** (default): in-process queue of 4 MB blocks (256 MB total).
  - **DISK mode** (`--disk-buffer <path> --disk-buffer-gb N`): pre-allocated ring file on SSD. Fully decouples TCP receive from x264 read speed; pipeline tolerates multi-second x264 freezes (lookahead refill, VRM throttle, AV scan) without TCP zero-window state and middleware-induced RSTs.
  - Default `--bind 10.0.0.2` (direct cable only) instead of `0.0.0.0` for security.
  - SO_RCVBUF=32 MB, SO_KEEPALIVE matching the sender.

- **GUI Panel 5: Remote encode** with checkbox to enable, host/port fields, and a "Bat для PC-приёмника" dialog that:
  - Auto-detects local→UNC mapping via `net share` (cp866 fallback chain for ru-Windows).
  - Generates a .bat file in cp866 (no BOM) with `python recv_to_stdout.py PORT | x264 ...` invocation.
  - Optional disk-buffer fields (path + size GB) for the receiver.
  - Validation: x264 not required on the sender when remote mode is active.

### Changed

- `_build_cmd` in bridge_gui.py now appends `--remote --remote-host --remote-port` when remote mode is enabled.
- `_validate` no longer requires local x264.exe when remote mode is on.
- Default `--bind` in recv_to_stdout.py changed from `0.0.0.0` to `10.0.0.2`.

### Fixed

- **DVD-mode drag-and-drop**: when DVD checkbox is set and a new source is dropped, topaz_w/topaz_h are now recomputed via `_on_dvd_toggle()` automatically. Previously you had to toggle the DVD checkbox manually after every new source drop.

### Notes

- TCP throughput on direct 2.5GbE cable: ~180-200 MB/s sustained.
- With disk-backed ring buffer on NVMe, ring file pre-allocation takes a few seconds; file is removed automatically on exit.
- For long-form 4K content, ring buffer size should NOT match film duration — buffer compensates for x264 freeze episodes, not for average speed mismatch. If x264 is fundamentally slower than Pass 2 output, backpressure will slow Topaz to x264's pace; this is normal.
