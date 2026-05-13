# AVS Virtual Bridge

GUI и pipeline-runner для двухпроходной обработки видео в AviSynth+ через виртуальный файл `bridge.yuv`. Pass 1 пишет результат Topaz Video AI в виртуальный файл, Pass 2 (AVS2-скрипт с RIFE+AiUpscale) читает его и кодирует в x264.

Doom9 thread: t=186920

## Архитектура pipeline

```
[AVS1: исходник + delogo/despot/deshake]
        |
        v  (avs2pipemod -y4mp / rawvideo)
[Topaz Video AI: ffmpeg + tvai_up]
        |
        v  (y4m)
[bridge.yuv — виртуальный файл на FUSE или SharedMem]
        |
        v  (RawSourcePlus)
[AVS2: RIFE + AiUpscale + post-processing]
        |
        v  (avs2pipemod -y4mp)
[x264 -> final.mkv]
```

## Два режима виртуального файла

**FUSE (winfspy)** — кросс-совместимый, файл `T:\bridge.yuv` виден как обычный файл.
**Shared Memory** — Windows named shared memory, ~3× быстрее FUSE (9.3 vs 3.4 fps на 4K), требует `SharedMemSource.dll` в AVS2.

## Remote encode (с версии 2025)

Pass 2 может стримить y4m по TCP на другой PC, где запущен x264. Освобождает локальный CPU/диск, использует прямой 2.5GbE/10GbE кабель между машинами.

### Архитектура remote режима

```
[PC2: avs2pipemod -y4mp AVS2]
        |
        v  (Python producer thread, 4MB blocks)
[in-process queue 256 MB]
        |
        v  (Python consumer thread, sendall)
[TCP socket: SO_SNDBUF=32MB, TCP_NODELAY=1, SO_KEEPALIVE]
        |
        v  ~180-200 MB/s sustained
[PC3: recv_to_stdout.py]
        |
        v  (Python receiver, 4MB blocks)
[RAM queue 256 MB] ИЛИ [disk-backed ring buffer N GB]
        |
        v
[x264 stdin -> UNC \\PC2\share\file.mkv]
```

### Расшивка зависимости от freeze x264 — disk-backed ring buffer

Когда x264 на приёмной стороне периодически замораживается (lookahead refill, VRM/PL1 throttle, AV scan), TCP уходит в zero-window state. Некоторое сетевое middleware (firewall, AV, driver) интерпретирует длинный zero-window как dead connection и присылает RST. Pipeline падает.

Решение: на приёмнике опциональный disk-backed ring buffer на SSD.

```
[TCP recv] -> [ring file 8 GB на NVMe] -> [x264 stdin]
```

Producer (TCP) и consumer (x264) полностью развязаны. TCP вычерпывается всегда на полной скорости. x264 читает из кольца независимо. zero-window state не возникает пока кольцо не полностью заполнено.

Включается флагом `--disk-buffer <path> --disk-buffer-gb 8` к `recv_to_stdout.py`. В GUI — галка в диалоге «Bat для PC-приёмника».

### TCP keepalive

Оба конца ставят `SO_KEEPALIVE` с агрессивным timing на Windows:
- idle=30s
- interval=5s
- probes=10 (Windows default)

Probes сбрасывают idle-таймеры middleware и не дают им прибивать соединение во время длительных zero-window state.

## Файлы

- `bridge_gui.py` — Tkinter GUI с 5 панелями (Source/AVS1, Topaz, AVS2, x264, Remote)
- `topaz_bridge.py` — runner, поднимает виртуальный файл, два Pass'а
- `recv_to_stdout.py` — TCP-receiver для PC3 (буферизованный, опционально disk-backed)

## Установка

### PC2 (sender)

1. AviSynth+ 64-bit, плагины RIFE / AiUpscale / RawSourcePlus / SharedMemSource (опц.)
2. Topaz Video AI с CLI ffmpeg
3. avs2pipemod64
4. Python 3.x + winfspy (для FUSE) / pywin32 (для SharedMem)
5. x264 (если кодирование локально) или сетевое соединение к PC3
6. `bridge_gui.py` + `topaz_bridge.py`

### PC3 (receiver, опционально)

1. Python 3.x
2. x264 для целевого разрешения/глубины (10-bit для high10 profile)
3. `recv_to_stdout.py`
4. SMB share с PC2 для записи выходного .mkv через UNC

### Сетевая конфигурация

Прямой кабель PC2↔PC3 на отдельной подсети (например 10.0.0.0/24). Без default gateway на этом интерфейсе с обеих сторон. Сетевой профиль — Private.

## Workflow

1. Drag-and-drop `01.avs` (или .mkv/.mp4) в окно GUI. Размеры, fps, число кадров определятся через ffprobe.
2. Настроить Topaz: модель, w/h (с пересчётом для DVD/PAL/NTSC), instances, GPU.
3. Указать AVS2-скрипт.
4. Codec: CRF, preset, profile.
5. Опционально: Remote encode → Bat для PC-приёмника → сохранить → скопировать на PC3 → запустить.
6. На PC2 — «Запустить».

## Известные проблемы и решения

- **Topaz ffmpeg может зависнуть** на длинных сессиях >100k кадров с `instances=2`. Workaround: `instances=1` или сменить модель.
- **CPU throttling (PL1/VRM)** на receiver-стороне может вызывать pulse-картину скорости. Решение: HWiNFO64 → Performance Limit Reasons → выяснить причину; настроить BIOS или power plan.
- **Intel hybrid CPU scheduler** может скидывать x264 на E-cores при не-foreground окне. Workaround: на receiver-стороне в Process Lasso или через `wmic ... setpriority "above normal"` поднять приоритет x264.
