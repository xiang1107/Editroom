"""Read and render a basic Editroom timeline with MLT's melt command."""

import argparse
import json
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET


def resolve_media(asset, folder):
    relative = asset.get("relativePath")
    if relative and not Path(relative).is_absolute() and not PureWindowsPath(relative).anchor:
        candidate = folder / relative
        if candidate.is_file():
            return candidate.resolve()
    original = Path(asset["path"])
    if original.is_absolute() and original.is_file():
        return original.resolve()
    raise ValueError(f"Missing media: {asset['path']} (relative path: {relative!r})")


def frame(seconds, fps):
    time = Fraction(str(seconds))
    if time < 0:
        raise ValueError(f"Negative timeline or source time: {seconds}")
    return int(time * fps + Fraction(1, 2))


def validate_clip(clip, kind):
    if clip["kind"] != kind:
        raise ValueError(f"Unsupported clip kind on {kind} track: {clip['kind']}")
    defaults = dict.fromkeys(("grade", "transform", "transitionIn", "reversedFrom", "ramp",
                              "mask", "greenScreen", "dropShadow", "hueSaturation", "levels",
                              "voiceIsolation"))
    defaults.update(freeze=False, reversed=False, speed=1, fadeIn=0, fadeOut=0, gainDB=0)
    for key, default in defaults.items():
        value = clip.get(key)
        if value is not None and value != default:
            raise ValueError(f"Clip {clip['id']} uses unsupported feature: {key}")


def load_timeline(room):
    with room.open(encoding="utf-8-sig") as document:
        saved = json.load(document)
    if saved["version"] != 1:
        raise ValueError(f"Unsupported .room version: {saved['version']}")
    project = saved["project"]
    if project.get("hdr") or project.get("captions") is not None:
        raise ValueError("The prototype supports SDR timelines without captions")
    fps = Fraction(str(project["fps"])).limit_denominator(1001)
    width, height = project["width"], project["height"]
    if fps <= 0 or any(type(size) is not int or size <= 0 or size % 2 for size in (width, height)):
        raise ValueError("Expected a positive frame rate and even, positive dimensions")
    assets = {asset["id"].lower(): asset for asset in project["assets"]}
    tracks = {}
    solo = any(track.get("solo") for track in project["audioTracks"])
    for kind, entries in (("audio", project["audioTracks"]), ("video", project["videoTracks"])):
        for number, track in enumerate(entries, 1):
            if kind == "audio":
                enabled = not track.get("muted") and (not solo or track.get("solo"))
            else:
                enabled = not track.get("hidden")
            tracks[track["id"].lower()] = (kind, number, enabled, track, [])

    length = 0
    for clip in project["clips"]:
        kind, _, enabled, track, entries = tracks[clip["trackID"].lower()]
        start_time = Fraction(str(clip["start"]))
        start = frame(start_time, fps)
        end = frame(start_time + Fraction(str(clip["duration"])), fps)
        if end <= start:
            raise ValueError(f"Clip {clip['id']} occupies fewer than one frame")
        length = max(length, end)
        if not enabled:
            continue
        validate_clip(clip, kind)
        if kind == "audio" and (track.get("gainDB", 0) or track.get("duckUnder")):
            raise ValueError(f"Audio track {track['id']} uses gain or ducking")
        asset = assets[(clip.get("assetID") or "").lower()]
        source = frame(clip["sourceStart"], fps)
        if source + end - start > frame(asset["duration"], fps):
            raise ValueError(f"Clip {clip['id']} extends past its source")
        entries.append(dict(start=start, end=end, source=source,
                            path=resolve_media(asset, room.parent).as_posix()))

    active_tracks = []
    for kind, number, _, track, entries in tracks.values():
        if not entries:
            continue
        entries.sort(key=lambda entry: entry["start"])
        if any(a["end"] > b["start"] for a, b in zip(entries, entries[1:])):
            raise ValueError(f"Overlapping clips on track {track['id']}")
        active_tracks.append(dict(kind=kind, number=number, clips=entries))
    if not active_tracks:
        raise ValueError("The timeline has no enabled video or audio clips")
    return dict(width=width, height=height, fps=str(fps), frames=length, tracks=active_tracks)


def properties(element, **values):
    for name, value in values.items():
        ET.SubElement(element, "property", name=name).text = str(value)


def write_mlt(timeline, destination):
    width, height = timeline["width"], timeline["height"]
    fps, length = Fraction(timeline["fps"]), timeline["frames"]
    aspect = Fraction(width, height)
    root = ET.Element("mlt", producer="timeline")
    ET.SubElement(root, "profile", width=str(width), height=str(height), progressive="1",
                  frame_rate_num=str(fps.numerator), frame_rate_den=str(fps.denominator),
                  sample_aspect_num="1", sample_aspect_den="1", colorspace="709",
                  display_aspect_num=str(aspect.numerator), display_aspect_den=str(aspect.denominator))
    duration = {"in": "0", "out": str(length - 1)}
    background = ET.SubElement(root, "producer", id="black", **duration)
    properties(background, mlt_service="color", resource="black", length=length, eof="pause")
    playlist = ET.SubElement(root, "playlist", id="background")
    ET.SubElement(playlist, "entry", producer="black", **duration)

    for number, track in enumerate(timeline["tracks"], 1):
        for index, clip in enumerate(track["clips"]):
            chain = ET.SubElement(root, "chain", id=f"source{number}_{index}")
            properties(chain, mlt_service="avformat", resource=clip["path"])
        playlist = ET.SubElement(root, "playlist", id=f"track{number}")
        position = 0
        for index, clip in enumerate(track["clips"]):
            if clip["start"] > position:
                ET.SubElement(playlist, "blank", length=str(clip["start"] - position))
            last = clip["source"] + clip["end"] - clip["start"] - 1
            ET.SubElement(playlist, "entry", producer=f"source{number}_{index}",
                          **{"in": str(clip["source"]), "out": str(last)})
            position = clip["end"]

    tractor = ET.SubElement(root, "tractor", id="timeline", **duration)
    ET.SubElement(tractor, "track", producer="background")
    for number, track in enumerate(timeline["tracks"], 1):
        hide = "video" if track["kind"] == "audio" else "audio"
        ET.SubElement(tractor, "track", producer=f"track{number}", hide=hide)
    for number, track in enumerate(timeline["tracks"], 1):
        if track["kind"] == "audio":
            transition = ET.SubElement(tractor, "transition", **duration)
            properties(transition, mlt_service="mix", a_track=0, b_track=number, always_active=1, sum=1)
    ET.ElementTree(root).write(destination, encoding="utf-8", xml_declaration=True)


def find_tool(name):
    tool = shutil.which(name)
    if not tool:
        raise ValueError(f"Tool not found: {name}. Add it to PATH or specify its executable path.")
    return str(Path(tool).resolve())


def render(timeline, output, melt="melt", seek_frame=None):
    output = output.resolve()
    if seek_frame is not None:
        if not 0 <= seek_frame < timeline["frames"] or output.suffix.lower() != ".png":
            raise ValueError("--frame requires a frame on the timeline and a .png output")
        encoding = ["f=image2", "vcodec=png", "an=1", "update=1"]
    elif output.suffix.lower() == ".mp4":
        encoding = ["f=mp4", "vcodec=libx264", "pix_fmt=yuv420p", "acodec=aac"]
    elif output.suffix.lower() == ".wav":
        encoding = ["f=wav", "vn=1", "acodec=pcm_s16le"]
    else:
        raise ValueError("Output must use the .mp4 or .wav extension")
    if output.exists():
        raise ValueError(f"Output already exists: {output}")
    melt = find_tool(melt)
    with TemporaryDirectory(prefix="editroom-", dir=output.parent) as working:
        xml = Path(working) / "timeline.mlt"
        result = Path(working) / ("render" + output.suffix.lower())
        write_mlt(timeline, xml)
        position = [] if seek_frame is None else [f"in={seek_frame}", f"out={seek_frame}"]
        command = [melt, "-silent", xml.name, *position, "-consumer", f"avformat:{result.name}",
                   "real_time=-1", "frequency=48000", "channels=2", *encoding]
        subprocess.run(command, cwd=working, check=True)
        if not result.is_file() or result.stat().st_size == 0:
            raise ValueError("MLT did not produce an output file")
        # Publish the completed file without replacing an existing export.
        if sys.platform == "win32":
            result.rename(output)
        else:
            output.hardlink_to(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("room", type=Path)
    parser.add_argument("--render", type=Path, help="Export MP4, WAV, or a single PNG with MLT")
    parser.add_argument("--frame", type=int, help="Export this zero-based timeline frame as PNG")
    parser.add_argument("--melt", default="melt", help="Path to the MLT executable")
    args = parser.parse_args()
    if args.frame is not None and args.render is None:
        parser.error("--frame requires --render")
    try:
        timeline = load_timeline(args.room.resolve())
        if args.render:
            render(timeline, args.render, args.melt, args.frame)
            print(args.render)
        else:
            print(json.dumps(timeline, indent=2))
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
