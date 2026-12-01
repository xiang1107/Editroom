# Editroom cross-platform media prototype

This command-line prototype reads a version 1 `.room` project and renders a basic SDR timeline with MLT. It leaves the project and its media unchanged. It supports video and audio cuts, source trims, track ordering, gaps, video track visibility, audio mute and solo, and audio mixing. It reports unsupported active effects such as titles, transitions, speed changes, and custom gain. It exports H.264/AAC MP4, 48 kHz stereo PCM WAV, or a PNG of an individual timeline frame.

Media resolves relative to the project first, then by its original absolute path. Copy the project and media with their relative layout intact. The prototype ignores macOS bookmarks and cached transcodes.

## Run the smoke test

Run the commands from the repository root. Use a new output directory on each run. The test generates its own project and source media, then verifies all 90 frames of a three-second export, seeks directly to four cut boundaries, and checks the codec, audio duration, and the two tones in both output formats.

### Ubuntu x64

```sh
sudo apt install python3 ffmpeg melt
python3 -B scripts/cross-platform/smoke_test.py build/cross-platform-smoke
```

### Windows x64

Open the [MSYS2 UCRT64 shell](https://www.msys2.org/) and run:

```sh
pacman -S --needed mingw-w64-ucrt-x86_64-python mingw-w64-ucrt-x86_64-mlt mingw-w64-ucrt-x86_64-ffmpeg
python -B scripts/cross-platform/smoke_test.py build/cross-platform-smoke
```

The [MSYS2 MLT package](https://packages.msys2.org/packages/mingw-w64-ucrt-x86_64-mlt) provides `melt.exe`. The smoke test also accepts explicit executable paths through `--melt`, `--ffmpeg`, and `--ffprobe`. The MLT installation needs its `avformat` module and access to the `libx264` encoder for the MP4 test. The installed dependencies are for development testing. Review the enabled Qt, MLT and FFmpeg components before bundling a release.

## Try a project

Use `python` in place of `python3` in the Windows UCRT64 shell. The examples use the generated project, and the same commands accept an existing `.room` project in the supported subset.

```sh
python3 -B scripts/cross-platform/room_probe.py build/cross-platform-smoke/basic.room
python3 -B scripts/cross-platform/room_probe.py build/cross-platform-smoke/basic.room --render build/preview.mp4
python3 -B scripts/cross-platform/room_probe.py build/cross-platform-smoke/basic.room --render build/mix.wav
python3 -B scripts/cross-platform/room_probe.py build/cross-platform-smoke/basic.room --frame 30 --render build/frame-30.png
```

`--prepare-only` on the smoke test generates the project and checks the timeline and media paths with FFmpeg only. A direct frame seek checks cut boundaries independently of sequential export. Interactive scrubbing latency and Mac round-trip compatibility still need separate tests.
