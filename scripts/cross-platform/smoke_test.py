"""Generate a portable .room fixture and check its MP4 and WAV exports."""

import argparse
import json
import math
import struct
import subprocess
import sys
import wave
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from room_probe import find_tool


WIDTH, HEIGHT, FPS = 160, 90, 30
SAMPLE_RATE = 48000
PROBE = Path(__file__).with_name("room_probe.py")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def uid(name):
    return str(uuid5(NAMESPACE_URL, f"editroom-cross-platform/{name}")).upper()


def ffmpeg(tool, *arguments):
    return subprocess.check_output([tool, "-hide_banner", "-loglevel", "error", *arguments])


def make_fixture(directory, tool):
    directory.mkdir(parents=True)
    media = directory / "media & clips"
    media.mkdir()
    assets = []

    def add(name, kind, duration, source, *options):
        local = media / name
        ffmpeg(tool, "-f", "lavfi", "-i", source, *options, str(local))
        assets.append(dict(id=uid(name), path=f"/Users/fixture/Unmoved/Originals/{name}",
                           relativePath=local.relative_to(directory).as_posix(),
                           playablePath=f"/Users/fixture/StaleCache/{name}",
                           name=name, kind=kind, duration=duration, hasAudio=kind == "audio",
                           width=WIDTH if kind == "video" else 0,
                           height=HEIGHT if kind == "video" else 0, fps=FPS if kind == "video" else 0))
        return uid(name)

    video_options = ("-c:v", "mpeg4", "-q:v", "2", "-pix_fmt", "yuv420p")
    red = add("red.mp4", "video", 2, "color=red:s=160x90:r=30:d=2", *video_options)
    blue = add("green then blue.mp4", "video", 1.5, "color=blue:s=160x90:r=30:d=1.5",
               "-vf", "drawbox=color=green:t=fill:enable=lt(t\\,0.5)", *video_options)
    tone_a = add("low.wav", "audio", 2, "sine=frequency=440:sample_rate=48000:duration=2")
    tone_b = add("high.wav", "audio", 2, "sine=frequency=880:sample_rate=48000:duration=2")

    def track(name, kind):
        return dict(id=uid(name), kind=kind, hidden=False, muted=False, gainDB=0,
                    solo=False, locked=False, duckDB=-12)

    def clip(name, owner, kind, asset, start, duration, source=0):
        return dict(id=uid(name), trackID=uid(owner), kind=kind, assetID=asset,
                    start=start, duration=duration, sourceStart=source, speed=1,
                    fadeIn=0, fadeOut=0, gainDB=0, color=dict(r=0.16, g=0.16, b=0.2, a=1),
                    text=dict(string="Text", fontName="Helvetica", bold=True, size=110,
                              color=dict(r=1, g=1, b=1, a=1), x=0.5, y=0.5))

    project = dict(width=WIDTH, height=HEIGHT, fps=FPS, settingsLocked=False, assets=assets,
                   videoTracks=[track("V1", "video"), track("V2", "video")],
                   audioTracks=[track("A1", "audio"), track("A2", "audio")],
                   clips=[clip("red", "V1", "video", red, 0.5, 2),
                          clip("blue", "V2", "video", blue, 1, 1, 0.5),
                          clip("first tone", "A1", "audio", tone_a, 0.5, 1.5),
                          clip("second tone", "A2", "audio", tone_b, 1, 2)])
    room = directory / "basic.room"
    room.write_text(json.dumps(dict(version=1, project=project), indent=2) + "\n", encoding="utf-8")
    return room


def verify_pixel(index, pixel):
    red, green, blue = pixel
    if 30 <= index < 60:
        correct = blue > 180 and red < 45 and green < 45
    elif 15 <= index < 75:
        correct = red > 180 and green < 45 and blue < 45
    else:
        correct = max(red, green, blue) < 30
    require(correct, f"Unexpected color at frame {index}: {(red, green, blue)}")


def verify_video(ffmpeg_tool, ffprobe_tool, output):
    details = json.loads(subprocess.check_output(
        [ffprobe_tool, "-v", "error", "-show_streams", "-of", "json", str(output)]))
    streams = {stream["codec_type"]: stream for stream in details["streams"]}
    video = streams["video"]
    require(video["codec_name"] == "h264" and streams["audio"]["codec_name"] == "aac",
            "Expected H.264 video and AAC audio")
    require((video["width"], video["height"]) == (WIDTH, HEIGHT), "Unexpected video size")
    require(video["avg_frame_rate"] == "30/1", "Unexpected video frame rate")
    pixels = ffmpeg(ffmpeg_tool, "-i", str(output), "-vf", "scale=1:1",
                    "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-")
    require(len(pixels) == 90 * 3, f"Expected 90 video frames, found {len(pixels) // 3}")
    for index in range(90):
        verify_pixel(index, pixels[index * 3:index * 3 + 3])


def verify_audio(tool, output):
    if output.suffix == ".wav":
        with wave.open(str(output), "rb") as wav:
            require((wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes())
                    == (2, 2, SAMPLE_RATE, 3 * SAMPLE_RATE), "Unexpected WAV format or duration")
    raw = ffmpeg(tool, "-i", str(output), "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
                 "-f", "s16le", "-")
    samples = [sample for sample, in struct.iter_unpack("<h", raw)]
    require(abs(len(samples) - 3 * SAMPLE_RATE) <= 1024, f"Unexpected audio duration in {output.name}")
    for start, expected in ((0.10, (False, False)), (0.40, (False, False)),
                            (0.50, (True, False)), (0.90, (True, False)), (1.05, (True, True)),
                            (1.85, (True, True)), (2.05, (False, True)), (2.80, (False, True))):
        begin = round(start * SAMPLE_RATE)
        window = samples[begin:begin + SAMPLE_RATE // 10]
        for frequency, present in zip((440, 880), expected):
            phase = 2 * math.pi * frequency / SAMPLE_RATE
            real = sum(sample * math.cos(index * phase) for index, sample in enumerate(window))
            imag = sum(sample * math.sin(index * phase) for index, sample in enumerate(window))
            amplitude = 2 * math.hypot(real, imag) / len(window)
            require(amplitude > 500 if present else amplitude < 100,
                    f"{output.name} at {start}s: unexpected {frequency} Hz amplitude {amplitude:.0f}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="A new directory for the fixture and exports")
    parser.add_argument("--prepare-only", action="store_true", help="Generate and inspect without MLT")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--melt", default="melt")
    args = parser.parse_args()
    try:
        tool = find_tool(args.ffmpeg)
        if not args.prepare_only:
            probe = find_tool(args.ffprobe)
            melt = find_tool(args.melt)
        room = make_fixture(args.directory.resolve(), tool)
        invocation = [sys.executable, str(PROBE), str(room)]
        timeline = json.loads(subprocess.check_output(invocation, encoding="utf-8"))
        require(timeline["frames"] == 90, "Expected a 90-frame timeline")
        require([track["kind"] for track in timeline["tracks"]] == ["audio", "audio", "video", "video"],
                "Unexpected timeline track order")
        require(timeline["tracks"][3]["clips"][0]["source"] == 15, "Unexpected source trim")
        for track in timeline["tracks"]:
            for clip in track["clips"]:
                require(Path(clip["path"]).parent == room.parent / "media & clips", "Wrong media link")
        print(f"PASS: project parsing, source trim and relative media links ({room})", flush=True)
        if not args.prepare_only:
            mp4, wav = room.with_suffix(".mp4"), room.with_suffix(".wav")
            for output in (mp4, wav):
                subprocess.run([*invocation, "--render", str(output), "--melt", melt], check=True)
            verify_video(tool, probe, mp4)
            verify_audio(tool, mp4)
            verify_audio(tool, wav)
            print("PASS: all 90 video frames, H.264/AAC output, WAV duration and audio mixing/sync")
            for index in (29, 30, 60, 75):
                still = room.with_name(f"frame-{index}.png")
                subprocess.run([*invocation, "--render", str(still), "--frame", str(index),
                                "--melt", melt], check=True)
                pixel = ffmpeg(tool, "-i", str(still), "-vf", "scale=1:1",
                               "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-")
                verify_pixel(index, pixel)
            print("PASS: direct frame seeks at four cut boundaries")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
