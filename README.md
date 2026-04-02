# avs-virtual-bridge

**Pipe external tools into AviSynth without intermediate files.**

A Python-based virtual file bridge using WinFsp (FUSE for Windows) that eliminates intermediate files when an external tool (Topaz Video AI, VapourSynth, ffmpeg filters, etc.) sits in the middle of an AviSynth processing chain.

## The Problem

AviSynth source filters require seekable files. You can't pipe into AviSynth. This forces massive intermediate files (FFV1, UT Video) whenever an external tool breaks the AviSynth chain.

## The Solution

A virtual raw YUV file on a FUSE-mounted drive. When AviSynth reads a frame that hasn't arrived yet from the external tool, the read **blocks** until the frame is available. Zero intermediate files, zero black frames.

```
AVS1 (preprocessing)
  → avs2pipemod → External tool (y4m stdout)
    → Python y4m parser → FrameBuffer (RAM)
      → WinFsp FUSE virtual file: T:\bridge.yuv
        → AVS2: RawSourcePlus("T:\bridge.yuv", w, h, "I420")
          → RIFE → AiUpscale → avs2pipemod → x264
```

## Requirements

- Windows 10/11
- [WinFsp](https://winfsp.dev/rel/) (free FUSE driver)
- Python 3.10+ with `fusepy`: `pip install fusepy`
- [RawSourcePlus](https://github.com/chikuzen/RawSource_2.6x/releases) for AviSynth+

## Usage

```bat
python topaz_bridge.py ^
    --avs1 "D:\vto\01.avs" ^
    --avs2 "D:\vto\01_pass2.avs" ^
    --output "D:\vto\01_final.mkv" ^
    --width 1440 --height 1152 --frames 75000
```

In AVS2, use:
```avs
RawSourcePlus("T:\bridge.yuv", 1440, 1152, "I420")
```

## How It Works

1. Pass 1 starts: avs2pipemod pipes AVS1 output to Topaz ffmpeg
2. Topaz outputs y4m to stdout → Python parses frames into a RAM buffer
3. WinFsp mounts a virtual drive (T:) with a single file `bridge.yuv`
4. Pass 2 starts: AVS2 opens `T:\bridge.yuv` via RawSourcePlus
5. When AVS2 reads frame N — if available, returns instantly; if not, **blocks until it arrives**
6. Old frames are evicted from RAM (sliding window of ~50 frames, ~125 MB)

## Test Results

Source: 640×480, 500 frames → Topaz gcg-5 2x → RIFE 25→50fps → AiUpscale 2x → 2560×1920

- Topaz: 5.0 fps | RIFE+AiUpscale+x264: 5.6 fps
- Total: 3 min 18 sec
- Disk usage for intermediate: **0 bytes**

## Beyond Topaz

Works with any tool that outputs raw video or y4m to stdout:
- VapourSynth (vspipe output back into AviSynth)
- External AI denoisers/upscalers
- ffmpeg filter chains
- Any case where you currently write an intermediate file to get back into AviSynth

## License

MIT
