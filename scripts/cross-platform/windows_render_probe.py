"""Diagnose which stage of native packaged MLT can render a short clip."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import subprocess
import sys

from room_probe import load_timeline, mlt_environment, write_mlt
from smoke_test import make_fixture

bin_dir = Path(sys.argv[1])
work = Path(sys.argv[2])
melt = str(bin_dir / "melt.exe")
room = make_fixture(work / "render fixture", str(bin_dir / "ffmpeg.exe"))
timeline = load_timeline(room)
print("Using", subprocess.check_output([melt, "--version"], text=True, timeout=15), flush=True)


def sample(job):
    name, platform, clock, producer, kind = job
    case = work / name
    case.mkdir()
    write_mlt(timeline, case / "timeline.mlt")
    environment = dict(mlt_environment(melt) or os.environ, QT_QPA_PLATFORM=platform)
    position = "44" if producer == "timeline.mlt" else "0"
    output = "result." + kind
    encoder = (["f=image2", "vcodec=png", "an=1", "update=1"] if kind == "png"
               else ["f=mp4", "vcodec=libx264", "pix_fmt=yuv420p", "acodec=aac"])
    params = [melt, "-loglevel", "debug", "-silent", producer, "in=" + position, "out=" + position,
              "-consumer", "avformat:" + output, "real_time=" + clock, "frequency=48000", "channels=2", *encoder]
    try:
        result = subprocess.run(params, cwd=case, env=environment, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=35)
        status = result.returncode
        log = result.stdout
    except subprocess.TimeoutExpired as error:
        status = "timed out"
        log = error.output or b""
    if (case / output).exists():
        detail = f"file size {(case / output).stat().st_size}"
    else:
        detail = "no file"
    return f"{name}: {status}, {detail}\n{log.decode(errors='replace')[-4000:]}"


with ThreadPoolExecutor(max_workers=3) as workers:
    cases = [
        ("xml-offscreen", "offscreen", "-1", "timeline.mlt", "png"),
        ("xml-native", "windows", "-1", "timeline.mlt", "png"),
        ("xml-synchronous", "offscreen", "0", "timeline.mlt", "png"),
        ("color-offscreen", "offscreen", "-1", "color:red", "png"),
        ("xml-mp4", "offscreen", "-1", "timeline.mlt", "mp4"),
    ]
    results_by_case = list(workers.map(sample, cases))
    for results in results_by_case:
        print(results, flush=True)
    if not results_by_case[0].startswith("xml-offscreen: 0, file size "):
        sys.exit("The packaged MLT renderer did not produce the project preview")
