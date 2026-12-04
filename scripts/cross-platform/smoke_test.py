"""Generate a portable .room fixture and check its MP4 and WAV exports."""

import argparse
import json
from base64 import b64decode
from fractions import Fraction
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import math
import struct
import subprocess
import sys
from threading import Thread
import wave
from pathlib import Path
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5
from xml.etree import ElementTree as ET

from room_probe import (download_media_copy, find_tool, index_library_transcripts, index_project_scenes,
                        load_timeline, render, search_project_transcripts, source_transcript, whisper_transcript)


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
    project["audioTracks"][1]["locked"] = True
    project["clips"][1]["linkID"] = project["clips"][2]["linkID"] = uid("linked")
    project["clips"][1]["extraMetadata"] = {"values": [1, "keep"]}
    project["extraMetadata"] = {"text": "keep"}
    project["folders"] = [dict(id=uid("media folder"), path="/Users/fixture/Unmoved/Originals",
                               relativePath=media.name)]
    project["hiddenMedia"] = ["/Users/fixture/Unmoved/Originals/excluded.mp4"]
    room = directory / "basic.room"
    room.write_text(json.dumps(dict(version=1, project=project), indent=2) + "\n", encoding="utf-8")
    return room


def verify_music_beats(room, tool, melt):
    directory = room.parent
    saved = json.loads(room.read_text(encoding="utf-8"))
    project = saved["project"]
    music = directory / "accented rhythm.wav"
    rate = 11025
    samples = bytearray(rate * 9 * 2)
    for beat in range(18):
        first = round((0.2 + beat * 0.5) * rate)
        level, frequency = (0.85, 65) if beat % 4 == 0 else (0.45, 95)
        for index in range(round(0.07 * rate)):
            elapsed = index / rate
            pulse = (math.sin(math.tau * frequency * elapsed) + 0.22 * math.sin(math.tau * 1120 * elapsed))
            value = round(26000 * level * pulse * math.exp(-65 * elapsed))
            struct.pack_into("<h", samples, (first + index) * 2, value)
    with wave.open(str(music), "wb") as recording:
        recording.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        recording.writeframes(samples)

    music_id = uid("music-beat-reference")
    project["assets"].append(dict(id=music_id, name=music.name, kind="audio", path=str(music),
                                  relativePath=music.name, duration=9, hasAudio=True))
    red, blue, audio_left, audio_right = project["clips"]
    project["audioTracks"][1]["locked"] = False
    cut, end = 53 / FPS, 77 / FPS
    red.update(start=0, duration=cut, linkID=uid("beat-left"))
    blue.update(start=cut, duration=end - cut, trackID=red["trackID"], sourceStart=0.3, linkID=uid("beat-right"))
    audio_left.update(start=0, duration=cut, trackID=audio_right["trackID"], linkID=red["linkID"])
    audio_right.update(start=cut, duration=end - cut, sourceStart=0.3, linkID=blue["linkID"])
    score = dict(audio_left, id=uid("score"), trackID=project["audioTracks"][0]["id"], assetID=music_id,
                 start=0.5, sourceStart=0.5, duration=8)
    score.pop("linkID")
    project["clips"].append(score)
    project["markers"] = [dict(id=uid("prior marker"), time=0.25, name="Existing", tint="yellow")]

    source = directory / "music beats.room"
    source.write_text(json.dumps(saved), encoding="utf-8")
    original = source.read_bytes()
    invocation = [sys.executable, str(PROBE), str(source), "--selected-clip", score["id"], "--ffmpeg", tool]
    marked = directory / "music beat markers.room"
    markers_plan = json.loads(subprocess.check_output([*invocation, "--add-beat-markers", "--save-copy",
                                                      str(marked)], encoding="utf-8"))
    misses = [index for index in range(21, 256, 15)
              if all(abs(marker["frame"] - index) > 1 for marker in markers_plan["markers"])]
    bars = [marker["frame"] for marker in markers_plan["markers"] if marker["name"] == "Bar start"]
    require(not misses and len(bars) == 4 and all(abs(a - b) <= 1 for a, b in zip(bars, range(66, 247, 60))),
            f"Detected music grid or downbeats differ from known timing: {misses}, {bars}")
    require(any(marker["name"] == "Existing" for marker in markers_plan["markers"]),
            "Music analysis removed an existing marker")
    repeated = directory / "duplicate beat markers.room"
    duplicate = subprocess.run([sys.executable, str(PROBE), str(marked), *invocation[3:],
                                "--add-beat-markers", "--save-copy", str(repeated)], capture_output=True)
    require(duplicate.returncode != 0 and not repeated.exists(), "Music analysis duplicated existing beat markers")

    aligned = directory / "music cuts aligned.room"
    edit = ["--align-cuts-to-beat", red["trackID"]]
    plan = json.loads(subprocess.check_output([*invocation, *edit, "--save-copy", str(aligned)], encoding="utf-8"))
    edited = json.loads(aligned.read_text(encoding="utf-8"))["project"]
    new_red, new_blue, new_left, new_right, new_score = edited["clips"]
    boundary = plan["focusFrame"]
    shift = (boundary - 53) / FPS
    require(abs(boundary - 51) <= 1 and new_red["duration"] == new_left["duration"]
            and round(new_blue["start"] * FPS) == boundary and new_right["start"] == new_blue["start"]
            and abs(new_blue["sourceStart"] - (0.3 + shift)) < 1e-8
            and new_right["sourceStart"] == new_blue["sourceStart"]
            and abs(new_blue["start"] + new_blue["duration"] - end) < 1e-8 and new_score == score,
            "Aligning to the beat did not roll the picture and its linked sound around fixed outer edges")
    require(source.read_bytes() == original, "Beat editing altered the source project")
    if melt is not None:
        pixel = []
        for project_file in (source, aligned):
            still = project_file.with_suffix(".png")
            subprocess.run([sys.executable, str(PROBE), str(project_file), "--melt", melt, "--frame", "52",
                            "--render", str(still)], check=True, stdout=subprocess.DEVNULL)
            pixel.append(tuple(ffmpeg(tool, "-i", str(still), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                                      "-f", "rawvideo", "-threads", "1", "-")))
        require(pixel[0][0] > 200 and pixel[1][1] > 100 and pixel[1][0] < 64,
                f"Rendered picture did not change at the moved edit: {pixel}")

    invalid = directory / "music cuts blocked.room"
    result = directory / "unexpected.music.room"
    project["audioTracks"][1]["locked"] = True
    invalid.write_text(json.dumps(saved), encoding="utf-8")
    blocked = subprocess.run([sys.executable, str(PROBE), str(invalid), *invocation[3:], *edit,
                              "--save-copy", str(result)], capture_output=True, encoding="utf-8")
    require(blocked.returncode != 0 and not result.exists(), "Align to music moved a locked linked clip")

    project["audioTracks"][1]["locked"] = False
    blue["sourceStart"] = 0
    invalid.write_text(json.dumps(saved), encoding="utf-8")
    no_handle = subprocess.run([sys.executable, str(PROBE), str(invalid), *invocation[3:], *edit,
                                "--save-copy", str(result)], capture_output=True)
    require(no_handle.returncode != 0 and not result.exists(), "Align to music extended past available source")

    retimed = directory / "music reference reversed at half speed.room"
    score.update(start=1, duration=16, speed=0.5, reversed=True)
    retimed.write_text(json.dumps(saved), encoding="utf-8")
    retimed_marked = directory / "retimed beat markers.room"
    retimed_plan = json.loads(subprocess.check_output([sys.executable, str(PROBE), str(retimed),
        *invocation[3:], "--add-beat-markers", "--save-copy", str(retimed_marked)], encoding="utf-8"))
    retimed_frames = [marker["frame"] for marker in retimed_plan["markers"] if marker["name"] != "Existing"]
    expected = [round((1 + (8.5 - (0.7 + beat * 0.5)) / 0.5) * FPS) for beat in reversed(range(16))]
    require(len(retimed_frames) == len(expected) and all(abs(a - b) <= 2 for a, b in zip(retimed_frames, expected)),
            f"Beat mapping through reverse and half-speed was incorrect: {retimed_frames}, {expected}")

    silent = directory / "silence for beat analysis.wav"
    with wave.open(str(silent), "wb") as recording:
        recording.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        recording.writeframes(bytes(len(samples)))
    project["assets"][-1].update(path=str(silent), relativePath=silent.name)
    invalid.write_text(json.dumps(saved), encoding="utf-8")
    rejected = subprocess.run([sys.executable, str(PROBE), str(invalid), *invocation[3:],
                               "--add-beat-markers", "--save-copy", str(result)], capture_output=True, encoding="utf-8")
    require(rejected.returncode != 0 and "No steady beat" in rejected.stderr and not result.exists(),
            "Music analysis generated a beat grid for silence")


def verify_local_magic(room):
    requested = []
    selected = next(clip for clip in json.loads(room.read_text(encoding="utf-8"))["project"]["clips"]
                    if clip["kind"] == "video" and clip["start"] == 0.5)

    class ModelHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            content = json.loads(payload["messages"][-1]["content"])
            requested.append((self.path, payload["model"], content, payload["format"]))
            if content["request"] == "Outside timeline":
                steps = [{"tool": "delete_clips", "clip_ids": ["c999"]}]
            else:
                timeline = content["timeline"]
                alias = next(row[0] for row in timeline["clips"] if row[-1])
                steps = [{"tool": "split_clip", "clip_id": alias, "at": timeline["playhead"]},
                         {"tool": "add_title", "text": "开场", "start": 0.5, "duration": 1}]
            message = json.dumps({"steps": steps, "message": ""})
            response = json.dumps({"message": {"content": message}, "done": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, _format, *_arguments):
            pass

    options = room.with_name("local-magic-request.json")
    before = room.read_bytes()
    generate = [sys.executable, str(PROBE), str(room), "--generate-magic-plan", str(options)]
    with HTTPServer(("127.0.0.1", 0), ModelHandler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            request = {"request": "在这里切开选中的片段，开头加标题", "model": "fixture:local",
                       "selection": selected["id"].lower(), "playhead": 1.5, "port": server.server_port}
            options.write_text(json.dumps(request), encoding="utf-8")
            output = subprocess.check_output(generate, timeout=20)
            plan = json.loads(output)
            steps = plan["steps"]
            require(steps[0]["clip_id"] == selected["id"] and steps[0]["at"] == 1.5
                    and steps[1]["text"] == "开场", "Local Magic lost the selection, playhead or title text")
            path, model, content, response_format = requested[0]
            plans = response_format["properties"]["steps"]["items"]["anyOf"]
            marker = next(item for item in plans if item["properties"]["tool"]["const"] == "add_marker")
            require(marker["required"] == ["tool", "at"] and set(marker["properties"]) == {"tool", "at"}
                    and not marker["additionalProperties"], "Ollama can attach unrelated fields to a marker step")
            require(path == "/api/chat" and model == request["model"] and content["request"] == request["request"],
                    "Local Magic did not send the request to the local model")
            require(str(room.parent) not in json.dumps(content) and content["timeline"]["duration"] == 3,
                    "Local Magic sent the media paths or lost the sequence duration")
            plan_file = room.with_name("local-magic-plan.json")
            plan_file.write_bytes(output)
            preview = json.loads(subprocess.check_output([sys.executable, str(PROBE), str(room),
                "--preview-magic-plan", str(plan_file)], timeout=20))
            require(len(preview["steps"]) == 2, "Local Magic produced a plan that cannot be reviewed")
            request["request"] = "Outside timeline"
            options.write_text(json.dumps(request), encoding="utf-8")
            rejected = subprocess.run(generate, text=True, capture_output=True, timeout=20)
            require(rejected.returncode and "outside the available timeline" in rejected.stderr,
                    "Local Magic accepted a fabricated clip ID")
        finally:
            server.shutdown()
            worker.join()
    require(room.read_bytes() == before, "Local Magic generation or preview modified the project")


def verify_magic_plan(room):
    saved = json.loads(room.read_text(encoding="utf-8"))
    original = room.read_bytes()
    clip = saved["project"]["clips"][0]
    plan = room.with_name("reviewed cut.json")
    steps = [dict(tool="split_clip", clip_id=clip["id"], at=1.5),
             dict(tool="move_clip", clip_id=clip["id"], start=0),
             dict(tool="add_marker", at=1.25),
             dict(tool="add_title", text="Checked edit plan", start=2.6, duration=0.4),
             dict(tool="set_sequence", width=320, height=180)]
    plan.write_text(json.dumps(dict(steps=steps)), encoding="utf-8")
    invocation = [sys.executable, str(PROBE), str(room)]
    preview = json.loads(subprocess.check_output([*invocation, "--preview-magic-plan", str(plan)], encoding="utf-8"))
    require([entry["tool"] for entry in preview["steps"]] == [step["tool"] for step in steps]
            and preview["beforeFrames"] == 90 and preview["afterFrames"] == 90 and room.read_bytes() == original,
            "Preview did not report the full order or altered the source project")

    destination = room.with_name("applied cut.room")
    result = json.loads(subprocess.check_output([*invocation, "--apply-magic-plan", str(plan),
                                                "--save-copy", str(destination)], encoding="utf-8"))
    product = json.loads(destination.read_text(encoding="utf-8"))["project"]
    original_piece = next(part for part in product["clips"] if part["id"] == clip["id"])
    matching = [part for part in product["clips"] if part.get("assetID") == clip["assetID"]]
    require((result["width"], result["height"], len(matching)) == (320, 180, 2)
            and original_piece["start"] == 0 and original_piece["duration"] == 1
            and any(part["start"] == 1.5 and part["sourceStart"] == 1 for part in matching)
            and any(entry["frame"] == 38 for entry in result["markers"])
            and any(part["kind"] == "text" and part["text"]["string"] == "Checked edit plan"
                    for part in product["clips"]) and room.read_bytes() == original,
            "The plan did not apply all steps to one independent project revision")

    split_plan = room.with_name("split-only plan.json")
    split_plan.write_text(json.dumps({"steps": [dict(tool="split_clip", clip_id=clip["id"], at=1.5)]}), encoding="utf-8")
    split_target = room.with_name("split plan report.room")
    report = json.loads(subprocess.check_output(
        [*invocation, "--apply-magic-plan", str(split_plan), "--save-copy", str(split_target)]))
    sides = report["editResult"]
    require(len(sides["left"]) == len(sides["right"]) == 1 and sides["left"][0]["id"] == clip["id"]
            and sides["right"][0]["id"] != clip["id"] and sides["right"][0]["start"] == 1.5,
            "Split plan did not report its committed pieces")

    plan.write_text(json.dumps(dict(steps=[*steps, dict(tool="set_sequence", width=319)])), encoding="utf-8")
    invalid = room.with_name("partially applied plan.room")
    failed = subprocess.run([*invocation, "--apply-magic-plan", str(plan), "--save-copy", str(invalid)],
                            capture_output=True, encoding="utf-8")
    require(failed.returncode != 0 and "step 6" in failed.stderr and not invalid.exists()
            and room.read_bytes() == original, "A late plan error published partial edits")

    clips = saved["project"]["clips"]
    linked = next(item for item in clips if item.get("linkID"))
    linked_ids = {item["id"] for item in clips if item.get("linkID") == linked["linkID"]}
    expected = linked_ids | {clip["id"]}
    picked = [clip["id"], linked["id"], *sorted(linked_ids)]
    plan.write_text(json.dumps({"steps": [{"tool": "delete_clips", "clip_ids": picked, "ripple": True}]}),
                    encoding="utf-8")
    deleted = room.with_name("batch delete plan.room")
    result = json.loads(subprocess.check_output(
        [*invocation, "--apply-magic-plan", str(plan), "--save-copy", str(deleted)], encoding="utf-8"))
    remaining = json.loads(deleted.read_text(encoding="utf-8"))["project"]["clips"]
    require(result["editResult"]["count"] == len(expected)
            and set(result["editResult"]["deleted_ids"]) == expected
            and remaining == [item for item in clips if item["id"] not in expected]
            and room.read_bytes() == original,
            "Batch delete did not remove each linked clip once or changed a locked clip")

    plan.write_text(json.dumps({"steps": [{"tool": "trim_clip", "clip_id": linked["id"],
                                          "start": 0.8, "end": 1.7}]}), encoding="utf-8")
    trimmed = room.with_name("linked trim plan.room")
    result = json.loads(subprocess.check_output(
        [*invocation, "--apply-magic-plan", str(plan), "--save-copy", str(trimmed)], encoding="utf-8"))
    pair = result["editResult"]["clips"]
    require({item["id"] for item in pair} == linked_ids
            and all(item["start"] == 0.8 and item["duration"] == 0.9 and item["sourceStart"] == 0.3
                    for item in pair)
            and room.read_bytes() == original,
            "The edit plan did not extend the video in-point and make the linked audio share both boundaries")


def verify_background_scene_index(room):
    seen = set()

    class FixtureMatcher:
        def image_vectors(self, source, image, _duration, _ffmpeg, _cache, _active):
            require(source.is_file() and not image, "Scene indexing received the wrong media")
            created = source not in seen
            seen.add(source)
            return (), (), created

    before = room.read_bytes()
    active = room.with_name("scene-index-active")
    active.touch()
    with patch("room_probe.SceneMatcher", return_value=FixtureMatcher()) as model:
        first = index_project_scenes(room, room.parent, sys.executable, active)
        require(first["indexed"] == 2 and first["created"] == 2 and not first["failed"],
                "Scene indexing did not prepare the two video sources")
        again = index_project_scenes(room, room.parent, sys.executable, active)
        require(again["indexed"] == 2 and not again["created"], "Scene indexing recreated cached samples")
        active.unlink()
        stopped = index_project_scenes(room, room.parent, sys.executable, active)
        require(not stopped["indexed"] and model.call_count == 2, "A stopped scene job loaded the model")
    require(room.read_bytes() == before, "Background scene indexing modified the project")


def verify_transcript_index(room):
    source = room.parent / "media & clips" / "low.wav"
    voice = room.with_name("indexed voice.wav")
    voice.write_bytes(source.read_bytes())
    saved = json.loads(room.read_text(encoding="utf-8"))
    asset = next(item for item in saved["project"]["assets"] if Path(item["path"]).name == source.name)
    asset.update(path=str(voice), relativePath=voice.name)
    saved["project"]["assets"] = [asset]
    project = room.with_name("speech-index.room")
    project.write_text(json.dumps(saved), encoding="utf-8")
    before = project.read_bytes()
    cache = room.with_name("speech-index")
    model = room.with_name("test-whisper.bin")
    model.write_bytes(b"fixture")
    transcript = {"language": "en", "words": [{"text": "indexed phrase", "start": 0.75, "end": 1.25}]}

    with patch("room_probe.recognize_transcript", return_value=transcript) as recognize:
        result = index_library_transcripts(project, cache, model, sys.executable, "en", "unused")
        require(result["created"] == 1 and result["indexed"] == 1 and not result["failed"],
                "The audio source was not indexed")
        reused = index_library_transcripts(project, cache, model, sys.executable, "en", "unused")
        require(reused["created"] == 0 and recognize.call_count == 1, "An unchanged source was indexed twice")
        disabled = index_library_transcripts(project, cache, model, sys.executable, "fr", "unused",
                                             room.with_name("missing-active-file"))
        require(disabled["created"] == 0 and recognize.call_count == 1, "A stopped job started recognition")
    located = search_project_transcripts(project, "indexed phrase", cache, model, "en")
    require(located["indexed"] == 1 and len(located["matches"]) == 1 and located["matches"][0]["frame"] is not None,
            "The background cache did not locate its words on the timeline")
    require(search_project_transcripts(project, "indexed phrase", cache, model, "fr")["indexed"] == 0,
            "Transcripts from another language were reused")
    voice.write_bytes(voice.read_bytes() + b"changed")
    require(search_project_transcripts(project, "indexed phrase", cache, model, "en")["indexed"] == 0,
            "Changed media reused a stale transcript")
    require(project.read_bytes() == before, "Background transcription modified the project")


def verify_transcript_search(room):
    saved = json.loads(room.read_text(encoding="utf-8"))
    project = saved["project"]
    first, second = project["clips"][2:]
    audio, alternate = project["assets"][2:]
    audio["transcript"] = dict(language="fr", words=[
        dict(text="Café", start=0.55, end=0.65),
        dict(text="time!", start=0.66, end=0.82),
        dict(text="café", start=1.75, end=1.85),
        dict(text="time?", start=1.86, end=1.99),
    ])
    first.update(sourceStart=0.25, duration=1)
    alternate["transcript"] = dict(language="zh", words=[dict(text="开始动作", start=0.75, end=0.85)])
    second.update(start=1, sourceStart=0.75, duration=1, speed=0.5, reversed=True)
    project["assets"].append(dict(audio, id=uid("unused transcript"), name="Unplaced audio"))

    source = room.with_name("transcripts for phrase search.room")
    source.write_text(json.dumps(saved), encoding="utf-8")
    prior = source.read_bytes()
    invocation = [sys.executable, str(PROBE), str(source)]

    def find(phrase):
        return json.loads(subprocess.check_output([*invocation, "--find-transcript=" + phrase], encoding="utf-8"))

    french = find("CAFE, TI")
    found = french["matches"]
    require(french["indexed"] == 3 and len(found) == 4 and not french["truncated"]
            and [item["start"] for item in found] == [0.55, 1.75, 0.55, 1.75]
            and "Café time!" in found[0]["excerpt"] and found[0]["frame"] == 24
            and found[0]["clip"] == first["id"] and all("frame" not in item for item in found[1:])
            and all(Path(item["path"]).is_file() for item in found),
            f"Phrase search missed source results or mapped trimmed-away words to the timeline: {found}")
    chinese = find("动作")["matches"]
    require(len(chinese) == 1 and chinese[0]["clip"] == second["id"] and chinese[0]["frame"] == 54,
            f"Phrase search missed the reversed half-speed placement: {chinese}")
    require(not find("time cafe nonexistent")["matches"] and source.read_bytes() == prior,
            "Phrase search matched an absent word or edited the project")
    incompatible = subprocess.run([*invocation, "--find-transcript", "time", "--waveforms"],
                                  capture_output=True)
    require(incompatible.returncode != 0, "Phrase search silently combined two read operations")


    def search(**queries):
        return json.loads(subprocess.check_output([*invocation, "--search-library", json.dumps(queries)],
                                                 encoding="utf-8"))

    combined = search(shows="unplaced audio", said="CAFE, TI")
    require(len(combined["found"]) == 1 and combined["found"][0]["asset_id"] == project["assets"][-1]["id"]
            and combined["found"][0]["name_match"] and combined["indexed"]["speech"] == 3
            and [(item["start"], item["end"]) for item in combined["found"][0]["said"]]
            == [(0.55, 0.82), (1.75, 1.99)] and not combined["truncated"],
            "Combined search did not intersect source names with timed phrases")
    spoken = search(said="动作")
    require(len(spoken["found"]) == 1 and spoken["found"][0]["said"][0]["frame"] == 54
            and search(shows="unplaced audio", said="absent")["found"] == []
            and source.read_bytes() == prior, "Library search changed the timeline or returned unrelated sources")

def verify_source_transcript(room):
    source = room.with_name("transcripts for phrase search.room")
    before = source.read_bytes()
    library = json.loads(before)["project"]["assets"]
    transcript = next(item for item in library if item.get("transcript", {}).get("language") == "fr")
    invocation = [sys.executable, str(PROBE), str(source), "--get-transcript", transcript["id"].lower()]
    spoken = json.loads(subprocess.check_output([*invocation, "--transcript-words"]))
    require(spoken["status"] == "ready" and spoken["language"] == "fr"
            and [s["text"] for s in spoken["sentences"]] == ["Café time!", "café time?"]
            and spoken["pauses"][:2] == [{"start": 0, "end": 0.55}, {"start": 0.82, "end": 1.75}]
            and spoken["words"][0] == [0.55, 0.65, "Café"],
            "Source transcription lost sentence or pause timing")
    summaries = json.loads(subprocess.check_output(invocation))
    require("words" not in summaries and source.read_bytes() == before, "Reading a transcript changed the project")
    video = next(item for item in library if item["kind"] == "video")
    result = json.loads(subprocess.check_output([sys.executable, str(PROBE), str(source),
                                                 "--get-transcript", video["id"]]))
    require(result["status"] == "no_sound", "A video without sound was handed to speech recognition")

    indexed = room.with_name("speech-index.room")
    indexed_bytes = indexed.read_bytes()
    asset = json.loads(indexed_bytes)["project"]["assets"][0]
    cache = room.with_name("direct-transcript-cache")
    model = room.with_name("test-whisper.bin")
    fixture = {"language": "en", "words": [{"start": 0.1, "end": 0.4, "text": "Hello."}]}
    with patch("room_probe.recognize_transcript", return_value=fixture) as recognize:
        first = source_transcript(indexed, asset["id"], True, cache, model, sys.executable, "en", "unused")
        second = source_transcript(indexed, asset["id"], True, cache, model, "missing-command", "en", "unused")
    require(first["status"] == "ready" and first == second and recognize.call_count == 1
            and indexed.read_bytes() == indexed_bytes, "On-demand speech recognition ignored the cache")


def verify_whisper_input(room):
    recognized = whisper_transcript(dict(result=dict(language="en"), transcription=[
        dict(text=" ", offsets={"from": 0, "to": 100}),
        dict(text=" A quiet", offsets={"from": 200, "to": 1000}),
        dict(text=" voice", offsets={"from": 1200, "to": 1500}),
        dict(text=".", offsets={"from": 1500, "to": 1500}),
    ]))
    texts = [entry["text"] for entry in recognized["words"]]
    spans = [(round(entry["start"], 3), round(entry["end"], 3)) for entry in recognized["words"]]
    require(recognized["language"] == "en" and texts == ["A", "quiet", "voice."]
            and spans == [(0.2, 0.6), (0.6, 1.0), (1.2, 1.5)],
            f"Whisper offsets, split text or punctuation were lost: {recognized}")

    output = room.with_name("missing-whisper-model.room")
    result = subprocess.run([sys.executable, str(PROBE), str(room), "--selected-clip", uid("first tone"),
                             "--transcribe-clip", str(room.with_name("unavailable model.bin")), "--save-copy",
                             str(output)], capture_output=True, encoding="utf-8")
    require(result.returncode != 0 and not output.exists() and "model not found" in result.stderr,
            "A failed Whisper run left a partial copy or hid the missing model error")


def verify_new_project(directory):
    output = directory / "new project.room"
    args = [sys.executable, str(PROBE), str(output)]
    plan = json.loads(subprocess.check_output([*args, "--new"], encoding="utf-8"))
    require((plan["width"], plan["height"], plan["fps"], plan["frames"]) == (1920, 1080, "30", 0),
            "New project has incorrect defaults")
    before = output.read_bytes()
    saved = json.loads(before)
    require(saved["version"] == 1, "Wrong .room format version")
    project = saved["project"]
    video, audio = project["videoTracks"], project["audioTracks"]
    require([track["kind"] for track in video + audio] == ["video", "video", "audio", "audio"],
            "New project has incorrect tracks")
    require(len({track["id"] for track in video + audio}) == 4 and not project["assets"] and not project["clips"],
            "New project did not start with an empty timeline and unique tracks")
    require(json.loads(subprocess.check_output(args, encoding="utf-8")) == plan, "Could not reopen new project")
    existing = subprocess.run([*args, "--new"], capture_output=True)
    require(existing.returncode != 0 and output.read_bytes() == before, "New project overwrote an existing file")
    invalid = output.with_suffix(".txt")
    failed = subprocess.run([sys.executable, str(PROBE), str(invalid), "--new"], capture_output=True)
    require(failed.returncode != 0 and not invalid.exists(), "New project accepted an invalid extension")


def verify_save_as(room, invocation):
    before = room.read_bytes()
    directory = room.parent / "project backups"
    directory.mkdir()
    target = directory / "checkpoint.room"
    args = [*invocation, "--copy-project", str(target), "--in-frame", "36", "--out-frame", "66"]
    plan = json.loads(subprocess.check_output(args, encoding="utf-8"))
    require((plan["inPoint"], plan["outPoint"]) == (36, 66), "Copy has incorrect range")
    saved = json.loads(target.read_text(encoding="utf-8"))["project"]
    original = json.loads(before)["project"]
    require((saved["inPoint"], saved["outPoint"]) == (1.2, 2.2), "Range was not written to .room in seconds")
    require(saved["clips"] == original["clips"] and saved["extraMetadata"] == original["extraMetadata"],
            "Save As altered clip timing or unknown fields")
    require(saved["assets"][0]["relativePath"] == "../media & clips/red.mp4", "Copy did not rebase its sources")
    require(json.loads(subprocess.check_output([sys.executable, str(PROBE), str(target)],
                                              encoding="utf-8")) == plan, "Copy could not be reopened")
    require(room.read_bytes() == before, "Save As changed the original file")
    duplicate = subprocess.run(args, capture_output=True)
    require(duplicate.returncode != 0, "Save As overwrote an existing project")

    cleared = directory / "cleared in.room"
    saved_args = [sys.executable, str(PROBE), str(target)]
    plan = json.loads(subprocess.check_output([*saved_args, "--copy-project", str(cleared),
                                               "--in-frame", "-1"], encoding="utf-8"))
    require("inPoint" not in plan and plan["outPoint"] == 66, "Copy did not clear just the in point")
    invalid = directory / "invalid.room"
    rejected = subprocess.run([*invocation, "--copy-project", str(invalid), "--out-frame", "91"],
                              capture_output=True)
    require(rejected.returncode != 0 and not invalid.exists(), "Save As stored a point outside the timeline")


def verify_workspace_save(room):
    document = room.with_name("session.cutplay")
    original = room.read_bytes()
    document.write_bytes(original)
    work_dir = room.parent / "workspace"
    work_dir.mkdir()
    working = work_dir / "revision.room"
    args = [sys.executable, str(PROBE)]
    opened = json.loads(subprocess.check_output([*args, str(document), "--workspace-copy", str(working)],
                                                encoding="utf-8"))
    require(opened["documentHash"] == sha256(original).hexdigest(), "Workspace hash differs from original")
    require(document.read_bytes() == original, "Opening a working copy modified the original project")
    temp = working.read_bytes()
    require(json.loads(temp)["project"]["assets"][0]["relativePath"] == "../media & clips/red.mp4",
            "The workspace could not resolve the media")
    save = [*args, str(working), "--replace-project", str(document),
            "--expected-hash", opened["documentHash"], "--in-frame", "36", "--out-frame", "-1"]
    info = json.loads(subprocess.check_output(save, encoding="utf-8"))
    after = document.read_bytes()
    require(after != original and working.read_bytes() == temp and room.read_bytes() == original,
            "Saving did not isolate the working revision from the documents")
    require(info["documentHash"] == sha256(after).hexdigest() and info["inPoint"] == 36,
            "Saved data or its hash is incorrect")
    require(json.loads(after)["project"]["assets"][0]["relativePath"] == "media & clips/red.mp4",
            "Saving to the original directory broke relative media links")
    require(json.loads(subprocess.check_output([*args, str(document)], encoding="utf-8"))["inPoint"] == 36,
            "Saved legacy .cutplay could not be opened")

    external = after + b"\n"
    document.write_bytes(external)
    save[save.index("--expected-hash") + 1] = info["documentHash"]
    blocked = subprocess.run(save, capture_output=True)
    require(blocked.returncode != 0 and b"changed on disk" in blocked.stderr and document.read_bytes() == external,
            "Save overwrote external changes")
    document.unlink()
    blocked = subprocess.run(save, capture_output=True)
    require(blocked.returncode != 0 and not document.exists(), "Save unexpectedly recreated a removed project")


def verify_split(room, invocation):
    before = room.read_bytes()
    original = json.loads(before)["project"]
    destination = room.parent / "edited copy"
    destination.mkdir()
    target = destination / "split.room"
    args = [*invocation, "--split-frame", "45", "--save-copy", str(target)]
    plan = json.loads(subprocess.check_output(args, encoding="utf-8"))
    require(room.read_bytes() == before, "Split changed the input project")
    require(plan["frames"] == 90, "Split changed the timeline length")
    saved = json.loads(target.read_text(encoding="utf-8"))["project"]
    left = saved["clips"][:4]
    right = saved["clips"][4:]
    require(len(right) == 3, "Expected three new clips and one untouched locked clip")
    require(left[3] == original["clips"][3], "Split changed a clip on a locked track")
    require([clip["duration"] for clip in left[:3]] == [1, 0.5, 1], "Wrong left-hand durations")
    require([clip["sourceStart"] for clip in right] == [1, 1, 1], "Wrong source offset after splitting")
    require(all(clip["start"] == 1.5 for clip in right), "Wrong right-hand start")
    require(len({clip["id"] for clip in saved["clips"]}) == 7, "Duplicate clip identifiers")
    require(right[1]["linkID"] == right[2]["linkID"] != left[1]["linkID"] == left[2]["linkID"],
            "Split did not preserve separate left and right link groups")
    require(right[1]["extraMetadata"] == left[1]["extraMetadata"], "Unknown clip fields changed")
    require(saved["extraMetadata"] == original["extraMetadata"], "Unknown project fields changed")
    require(saved["assets"][0]["relativePath"] == "../media & clips/red.mp4", "Asset was not rebased")
    require(saved["folders"][0]["relativePath"] == "../media & clips", "Folder was not rebased")
    require(Path(saved["hiddenMedia"][0]) == room.parent / "media & clips" / "excluded.mp4",
            "Hidden media path was not rebased")
    require(all(Path(clip["path"]).parent == room.parent / "media & clips"
                for track in plan["tracks"] for clip in track["clips"]), "Copy points at the wrong media")
    duplicate = subprocess.run(args, capture_output=True, text=True)
    require(duplicate.returncode != 0 and "already exists" in duplicate.stderr,
            "Split permitted overwriting an existing project")
    rejected = destination / "no cut.room"
    invalid = subprocess.run([*invocation, "--split-frame", "0", "--save-copy", str(rejected)],
                             capture_output=True, text=True)
    require(invalid.returncode != 0 and not rejected.exists(), "Split at an empty boundary created a file")
    selected_target = destination / "selected split.room"
    selected_id = original["clips"][1]["id"].lower()
    subprocess.run([*invocation, "--split-frame", "45", "--save-copy", str(selected_target),
                    "--selected-clip", selected_id], check=True, capture_output=True)
    selected = json.loads(selected_target.read_text(encoding="utf-8"))["project"]["clips"]
    require(len(selected) == 6, "Expected the selected video and linked audio to split")
    require(selected[0] == original["clips"][0] and selected[3] == original["clips"][3],
            "Selected split affected an unrelated clip")
    require(selected[4]["linkID"] == selected[5]["linkID"] != selected[1]["linkID"],
            "Selected split did not relink the right-hand pair")
    for frame_number, clip in ((30, original["clips"][1]), (45, original["clips"][3])):
        invalid = subprocess.run([*invocation, "--split-frame", str(frame_number), "--save-copy",
                                  str(rejected), "--selected-clip", clip["id"]], capture_output=True)
        require(invalid.returncode != 0 and not rejected.exists(),
                "Locked or out-of-range selection fell through to other clips")
    return target


def verify_trim(room, invocation, ffmpeg_tool, melt=None):
    before = room.read_bytes()
    original = json.loads(before)["project"]["clips"]
    selected = original[1]["id"]
    for edge, expected in (("head", [(1.5, 0.5, 1), (1.5, 0.5, 1)]),
                           ("tail", [(1, 0.5, 0.5), (0.5, 1, 0)])):
        target = room.with_name(f"trim {edge}.room")
        arguments = [*invocation, f"--trim-{edge}", "45", "--save-copy", str(target)]
        failed = subprocess.run(arguments, capture_output=True)
        require(failed.returncode != 0 and not target.exists(), "Trim without a selection succeeded")
        plan = json.loads(subprocess.check_output(
            [*arguments, "--selected-clip", selected], encoding="utf-8"))
        require(plan["frames"] == 90, "Trim moved the rest of the timeline")
        clips = json.loads(target.read_text(encoding="utf-8"))["project"]["clips"]
        require(len(clips) == len(original), "Trim added or removed clip records")
        require(clips[0] == original[0] and clips[3] == original[3],
                "Trim changed an unrelated or locked clip")
        for index, values in zip((1, 2), expected):
            clip = clips[index]
            require((clip["start"], clip["duration"], clip["sourceStart"]) == values,
                    f"Wrong timing after trimming the {edge}: {clip}")
            require((clip["id"], clip["linkID"]) == (original[index]["id"], original[index]["linkID"]),
                    "Trim changed clip identity or link group")
        require(room.read_bytes() == before, "Trim changed the input project")
        if melt is not None:
            for index in (44, 45):
                output = room.with_name(f"trim-{edge}-{index}.png")
                subprocess.run([sys.executable, str(PROBE), str(target), "--render", str(output),
                                "--frame", str(index), "--melt", melt], check=True)
                pixel = ffmpeg(ffmpeg_tool, "-i", str(output), "-vf", "scale=1:1",
                               "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-")
                expect_blue = index == (45 if edge == "head" else 44)
                verify_pixel(30 if expect_blue else 15, pixel)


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


def mono_samples(tool, output):
    raw = ffmpeg(tool, "-i", str(output), "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
                 "-f", "s16le", "-")
    return [sample for sample, in struct.iter_unpack("<h", raw)]


def tone_amplitude(samples, start, frequency):
    begin = round(start * SAMPLE_RATE)
    window = samples[begin:begin + SAMPLE_RATE // 10]
    phase = 2 * math.pi * frequency / SAMPLE_RATE
    real = sum(sample * math.cos(index * phase) for index, sample in enumerate(window))
    imag = sum(sample * math.sin(index * phase) for index, sample in enumerate(window))
    return 2 * math.hypot(real, imag) / len(window)


def verify_audio(tool, output, seconds=3, expected_tones=None):
    if output.suffix == ".wav":
        with wave.open(str(output), "rb") as wav:
            require((wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes())
                    == (2, 2, SAMPLE_RATE, seconds * SAMPLE_RATE), "Unexpected WAV format or duration")
    samples = mono_samples(tool, output)
    require(abs(len(samples) - seconds * SAMPLE_RATE) <= 1024, f"Unexpected audio duration in {output.name}")
    if expected_tones is None:
        expected_tones = ((0.10, (False, False)), (0.40, (False, False)), (0.50, (True, False)),
                          (0.90, (True, False)), (1.05, (True, True)), (1.85, (True, True)),
                          (2.05, (False, True)), (2.80, (False, True)))
    for start, expected in expected_tones:
        for frequency, present in zip((440, 880), expected):
            amplitude = tone_amplitude(samples, start, frequency)
            require(amplitude > 500 if present else amplitude < 100,
                    f"{output.name} at {start}s: unexpected {frequency} Hz amplitude {amplitude:.0f}")


def verify_sequence(room, invocation, tool, probe, melt=None):
    source = room.with_name("sequence-source.room")
    document = json.loads(room.read_text(encoding="utf-8"))
    original = document["project"]
    original.update(inPoint=0.5, outPoint=2.5,
                    markers=[dict(id=uid("sequence marker"), time=1.5, name="Cue", tint="red")])
    source.write_text(json.dumps(document), encoding="utf-8")
    before = source.read_bytes()
    args = [*invocation[:-1], str(source), "--sequence"]
    output = room.with_name("vertical-sequence.room")
    plan = json.loads(subprocess.check_output(
        [*args, "90", "160", "24000/1001", "--save-copy", str(output)], encoding="utf-8"))
    changed = json.loads(output.read_text(encoding="utf-8"))["project"]
    require((plan["width"], plan["height"], plan["fps"], plan["frames"]) == (90, 160, "24000/1001", 72),
            "Sequence output did not use the requested vertical dimensions and fractional frame rate")
    require((plan["inPoint"], plan["outPoint"], plan["markers"][0]["frame"]) == (12, 60, 36),
            "Sequence marks changed time when the frame rate changed")
    require(changed["clips"] == original["clips"] and changed["markers"] == original["markers"]
            and changed["inPoint"] == original["inPoint"] and changed["outPoint"] == original["outPoint"]
            and changed["settingsLocked"] and source.read_bytes() == before,
            "Sequence settings rewrote source times or the original document")

    rejected = room.with_name("sequence-rejected.room")
    for values in (("89", "160", "24"), ("90", "0", "24"), ("90", "160", "24/0"), ("90", "160", "0")):
        result = subprocess.run([*args, *values, "--save-copy", str(rejected)], capture_output=True)
        require(result.returncode != 0 and not rejected.exists(), "Invalid sequence settings were saved")

    if melt is not None:
        rendered = output.with_suffix(".mp4")
        subprocess.run([*invocation[:-1], str(output), "--render", str(rendered), "--melt", melt], check=True)
        streams = json.loads(subprocess.check_output(
            [probe, "-v", "error", "-show_streams", "-of", "json", str(rendered)]))["streams"]
        video = next(stream for stream in streams if stream["codec_type"] == "video")
        require((video["width"], video["height"], video["avg_frame_rate"]) == (90, 160, "24000/1001"),
                "MP4 frame size or frame rate does not match the sequence settings")
        pixels = ffmpeg(tool, "-i", str(rendered), "-vf", "crop=2:2:44:78,scale=1:1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        require(len(pixels) == 72 * 3, "The new frame rate changed the render duration")
        for index, old_position in ((0, 0), (16, 19), (36, 45), (50, 63), (65, 81)):
            verify_pixel(old_position, pixels[index * 3:index * 3 + 3])
        verify_audio(tool, rendered)
        verify_sequence_rounding(room, invocation, tool, melt)


def verify_match_sequence(room, invocation, tool, probe, melt=None):
    vertical = room.with_name("vertical-sequence.room")
    original = json.loads(vertical.read_text(encoding="utf-8"))
    clips = original["project"]["clips"]
    selected = clips[1]["id"]
    arguments = [*invocation[:-1], str(vertical)]
    plan = json.loads(subprocess.check_output(arguments, encoding="utf-8"))
    display = {clip["id"]: clip for track in plan["displayTracks"] for clip in track["clips"]}
    require(display[selected]["canMatchSequence"] and not display[clips[2]["id"]].get("canMatchSequence"),
            "Only the selected video should provide a sequence match")
    matched = room.with_name("matched-sequence.room")
    plan = json.loads(subprocess.check_output(
        [*arguments, "--match-sequence", "--selected-clip", selected, "--save-copy", str(matched)],
        encoding="utf-8"))
    require((plan["width"], plan["height"], plan["fps"], plan["frames"]) == (WIDTH, HEIGHT, "30", 90),
            "Match did not use the selected video's frame size and frame rate")
    display = next(clip for track in plan["displayTracks"] for clip in track["clips"] if clip["id"] == selected)
    require(not display["canMatchSequence"]
            and json.loads(matched.read_text(encoding="utf-8"))["project"]["clips"] == clips,
            "Matching still appears available or changed the edited clips")

    project = original["project"]
    asset = next(asset for asset in project["assets"] if asset["id"] == clips[1]["assetID"])
    asset.update(width=153, height=85, fps=25.005, path="/missing/unavailable.mp4",
                 relativePath="unavailable.mp4")
    project["videoTracks"][1]["locked"] = True
    offline = room.with_name("match-offline.room")
    offline.write_text(json.dumps(original), encoding="utf-8")
    alternate = room.with_name("match-locked-video.room")
    plan = json.loads(subprocess.check_output(
        [*invocation[:-1], str(offline), "--match-sequence", "--selected-clip", selected,
         "--save-copy", str(alternate)], encoding="utf-8"))
    require((plan["width"], plan["height"], plan["fps"]) == (152, 84, "25") and plan["offlineClips"],
            "Matching lost an offline asset's size or did not round to an encodable frame size and standard rate")

    rejected = room.with_name("match-audio-rejected.room")
    result = subprocess.run([*arguments, "--match-sequence", "--selected-clip", clips[2]["id"],
                             "--save-copy", str(rejected)], capture_output=True)
    require(result.returncode != 0 and not rejected.exists(), "An audio clip provided an invalid sequence match")
    if melt is not None:
        rendered = matched.with_suffix(".mp4")
        subprocess.run([*invocation[:-1], str(matched), "--render", str(rendered), "--melt", melt], check=True)
        verify_video(tool, probe, rendered)
        verify_audio(tool, rendered)


def verify_sequence_rounding(room, invocation, tool, melt):
    source = room.with_name("fps-rounding-source.room")
    document = json.loads(room.read_text(encoding="utf-8"))
    project = document["project"]
    short = room.parent / "media & clips" / "sequence-length.mp4"
    ffmpeg(tool, "-f", "lavfi", "-i", "color=red:s=160x90:r=30:d=0.6",
           "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(short))
    project["assets"][0].update(duration=0.6, relativePath=short.relative_to(room.parent).as_posix())
    picture = dict(project["clips"][0], start=4 / 30, duration=0.6)
    short_audio = dict(project["clips"][2], start=2 / 30, duration=1 / 30, linkID=None)
    project["clips"] = [picture, short_audio]
    source.write_text(json.dumps(document), encoding="utf-8")
    command = invocation[:-1]
    output = room.with_name("fps-rounding.room")
    plan = json.loads(subprocess.check_output(
        [*command, str(source), "--sequence", str(WIDTH), str(HEIGHT), "24", "--save-copy", str(output)],
        encoding="utf-8"))
    require(plan["frames"] == 18 and plan["tracks"][0]["clips"][0]["sourceLimit"] == 14,
            "Frame-rate change did not accept a source ending on independent sample boundaries")
    rendered = output.with_suffix(".mp4")
    last_frame = room.with_name("fps-rounding-last.png")
    for export, options in ((rendered, ()), (last_frame, ("--frame", "17"))):
        subprocess.run([*command, str(output), "--render", str(export), "--melt", melt, *options], check=True)
        pixels = ffmpeg(tool, "-i", str(export), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        require(len(pixels) == (18 if export == rendered else 1) * 3, "Rounded tail changed the output length")
        verify_pixel(15, pixels[-3:])

    subframe = room.with_name("fps-subframe.room")
    plan = json.loads(subprocess.check_output(
        [*command, str(source), "--sequence", str(WIDTH), str(HEIGHT), "10", "--save-copy", str(subframe)],
        encoding="utf-8"))
    display = next(track for track in plan["displayTracks"] if track["id"] == short_audio["trackID"])
    require(len(display["clips"]) == 1 and not any(track["kind"] == "audio" for track in plan["tracks"])
            and json.loads(subframe.read_text(encoding="utf-8"))["project"]["clips"] == project["clips"],
            "A clip shorter than one new output frame was erased or moved")


def verify_framing(room, invocation, tool, melt=None):
    before = room.read_bytes()
    document = json.loads(before)
    lower, upper, audio, _ = document["project"]["clips"]
    command = invocation[:-1]

    def set_framing(source, name, clip, values):
        target = room.with_name(name + ".room")
        plan = json.loads(subprocess.check_output(
            [*command, str(source), "--selected-clip", clip["id"], "--clip-framing", *values,
             "--save-copy", str(target)], encoding="utf-8"))
        return target, plan

    framed, plan = set_framing(room, "framed-video", upper, ("0.5", "0.2", "-0.15"))
    changed = json.loads(framed.read_text(encoding="utf-8"))["project"]["clips"]
    framing = dict(scale=0.5, x=0.2, y=-0.15)
    require(changed == [lower, dict(upper, transform=framing), *document["project"]["clips"][2:]]
            and plan["focusClip"] == upper["id"] and plan["composite"],
            "Framing did not preserve the clip and underlying timeline")
    reset, _ = set_framing(framed, "reset-framing", upper, ("1", "0", "0"))
    require(json.loads(reset.read_text(encoding="utf-8"))["project"]["clips"] == document["project"]["clips"],
            "Resetting framing changed the source or left non-default positions")
    rejected = room.with_name("framing-rejected.room")
    for clip, values in ((audio, ("0.5", "0", "0")), (upper, ("0.01", "0", "0")), (upper, ("0.5", "nan", "0"))):
        result = subprocess.run([*invocation, "--selected-clip", clip["id"], "--clip-framing", *values,
                                 "--save-copy", str(rejected)], capture_output=True)
        require(result.returncode != 0 and not rejected.exists(), "Invalid framing was saved")
    require(room.read_bytes() == before, "Framing changed the original project")

    if melt is None:
        return

    def samples(source, name, points, *options):
        output = room.with_name(name)
        subprocess.run([*command, str(source), "--render", str(output), "--melt", melt, *options], check=True)
        pictures = ffmpeg(tool, "-i", str(output), "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-")
        offsets = [((frame * HEIGHT + y) * WIDTH + x) * 3 for frame, x, y in points]
        return [pictures[index:index + 3] for index in offsets]

    inside, left, below = samples(framed, "framed-still.png", ((0, 112, 31), (0, 25, 31), (0, 112, 72)),
                                  "--frame", "45")
    verify_pixel(45, inside)
    verify_pixel(15, left)
    verify_pixel(15, below)
    inside, left, below = samples(framed, "framed-marked.mp4", ((7, 112, 31), (7, 25, 31), (7, 112, 72)),
                                  "--export-range", "34", "52")
    verify_pixel(45, inside)
    verify_pixel(15, left)
    verify_pixel(15, below)

    image = room.parent / "media & clips" / "framing alpha.png"
    ffmpeg(tool, "-f", "lavfi", "-i", "color=c=green@0.5:s=80x80:d=0.1,format=rgba",
           "-frames:v", "1", "-threads", "1", str(image))
    project = document["project"]
    asset = dict(id=uid("framed still source"), path=str(image), relativePath=image.relative_to(room.parent).as_posix(),
                 name=image.stem, kind="image", duration=0, hasAudio=False, width=80, height=80, fps=0)
    project["assets"].append(asset)
    still = dict(upper, id=uid("framed still"), kind="image", assetID=asset["id"], sourceStart=0,
                 start=0.5, duration=0.5, linkID=None)
    project["clips"].append(still)
    image_source = room.with_name("framing-alpha-source.room")
    image_source.write_text(json.dumps(document), encoding="utf-8")
    image_framed, _ = set_framing(image_source, "framing-alpha", still, ("0.6", "-0.15", "0.1"))
    inside, outside = samples(image_framed, "framing-alpha-frame.png", ((0, 56, 54), (0, 108, 54)),
                              "--frame", "22")
    require(60 < inside[0] < 200 and 45 < inside[1] < 125 and inside[2] < 45,
            f"Framing did not preserve the transparency of a still image: {tuple(inside)}")
    verify_pixel(15, outside)


def verify_zoom(room, invocation, tool, melt=None):
    before = room.read_bytes()
    original = json.loads(before)["project"]["clips"]
    video = original[1]
    command = invocation[:-1]
    zoom = dict(mode="inOut", **{"from": 0.5}, p1=0.1, p2=0.35, p3=0.65, p4=0.9, smooth=True)

    def set_zoom(source, name, data):
        target = room.with_name(name + ".room")
        result = json.loads(subprocess.check_output(
            [*command, str(source), "--clip-zoom", json.dumps(data), "--selected-clip", video["id"],
             "--save-copy", str(target)], encoding="utf-8"))
        return target, result

    animated, plan = set_zoom(room, "zoom-in-out", zoom)
    clips = json.loads(animated.read_text(encoding="utf-8"))["project"]["clips"]
    transform = dict(scale=2, x=0, y=0, zoom=zoom)
    require(clips == [original[0], dict(video, transform=transform), *original[2:]]
            and plan["focusClip"] == video["id"] and plan["composite"],
            "Zoom changed the source trim, timing, or neighboring clips")
    disabled, _ = set_zoom(animated, "zoom-disabled", None)
    require(json.loads(disabled.read_text(encoding="utf-8"))["project"]["clips"][1]["transform"]
            == dict(scale=2, x=0, y=0), "Removing zoom also discarded the target framing")

    split = room.with_name("zoom-split.room")
    subprocess.run([*command, str(animated), "--split-frame", "45", "--selected-clip", video["id"],
                    "--save-copy", str(split)], check=True, capture_output=True)
    parts = [clip for clip in json.loads(split.read_text(encoding="utf-8"))["project"]["clips"]
             if clip["trackID"] == video["trackID"]]
    require(len(parts) == 2 and parts[0]["transform"]["zoom"] == dict(zoom, p3=0.5, p4=0.5)
            and abs(parts[1]["transform"]["zoom"]["p3"] - 0.15) < 1e-9
            and abs(parts[1]["transform"]["zoom"]["p4"] - 0.4) < 1e-9,
            "Split clips retained zoom times relative to the old clip start")
    for data in (dict(zoom, p2=0.05), dict(zoom, p4=1.1), dict(zoom, mode="unknown")):
        invalid = room.with_name("zoom-rejected.room")
        result = subprocess.run([*invocation, "--clip-zoom", json.dumps(data), "--selected-clip", video["id"],
                                 "--save-copy", str(invalid)], capture_output=True)
        require(result.returncode != 0 and not invalid.exists(), "Invalid animation was saved")
    require(room.read_bytes() == before, "Zoom changed the original project")

    if melt is None:
        return

    def render_samples(source, filename, *options):
        output = room.with_name(filename)
        subprocess.run([*command, str(source), "--render", str(output), "--melt", melt, *options], check=True)
        pixels = ffmpeg(tool, "-i", str(output), "-vf", "crop=2:2:10:44,scale=1:1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        return [pixels[i:i + 3] for i in range(0, len(pixels), 3)]

    for frame_number, expected in ((31, 15), (43, 45), (59, 15)):
        pixel, = render_samples(animated, f"zoom-frame-{frame_number}.png", "--frame", str(frame_number))
        verify_pixel(expected, pixel)
    cut = render_samples(animated, "zoom-marked.mp4", "--export-range", "31", "60")
    require(len(cut) == 29, "Zoom changed the marked export duration")
    for index, expected in ((0, 15), (12, 45), (28, 15)):
        verify_pixel(expected, cut[index])

    inward, _ = set_zoom(animated, "zoom-in-only", dict(zoom, mode="in", smooth=False))
    outward, _ = set_zoom(animated, "zoom-out-only", dict(zoom, mode="out"))
    for project, label, expected in ((inward, "zoom-in-end", 45), (outward, "zoom-out-end", 15)):
        pixel, = render_samples(project, label + ".png", "--frame", "59")
        verify_pixel(expected, pixel)


def verify_axis_motion(room, invocation, tool, melt=None):
    original = json.loads(room.read_text(encoding="utf-8"))["project"]["clips"]
    video = original[1]
    command = invocation[:-1]

    def change(source, name, *options):
        target = room.with_name(name + ".room")
        subprocess.run([*command, str(source), *options, "--selected-clip", video["id"], "--save-copy", str(target)],
                       check=True, capture_output=True)
        return target

    x_move = dict(mode="in", **{"from": -0.33}, p1=0, p2=0.4, p3=1, p4=1, smooth=False)
    y_move = dict(mode="inOut", **{"from": -0.25}, p1=0, p2=0.4, p3=0.7, p4=0.95, smooth=True)
    static = ("--clip-framing", "0.45", "0.33", "0.25")
    framed = change(room, "axes-framed", *static)
    horizontal = change(framed, "axes-horizontal", "--clip-axis", "x", json.dumps(x_move))
    both = change(horizontal, "axes-both", "--clip-axis", "y", json.dumps(y_move))
    zoom = dict(mode="in", **{"from": 0.55}, p1=0.05, p2=0.4, p3=1, p4=1, smooth=True)
    zoomed = change(both, "axes-with-zoom", "--clip-zoom", json.dumps(zoom))
    composed = change(zoomed, "axes-composed", *static)
    clips = json.loads(composed.read_text(encoding="utf-8"))["project"]["clips"]
    expected = dict(scale=0.45, x=0.33, y=0.25, xMove=x_move, yMove=y_move, zoom=zoom)
    require(clips == [original[0], dict(video, transform=expected), *original[2:]],
            "Axis animation changed the linked clip or discarded another move")
    requested = change(room, "transform request", "--set-transform", json.dumps({
        "scale": 0.45, "x": 0.33, "y": 0.25, "x_from": -0.33, "x_seconds": 0.4, "x_smooth": False,
        "y_move": "in_out", "y_from": -0.25, "y_seconds": 0.4,
        "zoom": "in", "zoom_start": 0.05, "zoom_seconds": 0.35, "zoom_from": 0.55,
    }))
    configured = json.loads(requested.read_text(encoding="utf-8"))["project"]["clips"][1]["transform"]
    require(configured["xMove"] == x_move and configured["yMove"]["mode"] == "inOut"
            and abs(configured["yMove"]["p3"] - 0.6) < 1e-9
            and all(abs(configured["zoom"][key] - zoom[key]) < 1e-9 for key in ("from", "p1", "p2", "p3", "p4")),
            "A combined framing request did not preserve independent motion settings")
    removed_x = change(requested, "transform remove x", "--set-transform", '{"x_move":"off"}')
    state = json.loads(removed_x.read_text(encoding="utf-8"))["project"]["clips"][1]["transform"]
    require(state == {key: value for key, value in configured.items() if key != "xMove"},
            "Disabling one movement changed the others")
    disabled = change(composed, "axes-horizontal-disabled", "--clip-axis", "x", "null")
    transform = json.loads(disabled.read_text(encoding="utf-8"))["project"]["clips"][1]["transform"]
    require(transform == {key: value for key, value in expected.items() if key != "xMove"},
            "Removing a move cleared independent framing settings")
    split = change(composed, "axes-split", "--split-frame", "45")
    parts = [clip for clip in json.loads(split.read_text(encoding="utf-8"))["project"]["clips"]
             if clip["trackID"] == video["trackID"]]
    move = parts[1]["transform"]["yMove"]
    require(move["from"] == -0.25 and abs(move["p3"] - 0.2) < 1e-9 and abs(move["p4"] - 0.45) < 1e-9,
            "Axis keyframes did not move with the split")
    rejected = room.with_name("axes-rejected.room")
    for axis, data in (("z", x_move), ("x", dict(x_move, **{"from": "nan"}))):
        invalid = subprocess.run([*invocation, "--clip-axis", axis, json.dumps(data),
                                  "--selected-clip", video["id"], "--save-copy", str(rejected)], capture_output=True)
        require(invalid.returncode != 0 and not rejected.exists(), "Invalid axis animation was saved")

    if melt is None:
        return

    def proof(source, filename, coordinates, *options):
        output = room.with_name(filename)
        subprocess.run([*command, str(source), "--render", str(output), "--melt", melt, *options], check=True)
        pixels = ffmpeg(tool, "-i", str(output), "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-")
        for frame, x, y, expected_color in coordinates:
            index = ((frame * HEIGHT + y) * WIDTH + x) * 3
            verify_pixel(expected_color, pixels[index:index + 3])

    proof(composed, "axes-start.png", ((0, 25, 22, 45), (0, 130, 65, 15)), "--frame", "31")
    proof(composed, "axes-target.png", ((0, 25, 22, 15), (0, 130, 65, 45)), "--frame", "44")
    proof(composed, "axes-end.png", ((0, 130, 22, 45), (0, 130, 65, 15)), "--frame", "59")
    proof(composed, "axes-range.mp4", ((3, 25, 22, 45), (16, 130, 65, 45), (31, 130, 22, 45)),
          "--export-range", "28", "60")


def touching_fixture(room):
    document = json.loads(room.read_text(encoding="utf-8"))
    video_a, video_b, audio_a, audio_b = document["project"]["clips"]
    left, right = uid("left of transition"), uid("right of transition")
    document["project"]["clips"] = [
        dict(video_a, start=0, duration=1.5, sourceStart=0, linkID=left),
        dict(video_b, trackID=video_a["trackID"], start=1.5, duration=1, sourceStart=0.5, linkID=right),
        dict(audio_a, start=0, duration=1.5, sourceStart=0, linkID=left),
        dict(audio_b, trackID=audio_a["trackID"], start=1.5, duration=1, sourceStart=0.5, linkID=right),
    ]
    return document


def verify_dip_to_black(room, invocation, tool, melt=None):
    project = touching_fixture(room)
    original = project["project"]["clips"]
    incoming = original[1]
    source = room.with_name("dip-source.room")
    source.write_text(json.dumps(project), encoding="utf-8")
    before = source.read_bytes()
    command = invocation[:-1]

    def change(target, name, selected, *options):
        output = room.with_name(name + ".room")
        result = json.loads(subprocess.check_output(
            [*command, str(target), "--selected-clip", selected, *options, "--save-copy", str(output)], encoding="utf-8"))
        return output, result

    dip, plan = change(source, "dip-to-black", incoming["id"], "--clip-transition", "dipToBlack", "0.8")
    clips = json.loads(dip.read_text(encoding="utf-8"))["project"]["clips"]
    require(clips == [original[0], dict(incoming, transitionIn=dict(kind="dipToBlack", duration=0.8)), *original[2:]]
            and plan["focusClip"] == incoming["id"] and plan["frames"] == 75 and plan["composite"],
            "Dip changed the edit or source range")
    removed, _ = change(dip, "dip-disabled", incoming["id"], "--clip-transition", "none", "0")
    require(json.loads(removed.read_text(encoding="utf-8"))["project"]["clips"] == original,
            "Removing the dip changed nearby clips")
    split, _ = change(dip, "dip-split", incoming["id"], "--split-frame", "54")
    halves = [clip for clip in json.loads(split.read_text(encoding="utf-8"))["project"]["clips"]
              if clip["kind"] == "video" and clip["start"] >= 1.5]
    require(len(halves) == 2 and "transitionIn" in halves[0] and "transitionIn" not in halves[1],
            "Splitting added a duplicate transition to the new cut")
    rejected = room.with_name("dip-rejected.room")
    result = subprocess.run([*command, str(source), "--selected-clip", original[0]["id"], "--clip-transition",
                             "dipToBlack", "0.8", "--save-copy", str(rejected)], capture_output=True)
    require(result.returncode != 0 and not rejected.exists() and source.read_bytes() == before,
            "A dip was added without a preceding clip or changed the input project")

    if melt is None:
        return

    def render(filename, *options):
        output = room.with_name(filename)
        subprocess.run([*command, str(dip), "--render", str(output), "--melt", melt, *options], check=True)
        return output

    def video_colors(output):
        data = ffmpeg(tool, "-i", str(output), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                      "-f", "rawvideo", "-threads", "1", "-")
        return [data[i:i + 3] for i in range(0, len(data), 3)]

    pixels = video_colors(render("dip-preview.mp4"))
    require(len(pixels) == 75, "Dip changed the frame count")
    verify_pixel(15, pixels[24])
    verify_pixel(0, pixels[45])
    verify_pixel(45, pixels[65])
    require(55 < pixels[39][0] < 175 and 55 < pixels[51][2] < 175,
            "Dip did not fade on both sides of the cut")
    cut = video_colors(render("dip-marked.mp4", "--export-range", "38", "54"))
    require(len(cut) == 16 and all(abs(a - b) < 24 for pair in zip(cut, pixels[38:54]) for a, b in zip(*pair)),
            "Marked export moved the dip relative to the cut")

    audio = mono_samples(tool, render("dip-audio.wav"))
    before, after = tone_amplitude(audio, 0.9, 440), tone_amplitude(audio, 2.1, 880)
    require(before > 500 and after > 500
            and tone_amplitude(audio, 1.4, 440) < before * 0.3
            and tone_amplitude(audio, 1.5, 880) < after * 0.3,
            "Aligned linked sound did not fade down and back up")


def verify_dissolve(room, invocation, tool, melt=None):
    command = invocation[:-1]

    def save(document, label):
        source = room.with_name(label + ".room")
        source.write_text(json.dumps(document), encoding="utf-8")
        return source

    def dissolve(source, clip, label):
        destination = room.with_name(label + ".room")
        plan = json.loads(subprocess.check_output(
            [*command, str(source), "--selected-clip", clip["id"], "--clip-transition", "dissolve", "0.4",
             "--save-copy", str(destination)], encoding="utf-8"))
        return destination, plan

    document = touching_fixture(room)
    original = document["project"]["clips"]
    source = save(document, "dissolve-source")
    head, plan = dissolve(source, original[1], "dissolve-head")
    updated = json.loads(head.read_text(encoding="utf-8"))["project"]["clips"]
    transition = dict(kind="dissolve", duration=0.4)
    require(updated == [original[0], dict(original[1], transitionIn=transition), *original[2:]],
            "Dissolve changed clips that already had usable media handles")
    video = next(track["clips"] for track in plan["tracks"] if track["kind"] == "video")
    require(video[1]["start"] == 33 and video[1]["source"] == 3 and video[0]["end"] == 45,
            "Dissolve did not use the footage before the incoming clip")

    trailing = touching_fixture(room)
    tail_clips = trailing["project"]["clips"]
    for clip in (tail_clips[1], tail_clips[3]):
        clip["sourceStart"] = 0
    tail, plan = dissolve(save(trailing, "dissolve-tail-source"), tail_clips[1], "dissolve-tail")
    video = next(track["clips"] for track in plan["tracks"] if track["kind"] == "video")
    require(video[0]["end"] == 57 and video[1]["start"] == 45,
            "Dissolve did not fall back to the outgoing handle")

    no_room = touching_fixture(room)
    clips = no_room["project"]["clips"]
    clips[0]["duration"] = clips[2]["duration"] = 2
    for clip in (clips[1], clips[3]):
        clip.update(start=2, sourceStart=0)
    link = uid("next after dissolve")
    following = dict(clips[1], id=uid("following picture"), start=3, duration=0.4, linkID=link)
    following_sound = dict(clips[3], id=uid("following sound"), start=3, duration=0.4, linkID=link)
    clips.extend((following, following_sound))
    shortened, _ = dissolve(save(no_room, "dissolve-full-source"), clips[1], "dissolve-shortened")
    updated = json.loads(shortened.read_text(encoding="utf-8"))["project"]["clips"]
    require(all(updated[index]["sourceStart"] == 0.4 and updated[index]["duration"] == 0.6 for index in (1, 3))
            and updated[4]["start"] == updated[5]["start"] == 2.6,
            "Dissolve did not make room through linked edits and following clips")

    if melt is None:
        return

    def render(source, filename, *options):
        output = room.with_name(filename)
        subprocess.run([*command, str(source), "--render", str(output), "--melt", melt, *options], check=True)
        return output

    def colors(output):
        data = ffmpeg(tool, "-i", str(output), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                      "-f", "rawvideo", "-threads", "1", "-")
        return [data[i:i + 3] for i in range(0, len(data), 3)]

    def mixed(color):
        return 65 < color[0] < 185 and 25 < color[1] < 100 and color[2] < 50

    head_colors = colors(render(head, "dissolve-head.mp4"))
    tail_colors = colors(render(tail, "dissolve-tail.mp4"))
    require(len(head_colors) == len(tail_colors) == 75
            and mixed(head_colors[39]) and mixed(tail_colors[51]),
            f"Dissolves did not overlap both pictures: {head_colors[39]}, {tail_colors[51]}")
    verify_pixel(15, head_colors[30])
    verify_pixel(45, head_colors[47])
    verify_pixel(15, tail_colors[45])
    cut = colors(render(head, "dissolve-range.mp4", "--export-range", "37", "49"))
    require(len(cut) == 12 and mixed(cut[2]), "Marked export omitted the transition handle")

    audio = mono_samples(tool, render(head, "dissolve-audio.wav"))
    before, after = tone_amplitude(audio, 0.85, 440), tone_amplitude(audio, 2.0, 880)
    cross_left, cross_right = tone_amplitude(audio, 1.25, 440), tone_amplitude(audio, 1.25, 880)
    require(before > 500 and after > 500 and before * 0.55 < cross_left < before * 0.88
            and after * 0.55 < cross_right < after * 0.88,
            f"Linked sound did not use an equal-power crossfade: {before:.0f}, {after:.0f}, {cross_left:.0f}, {cross_right:.0f}")


def verify_wipe(room, invocation, tool, melt=None):
    source = room.with_name("wipe-source.room")
    document = touching_fixture(room)
    source.write_text(json.dumps(document), encoding="utf-8")
    incoming = document["project"]["clips"][1]
    command = invocation[:-1]

    def change(project, name, *options):
        output = room.with_name(name + ".room")
        plan = json.loads(subprocess.check_output(
            [*command, str(project), *options, "--selected-clip", incoming["id"], "--save-copy", str(output)],
            encoding="utf-8"))
        return output, plan

    wipe, plan = change(source, "wipe-edit", "--clip-transition", "wipe", "0.4")
    clips = json.loads(wipe.read_text(encoding="utf-8"))["project"]["clips"]
    require(clips[1] == dict(incoming, transitionIn=dict(kind="wipe", duration=0.4))
            and clips[::2] == document["project"]["clips"][::2] and plan["frames"] == 75,
            "Wipe changed the sound or cut position")
    wipe_video = next(track["clips"][1] for track in plan["tracks"] if track["kind"] == "video")
    require(wipe_video["start"] == 33 and "wipe" in wipe_video and "videoFades" not in wipe_video,
            "Wipe did not use the incoming handle")
    framed, _ = change(wipe, "wipe-framed", "--clip-framing", "0.5", "0.2", "0")
    if melt is None:
        return

    def render(project, name, *options):
        output = room.with_name(name)
        subprocess.run([*command, str(project), "--render", str(output), "--melt", melt, *options], check=True)
        return output

    def rgb(output):
        return ffmpeg(tool, "-i", str(output), "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-")

    def pixels(data, x, n=0):
        offset = ((n * HEIGHT + HEIGHT // 2) * WIDTH + x) * 3
        return data[offset:offset + 3]

    def green(pixel):
        return len(pixel) == 3 and pixel[1] > 75 and pixel[0] < 65 and pixel[2] < 65

    before = rgb(render(wipe, "wipe-before.png", "--frame", "33"))
    middle = rgb(render(wipe, "wipe-middle.png", "--frame", "39"))
    after = rgb(render(wipe, "wipe-after.png", "--frame", "47"))
    verify_pixel(15, pixels(before, 20))
    require(green(pixels(middle, 25)), "Wipe did not reveal the left of the incoming picture")
    verify_pixel(15, pixels(middle, 130))
    verify_pixel(45, pixels(after, 130))

    offset = rgb(render(framed, "wipe-framed-middle.png", "--frame", "41"))
    require(green(pixels(offset, 94)), "Wipe did not reveal the shifted clip before the sequence wipe edge")
    verify_pixel(15, pixels(offset, 130))
    cut = rgb(render(wipe, "wipe-range.mp4", "--export-range", "37", "49"))
    require(len(cut) == 12 * WIDTH * HEIGHT * 3 and green(pixels(cut, 25, 2)),
            "Marked export shifted the wipe relative to the cut")
    verify_pixel(15, pixels(cut, 130, 2))

    samples = mono_samples(tool, render(wipe, "wipe-sound.wav"))
    slow, high = tone_amplitude(samples, 1.25, 440), tone_amplitude(samples, 1.25, 880)
    require(slow > 400 and high > 400 and 0.75 < slow / high < 1.25, "Wipe did not preserve the linked audio crossfade")


def verify_grade(room, invocation, tool, melt=None):
    command = invocation[:-1]
    before = room.read_bytes()
    document = json.loads(before)
    video, _, audio, _ = document["project"]["clips"]
    grade = dict(saturation=-100)

    def update(source, name, clip, values):
        target = room.with_name(name + ".room")
        plan = json.loads(subprocess.check_output(
            [*command, str(source), "--clip-grade", json.dumps(values), "--selected-clip", clip["id"],
             "--save-copy", str(target)], encoding="utf-8"))
        return target, plan

    graded, plan = update(room, "graded-video", video, grade)
    clips = json.loads(graded.read_text(encoding="utf-8"))["project"]["clips"]
    require(clips[0] == dict(video, grade=grade) and clips[1:] == document["project"]["clips"][1:]
            and plan["focusClip"] == video["id"], "Color grade changed the source, timing or neighboring clips")
    bypassed, _ = update(graded, "grade-bypassed", video, dict(off=True))
    require(json.loads(bypassed.read_text(encoding="utf-8"))["project"]["clips"][0]["grade"] == dict(grade, off=True),
            "Turning off grade discarded adjustments")
    rejected = room.with_name("grade-rejected.room")
    for clip, data in ((audio, grade), (video, dict(exposure=99)), (video, dict(shadows="invalid"))):
        invalid = subprocess.run([*invocation, "--clip-grade", json.dumps(data), "--selected-clip", clip["id"],
                                  "--save-copy", str(rejected)], capture_output=True)
        require(invalid.returncode != 0 and not rejected.exists(), "An invalid color adjustment was saved")
    cube = room.with_name("batch grade identity.cube")
    cube.write_text("LUT_3D_SIZE 2\n" + "".join(f"{r} {g} {b}\n"
                    for b in (0, 1) for g in (0, 1) for r in (0, 1)), encoding="utf-8")
    batch = room.with_name("batch graded.room")
    ids = [clip["id"] for clip in document["project"]["clips"] if clip["kind"] == "video"]
    updates = dict(clip_ids=ids, look=str(cube), look_intensity=0.5, midtones_level=12)
    result = json.loads(subprocess.check_output(
        [*invocation, "--set-grades", json.dumps(updates), "--save-copy", str(batch)]))
    require([clip["id"] for clip in result["editResult"]["clips"]] == ids
            and all(clip["grade"]["lookIntensity"] == 0.5 and clip["grade"]["midtonesLevel"] == 12
                    for clip in result["editResult"]["clips"]),
            "Batch grade did not apply the LUT and color settings to both clips")
    invalid_batch = dict(updates, clip_ids=[ids[0], audio["id"]])
    invalid = subprocess.run([*invocation, "--set-grades", json.dumps(invalid_batch),
                              "--save-copy", str(rejected)], capture_output=True)
    require(invalid.returncode != 0 and not rejected.exists(), "An invalid batch saved a partially graded project")
    require(room.read_bytes() == before, "Color correction changed the original project")

    if melt is None:
        return

    def render(source, name, *options, sampling="scale=1:1"):
        output = room.with_name(name)
        subprocess.run([*command, str(source), "--render", str(output), "--melt", melt, *options], check=True)
        return ffmpeg(tool, "-i", str(output), "-vf", sampling, "-pix_fmt", "rgb24",
                      "-f", "rawvideo", "-threads", "1", "-")

    gray = render(graded, "grade-gray.png", "--frame", "22")
    require(len(gray) == 3 and 30 < min(gray) and max(gray) - min(gray) <= 5,
            "Saturation did not produce a neutral preview")
    verify_pixel(15, render(bypassed, "grade-disabled.png", "--frame", "22"))
    cut = render(graded, "grade-range.mp4", "--export-range", "19", "26")
    require(len(cut) == 21 and all(max(cut[i:i + 3]) - min(cut[i:i + 3]) <= 5 for i in range(0, len(cut), 3)),
            "Marked export did not retain the correction")

    solid = dict(video, kind="solid", assetID=None, color=dict(r=0.45, g=0.45, b=0.45, a=1))
    project = document["project"]
    project["clips"] = [solid]
    neutral = room.with_name("grade-neutral-solid.room")
    neutral.write_text(json.dumps(document), encoding="utf-8")
    warm, _ = update(neutral, "grade-warm-solid", solid,
                     dict(shadows={"x": 1, "y": 0}, shadowsLevel=30, exposure=0.3))
    pixels = render(warm, "grade-warm.png", "--frame", "22")
    require(pixels[0] - max(pixels[1:]) > 23 and pixels[0] > 155, "Tonal wheels did not tint and lift the solid")

    alpha_source = room.with_name("framing-alpha-source.room")
    still = json.loads(alpha_source.read_text(encoding="utf-8"))["project"]["clips"][-1]
    alpha, _ = update(alpha_source, "graded-alpha", still, grade)
    isolated = json.loads(alpha.read_text(encoding="utf-8"))
    isolated["project"]["clips"] = [isolated["project"]["clips"][-1]]
    black_background = room.with_name("grade-alpha-over-black.room")
    black_background.write_text(json.dumps(isolated), encoding="utf-8")
    center = "crop=2:2:80:44,scale=1:1"
    mix = render(alpha, "grade-transparency.png", "--frame", "22", sampling=center)
    bare = render(black_background, "grade-transparency-black.png", "--frame", "22", sampling=center)
    require(85 < mix[0] - bare[0] < 145 and max(bare) < 110,
            f"Grade changed the still image's alpha channel: {tuple(mix)} over red, {tuple(bare)} over black")


def verify_builtin_looks(room, invocation, tool, melt=None):
    command = invocation[:-1]
    document = json.loads(room.read_text(encoding="utf-8"))
    clip = document["project"]["clips"][0]
    solid = dict(clip, kind="solid", assetID=None, color=dict(r=0.45, g=0.45, b=0.45, a=1))
    document["project"]["clips"] = [solid]
    neutral = room.with_name("look-neutral.room")
    neutral.write_text(json.dumps(document), encoding="utf-8")

    def update(source, name, grade):
        output = room.with_name(name + ".room")
        plan = json.loads(subprocess.check_output(
            [*command, str(source), "--selected-clip", clip["id"], "--clip-grade", json.dumps(grade),
             "--save-copy", str(output)], encoding="utf-8"))
        require(plan["focusClip"] == clip["id"], "Setting a look moved selection")
        return output

    names = ("Warm film", "Golden hour", "Film print", "Teal and orange", "Pastel",
             "Bleach bypass", "Mono", "Cool night", "Faded")
    variants = {}
    for index, name in enumerate(names):
        grade = dict(look=name, lookIntensity=1)
        variant = update(neutral, f"look-{index}", grade)
        variants[name] = variant
        require(json.loads(variant.read_text(encoding="utf-8"))["project"]["clips"] == [dict(solid, grade=grade)],
                f"Look {name} did not round-trip in the project")
    half = update(neutral, "look-half", dict(look="Warm film", lookIntensity=0.5))
    off = update(neutral, "look-zero", dict(look="Warm film", lookIntensity=0))
    mono = update(room, "look-mono", dict(look="Mono", lookIntensity=1))
    warmer_mono = update(mono, "look-mono-grade", dict(temperature=40))

    if melt is None:
        return

    def sample(project, label):
        output = room.with_name(label + ".png")
        subprocess.run([*command, str(project), "--render", str(output), "--melt", melt, "--frame", "22"],
                       check=True)
        return ffmpeg(tool, "-i", str(output), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                      "-f", "rawvideo", "-threads", "1", "-")

    base = sample(neutral, "look-neutral-frame")
    warm = sample(variants["Warm film"], "look-warm-frame")
    cool = sample(variants["Cool night"], "look-cool-frame")
    partial = sample(half, "look-half-frame")
    require(warm[0] > partial[0] > base[0] and warm[0] - warm[2] > 20
            and cool[2] - cool[0] > 15 and sample(off, "look-zero-frame") == base,
            "Look intensity or color direction does not match the built-in recipe")
    print_frame = sample(variants["Film print"], "look-print-frame")
    require(len(print_frame) == 3 and sum(abs(a - b) for a, b in zip(print_frame, base)) > 30,
            "Film print rendered as the original image")
    monochrome = sample(mono, "look-mono-frame")
    tinted = sample(warmer_mono, "look-mono-grade-frame")
    require(max(monochrome) - min(monochrome) <= 5 and tinted[0] - tinted[2] > 20,
            "The look was not applied before the clip's color adjustments")


def verify_custom_lut(room, invocation, tool, melt=None):
    command = invocation[:-1]
    project = json.loads(room.read_text(encoding="utf-8"))
    clip = project["project"]["clips"][0]
    project["project"]["clips"] = [
        dict(clip, kind="solid", assetID=None, color=dict(r=0.15, g=0.45, b=0.85, a=1))
    ]
    source = room.with_name("lut-original")
    source.mkdir()
    original = source / "original.room"
    original.write_text(json.dumps(project), encoding="utf-8")
    cube = source / "Swap channels.cube"
    cube.write_text('# © example\nTITLE "Swapped"\nDOMAIN_MIN 0 0 0\nLUT_3D_SIZE\t2 # red fastest\n'
                    + "".join(f"{blue} {green} {red}\n" for blue in range(2) for green in range(2)
                              for red in range(2)), encoding="latin-1")
    malformed = source / "Incomplete.cube"
    malformed.write_text("LUT_3D_SIZE 2\n1 1 1\n", encoding="ascii")
    for path, error in ((source / "absent.cube", "existing .cube"), (malformed, "RGB samples")):
        rejected = subprocess.run(
            [*command, str(original), "--selected-clip", clip["id"], "--clip-grade", json.dumps(dict(look=str(path))),
             "--save-copy", str(source / "rejected.room")], capture_output=True, text=True)
        require(rejected.returncode != 0 and error in rejected.stderr and not (source / "rejected.room").exists(),
                "Invalid LUT created a project or failed without an explanation")

    def update(project, output, **grade):
        subprocess.run([*command, str(project), "--selected-clip", clip["id"], "--clip-grade", json.dumps(grade),
                        "--save-copy", str(output)], capture_output=True, check=True)

    graded = source / "graded.room"
    update(original, graded, look=str(cube), lookIntensity=1)
    half = source / "half.room"
    update(graded, half, lookIntensity=0.5)
    changed = source / "changed.room"
    update(graded, changed, look="Film print")
    cleared_grade = json.loads(changed.read_text(encoding="utf-8"))["project"]["clips"][0]["grade"]
    require("lookRelativePath" not in cleared_grade and cleared_grade["look"] == "Film print",
            "Changing to a built-in look kept the old file reference")

    destination = room.with_name("lut-save-as")
    destination.mkdir()
    saved = destination / "saved.room"
    subprocess.run([*command, str(graded), "--copy-project", str(saved)], check=True, capture_output=True)
    saved_grade = json.loads(saved.read_text(encoding="utf-8"))["project"]["clips"][0]["grade"]
    require(saved_grade == dict(look=str(cube), lookRelativePath="../lut-original/Swap channels.cube",
                                lookIntensity=1), "Save As lost the relative LUT path")

    pasted = destination / "pasted.room"
    blank = destination / "blank.room"
    subprocess.run([*command, str(blank), "--new"], capture_output=True, check=True)
    subprocess.run([*command, str(blank), "--paste-clips", "0", str(graded), clip["id"], "other",
                    "--save-copy", str(pasted)], capture_output=True, check=True)
    pasted_grade = json.loads(pasted.read_text(encoding="utf-8"))["project"]["clips"][0]["grade"]
    require(pasted_grade == saved_grade, "Cross-project paste changed the LUT reference")

    relocated = room.with_name("lut-relocated")
    relocated.mkdir()
    new_source = source.rename(relocated / source.name)
    new_destination = destination.rename(relocated / destination.name)

    if melt is None:
        return

    def sample(project, output):
        subprocess.run([*command, str(project), "--render", str(output), "--melt", melt, "--frame", "22"], check=True)
        return ffmpeg(tool, "-i", str(output), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                      "-f", "rawvideo", "-threads", "1", "-")

    base = sample(new_source / original.name, relocated / "original.png")
    swapped = sample(new_destination / saved.name, relocated / "swapped.png")
    partial = sample(new_source / half.name, relocated / "half.png")
    require(base[2] - base[0] > 140 and swapped[0] - swapped[2] > 140
            and abs(swapped[1] - base[1]) < 10 and abs(partial[2] - partial[0]) < 10,
            "The relocated .cube did not interpolate and blend red and blue correctly")
    (new_source / cube.name).rename(new_source / "offline.cube")
    require(sample(new_destination / saved.name, relocated / "offline.png") == base,
            "A missing LUT blocked or changed the original image")


def verify_hue_saturation(room, invocation, tool, melt=None):
    command = invocation[:-1]
    original = room.read_bytes()
    clips = json.loads(original)["project"]["clips"]
    video, audio = clips[0], clips[2]
    adjustments = dict(on=True, shifts={"reds": dict(hue=120, saturation=0, lightness=0)})

    def update(source, label, target, effect):
        destination = room.with_name(label + ".room")
        plan = json.loads(subprocess.check_output(
            [*command, str(source), "--clip-hue-saturation", json.dumps(effect), "--selected-clip", target["id"],
             "--save-copy", str(destination)], encoding="utf-8"))
        require(plan["focusClip"] == target["id"], "Hue/Saturation changed the selected clip")
        return destination

    colored = update(room, "hue-red-to-green", video, adjustments)
    require(json.loads(colored.read_text(encoding="utf-8"))["project"]["clips"]
            == [dict(video, hueSaturation=adjustments), *clips[1:]], "Hue/Saturation changed other clip settings")
    disabled = update(colored, "hue-disabled", video, dict(adjustments, on=False))
    removed = update(disabled, "hue-removed", video, None)
    require("hueSaturation" not in json.loads(removed.read_text(encoding="utf-8"))["project"]["clips"][0],
            "Removing Hue/Saturation left its settings active")
    rejected = room.with_name("hue-rejected.room")
    for target, effect in ((audio, adjustments), (video, dict(shifts={"red": dict(hue=120)})),
                           (video, dict(shifts={"reds": dict(saturation=101)}))):
        result = subprocess.run([*invocation, "--clip-hue-saturation", json.dumps(effect), "--selected-clip",
                                 target["id"], "--save-copy", str(rejected)], capture_output=True)
        require(result.returncode and not rejected.exists(), "An invalid Hue/Saturation edit was saved")
    require(room.read_bytes() == original, "Hue/Saturation changed the original project")

    if melt is None:
        return

    def sample(source, label, at="22", sampling="scale=1:1"):
        output = room.with_name(label + ".png")
        subprocess.run([*command, str(source), "--render", str(output), "--melt", melt, "--frame", at], check=True)
        return ffmpeg(tool, "-i", str(output), "-vf", sampling, "-pix_fmt", "rgb24",
                      "-f", "rawvideo", "-threads", "1", "-")

    original_red = sample(room, "hue-original")
    shifted = sample(colored, "hue-shifted")
    require(shifted[1] > 205 and max(shifted[0], shifted[2]) < 25, "The Reds hue shift did not produce green")
    require(sample(disabled, "hue-bypass") == original_red and sample(removed, "hue-clear") == original_red,
            "Bypassing and removing Hue/Saturation did not restore the original")
    require(sample(colored, "hue-blue-unchanged", "40") == sample(room, "hue-blue-reference", "40"),
            "Shifting Reds affected a blue clip")

    grade_before = room.with_name("hue-with-grade.room")
    subprocess.run([*command, str(colored), "--clip-grade", '{"saturation":-100}', "--selected-clip", video["id"],
                    "--save-copy", str(grade_before)], capture_output=True, check=True)
    gray = sample(grade_before, "hue-grade-first")
    require(max(gray) - min(gray) <= 5, "Hue/Saturation ran ahead of the clip grade")

    alpha_source = room.with_name("framing-alpha-source.room")
    still = json.loads(alpha_source.read_text(encoding="utf-8"))["project"]["clips"][-1]
    alpha = update(alpha_source, "hue-green-to-blue", still,
                   dict(shifts={"greens": dict(hue=120, lightness=25)}))
    mixed = sample(alpha, "hue-alpha", sampling="crop=2:2:80:44,scale=1:1")
    require(70 < mixed[0] < 200 and mixed[2] > 95 and mixed[1] < 55,
            f"Hue/Saturation changed the still's alpha or failed to rotate its hue: {tuple(mixed)}")


def verify_levels(room, invocation, tool, melt=None):
    command = invocation[:-1]
    original = room.read_bytes()
    video, _, audio, _ = json.loads(original)["project"]["clips"]

    def update(source, name, target, option, effect):
        destination = room.with_name(name + ".room")
        plan = json.loads(subprocess.check_output(
            [*command, str(source), option, json.dumps(effect), "--selected-clip", target["id"],
             "--save-copy", str(destination)], encoding="utf-8"))
        require(plan["focusClip"] == target["id"], "Levels changed the selected clip")
        return destination

    gray = update(room, "levels-gray", video, "--clip-grade", dict(saturation=-100, exposure=1))
    settings = dict(on=True, black=32, white=230, midtones=2)
    lifted = update(gray, "levels-lifted", video, "--clip-levels", settings)
    linear = update(gray, "levels-linear", video, "--clip-levels", dict(settings, midtones=None))
    white = update(gray, "levels-white", video, "--clip-levels", dict(settings, black=0, white=50))
    black = update(gray, "levels-black", video, "--clip-levels", dict(settings, black=200, white=255))
    bypassed = update(lifted, "levels-bypassed", video, "--clip-levels", dict(settings, on=False))
    removed = update(bypassed, "levels-removed", video, "--clip-levels", None)
    require(json.loads(bypassed.read_text(encoding="utf-8"))["project"]["clips"][0]["levels"]
            == dict(settings, on=False), "Bypassing levels discarded the values")
    require("levels" not in json.loads(removed.read_text(encoding="utf-8"))["project"]["clips"][0],
            "Removing levels left its settings behind")

    rejected = room.with_name("levels-rejected.room")
    for target, value in ((audio, settings), (video, dict(settings, white=31)),
                          (video, dict(settings, midtones=0))):
        result = subprocess.run([*invocation, "--clip-levels", json.dumps(value), "--selected-clip",
                                 target["id"], "--save-copy", str(rejected)], capture_output=True)
        require(result.returncode and not rejected.exists(), "Invalid levels were written to the project")
    require(room.read_bytes() == original, "Levels changed the original project")

    if melt is None:
        return

    def sample(source, name):
        output = room.with_name(name + ".png")
        subprocess.run([*command, str(source), "--render", str(output), "--melt", melt, "--frame", "22"], check=True)
        return ffmpeg(tool, "-i", str(output), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                      "-f", "rawvideo", "-threads", "1", "-")

    reference = sample(gray, "levels-reference")
    lowered = sample(linear, "levels-adjusted")
    brightened = sample(lifted, "levels-brightened")
    require(90 < reference[0] < 140 and 70 < lowered[0] < reference[0] - 3
            and brightened[0] > reference[0] + 25 and max(brightened) - min(brightened) <= 5,
            f"Levels did not remap the grade using black, white and gamma: {reference}, {lowered}, {brightened}")
    require(min(sample(white, "levels-white-point")) >= 245 and max(sample(black, "levels-black-point")) <= 10,
            "Levels did not clip values above white and below black")
    require(sample(bypassed, "levels-disabled") == reference and sample(removed, "levels-clear") == reference,
            "Bypassing or removing levels changed the clip grade")

    muted_hue = update(room, "levels-hue", video, "--clip-hue-saturation",
                       dict(shifts={"master": dict(lightness=-50)}))
    muted_hue = update(muted_hue, "levels-after-hue", video, "--clip-levels", dict(black=150, white=255))
    require(max(sample(muted_hue, "levels-hue-before-levels")) <= 10, "Levels ran ahead of Hue/Saturation")


def verify_green_screen(room, invocation, tool, melt=None):
    command = invocation[:-1]
    document = json.loads(room.read_text(encoding="utf-8"))
    lower, upper, audio, _ = document["project"]["clips"]
    upper = dict(upper, start=0.5, duration=1.5, sourceStart=0, linkID=None)
    document["project"]["clips"] = [lower, upper]
    source = room.with_name("screen-raw.room")
    source.write_text(json.dumps(document), encoding="utf-8")
    key = dict(on=True, blue=False, threshold=40, feather=10)

    def update(project, label, target, effect):
        output = room.with_name(label + ".room")
        plan = json.loads(subprocess.check_output(
            [*command, str(project), "--clip-green-screen", json.dumps(effect), "--selected-clip", target["id"],
             "--save-copy", str(output)], encoding="utf-8"))
        require(plan["focusClip"] == target["id"], "Green screen changed the selected clip")
        return output

    green = update(source, "screen-green", upper, key)
    blue = update(source, "screen-blue", upper, dict(key, blue=True))
    disabled = update(green, "screen-disabled", upper, dict(key, on=False))
    require(json.loads(disabled.read_text(encoding="utf-8"))["project"]["clips"]
            == [lower, dict(upper, greenScreen=dict(key, on=False))], "Bypass lost a screen setting or changed timing")
    removed = update(green, "screen-removed", upper, None)
    require("greenScreen" not in json.loads(removed.read_text(encoding="utf-8"))["project"]["clips"][1],
            "Removing green screen kept the effect")
    for target, effect in ((upper, dict(key, feather=101)), (upper, dict(key, blue="false")), (audio, key)):
        rejected = room.with_name("screen-rejected.room")
        result = subprocess.run([*invocation, "--clip-green-screen", json.dumps(effect),
                                 "--selected-clip", target["id"], "--save-copy", str(rejected)], capture_output=True)
        require(result.returncode and not rejected.exists(), "An invalid green screen edit was saved")

    alpha_project = room.with_name("framing-alpha-source.room")
    alpha_document = json.loads(alpha_project.read_text(encoding="utf-8"))
    image = room.parent / "media & clips" / "split alpha.png"
    ffmpeg(tool, "-f", "lavfi", "-i",
           "color=c=yellow@0.5:s=80x80:d=0.1,format=rgba,drawbox=x=0:y=0:w=40:h=80:color=green@0.5:t=fill:replace=1",
           "-frames:v", "1", "-threads", "1", str(image))
    asset = alpha_document["project"]["assets"][-1]
    asset.update(path=str(image), relativePath=image.relative_to(room.parent).as_posix())
    still = alpha_document["project"]["clips"][-1]
    alpha_source = room.with_name("screen-alpha-original.room")
    alpha_source.write_text(json.dumps(alpha_document), encoding="utf-8")
    alpha = update(alpha_source, "screen-alpha", still, key)

    if melt is None:
        return

    def sample(project, name, at="22", crop="scale=1:1"):
        output = room.with_name(name + ".png")
        subprocess.run([*command, str(project), "--render", str(output), "--melt", melt, "--frame", at], check=True)
        return ffmpeg(tool, "-i", str(output), "-vf", crop, "-pix_fmt", "rgb24",
                      "-f", "rawvideo", "-threads", "1", "-")

    raw = sample(source, "screen-raw-green")
    verify_pixel(15, sample(green, "screen-green-frame"))
    verify_pixel(45, sample(green, "screen-green-keep-blue", "34"))
    verify_pixel(15, sample(blue, "screen-blue-frame", "34"))
    kept_green = sample(blue, "screen-blue-keep-green")
    require(kept_green[1] > 100 and max(kept_green[0], kept_green[2]) < 25, "Blue key removed green footage")
    require(raw == sample(disabled, "screen-bypass") == sample(removed, "screen-clear"),
            "Bypassing the key did not restore the screen")
    green_side = sample(alpha, "screen-alpha-keyed", crop="crop=2:2:50:44,scale=1:1")
    yellow_side = sample(alpha, "screen-alpha-kept", crop="crop=2:2:100:44,scale=1:1")
    verify_pixel(15, green_side)
    require(yellow_side[0] > 205 and 95 < yellow_side[1] < 170 and yellow_side[2] < 25,
            f"Keying changed transparency outside the selected color: {tuple(yellow_side)}")


def verify_mask(room, invocation, tool, melt=None):
    command = invocation[:-1]
    before = room.read_bytes()
    lower, video, audio, locked = json.loads(before)["project"]["clips"]
    effect = dict(on=True, x=0.5, y=0.5, width=0.5, height=0.5, rotation=0,
                  corners=0, feather=0, keepOutside=False)

    def update(source, label, target, settings):
        output = room.with_name(label + ".room")
        plan = json.loads(subprocess.check_output(
            [*command, str(source), "--clip-mask", json.dumps(settings), "--selected-clip", target["id"],
             "--save-copy", str(output)], encoding="utf-8"))
        require(plan["focusClip"] == target["id"], "The mask edit changed the selected clip")
        return output

    rectangle = update(room, "mask-rectangle", video, effect)
    require(json.loads(rectangle.read_text(encoding="utf-8"))["project"]["clips"]
            == [lower, dict(video, mask=effect), audio, locked], "Mask changed timing or neighboring clips")
    outside = update(room, "mask-outside", video, dict(effect, keepOutside=True))
    rotated = update(room, "mask-rotated", video, dict(effect, width=0.6, height=0.3, rotation=90))
    rounded = update(room, "mask-rounded", video, dict(effect, width=0.4, height=64 / 90, corners=100))
    feathered = update(room, "mask-feathered", video, dict(effect, feather=200))
    disabled = update(rectangle, "mask-disabled", video, dict(effect, on=False))
    removed = update(rectangle, "mask-removed", video, None)
    require("mask" not in json.loads(removed.read_text(encoding="utf-8"))["project"]["clips"][1],
            "Removing the mask kept its settings")

    moved = room.with_name("mask-moved.room")
    subprocess.run([*command, str(rectangle), "--clip-framing", "0.7", "0.22", "0.1", "--selected-clip",
                    video["id"], "--save-copy", str(moved)], check=True, capture_output=True)
    alpha_source = room.with_name("framing-alpha-source.room")
    still = json.loads(alpha_source.read_text(encoding="utf-8"))["project"]["clips"][-1]
    still_mask = update(alpha_source, "mask-on-alpha", still, dict(effect, x=0.35, width=0.25))
    rejected = room.with_name("mask-rejected.room")
    for target, settings in ((audio, effect), (video, dict(effect, width=0)), (video, dict(effect, corners=101))):
        result = subprocess.run([*invocation, "--clip-mask", json.dumps(settings), "--selected-clip", target["id"],
                                 "--save-copy", str(rejected)], capture_output=True)
        require(result.returncode and not rejected.exists(), "An invalid mask was saved")
    require(room.read_bytes() == before, "Mask editing changed the original project")

    if melt is None:
        return

    def samples(source, label, positions, at="40"):
        output = room.with_name(label + ".png")
        subprocess.run([*command, str(source), "--render", str(output), "--melt", melt, "--frame", at], check=True)
        return [ffmpeg(tool, "-i", str(output), "-vf", f"crop=2:2:{x}:{y},scale=1:1", "-pix_fmt", "rgb24",
                       "-f", "rawvideo", "-threads", "1", "-") for x, y in positions]

    center = (80, 44)
    for source, label, inside, outside_point in (
            (rectangle, "rectangle", center, (22, 44)),
            (outside, "inverted", (22, 44), center),
            (rotated, "rotated", (80, 76), (112, 44)),
            (rounded, "rounded", center, (104, 68)),
            (moved, "transformed", (116, 54), (76, 44))):
        kept, hidden = samples(source, "mask-frame-" + label, (inside, outside_point))
        verify_pixel(45, kept)
        verify_pixel(15, hidden)

    inner, edge = samples(feathered, "mask-frame-feather", (center, (112, 44)))
    verify_pixel(45, inner)
    require(40 < edge[0] < 220 and 30 < edge[2] < 225, f"Feather did not mix both clips: {tuple(edge)}")
    for source, name in ((disabled, "bypass"), (removed, "clear")):
        verify_pixel(45, samples(source, "mask-frame-" + name, ((22, 44),))[0])

    translucent, hidden = samples(still_mask, "mask-frame-alpha", ((50, 44), (92, 44)), at="22")
    verify_pixel(15, hidden)
    require(70 < translucent[0] < 190 and 40 < translucent[1] < 110 and translucent[2] < 40,
            f"Mask changed image transparency or the fitted placement: {tuple(translucent)}")


def verify_drop_shadow(room, invocation, tool, melt=None):
    command = invocation[:-1]
    mask_source = room.with_name("mask-rectangle.room")
    clips = json.loads(mask_source.read_text(encoding="utf-8"))["project"]["clips"]
    video, audio = clips[1:3]
    color = dict(r=0, g=1, b=0, a=1)
    shadow = dict(on=True, color=color, opacity=0.85, blur=0, distance=120)

    def update(source, label, option, target, values):
        output = room.with_name(label + ".room")
        plan = json.loads(subprocess.check_output(
            [*command, str(source), option, json.dumps(values), "--selected-clip", target["id"],
             "--save-copy", str(output)], encoding="utf-8"))
        require(plan["focusClip"] == target["id"], "Drop shadow changed the selected clip")
        return output

    def set_shadow(source, label, values):
        return update(source, label, "--clip-drop-shadow", video, values)

    sharp = set_shadow(mask_source, "shadow-sharp", shadow)
    blurred = set_shadow(sharp, "shadow-blurred", dict(shadow, blur=120))
    bypass = set_shadow(sharp, "shadow-bypass", dict(shadow, on=False))
    cleared = set_shadow(sharp, "shadow-removed", None)
    mask_override = update(sharp, "shadow-mask-override", "--clip-mask", video,
                           dict(video["mask"], x=0.5, y=0.5, width=0.7, height=0.6, shadow=100))
    require(json.loads(bypass.read_text(encoding="utf-8"))["project"]["clips"]
            == [clips[0], dict(video, dropShadow=dict(shadow, on=False)), *clips[2:]],
            "Disabling drop shadow changed the clip or discarded its style")
    require("dropShadow" not in json.loads(cleared.read_text(encoding="utf-8"))["project"]["clips"][1],
            "Clearing drop shadow kept its parameters")
    rejected = room.with_name("shadow-rejected.room")
    for target, settings in ((audio, shadow), (video, dict(shadow, blur=-1)), (video, dict(shadow, opacity=1.01))):
        result = subprocess.run([*invocation, "--clip-drop-shadow", json.dumps(settings), "--selected-clip",
                                 target["id"], "--save-copy", str(rejected)], capture_output=True)
        require(result.returncode and not rejected.exists(), "An invalid clip shadow was saved")

    if melt is None:
        return

    def sample(project, label, points, frame="40"):
        output = room.with_name(label + ".png")
        subprocess.run([*command, str(project), "--render", str(output), "--melt", melt, "--frame", frame],
                       check=True)
        return [ffmpeg(tool, "-i", str(output), "-vf", f"crop=2:2:{x}:{y},scale=1:1", "-pix_fmt", "rgb24",
                       "-f", "rawvideo", "-threads", "1", "-") for x, y in points]

    points = ((80, 44), (80, 72), (80, 80), (10, 72))
    picture, cast, edge, far = sample(sharp, "shadow-frame-sharp", points)
    verify_pixel(45, picture)
    verify_pixel(15, edge)
    verify_pixel(15, far)
    require(cast[1] > 155 and cast[0] < 80 and cast[2] < 30, f"Shadow did not follow the mask: {tuple(cast)}")
    stilled, softened, outside, unchanged = sample(blurred, "shadow-frame-blur", points)
    verify_pixel(45, stilled)
    verify_pixel(15, unchanged)
    require(0 < outside[1] < softened[1] < cast[1] and far[0] > outside[0] > cast[0],
            f"Blur did not soften and spread the shadow: {tuple(softened)}, {tuple(outside)}")
    for project, label in ((bypass, "shadow-frame-bypass"), (cleared, "shadow-frame-clear")):
        verify_pixel(15, sample(project, label, (points[1],))[0])
    gray_shadow = sample(mask_override, "shadow-frame-override", ((80, 72),))[0]
    require(gray_shadow[1] < 25 and 65 < gray_shadow[0] < 220,
            f"The mask shadow did not override the clip's green shadow: {tuple(gray_shadow)}")


def verify_speed_ramp(room, invocation, tool, melt=None):
    command = invocation[:-1]
    document = json.loads(room.read_text(encoding="utf-8"))
    project = document["project"]
    _, picture, audio, _ = project["clips"]
    picture = dict(picture, start=0, sourceStart=0, duration=1.5)
    audio = dict(audio, start=0, duration=1.5)
    project["clips"] = [picture, audio]
    original = room.with_name("ramp-original.room")
    original.write_text(json.dumps(document), encoding="utf-8")
    values = dict(inFrom=0.25, inTo=0.65, outFrom=0.95, outTo=1.35, startSpeed=0.5, endSpeed=2)

    def edit(source, label, *options):
        output = room.with_name(label + ".room")
        plan = json.loads(subprocess.check_output(
            [*command, str(source), *options, "--selected-clip", picture["id"], "--save-copy", str(output)],
            encoding="utf-8"))
        clips = json.loads(output.read_text(encoding="utf-8"))["project"]["clips"]
        return output, plan, clips

    ramped, plan, clips = edit(original, "ramp-applied", "--speed-ramp", json.dumps(values))
    require(all(clip["ramp"] == values and clip["duration"] == clips[0]["duration"] for clip in clips)
            and 48 <= plan["frames"] <= 61 and plan["focusClip"] == picture["id"],
            "Applying the ramp failed to retime linked audio and video together")
    _, timed_plan, timed = edit(original, "ramp-source-seconds", "--set-speed-ramp",
                               json.dumps({"from": 0.55, "to": 1.05, "speed": 2, "around": 1, "ease": 0.2}))
    points = {"inFrom": 0.35, "inTo": 0.55, "outFrom": 1.05, "outTo": 1.25, "startSpeed": 1, "endSpeed": 1}
    require(timed_plan["editResult"]["clips"] == timed and all(clip["speed"] == 2 and
            all(abs(clip["ramp"][key] - value) < 1e-9 for key, value in points.items()) for clip in timed),
            "Source-time ramp did not compute the requested marks for linked clips")

    split, _, pieces = edit(ramped, "ramp-split", "--split-frame", "23")
    right = [clip for clip in pieces if clip["start"] > 0]
    require(len(right) == 2 and all(0.3 < clip["sourceStart"] < 0.5 and clip["ramp"] == values for clip in right)
            and len({clip["linkID"] for clip in right}) == 1,
            "Splitting lost the source-time ramp or broke the linked pair")
    head, _, head_clips = edit(ramped, "ramp-head", "--trim-head", "23")
    require(all(abs(clip["sourceStart"] - right[0]["sourceStart"]) < 1e-8 for clip in head_clips),
            "Head trim did not use the same source time as a split")
    reversed_room, _, reversed_clips = edit(ramped, "ramp-reversed", "--reverse-clip")
    require(all(clip["reversed"] and clip["ramp"]["startSpeed"] == 2 and clip["ramp"]["endSpeed"] == 0.5
                and clip["ramp"]["inTo"] > clip["ramp"]["inFrom"] for clip in reversed_clips),
            "Reversing failed to mirror the speed curve")
    _, fast_plan, fast_clips = edit(ramped, "ramp-faster-middle", "--clip-speed", "1.5")
    require(fast_plan["frames"] < plan["frames"] and all(clip["ramp"] == values and clip["speed"] == 1.5
                                                        for clip in fast_clips),
            "Changing the middle speed discarded the curve or did not retime the footage")
    frozen, _, frozen_clips = edit(ramped, "ramp-freeze", "--freeze-frame", "23", "0.2")
    held = next(clip for clip in frozen_clips if clip.get("freeze"))
    require(abs(held["sourceStart"] - right[0]["sourceStart"]) < 1e-8 and "ramp" not in held,
            "Freeze held a different source frame from the ramped cut")
    cleared, clear_plan, clear_clips = edit(ramped, "ramp-cleared", "--speed-ramp", "null")
    require(all("ramp" not in clip for clip in clear_clips) and abs(clear_plan["frames"] - 45) <= 1,
            "Removing the ramp failed to restore the footage span at constant speed")
    rejected = room.with_name("ramp-rejected.room")
    for invalid in (dict(values, startSpeed=0), dict(values, outFrom=0.3), dict(values, inTo="nan")):
        result = subprocess.run([*command, str(original), "--speed-ramp", json.dumps(invalid),
                                 "--selected-clip", picture["id"], "--save-copy", str(rejected)],
                                capture_output=True)
        require(result.returncode and not rejected.exists(), "Invalid ramp points or rates were written")

    if melt is None:
        return

    def sample(project, label, position):
        output = room.with_name(label + ".png")
        subprocess.run([*command, str(project), "--render", str(output), "--melt", melt, "--frame", str(position)],
                       check=True)
        return ffmpeg(tool, "-i", str(output), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                      "-f", "rawvideo", "-threads", "1", "-")

    before_cut = sample(ramped, "ramp-twenty-three", 23)
    require(before_cut[1] > 100 and max(before_cut[0], before_cut[2]) < 25,
            "The eased slow start did not retain the first part of the source")
    verify_pixel(45, sample(original, "ramp-original-frame", 23))
    verify_pixel(45, sample(ramped, "ramp-after-change", 33))
    verify_pixel(45, sample(reversed_room, "ramp-reversed-head", 2))
    terminal = sample(reversed_room, "ramp-reversed-tail", plan["frames"] - 2)
    require(terminal[1] > 100 and max(terminal[0], terminal[2]) < 25,
            "The reversed ramp did not end on the initial source footage")
    require(sample(split, "ramp-split-seek", 23) == before_cut == sample(head, "ramp-head-seek", 23),
            "Split or trim changed the displayed source frame")
    held_pixel = sample(frozen, "ramp-held-frame", 25)
    require(held_pixel[1] > 100 and max(held_pixel[0], held_pixel[2]) < 25,
            "Freeze lost the ramped source image")

    marked = room.with_name("ramp-marked.mp4")
    subprocess.run([*command, str(ramped), "--render", str(marked), "--melt", melt, "--export-range", "22", "36"],
                   check=True)
    pixels = ffmpeg(tool, "-i", str(marked), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                    "-f", "rawvideo", "-threads", "1", "-")
    require(len(pixels) == 42 and pixels[1] > 100 and pixels[-1] > 200,
            "Marked export restarted the ramp at the wrong source time")

    sound = room.with_name("ramp-pitch.wav")
    subprocess.run([*command, str(ramped), "--render", str(sound), "--melt", melt], check=True)
    with wave.open(str(sound)) as pcm:
        require(pcm.getframerate() == 48000 and pcm.getnchannels() == 2, "Unexpected retimed audio format")
        waveform = [pair[0] for pair in struct.iter_unpack("<hh", pcm.readframes(pcm.getnframes()))]
    for start in (4000, 54000, 68000):
        segment = waveform[start:start + 4800]
        count = sum(a < 0 <= b for a, b in zip(segment, segment[1:]))
        require(40 <= count <= 49 and max(segment) > 120,
                f"Variable speed changed the 440 Hz source pitch near sample {start}: {count * 10} Hz")


def verify_captions(room, invocation, tool, melt=None):
    command = invocation[:-1]
    original = room.read_bytes()
    document = json.loads(original)
    video, audio = document["project"]["clips"][1:3]
    source = room.with_name("caption-source.room")
    width, height = 320, 180
    document["project"].update(width=width, height=height)
    source.write_text(json.dumps(document), encoding="utf-8")
    script = dict(language="en-US", words=[dict(start=0.12, end=0.36, text="FIRST"),
                                           dict(start=0.46, end=0.71, text="<SECOND>")])
    transcript = room.with_name("timed caption transcript.json")
    transcript.write_text(json.dumps(script), encoding="utf-8")

    def update(source, label, *options):
        output = room.with_name(label + ".room")
        plan = json.loads(subprocess.check_output([*command, str(source), *options, "--save-copy", str(output)],
                                                  encoding="utf-8"))
        return output, plan

    def segments(plan):
        return plan["captionSegments"]

    captioned, plan = update(source, "captions-imported", "--attach-transcript", str(transcript),
                             "--selected-clip", video["id"])
    saved = json.loads(captioned.read_text(encoding="utf-8"))["project"]
    narrating = next(asset for asset in saved["assets"] if asset["id"] == audio["assetID"])
    require(narrating["transcript"] == script and saved["clips"][2]["captioned"] is True
            and plan["focusClip"] == video["id"], "The timed transcript did not attach to the linked audio")
    shown = segments(plan)
    require([(clip["start"], clip["end"], clip["caption"]["lit"]) for clip in shown]
            == [(19, 29, 0), (29, 44, 1)], "Word highlights did not follow the source audio timing")

    hidden, hidden_plan = update(captioned, "captions-hidden", "--captions-visible", "false")
    require(hidden_plan["captions"]["hidden"] is True and not segments(hidden_plan),
            "Hiding captions left them in the render plan")
    visible, visible_plan = update(hidden, "captions-visible", "--captions-visible", "true")
    require(segments(visible_plan) == shown, "Showing captions failed to restore the word timing")
    _, moved_plan = update(captioned, "captions-moved", "--move-to", "6", "--selected-clip", audio["id"])
    require(segments(moved_plan)[0]["start"] == 10, "Moving linked audio did not move its captions")
    _, trimmed_plan = update(captioned, "captions-trimmed", "--trim-head", "27", "--selected-clip", audio["id"])
    require(all(clip["caption"]["texts"] == ["<SECOND>"] for clip in segments(trimmed_plan))
            and len(segments(trimmed_plan)) == 1, "Head trim retained the earlier transcript word")

    saved["captionFixes"] = [audio["assetID"], [dict(start=0.12, text="Hello world"),
                                              dict(start=0.46, text="", merged=True)]]
    fixed = room.with_name("captions-fixed.room")
    fixed.write_text(json.dumps(dict(document, project=saved)), encoding="utf-8")
    fix_plan = json.loads(subprocess.check_output([*command, str(fixed)], encoding="utf-8"))
    require([clip["caption"]["texts"] for clip in segments(fix_plan)] == [["Hello", "world"]] * 2,
            "Mac-style caption corrections and merged words were not applied")
    blank = room.with_name("caption-blank.room")
    subprocess.run([*command, str(blank), "--new"], check=True, capture_output=True)
    _, paste_plan = update(blank, "captions-pasted", "--paste-clips", "0", str(fixed), audio["id"], "other")
    require(segments(paste_plan) and segments(paste_plan)[0]["caption"]["texts"] == ["Hello", "world"],
            "Cross-project paste dropped the transcript or edited words")
    broken = room.with_name("invalid transcript.json")
    broken.write_text(json.dumps(dict(words=[dict(start=0, end=-1, text="wrong")])), encoding="utf-8")
    rejected = room.with_name("caption-rejected.room")
    error = subprocess.run([*invocation, "--attach-transcript", str(broken), "--selected-clip",
                            audio["id"], "--save-copy", str(rejected)], capture_output=True)
    require(error.returncode and not rejected.exists() and room.read_bytes() == original,
            "Invalid timed words were saved or the original project changed")

    if melt is None:
        return

    def coordinates(data):
        golden, white = [], []
        for index, (r, g, b) in enumerate(struct.iter_unpack("BBB", data)):
            if r > 145 and g > 110 and b < 130:
                golden.append(index % width)
            if min(r, g, b) > 150:
                white.append(index % width)
        return golden, white

    def sample(source, label, position):
        output = room.with_name(label + ".png")
        subprocess.run([*command, str(source), "--render", str(output), "--melt", melt, "--frame", str(position)],
                       check=True)
        return coordinates(ffmpeg(tool, "-i", str(output), "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-"))

    gold1, white1 = sample(captioned, "caption-first-word", 25)
    gold2, white2 = sample(visible, "caption-second-word", 33)
    require(min(len(gold1), len(white1), len(gold2), len(white2)) > 7
            and sum(gold1) / len(gold1) + 10 < sum(gold2) / len(gold2),
            "The current word did not highlight while the other word remained readable")
    require(sample(hidden, "caption-hidden-frame", 25) == ([], []), "Hidden caption text appeared in the preview")
    marked = room.with_name("captions-marked.mp4")
    subprocess.run([*command, str(captioned), "--render", str(marked), "--melt", melt, "--export-range", "23", "35"],
                   check=True)
    pixels = ffmpeg(tool, "-i", str(marked), "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-")
    frame_bytes = width * height * 3
    first = coordinates(pixels[:frame_bytes])[0]
    last = coordinates(pixels[-frame_bytes:])[0]
    require(len(pixels) == 12 * frame_bytes and first and last
            and sum(first) / len(first) < sum(last) / len(last), "Marked video export lost word highlighting")


def verify_caption_style(room, invocation, tool, melt=None):
    command = invocation[:-1]
    source = room.with_name("captions-imported.room")
    settings = dict(size=130, y=0.4, highlight=False, outline=False,
                    textColor=dict(r=1, g=0, b=1, a=1),
                    highlightColor=dict(r=1, g=0.8, b=0, a=0.8),
                    outlineColor=dict(r=0, g=0.2, b=0, a=0.5))

    def apply_style(project, name, style):
        output = room.with_name(name + ".room")
        plan = json.loads(subprocess.check_output([*command, str(project), "--caption-style", json.dumps(style),
                                                   "--save-copy", str(output)], encoding="utf-8"))
        return output, plan

    styled, plan = apply_style(source, "caption-restyled", settings)
    visible = plan["captionSegments"]
    require(len(visible) == 1 and visible[0]["caption"]["lit"] is None
            and visible[0]["caption"]["style"] == settings,
            "Caption style did not reach the complete caption block")
    _, patched = apply_style(styled, "caption-patch", dict(outline=True))
    require(patched["captions"]["style"] == dict(settings, outline=True),
            "Changing the outline discarded other caption style choices")
    _, hidden = apply_style(room.with_name("captions-hidden.room"), "caption-hidden-style", settings)
    require(hidden["captions"] == dict(style=settings, hidden=True) and not hidden["captionSegments"],
            "Editing a hidden caption track showed it or lost its style")
    rejected = room.with_name("caption-style-rejected.room")
    for project, values in ((room, settings), (source, dict(y=2)), (source, dict(size=27)),
                            (source, dict(textColor=dict(settings["textColor"], a=-1)))):
        result = subprocess.run([*command, str(project), "--caption-style", json.dumps(values),
                                 "--save-copy", str(rejected)], capture_output=True)
        require(result.returncode and not rejected.exists(), "An invalid caption style was saved")

    if melt is None:
        return
    original = room.with_name("caption-first-word.png")
    edited = room.with_name("caption-style-frame.png")
    subprocess.run([*command, str(styled), "--render", str(edited), "--melt", melt, "--frame", "25"], check=True)

    def positions(frame, selects):
        data = ffmpeg(tool, "-i", str(frame), "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-")
        return [index // 320 for index, (r, g, b) in enumerate(struct.iter_unpack("BBB", data)) if selects(r, g, b)]

    old_y = positions(original, lambda r, g, b: min(r, g, b) > 150)
    new_y = positions(edited, lambda r, g, b: r > 170 and g < 100 and b > 150)
    require(len(new_y) > 100 and old_y and 60 < sum(new_y) / len(new_y) < 85
            and sum(old_y) / len(old_y) > 125,
            "Caption color, size or position failed to reach the rendered frame")


def verify_caption_text(room, invocation, tool, melt=None):
    command = invocation[:-1]
    source = room.with_name("captions-imported.room")
    initial = json.loads(subprocess.check_output([*command, str(source)], encoding="utf-8"))
    block = initial["captionTexts"][0]
    require(block["text"] == "FIRST <SECOND>" and block["start"] == 19 and block["end"] == 44,
            "Caption text was not available at the expected playhead interval")
    document = json.loads(source.read_text(encoding="utf-8"))
    narrator = document["project"]["clips"][2]
    document["project"]["clips"].append(dict(narrator, id=uid("caption reuse"), start=2.25, linkID=None))
    shared = room.with_name("caption-edit-shared.room")
    shared.write_text(json.dumps(document), encoding="utf-8")

    def apply(source, label, text):
        result = room.with_name(label + ".room")
        changes = dict(id=block["id"], text=text)
        plan = json.loads(subprocess.check_output([*command, str(source), "--caption-text", json.dumps(changes),
                                                   "--save-copy", str(result)], encoding="utf-8"))
        return result, plan

    timed = room.with_name("caption corrected by timeline time.room")
    operations = {"edit": [{"at": 0.66, "text": "READY NOW"}], "hidden": True, "position": 0.72,
                  "size": 80, "highlight": False}
    update = json.loads(subprocess.check_output(
        [*command, str(shared), "--set-captions", json.dumps(operations), "--save-copy", str(timed)]))
    summary = update["editResult"]["captions"]
    require(summary["hidden"] and not summary["highlight"] and summary["size"] == 80 and summary["position"] == 0.72
            and [cue["text"] for cue in summary["captions"]] == ["READY NOW"] * 2,
            "Caption settings and timeline correction did not stay in one edit")
    removed = room.with_name("caption track removed.room")
    result = json.loads(subprocess.check_output(
        [*command, str(timed), "--set-captions", '{"remove":true}', "--save-copy", str(removed)]))
    cleared_project = json.loads(removed.read_text(encoding="utf-8"))["project"]
    require(result["editResult"]["captions"] is None and "captions" not in cleared_project
            and "captionFixes" not in cleared_project and all(not clip.get("captioned") for clip in cleared_project["clips"]),
            "Removing captions left the track, its clip flags or its corrections behind")

    corrected, plan = apply(shared, "caption-corrected-two", "READY NOW")
    require([caption["text"] for caption in plan["captionTexts"]] == ["READY NOW"] * 2
            and [item["start"] for item in plan["captionSegments"][:2]] == [19, 29],
            "Equal word counts did not preserve timings or update both uses of the file")
    merged, merge_plan = apply(corrected, "caption-corrected-one", "Ready")
    require([caption["text"] for caption in merge_plan["captionTexts"]] == ["Ready"] * 2
            and merge_plan["captionTexts"][0]["end"] == block["end"],
            "Retyping one word failed to retain the complete caption interval")
    fixes = json.loads(merged.read_text(encoding="utf-8"))["project"]["captionFixes"]
    require(fixes == [narrator["assetID"].lower(), [dict(start=0.12, text="Ready"),
                                                   dict(start=0.46, text="", merged=True)]],
            "Caption changes were not saved as compatible source word fixes")
    cleared, empty = apply(merged, "caption-corrected-empty", " ")
    require(not empty["captionTexts"] and not empty["captionSegments"], "An empty edit retained the caption")
    rejected = room.with_name("caption-edit-rejected.room")
    result = subprocess.run([*command, str(cleared), "--caption-text", json.dumps(dict(id=block["id"], text="stale")),
                             "--save-copy", str(rejected)], capture_output=True)
    require(result.returncode and not rejected.exists(), "A missing caption could still be changed")

    if melt is None:
        return

    def render(project, name):
        output = room.with_name(name + ".png")
        subprocess.run([*command, str(project), "--render", str(output), "--melt", melt, "--frame", "25"], check=True)
        return ffmpeg(tool, "-i", str(output), "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-")

    initial_pixels = render(shared, "caption-text-before")
    fixed_pixels = render(corrected, "caption-text-after")
    blank_pixels = render(cleared, "caption-text-empty")
    require(len(initial_pixels) == len(fixed_pixels) == len(blank_pixels) == 320 * 180 * 3
            and len({initial_pixels, fixed_pixels, blank_pixels}) == 3,
            "Changing or clearing the caption did not update the preview")


def verify_hlg_sequence(room, tool, probe, melt=None):
    source = room.with_name("sequence for HLG export.room")
    saved = json.loads(room.read_text(encoding="utf-8"))
    project = saved["project"]
    width, height = 896, HEIGHT
    chart = room.with_name("10 bit HLG sequence ramp.mkv")
    expression = (f"nullsrc=s={width}x{height}:r=30:d=0.4,format=yuv420p10le,"
                  "geq=lum='64+min(X,876)':cb=512:cr=512,"
                  "setparams=range=limited:color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc")
    ffmpeg(tool, "-f", "lavfi", "-i", expression, "-c:v", "ffv1", str(chart))

    def picture_stream(media):
        return json.loads(subprocess.check_output([probe, "-v", "error", "-select_streams", "v:0",
                                                  "-show_streams", "-of", "json", str(media)]))["streams"][0]

    signal = picture_stream(chart)
    require((signal.get("pix_fmt"), signal.get("color_space"), signal.get("color_transfer"),
             signal.get("color_primaries"), signal.get("color_range")) ==
            ("yuv420p10le", "bt2020nc", "arib-std-b67", "bt2020", "tv"),
            f"The HLG source chart lost its color tags or bit depth: {signal}")
    asset = dict(project["assets"][0], id=uid("10-bit HLG source"), path=str(chart),
                 relativePath=chart.name, width=width, height=height, duration=0.4)
    base, overlay = project["clips"][:2]
    base.update(assetID=asset["id"], start=0, duration=0.4, sourceStart=0)
    overlay.update(assetID=project["assets"][0]["id"], start=0, duration=0.4, sourceStart=0,
                   transform=dict(x=0, y=0, scale=0.55))
    overlay.pop("linkID", None)
    white = dict(base, id=uid("HLG SDR reference white"), kind="solid", assetID=None, start=0.4, duration=0.4,
                 color=dict(r=1, g=1, b=1, a=1))
    project.update(width=width, height=height, assets=[asset, project["assets"][0]], clips=[base, overlay, white])
    source.write_text(json.dumps(saved), encoding="utf-8")
    destination = room.with_name("HLG sequence.room")
    args = [sys.executable, str(PROBE)]
    plan = json.loads(subprocess.check_output([*args, str(source), "--sequence-color", "hlg", "--save-copy",
                                              str(destination)], encoding="utf-8"))
    require(plan["hdr"] and plan["frames"] == 24 and
            json.loads(destination.read_text(encoding="utf-8"))["project"]["hdr"],
            "The HLG setting changed the picture edits or was not saved")

    if melt is None:
        return
    invocation = [*args, str(destination), "--ffmpeg", tool, "--ffprobe", probe, "--melt", melt]
    preview = room.with_name("HLG project SDR preview.mp4")
    subprocess.run([*invocation, "--playback-preview", "--render", str(preview)], check=True,
                   stdout=subprocess.DEVNULL)

    stream = picture_stream(preview)
    require(stream["codec_name"] == "h264" and stream["color_transfer"] == "bt709",
            "The SDR playback preview of an HDR timeline used the wrong transfer")

    version = subprocess.run([melt, "--version"], check=True, capture_output=True, encoding="utf-8")
    version_text = (version.stdout + version.stderr).splitlines()
    mlt_version = next(line.split()[1] for line in version_text if line.startswith("melt"))
    master = room.with_name("HLG sequence.mp4")
    export = subprocess.run([*invocation, "--render", str(master)], capture_output=True, encoding="utf-8")
    if tuple(map(int, mlt_version.split(".")[:3])) < (7, 38, 0):
        require(export.returncode != 0 and "MLT 7.38" in export.stderr and not master.exists(),
                "An older MLT produced a file labeled as a 10-bit HDR master")
        return
    require(export.returncode == 0, f"Could not export the HLG sequence: {export.stderr}")

    def check_master(filename, expected_size, count):
        signal = picture_stream(filename)
        require((signal["codec_name"], signal["codec_tag_string"], signal["pix_fmt"], signal["color_space"],
                 signal["color_transfer"], signal["color_primaries"], signal["color_range"],
                 signal["width"], signal["height"], signal["nb_frames"]) ==
                ("hevc", "hvc1", "yuv420p10le", "bt2020nc", "arib-std-b67", "bt2020", "tv", *expected_size, str(count)),
                f"Wrong HDR MP4 tags, layout or precision: {signal}")

    check_master(master, (width, height), 24)

    def signal_at(seek, media=master):
        data = ffmpeg(tool, "-ss", str(seek), "-i", str(media), "-frames:v", "1",
                      "-f", "rawvideo", "-pix_fmt", "yuv420p10le", "-threads", "1", "-")
        return [sample for sample, in struct.iter_unpack("<H", data[:width * height * 2])]

    def ramp_samples(media):
        step = signal_at(0.15, media)
        top = step[8 * width:9 * width]
        return len(set(top)), top[830], top[width // 2], step[(height // 2) * width + width // 2]

    levels, highlight, base, inset = ramp_samples(master)
    if levels <= 450 or abs(highlight - 894) > 12 or abs(inset - base) <= 35:
        print(f"HDR source ramp (levels, highlight, ramp center, picture center): {ramp_samples(chart)}",
              flush=True)

        class DraftMeasured(Exception):
            pass

        def inspect_draft(_tool, draft, *_args, **_kwargs):
            print(f"HDR lossless composite (levels, highlight, ramp center, picture center): {ramp_samples(draft)}",
                  flush=True)
            raise DraftMeasured

        try:
            with patch("room_probe.finalize_export", side_effect=inspect_draft):
                render(load_timeline(destination), room.with_name("HLG diagnostic.mp4"), melt,
                       ffmpeg=tool, ffprobe=probe)
        except DraftMeasured:
            pass
    require(levels > 450 and abs(highlight - 894) <= 12 and abs(inset - base) > 35,
            f"HDR compositing failed: ramp levels={levels}, highlight={highlight} (source 894), "
            f"ramp center={base}, inset SDR center={inset}, MLT {mlt_version}")
    white_signal = signal_at(0.62)[(height // 2) * width + width // 2]
    require(abs(white_signal - 721) < 9, f"SDR graphic white exceeded the HLG reference: {white_signal}")
    marked = room.with_name("square marked HDR sequence.mp4")
    subprocess.run([*invocation, "--render", str(marked), "--export-range", "4", "16",
                    "--video-framing", "square", "90", "0.5", "0.5"], check=True, stdout=subprocess.DEVNULL)
    check_master(marked, (90, 90), 12)

    wipe_room = make_fixture(room.parent / "10-bit wipe material", tool)
    wipe_args = [sys.executable, str(PROBE), str(wipe_room)]
    verify_wipe(wipe_room, wipe_args, tool)
    framed = wipe_room.with_name("wipe-framed.room")
    hdr_wipe = wipe_room.with_name("HLG framed wipe.room")
    subprocess.run([*args, str(framed), "--sequence-color", "hlg", "--save-copy", str(hdr_wipe)], check=True,
                   stdout=subprocess.DEVNULL)
    wipe_video = wipe_room.with_name("HLG framed wipe.mp4")
    subprocess.run([*args, str(hdr_wipe), "--melt", melt, "--ffmpeg", tool, "--ffprobe", probe,
                    "--render", str(wipe_video), "--export-range", "37", "49"], check=True,
                   stdout=subprocess.DEVNULL)
    wipe_pixels = ffmpeg(tool, "-i", str(wipe_video), "-vf", "scale=in_color_matrix=bt2020:out_range=full",
                         "-f", "rawvideo", "-pix_fmt", "rgb24", "-threads", "1", "-")

    def wipe_rgb(index, x):
        start = (index * HEIGHT * WIDTH + (HEIGHT // 2) * WIDTH + x) * 3
        return wipe_pixels[start:start + 3]

    entering = wipe_rgb(4, 94)
    unrevealed = wipe_rgb(4, 130)
    require(len(wipe_pixels) == 12 * WIDTH * HEIGHT * 3 and entering[1] > entering[0] + 20
            and unrevealed[0] > unrevealed[1] + 60,
            "The HDR wipe did not respect the shifted clip or its marked position")


def verify_source_colors(room, tool, probe, melt=None):
    source = room.with_name("source tone charts.room")
    saved = json.loads(room.read_text(encoding="utf-8"))
    project = saved["project"]
    project["clips"] = []
    project["assets"] = []
    project["settingsLocked"] = True
    source.write_text(json.dumps(saved), encoding="utf-8")
    video = room.with_name("encoded color steps.yuv")
    codes = (64, 224, 448, 640, 792, 888)
    y = [codes[min(len(codes) - 1, column * len(codes) // WIDTH)] for column in range(WIDTH)]
    y_plane = struct.pack(f"<{WIDTH}H", *y) * HEIGHT
    uv = struct.pack("<H", 512) * (WIDTH * HEIGHT // 2)
    video.write_bytes((y_plane + uv) * 12)
    outputs = []
    for name, transfer in (("HLG", "arib-std-b67"), ("PQ", "smpte2084"), ("Untagged Log", "unknown")):
        output = room.with_name(f"{name} source chart.mkv")
        colors = f"setparams=range=limited:color_primaries=bt2020:color_trc={transfer}:colorspace=bt2020nc"
        ffmpeg(tool, "-f", "rawvideo", "-pixel_format", "yuv420p10le", "-video_size", f"{WIDTH}x{HEIGHT}",
               "-framerate", str(FPS), "-i", str(video), "-vf", colors, "-c:v", "ffv1", str(output))
        outputs.append(output)
    project_file = room.with_name("imported color chart sources.room")
    args = [sys.executable, str(PROBE)]
    append = [argument for file in outputs for argument in ("--append-media", str(file))]
    subprocess.run([*args, str(source), "--ffprobe", probe, *append,
                    "--save-copy", str(project_file)], check=True, stdout=subprocess.DEVNULL)
    imported = json.loads(project_file.read_text(encoding="utf-8"))
    assets, clips = (imported["project"][key] for key in ("assets", "clips"))
    require([asset["sourceColor"]["mode"] for asset in assets] == ["hlg", "pq", "sdr"],
            "Tagged HDR sources or the untagged source were interpreted incorrectly")

    log_project = room.with_name("interpret log color chart.room")
    subprocess.run([*args, str(project_file), "--source-color", "apple-log", "--selected-clip", clips[2]["id"],
                    "--save-copy", str(log_project)], check=True, stdout=subprocess.DEVNULL)
    edited = json.loads(log_project.read_text(encoding="utf-8"))["project"]
    require(edited["assets"][2]["sourceColorMode"] == "apple-log" and edited["clips"] == clips,
            "A source color override was applied as a destructive clip edit")
    legacy = room.with_name("legacy HDR sources without analysis.room")
    for asset in imported["project"]["assets"]:
        asset.pop("sourceColor")
    legacy.write_text(json.dumps(imported), encoding="utf-8")

    if melt is None:
        return

    def samples(project_path, index, label):
        frame_path = room.with_name(f"{label} source still.png")
        subprocess.run([*args, str(project_path), "--ffmpeg", tool, "--ffprobe", probe, "--melt", melt,
                        "--render", str(frame_path), "--frame", str(index)], check=True, stdout=subprocess.DEVNULL)
        pixels = ffmpeg(tool, "-i", str(frame_path), "-f", "rawvideo", "-pix_fmt", "rgb24", "-threads", "1", "-")
        samples = [tuple(pixels[offset:offset + 3]) for offset in
                   ((WIDTH * (HEIGHT // 2) + int((column + 0.5) * WIDTH / len(codes))) * 3
                    for column in range(len(codes)))]
        require(all(max(pixel) - min(pixel) < 5 for pixel in samples), f"Neutral chart gained a color cast: {samples}")
        return [pixel[0] for pixel in samples]

    hlg = samples(log_project, 3, "HLG to Rec.709")
    pq = samples(log_project, 15, "PQ to Rec.709")
    log = samples(log_project, 27, "Apple Log to Rec.709")
    flat = samples(project_file, 27, "untagged source")
    require(max(abs(a - b) for a, b in zip(hlg, samples(legacy, 3, "legacy HLG"))) <= 1,
            "Legacy projects with no stored metadata lost automatic HDR normalization")
    require(all(values == sorted(values) and values[0] <= 5 and 200 <= values[-1] <= 255
                for values in (hlg, pq, log, flat)) and hlg != pq
            and hlg[2] < flat[2] - 20 and pq[1] < hlg[1] - 15 and log[3] > hlg[3] + 35,
            f"Unexpected source transfer or compressed highlight levels: {hlg}, {pq}, {log}, {flat}")

    mp4 = room.with_name("normalized HDR and Log export.mp4")
    subprocess.run([*args, str(log_project), "--ffmpeg", tool, "--ffprobe", probe, "--melt", melt,
                    "--render", str(mp4)], check=True, stdout=subprocess.DEVNULL)
    stream = json.loads(subprocess.check_output([probe, "-v", "error", "-select_streams", "v:0", "-show_streams",
                                                "-of", "json", str(mp4)]))["streams"][0]
    require(all(stream.get(key) == "bt709" for key in ("color_space", "color_primaries", "color_transfer"))
            and stream["pix_fmt"] == "yuv420p" and stream["nb_frames"] == "36",
            "Normalized MP4 lacked Rec.709 tags or changed frame count")


def verify_voice_isolation(room, tool, melt=None):
    saved = json.loads(room.read_text(encoding="utf-8"))
    project = saved["project"]
    video, companion, audio, other = project["clips"]
    asset = project["assets"][2]
    mix = room.with_name("voice with a background tone.wav")
    ffmpeg(tool, "-f", "lavfi", "-i", "aevalsrc=0.08*sin(2*PI*440*t)+0.12*sin(2*PI*880*t):s=48000:d=2",
           "-ac", "2", str(mix))
    stem = room.with_name("isolated voice fixture.wav")
    ffmpeg(tool, "-f", "lavfi", "-i", "aevalsrc=0.08*sin(2*PI*440*t):s=48000:d=2", "-ac", "2", str(stem))
    asset.update(path=str(mix), relativePath=mix.name, voiceStem=dict(
        path="/Users/fixture/Originals/vocals.wav", relativePath=stem.name,
        source=[mix.stat().st_size, mix.stat().st_mtime_ns]))
    project["clips"] = [video, companion, audio]
    audio.update(start=0.75, sourceStart=0.5, duration=1)
    source = room.with_name("voice isolation.room")
    source.write_text(json.dumps(saved), encoding="utf-8")
    original = source.read_bytes()
    invocation = [sys.executable, str(PROBE)]
    render = []
    for state, amount in (("off", "100"), ("on", "50"), ("on", "100")):
        destination = room.with_name(f"voice-{state}-{amount}.room")
        plan = json.loads(subprocess.check_output([*invocation, str(source), "--voice-isolation", state, amount,
                                                  "--selected-clip", companion["id"], "--save-copy",
                                                  str(destination)], encoding="utf-8"))
        current = json.loads(destination.read_text(encoding="utf-8"))["project"]
        edited = current["clips"][2]
        require(current["clips"][:2] == [video, companion] and edited == dict(
            audio, voiceIsolation=dict(on=state == "on", amount=float(amount))) and plan["focusClip"] == companion["id"],
            "Voice isolation changed the selected picture, link, or unrelated clip settings")
        render.append(destination)

    bypass, blend, isolated = render
    combined = room.with_name("combined picture and voice effects.room")
    request = {"mask": {"corners": 36, "shadow": 42}, "green_screen": {"screen": "blue", "threshold": 39},
               "hue_saturation": {"range": "reds", "hue": 26}, "levels": {"black": 20, "white": 230, "midtones": 70},
               "voice_isolation": {"amount": 50}}
    command = [*invocation, str(source), "--selected-clip", companion["id"], "--set-effects"]
    report = json.loads(subprocess.check_output([*command, json.dumps(request), "--save-copy", str(combined)]))
    picture, dialogue = report["editResult"]["clips"]
    require(picture["mask"]["corners"] == 36 and picture["mask"]["shadow"] == 42 and picture["greenScreen"]["blue"]
            and picture["hueSaturation"]["shifts"]["reds"]["hue"] == 26
            and picture["levels"]["midtones"] > 1 and dialogue["voiceIsolation"] == dict(on=True, amount=50),
            "The effect request did not update both picture and linked sound")
    bad = room.with_name("invalid combined effects.room")
    rejected = subprocess.run([*command, json.dumps(dict(request, green_screen={"screen": "invalid"})),
                               "--save-copy", str(bad)], capture_output=True)
    require(rejected.returncode and not bad.exists() and source.read_bytes() == original,
            "An invalid effect partially applied the picture or sound changes")
    require(source.read_bytes() == original, "Voice isolation overwrote the source project")
    if melt is not None:
        signal = []
        for sequence, preview in ((bypass, False), (blend, False), (isolated, False), (blend, True)):
            output = sequence.with_suffix(".mp4" if preview else ".wav")
            subprocess.run([*invocation, str(sequence), "--melt", melt, "--ffmpeg", tool,
                            "--render", str(output), "--export-range", "30", "48",
                            *(["--playback-preview"] if preview else [])], check=True)
            samples = mono_samples(tool, output)
            signal.append([tone_amplitude(samples, 0.2, frequency) for frequency in (440, 880)])
        base, half, full, preview = signal
        require(base[0] > 700 and base[1] > 1000 and
                all(abs(pair[0] / base[0] - 1) < 0.06 for pair in (half, full, preview)) and
                abs(half[1] / base[1] - 0.5) < 0.035 and abs(preview[1] / base[1] - 0.5) < 0.08 and
                full[1] < 40, f"Voice isolation blend changed the voice, attenuation, or preview: {signal}")

        asset["voiceStem"]["source"][-1] = 0
        stale = room.with_name("stale voice stem.room")
        audio["voiceIsolation"] = dict(on=True, amount=60)
        stale.write_text(json.dumps(saved), encoding="utf-8")
        check = subprocess.run([*invocation, str(stale), "--melt", melt, "--render",
                                str(stale.with_suffix(".wav"))], capture_output=True, encoding="utf-8")
        require(check.returncode != 0 and "Prepare voice isolation again" in check.stderr,
                "Voice isolation silently used an outdated stem")
    target = room.with_name("invalid voice percentage.room")
    failed = subprocess.run([*invocation, str(source), "--voice-isolation", "on", "101",
                             "--selected-clip", audio["id"], "--save-copy", str(target)], capture_output=True)
    require(failed.returncode != 0 and not target.exists(), "Voice isolation accepted more than 100 percent")


def verify_audio_ducking(room, invocation, tool, melt=None):
    command = invocation[:-1]
    document = json.loads(room.read_text(encoding="utf-8"))
    project = document["project"]
    music, voice = project["audioTracks"]
    voice["locked"] = False
    tracks = project["clips"][2:4]
    for clip in tracks:
        clip.update(start=0, duration=4, sourceStart=0, linkID=None)
    assets = {asset["id"]: asset for asset in project["assets"]}
    files = ("background.wav", "intermittent voice.wav")
    for index, (clip, filename) in enumerate(zip(tracks, files)):
        output = room.parent / "media & clips" / filename
        frequency = 440 if index == 0 else 880
        gate = () if index == 0 else ("-af", "volume=0:enable='not(between(t,0.7,1.05)+between(t,1.2,1.5))'")
        ffmpeg(tool, "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=48000:duration=4",
               *gate, str(output))
        assets[clip["assetID"]].update(path=str(output), relativePath=output.relative_to(room.parent).as_posix(),
                                        duration=4)
    original = room.with_name("ducking-original.room")
    original.write_text(json.dumps(document), encoding="utf-8")

    def edit(source, label, *options):
        output = room.with_name(label + ".room")
        plan = json.loads(subprocess.check_output([*command, str(source), *options, "--save-copy", str(output)],
                                                  encoding="utf-8"))
        return output, plan

    ducked, plan = edit(original, "ducking-on", "--track-duck", music["id"], voice["id"], "-12")
    track = next(track for track in plan["displayTracks"] if track["id"] == music["id"])
    require(track["duckUnder"] == voice["id"] and track["duckDB"] == -12,
            "The ducking track or reduction did not round-trip")
    bypass, _ = edit(ducked, "ducking-off", "--track-duck", music["id"], "none", "-12")
    muted, _ = edit(ducked, "ducking-voice-muted", "--track-setting", voice["id"], "muted", "on")
    solo, _ = edit(ducked, "ducking-music-solo", "--track-setting", music["id"], "solo", "on")
    _, removed = edit(ducked, "ducking-voice-removed", "--remove-track", voice["id"])
    require(all(not track["duckUnder"] for track in removed["displayTracks"]),
            "Removing the voice track left a dangling ducking reference")
    rejected = room.with_name("ducking-rejected.room")
    for first, driver, amount in ((music["id"], music["id"], "-12"), (music["id"], voice["id"], "1"),
                                  (project["videoTracks"][0]["id"], voice["id"], "-12")):
        result = subprocess.run([*command, str(original), "--track-duck", first, driver, amount,
                                 "--save-copy", str(rejected)], capture_output=True)
        require(result.returncode and not rejected.exists(), "Invalid ducking configuration was saved")

    if melt is None:
        return

    def render(project, label, *options):
        output = room.with_name(label + ".wav")
        subprocess.run([*command, str(project), "--render", str(output), "--melt", melt, *options], check=True)
        with wave.open(str(output), "rb") as pcm:
            require(pcm.getnchannels() == 2 and pcm.getframerate() == 48000, "Unexpected mix audio layout")
            return [pair[0] for pair in struct.iter_unpack("<hh", pcm.readframes(pcm.getnframes()))]

    def tone(audio, time, hz):
        start = round(time * 48000)
        values = audio[start:start + 4800]
        phases = [2 * math.pi * hz * index / 48000 for index in range(len(values))]
        real = sum(sample * math.cos(phase) for sample, phase in zip(values, phases))
        imag = sum(sample * math.sin(phase) for sample, phase in zip(values, phases))
        return math.hypot(real, imag) / len(values)

    base = render(original, "ducking-reference")
    shaped = render(ducked, "ducking-mix")
    def ratio(time):
        return tone(shaped, time, 440) / tone(base, time, 440)

    ratios = [ratio(time) for time in (0.25, 0.60, 0.84, 1.08, 1.72, 2.18)]
    quiet, attack, under, between, release, recovered = ratios
    require(quiet > 0.97 and 0.29 < attack < 0.80 and 0.22 < under < 0.28 and 0.22 < between < 0.28
            and 0.42 < release < 0.84 and recovered > 0.97, f"Wrong ducking envelope: {ratios}")
    require(abs(tone(shaped, 0.84, 880) / tone(base, 0.84, 880) - 1) < 0.05,
            "Ducking changed the voice track's level")
    for source, label in ((bypass, "clear"), (muted, "muted"), (solo, "solo")):
        inactive = render(source, "ducking-inactive-" + label)
        require(tone(inactive, 0.84, 440) / tone(base, 0.84, 440) > 0.97,
                f"Ducking remained active when {label}")
    marked = render(ducked, "ducking-marked", "--export-range", "48", "70")
    require(abs(tone(marked, 0.10, 440) / tone(base, 1.7, 440) - ratio(1.7)) < 0.08,
            "Marked export lost the release that began before its start")
    preview = room.with_name("ducking scrub.pcm")
    subprocess.run([*command, str(ducked), "--audio-scrub-preview", "--render", str(preview),
                    "--melt", melt, "--export-range", "48", "70"], check=True, capture_output=True)
    left = [pair[0] for pair in struct.iter_unpack("<hh", preview.read_bytes())]
    require(len(left) == len(marked) == 22 * 1600 and
            abs(tone(left, 0.10, 440) / tone(base, 1.7, 440) - ratio(1.7)) < 0.08,
            "Scrub audio did not match the marked mix or retain its ducking envelope")


def verify_loudness(room, invocation, ffmpeg_path, melt=None):
    if melt is None:
        return
    source = room.with_name("ducking-original.room")
    ducked = room.with_name("ducking-on.room")
    command = invocation[:-1]
    options = ["--measure-loudness", "--melt", melt, "--ffmpeg", ffmpeg_path]

    def measure(path, *extra):
        return json.loads(subprocess.check_output([*command, str(path), *options, *extra], encoding="utf-8"))

    original = ducked.read_bytes()
    baseline = measure(source)
    mix = measure(ducked)
    require(baseline["frames"] == mix["frames"] == 120 and -22 < baseline["lufs"] < -20
            and -17.2 < baseline["peakDB"] < -15.2 and baseline["truePeakDB"] >= baseline["peakDB"] - 0.1
            and mix["lufs"] < baseline["lufs"] - 0.8 and mix["peakDB"] < baseline["peakDB"] - 1,
            f"The level meter did not measure the ducked mix and its peaks correctly: {baseline}, {mix}")
    marked = measure(ducked, "--export-range", "24", "37")
    require(marked["frames"] == 13 and -24 < marked["lufs"] < -21 and marked["peakDB"] < mix["peakDB"],
            f"The meter missed the marked range: {marked}")
    brief = measure(ducked, "--export-range", "24", "30")
    require(brief["frames"] == 6 and brief["lufs"] is None and brief["peakDB"] is not None,
            "A short range should still report its peak")

    project = json.loads(original)
    for track in project["project"]["audioTracks"]:
        track["muted"] = True
    muted = room.with_name("loudness-muted.room")
    muted.write_text(json.dumps(project), encoding="utf-8")
    require(measure(muted) == dict(frames=120, lufs=None, peakDB=None, truePeakDB=None),
            "Muted audio contributed to the meter")
    require(ducked.read_bytes() == original, "Loudness measurement changed the project")
    invalid = subprocess.run([*command, str(ducked), *options, "--export-range", "40", "39"],
                             capture_output=True, text=True)
    require(invalid.returncode and "export range" in invalid.stderr, "Invalid measurement range was accepted")


def verify_loudness_export(room, invocation, tool, probe=None, melt=None):
    if melt is None:
        return
    source = room.with_name("ducking-on.room")
    command = invocation[:-1]

    def render(project, name, target, *options):
        output = room.with_name(name)
        subprocess.run([*command, str(project), "--render", str(output), "--melt", melt, "--ffmpeg", tool,
                        "--loudness-target", str(target), *options], check=True)
        return output

    def measure(output):
        report = subprocess.run([tool, "-hide_banner", "-loglevel", "info", "-nostats", "-i", str(output),
                                 "-map", "0:a:0", "-af", "ebur128=peak=true:framelog=verbose", "-f", "null", "-"],
                                check=True, capture_output=True, encoding="utf-8").stderr.split("Summary:")[-1]
        loudness = float(report.split("I:")[1].split()[0])
        true_peak = float(report.split("True peak:")[1].split("Peak:")[1].split()[0])
        return loudness, true_peak

    wav = render(source, "loudness-web.wav", -14)
    loudness, peak = measure(wav)
    with wave.open(str(wav), "rb") as audio:
        require(audio.getnframes() == 192000 and audio.getframerate() == 48000 and audio.getnchannels() == 2,
                "Loudness targeting changed the audio duration or format")
    require(abs(loudness + 14) <= 0.2 and peak <= -1.0, f"Unexpected WAV loudness: {loudness}, {peak}")

    picture = render(room, "loudness-podcast.mp4", -16, "--export-range", "24", "54")
    loudness, peak = measure(picture)
    info = json.loads(subprocess.check_output([probe, "-v", "error", "-show_streams", "-of", "json", str(picture)],
                                             encoding="utf-8"))
    video, audio = info["streams"]
    require(video["codec_name"] == "h264" and int(video["nb_frames"]) == 30 and audio["codec_name"] == "aac"
            and abs(float(audio["duration"]) - 1) < 0.03 and abs(loudness + 16) <= 0.3 and peak <= -1.0,
            f"Unexpected marked MP4 timing, codecs or loudness: {loudness}, {peak}")

    session = json.loads(room.with_name("ducking-original.room").read_text(encoding="utf-8"))
    project = session["project"]
    audio_clip = project["clips"][2]
    project["clips"] = [audio_clip]
    media = next(asset for asset in project["assets"] if asset["id"] == audio_clip["assetID"])
    transient = room.with_name("media & clips") / "crest.wav"
    ffmpeg(tool, "-f", "lavfi", "-i",
           r"aevalsrc=if(lt(abs(t-1.2)\,0.003)\,0.86*sin(2*PI*6100*t)\,0.018*sin(2*PI*440*t)):s=48000:d=4",
           str(transient))
    media.update(path=str(transient), relativePath=transient.relative_to(room.parent).as_posix())
    crest = room.with_name("loudness-crest.room")
    crest.write_text(json.dumps(session), encoding="utf-8")
    result = render(crest, "loudness-web-limited.wav", -14)
    loudness, peak = measure(result)
    require(abs(loudness + 14) <= 0.35 and -2.2 <= peak <= -1.0,
            f"A high crest mix missed its loudness or true peak ceiling: {loudness}, {peak}")

    broadcast = render(source, "loudness-broadcast.wav", -23)
    loudness, peak = measure(broadcast)
    require(abs(loudness + 23) <= 0.2 and peak <= -1.0,
            f"Broadcast preset missed its target: {loudness}, {peak}")

    invalid = room.with_name("loudness-invalid.png")
    rejected = subprocess.run([*invocation, "--render", str(invalid), "--frame", "20",
                               "--loudness-target", "-14"], capture_output=True)
    require(rejected.returncode and not invalid.exists(), "An image export accepted an audio loudness target")


def verify_waveforms(room, invocation, tool):
    command = invocation[:-1]
    source = room.with_name("ducking-original.room")
    document = json.loads(source.read_text(encoding="utf-8"))
    voice = document["project"]["clips"][3]

    def peaks(project, clip):
        args = [*command, str(project)]
        plan = json.loads(subprocess.check_output(args, encoding="utf-8"))
        shown = next(item for track in plan["displayTracks"] for item in track["clips"] if item["id"] == clip["id"])
        key = shown["waveformKey"]
        data = json.loads(subprocess.check_output([*args, "--waveforms", "--waveform-clip", clip["id"],
                                                   "--ffmpeg", tool], encoding="utf-8"))
        require(list(data) == [key], "Waveform analysis read clips outside the request")
        return data[key], key

    def edit(label, *options):
        outcome = room.with_name(label + ".room")
        subprocess.run([*command, str(source), *options, "--selected-clip", voice["id"],
                        "--save-copy", str(outcome)], check=True, capture_output=True)
        return outcome

    base, key = peaks(source, voice)
    require(len(base) == 180 and max(base[:25]) == 0 and min(base[37:43]) > 10
            and max(base[51:52]) == 0 and min(base[58:62]) > 10 and max(base[80:]) == 0,
            "Waveform did not match the two audible regions and intervening silence")
    move = edit("waveform-move", "--move-to", "6")
    require(peaks(move, voice) == (base, key), "Moving a clip invalidated its unchanged waveform")
    trim, trim_key = peaks(edit("waveform-trim", "--trim-head", "24"), voice)
    require(trim_key != key and len(trim) == 144 and min(trim[:8]) > 10 and max(trim[-50:]) == 0,
            "Waveform did not follow the trimmed source range")
    backwards, reverse_key = peaks(edit("waveform-reverse", "--reverse-clip"), voice)
    require(reverse_key != key and backwards == base[::-1], "Reverse did not mirror the waveform")
    fast, _ = peaks(edit("waveform-fast", "--clip-speed", "2"), voice)
    require(len(fast) == 90 and min(fast[19:22]) > 10 and max(fast[45:]) == 0,
            "Waveform did not retime with the constant-speed edit")
    values = dict(inFrom=0.5, inTo=1, outFrom=2, outTo=3, startSpeed=0.5, endSpeed=2)
    ramp, ramp_key = peaks(edit("waveform-ramp", "--speed-ramp", json.dumps(values)), voice)
    ramp_onset = next(index for index, peak in enumerate(ramp) if peak > 10)
    require(ramp_key not in (key, reverse_key) and ramp_onset > 47 and max(ramp[-25:]) == 0,
            "Waveform did not stretch the slow section of the speed ramp")

    muted = room.with_name("ducking-voice-muted.room")
    require(peaks(muted, voice) == (base, key), "Muting a track discarded its source waveform")


def verify_playback_meter(room, invocation, tool, melt=None):
    if melt is None:
        return
    session = json.loads(room.read_text(encoding="utf-8"))
    project = session["project"]
    clip = project["clips"][2]
    clip.update(start=0, duration=2, sourceStart=0, linkID=None)
    project["clips"] = [clip]
    source = next(asset for asset in project["assets"] if asset["id"] == clip["assetID"])
    audio = room.with_name("media & clips") / "stereo meter.wav"
    ffmpeg(tool, "-f", "lavfi", "-i", r"aevalsrc=if(lt(t\,0.9)\,0.25*sin(2*PI*440*t)\,0)|"
           r"if(gt(t\,1.1)\,0.15*sin(2*PI*880*t)\,0):s=48000:d=2:c=stereo", str(audio))
    source.update(path=str(audio), relativePath=audio.relative_to(room.parent).as_posix(), duration=2)
    project_file = room.with_name("stereo-meter.room")
    project_file.write_text(json.dumps(session), encoding="utf-8")
    command = [*invocation[:-1], str(project_file), "--playback-preview", "--playback-levels",
               "--melt", melt, "--ffmpeg", tool]

    def playback(name, *extra):
        target = room.with_name(name)
        report = json.loads(subprocess.check_output([*command, "--render", str(target), *extra], encoding="utf-8"))
        require(target.is_file() and report["intervalMs"] == 40, "Playback did not create its cache and peak meter")
        return report["peaks"]

    whole = playback("stereo-meter-full.mp4")
    require(50 <= len(whole) <= 52 and -170 < whole[10][0] < -80 and whole[10][1] <= -460
            and max(whole[25]) <= -400 and whole[40][0] <= -460 and -220 < whole[40][1] < -130,
            f"Stereo meter lost channel separation or silence: {whole[10]}, {whole[25]}, {whole[40]}")
    marked = playback("stereo-meter-marked.mp4", "--export-range", "36", "54")
    require(15 <= len(marked) <= 16 and marked[5][0] <= -460 and abs(marked[5][1] - whole[35][1]) < 20,
            "Marked playback did not start its meter at the correct offset")
    raw = room.with_name("stereo audio scrub.pcm")
    subprocess.run([*invocation[:-1], str(project_file), "--audio-scrub-preview", "--render", str(raw),
                    "--melt", melt, "--ffmpeg", tool, "--export-range", "21", "39"], check=True, capture_output=True)
    samples = list(struct.iter_unpack("<hh", raw.read_bytes()))
    require(len(samples) == 18 * 1600 and max(abs(left) for left, _ in samples[:4800]) > 4000
            and all(right == 0 for _, right in samples[:4800]) and not any(samples[14400])
            and all(left == 0 for left, _ in samples[-4800:]) and max(abs(right) for _, right in samples[-4800:]) > 3000,
            "Scrub PCM lost channel separation, edit timing or the silent gap")


def verify_fcpxml(room, invocation, tool):
    command = invocation[:-1]
    session = json.loads(room.read_text(encoding="utf-8"))
    project = session["project"]
    project.update(fps=30000 / 1001)
    video, overlay, audio, muted = project["clips"]
    shared = next(asset for asset in project["assets"] if asset["id"] == video["assetID"])
    filepath = room.with_name("media & clips") / "linked & café.mp4"
    ffmpeg(tool, "-i", str(room.parent / shared["relativePath"]), "-f", "lavfi", "-i", "sine=duration=2",
           "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-shortest", str(filepath))
    shared.update(hasAudio=True, path=str(filepath), relativePath=filepath.relative_to(room.parent).as_posix())
    video.update(duration=1, sourceStart=0.25, linkID=uid("xml-link"), transform=dict(x=0.1, y=-0.2, scale=0.8))
    audio.update(assetID=video["assetID"], start=video["start"], duration=video["duration"],
                 sourceStart=video["sourceStart"], gainDB=-6, linkID=video["linkID"])
    project["audioTracks"][1]["muted"] = True
    title = dict(video, id=uid("xml-title"), start=1.5, duration=0.5, kind="text", assetID=None, linkID=None,
                 text=dict(string="Here & there", fontName="Sans", bold=True, size=60, x=0.5, y=0.5,
                           color=dict(r=1, g=1, b=1, a=1)),
                 transitionIn=dict(kind="dissolve", duration=0.3), transform=None)
    solid = dict(video, id=uid("xml-solid"), start=2, duration=0.5, kind="solid", assetID=None, linkID=None)
    project["clips"].extend([title, solid])
    project["markers"] = [dict(id=uid("xml-marker"), time=0.25, name="Introduction & café")]
    source = room.with_name("fcpxml-source.room")
    source.write_text(json.dumps(session), encoding="utf-8")

    def export(source, output):
        path = room.with_name(output)
        subprocess.run([*command, str(source), "--export-fcpxml", str(path), "--project-title", "Cut & café"],
                       check=True, capture_output=True)
        return path, ET.parse(path).getroot()

    output, xml = export(source, "portable-edit.fcpxml")
    require(xml.get("version") == "1.10" and b"<!DOCTYPE fcpxml>" in output.read_bytes(),
            "FCPXML version or document type is missing")
    require(xml.find("resources/format").get("frameDuration") == "1001/30000s",
            "The sequence lost its fractional frame rate")
    require(xml.find("library/event/project").get("name") == "Cut & café" and
            xml.find(".//gap/marker").get("value") == "Introduction & café",
            "The project name or marker did not survive XML escaping")
    require(any(rep.get("src") == filepath.as_uri() for rep in xml.findall("resources/asset/media-rep")),
            "The source media link is incorrect")
    spine = xml.find("library/event/project/sequence/spine")
    require([item.tag for item in spine] == ["gap", "asset-clip", "transition", "title", "video", "gap"],
            "Primary clips, generators and gaps did not form the correct spine")
    bundled = spine[1]
    require(bundled.get("srcEnable") == "all" and bundled.find("adjust-volume").get("amount") == "-6dB"
            and bundled.find("adjust-transform").get("scale") == "0.8 0.8"
            and bundled.find("./asset-clip[@lane='1']") is not None,
            "Linked audio, static framing or the overlay lane was lost")
    audio_only = xml.findall(".//asset-clip[@srcEnable='audio']")
    require(len(audio_only) == 1 and audio_only[0].get("enabled") == "0" and audio_only[0].get("lane") == "-2",
            "Linked audio was duplicated or detached audio played picture")
    require(spine.find("title/text/text-style").text == "Here & there", "Title text was not transferred")

    for source_name, target, reversed_ in (("ramp-applied.room", "ramp-edit.fcpxml", False),
                                           ("ramp-reversed.room", "ramp-reverse-edit.fcpxml", True)):
        _, ramped = export(room.with_name(source_name), target)
        points = ramped.find(".//timeMap").findall("timept")
        values = [Fraction(point.get("value")[:-1]) for point in points]
        require(len(values) > 4 and values == sorted(values, reverse=reversed_),
                "The speed ramp did not preserve its source time and playback direction")
    before = output.read_bytes()
    overwrite = subprocess.run([*command, str(source), "--export-fcpxml", str(output)], capture_output=True)
    require(overwrite.returncode and output.read_bytes() == before, "FCPXML export overwrote an existing document")


def verify_export_encoding(room, invocation, tool, probe, melt):
    if melt is None:
        return
    command = [*invocation, "--melt", melt, "--ffmpeg", tool, "--export-report"]
    picture = room.with_name("web hevc without audio.mp4")
    export = json.loads(subprocess.check_output(
        [*command, "--render", str(picture), "--video-codec", "hevc", "--export-quality", "web", "--no-export-audio",
         "--video-framing", "vertical", "144", "0.5", "0.5", "--export-range", "15", "45"]))
    streams = json.loads(subprocess.check_output(
        [probe, "-v", "error", "-show_streams", "-of", "json", str(picture)]))["streams"]
    require(len(streams) == 1 and streams[0]["codec_name"] == export["codec"] == "hevc"
            and streams[0]["pix_fmt"] == "yuv420p" and streams[0]["color_transfer"] == "bt709"
            and streams[0]["width"] == export["width"] == 144 and streams[0]["height"] == export["height"] == 256
            and int(streams[0]["nb_frames"]) == export["frames"] == 30 and export["duration"] == 1
            and not export["include_audio"], "HEVC preview, crop or audio options produced the wrong stream")
    audio = room.with_name("custom loudness export.wav")
    loudness = json.loads(subprocess.check_output(
        [*command, "--render", str(audio), "--loudness-target=-20.5"]))
    require(loudness["loudnessTarget"] == -20.5 and abs(loudness["lufs"] + 20.5) <= 0.35
            and loudness["truePeakDB"] <= -1 and loudness["include_audio"],
            "Export report missed the requested loudness or the level of the written file")


def verify_export_framing(room, invocation, tool, probe=None, melt=None):
    if melt is None:
        return
    command = invocation[:-1]
    session = json.loads(room.read_text(encoding="utf-8"))
    project = session["project"]
    project.update(width=320, height=180)
    clip = project["clips"][0]
    clip.update(start=0, duration=2, sourceStart=0)
    project["clips"] = [clip]
    media = room.with_name("media & clips") / "Framing colors.mp4"
    ffmpeg(tool, "-f", "lavfi", "-i", "color=c=red:s=320x180:r=30:d=2", "-vf",
           "drawbox=x=160:y=0:w=160:h=180:color=blue:t=fill", "-c:v", "mpeg4", str(media))
    asset = next(asset for asset in project["assets"] if asset["id"] == clip["assetID"])
    asset.update(path=str(media), relativePath=media.relative_to(room.parent).as_posix(), width=320, height=180)
    source = room.with_name("reframe-source.room")
    source.write_text(json.dumps(session), encoding="utf-8")
    before = source.read_bytes()

    def export(project, label, shape, size, x, y, *extra):
        output = room.with_name(label + ".mp4")
        subprocess.run([*command, str(project), "--render", str(output), "--melt", melt, "--ffmpeg", tool,
                        "--video-framing", shape, str(size), str(x), str(y), *extra],
                       check=True, capture_output=True)
        stream = json.loads(subprocess.check_output([probe, "-v", "error", "-select_streams", "v:0",
                                                     "-show_streams", "-of", "json", str(output)], encoding="utf-8"))
        return output, stream["streams"][0]

    left, info = export(source, "reframe-left", "vertical", 180, 0, 0.5)
    right, _ = export(source, "reframe-right", "vertical", 180, 1, 0.5)
    square, sq = export(source, "reframe-square", "square", 0, 0.5, 0.5)
    _, portrait = export(source, "reframe-portrait", "portrait", 144, 0.5, 0.5)
    _, original = export(source, "reframe-resized", "original", 90, 0.5, 0.5)
    require((info["width"], info["height"], info["sample_aspect_ratio"], int(info["nb_frames"]))
            == (180, 320, "1:1", 60) and (sq["width"], sq["height"]) == (180, 180)
            and (portrait["width"], portrait["height"]) == (144, 180)
            and (original["width"], original["height"]) == (160, 90),
            "Exported video dimensions, frame count or pixel aspect did not match the selected shape")

    def pixels(path, size):
        return ffmpeg(tool, "-i", str(path), "-vf", f"scale={size}:1", "-frames:v", "1", "-pix_fmt", "rgb24",
                      "-f", "rawvideo", "-threads", "1", "-")

    left_pixel, right_pixel = pixels(left, 1), pixels(right, 1)
    require(left_pixel[0] > 215 and left_pixel[2] < 20 and right_pixel[0] < 25 and right_pixel[2] > 215,
            "Changing the crop center did not choose a different source region")
    centered = [ffmpeg(tool, "-i", str(square), "-vf", f"crop=2:2:{x}:90,scale=1:1", "-frames:v", "1",
                       "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-") for x in (40, 140)]
    require(centered[0][0] > 180 and centered[0][2] < 30 and centered[1][0] < 30 and centered[1][2] > 180,
            "The square crop did not keep both sides of the source composition")

    captioned, cropped = export(room.with_name("captions-imported.room"), "reframe-captions", "vertical", 180,
                                0, 0.5, "--export-range", "24", "45", "--loudness-target", "-14")
    require(cropped["width"] == 180 and cropped["height"] == 320 and int(cropped["nb_frames"]) == 21,
            "Marked and target-loudness exports lost their video framing")
    sample = ffmpeg(tool, "-i", str(captioned), "-vf", "crop=180:72:0:214", "-frames:v", "1", "-pix_fmt", "rgb24",
                    "-f", "rawvideo", "-threads", "1", "-")
    whites = [index % 180 for index, (r, g, b) in enumerate(struct.iter_unpack("BBB", sample))
              if min(r, g, b) > 155]
    require(len(whites) > 8 and 55 < sum(whites) / len(whites) < 137,
            "Captions did not stay in the reframed output")
    require(source.read_bytes() == before, "Reframing changed the saved sequence")


def verify_paste_grade(room, invocation, tool, melt=None):
    command = invocation[:-1]
    source_dir = room.with_name("grade-copy-source")
    target_dir = room.with_name("grade-copy-target")
    source_dir.mkdir()
    target_dir.mkdir()
    lut = source_dir / "Swapped.cube"
    lut.write_text("LUT_3D_SIZE 2\n" + "".join(f"{blue} {green} {red}\n" for blue in range(2)
                                             for green in range(2) for red in range(2)), encoding="ascii")
    session = json.loads(room.read_text(encoding="utf-8"))
    for asset in session["project"]["assets"]:
        asset["relativePath"] = "../" + asset["relativePath"]
    clip = session["project"]["clips"][0]
    clip.update(grade=dict(look="Swapped.cube", lookIntensity=1),
                hueSaturation=dict(shifts={"greens": dict(saturation=-50)}),
                levels=dict(black=4, white=250, midtones=1.1))
    source = source_dir / "graded.room"
    source.write_text(json.dumps(session), encoding="utf-8")

    destination = target_dir / "target.room"
    target_data = json.loads(json.dumps(session))
    target = target_data["project"]["clips"][0]
    target.update(grade=dict(look="Mono"), hueSaturation=dict(shifts={"master": dict(lightness=35)}),
                  levels=dict(black=40, white=200), transform=dict(scale=1.2, x=0.03, y=0))
    destination.write_text(json.dumps(target_data), encoding="utf-8")

    def paste(source, into, output, source_id, clip_id, check=True):
        return subprocess.run([*command, str(into), "--paste-grade", str(source), source_id,
                               "--selected-clip", clip_id, "--save-copy", str(output)],
                              check=check, capture_output=True, encoding="utf-8")

    output = target_dir / "pasted.room"
    action = paste(source, destination, output, clip["id"], target["id"])
    actual = json.loads(output.read_text(encoding="utf-8"))["project"]["clips"]
    old_source = clip["grade"]
    expected = dict(target, grade=dict(look=str(lut), lookRelativePath="../grade-copy-source/Swapped.cube",
                                      lookIntensity=old_source["lookIntensity"]),
                    hueSaturation=clip["hueSaturation"], levels=clip["levels"])
    require(actual[0] == expected and actual[1:] == target_data["project"]["clips"][1:]
            and json.loads(action.stdout)["focusClip"] == target["id"],
            "Grade paste did not replace matching effects or changed other clip settings")
    ungraded = session["project"]["clips"][1]
    cleared = target_dir / "cleared.room"
    paste(source, output, cleared, ungraded["id"], target["id"])
    empty = json.loads(cleared.read_text(encoding="utf-8"))["project"]["clips"][0]
    require(all(key not in empty for key in ("grade", "hueSaturation", "levels"))
            and empty["transform"] == target["transform"], "Pasting an ungraded clip did not clear only the grade")
    rejected = target_dir / "rejected.room"
    audio = session["project"]["clips"][2]["id"]
    require(paste(source, destination, rejected, clip["id"], audio, check=False).returncode and not rejected.exists(),
            "The grade clipboard wrote onto an audio clip")

    if melt is not None:
        still = target_dir / "fcp-grade-preview.png"
        subprocess.run([*command, str(output), "--render", str(still), "--melt", melt, "--frame", "20"],
                       check=True, capture_output=True)
        values = ffmpeg(tool, "-i", str(still), "-vf", "scale=1:1", "-frames:v", "1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        require(values[2] > 215 and values[0] < 20, "Pasted custom LUT did not render")


def verify_ripple_trim(room, invocation, tool, melt=None):
    before = room.read_bytes()
    project = json.loads(before)["project"]
    base, picture, audio, locked = project["clips"]
    command = invocation[:-1]

    def trim(name, edge, position, *options):
        target = room.with_name(name + ".room")
        reply = json.loads(subprocess.check_output(
            [*invocation, "--ripple-trim-" + edge, str(position), *options, "--save-copy", str(target)],
            encoding="utf-8"))
        clips = json.loads(target.read_text(encoding="utf-8"))["project"]["clips"]
        return target, reply, clips

    head, plan, clips = trim("ripple-head", "head", 45)
    require(plan["focusFrame"] == 30 and locked in clips, "Ripple head did not land at the edit or touched a lock")
    after_picture = next(clip for clip in clips if clip["trackID"] == picture["trackID"])
    after_audio = next(clip for clip in clips if clip["trackID"] == audio["trackID"] and clip["start"] == 1)
    require((after_picture["start"], after_picture["sourceStart"], after_picture["duration"]) == (1, 1, 0.5)
            and (after_audio["sourceStart"], after_audio["duration"]) == (1, 0.5)
            and after_picture["linkID"] == after_audio["linkID"] != audio["linkID"],
            "Ripple head did not preserve staggered audio/video alignment and links")
    after_base = next(clip for clip in clips if clip["trackID"] == base["trackID"] and clip["start"] == 1)
    require((after_base["sourceStart"], after_base["duration"]) == (1, 1),
            "Ripple head did not cut through the other unlocked tracks")

    _, plan, clips = trim("ripple-tail-selected", "tail", 45, "--selected-clip", picture["id"])
    require(plan["focusFrame"] == 45 and base in clips and locked in clips
            and dict(picture, duration=0.5) in clips and dict(audio, duration=1) in clips,
            "Selected ripple tail touched unrelated tracks or kept the wrong part of a linked clip")
    _, _, clips = trim("ripple-tail-all", "tail", 45)
    require(dict(base, duration=1) in clips
            and any(clip["trackID"] == base["trackID"] and (clip["start"], clip["sourceStart"], clip["duration"])
                    == (1.5, 1.5, 0.5) for clip in clips), "Global ripple tail left a gap on another track")

    rejected = room.with_name("ripple-trim-rejected.room")
    for pos in (0, 85):
        result = subprocess.run([*invocation, "--ripple-trim-head", str(pos), "--save-copy", str(rejected)],
                                capture_output=True)
        require(result.returncode != 0 and not rejected.exists(), "Ripple trim accepted an empty or locked position")
    require(room.read_bytes() == before, "Ripple trim changed the source project")

    if melt is not None:
        rendered = head.with_suffix(".mp4")
        subprocess.run([*command, str(head), "--render", str(rendered), "--melt", melt], check=True)
        pixels = ffmpeg(tool, "-i", str(rendered), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        require(len(pixels) == 90 * 3, "Ripple trim moved media on a locked track")
        verify_pixel(45, pixels[38 * 3:39 * 3])
        verify_pixel(15, pixels[48 * 3:49 * 3])
        verify_pixel(0, pixels[65 * 3:66 * 3])
        verify_audio(tool, rendered, expected_tones=((1.2, (True, True)), (1.65, (False, True))))


def verify_close_gap(room, invocation, tool, melt=None):
    before = room.read_bytes()
    saved = json.loads(before)
    project = saved["project"]
    lower, upper, audio, locked = project["clips"]
    pair = uid("clips after a gap")
    video = dict(upper, id=uid("picture after a gap"), start=3, duration=0.5, linkID=pair)
    sound = dict(audio, id=uid("sound after a gap"), start=3.2, duration=0.4, linkID=pair)
    project["clips"].extend((video, sound))
    source = room.with_name("gap-source.room")
    source.write_text(json.dumps(saved), encoding="utf-8")
    command = invocation[:-1]

    def close(project, name, track, position):
        output = room.with_name(name + ".room")
        subprocess.run([*command, str(project), "--close-gap", track, str(position),
                        "--save-copy", str(output)], check=True, capture_output=True)
        return output, json.loads(output.read_text(encoding="utf-8"))["project"]["clips"]

    closed, clips = close(source, "gap-closed", video["trackID"], 75)
    require(clips == [lower, upper, audio, locked, dict(video, start=2), dict(sound, start=2.2)],
            "Closing the gap did not shift later linked clips by the same amount")
    _, clips = close(source, "leading-gap-closed", lower["trackID"], 10)
    require(clips == [dict(lower, start=0), upper, audio, locked, video, sound],
            "Closing a leading gap moved other tracks")

    obstacle = dict(audio, id=uid("earlier obstacle"), start=2.5, duration=0.5, linkID=None)
    project["clips"].append(obstacle)
    blocked = room.with_name("gap-blocked.room")
    blocked.write_text(json.dumps(saved), encoding="utf-8")
    _, clips = close(blocked, "gap-partial", video["trackID"], 75)
    require(clips[-3:] == [dict(video, start=2.8), dict(sound, start=3), obstacle],
            "Closing a gap did not stop at an earlier clip on a linked track")

    invalid = room.with_name("gap-rejected.room")
    for track, position in ((video["trackID"], 35), (lower["trackID"], 100), (locked["trackID"], 15)):
        result = subprocess.run([*command, str(source), "--close-gap", track, str(position),
                                 "--save-copy", str(invalid)], capture_output=True)
        require(result.returncode != 0 and not invalid.exists(), "Occupied, trailing or locked gap was closed")
    require(room.read_bytes() == before, "Closing the gap changed the source project")

    if melt is not None:
        rendered = closed.with_suffix(".mp4")
        subprocess.run([*command, str(closed), "--render", str(rendered), "--melt", melt], check=True)
        pixels = ffmpeg(tool, "-i", str(rendered), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        require(len(pixels) == 90 * 3, "Closing a gap changed the duration of a locked track")
        verify_pixel(45, pixels[67 * 3:68 * 3])
        verify_audio(tool, rendered, expected_tones=((2.05, (False, True)), (2.3, (True, True))))


def verify_close_all_gaps(room, invocation):
    source = room.with_name("gap-source.room")
    saved = json.loads(source.read_text(encoding="utf-8"))
    project = saved["project"]
    lower, upper, _, locked = project["clips"][:4]
    extra_lower = dict(lower, id=uid("later lower track"), start=4.2, duration=0.4)
    extra_upper = dict(upper, id=uid("later upper track"), start=4.4, duration=0.25, linkID=None)
    project["clips"].extend((extra_lower, extra_upper))
    fixture = room.with_name("all-gaps-source.room")
    fixture.write_text(json.dumps(saved), encoding="utf-8")
    original = fixture.read_bytes()
    command = invocation[:-1]

    def close(input_room, output_name, *options):
        target = room.with_name(output_name + ".room")
        subprocess.run([*command, str(input_room), "--close-all-gaps", *options, "--save-copy", str(target)],
                       check=True, capture_output=True)
        return target, json.loads(target.read_text(encoding="utf-8"))["project"]["clips"]

    selected, clips = close(fixture, "gaps-selected", "--selected-clip", upper["id"])
    require(clips[0:4] == project["clips"][:4] and [clip["start"] for clip in clips[4:]] == [2, 2.2, 4.2, 2.5],
            "Closing all gaps on one track moved another track or lost a linked position")
    all_tracks, clips = close(fixture, "gaps-all")
    require(clips[0:4] == project["clips"][:4] and [clip["start"] for clip in clips[4:]] == [2, 2.2, 2.5, 2.5],
            "Closing all gaps did not cover all unlocked tracks or preserve an earlier locked clip")
    _, sequential = close(selected, "gaps-all-after-selected")
    require(sequential == clips and fixture.read_bytes() == original,
            "Closing remaining gaps from the scoped edit produced a different timeline or changed the source")

    rejected = room.with_name("gaps-all-rejected.room")
    for input_room, options in ((all_tracks, []), (fixture, ["--selected-clip", locked["id"]])):
        result = subprocess.run([*command, str(input_room), "--close-all-gaps", *options,
                                 "--save-copy", str(rejected)], capture_output=True)
        require(result.returncode != 0 and not rejected.exists(), "A blocked or locked gap created an edit")


def verify_reverse(room, invocation, tool, melt=None):
    project = json.loads(room.read_text(encoding="utf-8"))["project"]
    lower, video, audio, locked = project["clips"]
    video["sourceStart"] = 0.1
    tone = project["assets"][2]
    if melt is not None:
        two_tones = room.parent / "media & clips" / "forward and backward tones.wav"
        ffmpeg(tool, "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
               "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=1",
               "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1", str(two_tones))
        tone["relativePath"] = two_tones.relative_to(room.parent).as_posix()
    source = room.with_name("reverse-source.room")
    source.write_text(json.dumps(dict(version=1, project=project)), encoding="utf-8")
    before = source.read_bytes()
    command = invocation[:-1]
    target = room.with_name("reverse.room")
    reverse = ["--reverse-clip", "--selected-clip", video["id"]]
    plan = json.loads(subprocess.check_output(
        [*command, str(source), *reverse, "--save-copy", str(target)], encoding="utf-8"))
    clips = json.loads(target.read_text(encoding="utf-8"))["project"]["clips"]
    require(clips == [lower, dict(video, reversed=True, sourceStart=0.4),
                      dict(audio, reversed=True, sourceStart=0.5), locked]
            and plan["focusClip"] == video["id"] and plan["editResult"]["clips"] == clips[1:3],
            "Reverse did not preserve or report the selected source intervals and links")
    require(source.read_bytes() == before and plan["frames"] == 90, "Reverse changed the timeline length or source file")

    restored = room.with_name("reverse-restored.room")
    subprocess.run([*command, str(target), *reverse, "--save-copy", str(restored)], capture_output=True, check=True)
    require(json.loads(restored.read_text(encoding="utf-8"))["project"]["clips"] == project["clips"],
            "Reversing again did not restore the original source intervals")

    legacy = room.with_name("reverse-legacy.room")
    project["clips"][1] = dict(video, assetID=lower["assetID"], sourceStart=0,
                               reversedFrom=dict(assetID=video["assetID"], sourceStart=video["sourceStart"]))
    legacy.write_text(json.dumps(dict(version=1, project=project)), encoding="utf-8")
    legacy_restored = room.with_name("reverse-legacy-restored.room")
    subprocess.run([*command, str(legacy), *reverse, "--save-copy", str(legacy_restored)], capture_output=True, check=True)
    require(json.loads(legacy_restored.read_text(encoding="utf-8"))["project"]["clips"][1] == video,
            "A project with pre-reversed media could not restore its original footage")

    if melt is None:
        return

    def render(project, output_name, *options):
        output = room.with_name(output_name)
        subprocess.run([*command, str(project), "--render", str(output), "--melt", melt, *options], check=True)
        pixels = ffmpeg(tool, "-i", str(output), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        return output, pixels

    full, pixels = render(target, "reverse.mp4")
    verify_pixel(45, pixels[37 * 3:38 * 3])
    require(pixels[54 * 3 + 1] > 85 and pixels[54 * 3 + 2] < 45, "Video did not run backwards to its earlier frame")
    samples = mono_samples(tool, full)
    require(tone_amplitude(samples, 0.68, 660) > 700 and tone_amplitude(samples, 0.68, 440) < 150
            and tone_amplitude(samples, 1.19, 440) > 700 and tone_amplitude(samples, 1.19, 880) > 500
            and tone_amplitude(samples, 1.19, 660) < 150, "Audio did not play in reverse with the original pitch")

    split = room.with_name("reverse-split.room")
    subprocess.run([*command, str(target), "--split-frame", "45", "--selected-clip", video["id"],
                    "--save-copy", str(split)], capture_output=True, check=True)
    _, marked = render(split, "reverse-marked.mp4", "--export-range", "40", "56")
    require(len(marked) == 16 * 3 and all(abs(a - b) <= 7 for a, b in zip(marked, pixels[40 * 3:56 * 3])),
            "Splitting and cropping reverse playback changed its frame order")

    frozen = room.with_name("reverse-freeze.room")
    subprocess.run([*command, str(target), "--freeze-frame", "52", "1", "--selected-clip", video["id"],
                    "--save-copy", str(frozen)], capture_output=True, check=True)
    _, still = render(frozen, "reverse-freeze.png", "--frame", "62")
    require(len(still) == 3 and still[1] > 85 and still[2] < 45, "Freeze did not sample the displayed reversed frame")


def verify_speed(room, invocation, tool, melt=None):
    before = room.read_bytes()
    document = json.loads(before)
    project = document["project"]
    lower, video, audio, locked = project["clips"]
    video["sourceStart"] = 0.1
    follower = dict(lower, id=uid("clip after speed change"), trackID=video["trackID"], start=2, duration=0.25)
    project["clips"].append(follower)
    source = room.with_name("speed-source.room")
    source.write_text(json.dumps(document), encoding="utf-8")
    command = invocation[:-1]
    speed_args = [*command, str(source), "--selected-clip", video["id"], "--clip-speed"]
    fast = room.with_name("speed-fast.room")
    plan = json.loads(subprocess.check_output([*speed_args, "2", "--save-copy", str(fast)], encoding="utf-8"))
    clips = json.loads(fast.read_text(encoding="utf-8"))["project"]["clips"]
    require(clips[1] == dict(video, speed=2, duration=0.5) and clips[2]["speed"] == 2
            and abs(clips[2]["duration"] - 23 / FPS) < 1e-9 and clips[2]["linkID"] == audio["linkID"],
            "Speed change lost a source span or changed the linked audio timing")
    require(clips[0] == lower and clips[3] == locked and clips[4] == follower
            and plan["focusClip"] == video["id"], "Faster speed affected other clips or cleared the selection")

    slow = room.with_name("speed-slow.room")
    subprocess.run([*speed_args, "1/2", "--save-copy", str(slow)], capture_output=True, check=True)
    clips = json.loads(slow.read_text(encoding="utf-8"))["project"]["clips"]
    require(clips[1] == dict(video, speed=0.5, duration=2) and clips[2] == dict(audio, speed=0.5, duration=3)
            and clips[4] == dict(follower, start=3) and clips[3] == locked,
            "Slower speed overwrote the following clip or moved a locked track")

    split = room.with_name("speed-split.room")
    subprocess.run([*command, str(fast), "--selected-clip", video["id"], "--split-frame", "36",
                    "--save-copy", str(split)], capture_output=True, check=True)
    halves = json.loads(split.read_text(encoding="utf-8"))["project"]["clips"]
    require((halves[-2]["sourceStart"], halves[-1]["sourceStart"]) == (0.5, 1.4)
            and halves[-2]["speed"] == halves[-1]["speed"] == 2, "Split used the wrong speed-adjusted source offset")
    rejected = room.with_name("speed-rejected.room")
    for rate in ("0", "101"):
        result = subprocess.run([*speed_args, rate, "--save-copy", str(rejected)], capture_output=True)
        require(result.returncode != 0 and not rejected.exists(), "Invalid clip speed was saved")
    require(room.read_bytes() == before, "Speed change modified the input project")

    if melt is None:
        return

    def render(project, output_name, *options):
        output = room.with_name(output_name)
        subprocess.run([*command, str(project), "--render", str(output), "--melt", melt, *options], check=True)
        pixels = ffmpeg(tool, "-i", str(output), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        return output, pixels

    full, pixels = render(fast, "speed-fast.mp4")
    require(len(pixels) == 90 * 3 and pixels[34 * 3 + 1] > 85 and pixels[34 * 3 + 2] < 45,
            "Faster video did not start inside the intended source span")
    verify_pixel(45, pixels[39 * 3:40 * 3])
    verify_pixel(15, pixels[45 * 3:46 * 3])
    samples = mono_samples(tool, full)
    before_high = 0.72
    require(tone_amplitude(samples, before_high, 440) > 800
            and tone_amplitude(samples, before_high, 880) < 180,
            "Faster audio did not preserve the original pitch")
    verify_audio(tool, full, expected_tones=((0.10, (False, False)), (0.72, (True, False)),
                                            (1.09, (True, True)), (1.6, (False, True))))

    _, marked = render(split, "speed-marked.mp4", "--export-range", "34", "42")
    require(len(marked) == 8 * 3 and all(abs(a - b) <= 7 for a, b in zip(marked, pixels[34 * 3:42 * 3])),
            "Marked speed export jumped in the source after splitting")
    _, image = render(fast, "speed-still.png", "--frame", "39")
    verify_pixel(45, image)
    slowed, slow_pixels = render(slow, "speed-slow.mp4")
    require(len(slow_pixels) == 105 * 3 and slow_pixels[48 * 3 + 1] > 85,
            "Slower video did not retain the earlier picture for longer")
    slow_samples = mono_samples(tool, slowed)
    require(tone_amplitude(slow_samples, 0.8, 440) > 800 and tone_amplitude(slow_samples, 0.8, 220) < 180,
            "Slower audio did not preserve the original pitch")


def verify_sticky_speed(room, invocation):
    before = room.read_bytes()
    saved = json.loads(before)
    project = saved["project"]
    base, video, audio, locked = project["clips"]
    link = uid("sticky speed links")
    follower = dict(base, id=uid("sticky speed follower"), trackID=video["trackID"],
                    start=2, duration=0.4, linkID=link)
    partner = dict(audio, id=uid("sticky speed partner"), start=2.1, duration=0.3, linkID=link)
    later = dict(base, id=uid("sticky speed later"), trackID=video["trackID"], start=2.8, duration=0.2)
    project["clips"].extend((follower, partner, later))
    source = room.with_name("sticky speed source.room")
    source.write_text(json.dumps(saved), encoding="utf-8")

    def edit(name, *options):
        output = room.with_name(f"sticky speed {name}.room")
        subprocess.run([*invocation[:-1], str(source), "--selected-clip", video["id"], "--sticky-edges",
                        *options, "--save-copy", str(output)], check=True, capture_output=True)
        return json.loads(output.read_text(encoding="utf-8"))["project"]["clips"]

    edited = edit("fixed", "--clip-speed", "2")
    require(edited[1]["duration"] == 0.5 and edited[1]["sourceStart"] == video["sourceStart"]
            and edited[2]["speed"] == 2 and edited[2]["linkID"] == audio["linkID"]
            and edited[4] == dict(follower, start=1.5) and edited[5] == dict(partner, start=1.6)
            and edited[6] == later and edited[3] == locked,
            "Sticky fixed speed left a gap, lost the linked offset, or moved a separated or locked clip")

    curve = dict(inFrom=0.55, inTo=0.7, outFrom=1.2, outTo=1.4, startSpeed=2, endSpeed=2)
    edited = edit("ramp", "--speed-ramp", json.dumps(curve))
    cut = round((edited[1]["start"] + edited[1]["duration"]) * FPS)
    require(edited[1]["ramp"] == curve and edited[2]["ramp"]["startSpeed"] == 2
            and cut < round(follower["start"] * FPS)
            and round(edited[4]["start"] * FPS) == cut and round(edited[5]["start"] * FPS) == cut + 3
            and edited[6] == later and room.read_bytes() == before,
            "Sticky speed ramp did not keep the following linked pair attached to the change")

    locked_source = room.with_name("sticky speed locked source.room")
    locked["linkID"] = link
    locked_source.write_text(json.dumps(saved), encoding="utf-8")
    output = room.with_name("sticky speed blocked.room")
    failed = subprocess.run([*invocation[:-1], str(locked_source), "--selected-clip", video["id"],
                             "--sticky-edges", "--clip-speed", "2", "--save-copy", str(output)],
                            capture_output=True)
    require(failed.returncode != 0 and b"locked clip blocks the speed change" in failed.stderr
            and not output.exists(), "Sticky speed applied some changes despite a locked linked follower")


def verify_freeze(room, invocation, tool, melt=None):
    before = room.read_bytes()
    original = json.loads(before)
    project = original["project"]
    clips = project["clips"]
    video, audio = clips[1:3]
    video["sourceStart"] = 0.1
    source = room.with_name("freeze-source.room")
    source.write_text(json.dumps(original), encoding="utf-8")
    command = invocation[:-1]
    result = room.with_name("freeze.room")
    plan = json.loads(subprocess.check_output(
        [*command, str(source), "--freeze-frame", "39", "2", "--selected-clip", video["id"],
         "--save-copy", str(result)], encoding="utf-8"))
    edited = json.loads(result.read_text(encoding="utf-8"))["project"]["clips"]
    frozen = edited[-1]
    require(frozen["freeze"] and (frozen["start"], frozen["duration"], frozen["sourceStart"]) == (1.3, 2, 0.4)
            and frozen["assetID"] == video["assetID"] and not frozen.get("linkID"), "Freeze captured the wrong frame")
    require(plan["focusClip"] == frozen["id"] and plan["focusFrame"] == 39 and plan["frames"] == 120,
            "Freeze was not selected or did not extend the affected tracks")
    tails = [clip for clip in edited if clip["start"] == 3.3]
    require(len(tails) == 2 and tails[0]["linkID"] == tails[1]["linkID"] != video["linkID"]
            and {clip["sourceStart"] for clip in tails} == {0.4, 0.8}
            and clips[0] in edited and clips[3] in edited, "Freeze lost sync or moved unrelated clips")

    timed = room.with_name("freeze default midpoint.room")
    midpoint = json.loads(subprocess.check_output(
        [*command, str(source), "--freeze-at", "{}", "--selected-clip", video["id"], "--save-copy", str(timed)]))
    hold = midpoint["editResult"]["clips"][0]
    require(hold["freeze"] and hold["start"] == 1.5 and hold["duration"] == 2
            and hold["id"] == midpoint["focusClip"] and midpoint["focusFrame"] == 45,
            "Timed freeze did not hold the midpoint for the default duration")

    split = room.with_name("freeze-split.room")
    subprocess.run([*command, str(result), "--split-frame", "60", "--selected-clip", frozen["id"],
                    "--save-copy", str(split)], capture_output=True, check=True)
    halves = [clip for clip in json.loads(split.read_text(encoding="utf-8"))["project"]["clips"] if clip.get("freeze")]
    require(len(halves) == 2 and all(clip["sourceStart"] == 0.4 for clip in halves),
            "Splitting changed the sampled frame")
    trim = room.with_name("freeze-trimmed.room")
    subprocess.run([*command, str(result), "--trim-head", "48", "--selected-clip", frozen["id"],
                    "--save-copy", str(trim)], capture_output=True, check=True)
    shortened = json.loads(trim.read_text(encoding="utf-8"))["project"]["clips"][-1]
    require(shortened["sourceStart"] == 0.4 and shortened["start"] == 1.6, "Trim changed the sampled source frame")

    rejected = room.with_name("freeze-invalid.room")
    for selected, position in ((audio["id"], 39), (video["id"], 20)):
        error = subprocess.run([*command, str(source), "--freeze-frame", str(position), "2",
                                "--selected-clip", selected, "--save-copy", str(rejected)], capture_output=True)
        require(error.returncode != 0 and not rejected.exists(), "Freeze accepted an invalid selection or playhead")

    boundary = room.with_name("freeze-clip-start.room")
    subprocess.run([*command, str(source), "--freeze-frame", "30", "2", "--selected-clip", video["id"],
                    "--save-copy", str(boundary)], capture_output=True, check=True)
    at_start = json.loads(boundary.read_text(encoding="utf-8"))["project"]["clips"]
    early = next(clip for clip in at_start if clip["id"] == audio["id"])
    require(early["start"] == 0.5 and early["duration"] == 0.5,
            "Freeze at a video boundary moved the earlier linked audio")
    require(room.read_bytes() == before, "Freezing changed the input project")

    if melt is None:
        return

    def render(target, name, *options):
        output = room.with_name(name)
        subprocess.run([*command, str(target), "--render", str(output), "--melt", melt, *options], check=True)
        colors = ffmpeg(tool, "-i", str(output), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        return output, colors

    def is_green(color):
        red, green, blue = color
        return green > 82 and max(red, blue) < 55

    output, pixels = render(result, "freeze.mp4")
    require(len(pixels) == 120 * 3 and all(is_green(pixels[i * 3:i * 3 + 3]) for i in range(39, 99)),
            "Hold contains changing frames or the wrong source frame")
    verify_pixel(45, pixels[105 * 3:106 * 3])
    verify_audio(tool, output, seconds=4, expected_tones=((1.1, (True, True)), (2.0, (False, True)),
                                                          (3.05, (False, False)), (3.5, (True, False))))
    _, cropped = render(split, "freeze-range.mp4", "--export-range", "68", "80")
    require(len(cropped) == 12 * 3 and all(is_green(cropped[i:i + 3]) for i in range(0, len(cropped), 3)),
            "Marked export lost the frozen frame after a split")
    _, direct = render(trim, "freeze-trim.png", "--frame", "75")
    require(len(direct) == 3 and is_green(direct), "Direct seek changed the trimmed freeze frame")

    faded = room.with_name("freeze-faded.room")
    subprocess.run([*command, str(result), "--selected-clip", frozen["id"], "--video-fades",
                    "0.4", "linear", "0", "linear", "--save-copy", str(faded)], capture_output=True, check=True)
    _, first = render(faded, "freeze-fade-start.png", "--frame", "39")
    _, later = render(faded, "freeze-fade-full.png", "--frame", "55")
    verify_pixel(15, first)
    require(is_green(later), "Video fade did not advance across the freeze clip")


def verify_markers(room, invocation):
    original = json.loads(room.read_text(encoding="utf-8"))
    original["project"]["markers"] = [
        dict(id=uid("past timeline"), time=3.5, name="", tint="white"),
        dict(id=uid("first marker"), time=0.4, name="Start", tint="green", extra="keep"),
    ]
    source = room.with_name("marker-source.room")
    source.write_text(json.dumps(original), encoding="utf-8")
    command = invocation[:-1]
    plan = json.loads(subprocess.check_output([*command, str(source)], encoding="utf-8"))
    require([(marker["frame"], marker["name"]) for marker in plan["markers"]] == [(12, "Start"), (105, "")],
            "Stored markers were unsorted, moved or lost")

    def change(project, target_name, *edit):
        target = room.with_name(f"{target_name}.room")
        plan = json.loads(subprocess.check_output(
            [*command, str(project), *edit, "--save-copy", str(target)], encoding="utf-8"))
        return target, plan

    added, plan = change(source, "marker-added", "--add-marker", "45")
    marker = plan["markers"][1]
    require((marker["frame"], marker["name"], marker["tint"]) == (45, "Marker 3", "yellow"),
            "New marker did not use the requested frame and defaults")
    edited, plan = change(added, "marker-edited", "--edit-marker", marker["id"],
                          json.dumps(dict(frame=51, name="--旁白 & Intro", tint="purple")))
    require(plan["markers"][1] == dict(marker, frame=51, name="--旁白 & Intro", tint="purple"),
            "Marker edit changed its ID or did not preserve the name and color")
    saved = json.loads(edited.read_text(encoding="utf-8"))["project"]
    require(saved["markers"][:2] == original["project"]["markers"] and saved["clips"] == original["project"]["clips"],
            "Marker editing changed earlier markers or clips")

    removed, plan = change(edited, "marker-removed", "--remove-marker", marker["id"])
    require([marker["frame"] for marker in plan["markers"]] == [12, 105], "Marker removal affected other markers")
    cleared, plan = change(removed, "markers-cleared", "--clear-markers")
    require(not plan["markers"] and "markers" not in json.loads(cleared.read_text(encoding="utf-8"))["project"],
            "Clear markers left marker data in the project")

    rejected = room.with_name("marker-rejected.room")
    for number in (12, 91):
        result = subprocess.run([*command, str(source), "--add-marker", str(number),
                                 "--save-copy", str(rejected)], capture_output=True)
        require(result.returncode != 0 and not rejected.exists(), "Duplicate or out-of-range marker was added")


def verify_paste(room, invocation, tool, melt=None):
    before = room.read_bytes()
    original = json.loads(before)["project"]
    clips = original["clips"]
    same = room.with_name("paste-same.room")
    source = [str(room), clips[1]["id"]]
    plan = json.loads(subprocess.check_output(
        [*invocation, "--paste-clips", "45", *source, "same", "--save-copy", str(same)], encoding="utf-8"))
    pasted = json.loads(same.read_text(encoding="utf-8"))["project"]
    audio = pasted["clips"][2]
    copies = pasted["clips"][-2:]
    require(audio == dict(clips[2], duration=1) and pasted["clips"][3] == clips[3],
            "Paste changed a different track or did not trim the earlier audio")
    require([(clip["trackID"], clip["start"]) for clip in copies]
            == [(clips[1]["trackID"], 2), (clips[2]["trackID"], 1.5)]
            and copies[0]["linkID"] == copies[1]["linkID"] != clips[1]["linkID"],
            "Paste lost linked offsets or track identity")
    require((plan["focusClip"], plan["focusFrame"]) == (copies[0]["id"], 90),
            "The pasted selection or playhead was not updated")

    target_folder = room.parent / "paste destination"
    target_folder.mkdir()
    blank = target_folder / "another.room"
    target = dict(original, assets=[], clips=[], settingsLocked=False,
                  audioTracks=[dict(track, id=uid(f"target audio {index}"), locked=True)
                               for index, track in enumerate(original["audioTracks"])],
                  videoTracks=[dict(track, id=uid(f"target video {index}"))
                               for index, track in enumerate(original["videoTracks"])])
    tone = original["assets"][2]
    target["assets"].append(dict(tone, id=uid("tone already in target"),
                                 relativePath=(Path("..") / tone["relativePath"]).as_posix()))
    blank.write_text(json.dumps(dict(version=1, project=target)), encoding="utf-8")
    target_before = blank.read_bytes()
    cross = target_folder / "pasted.room"
    plan = json.loads(subprocess.check_output(
        [*invocation[:-1], str(blank), "--paste-clips", "0", *source, "other",
         "--save-copy", str(cross)], encoding="utf-8"))
    saved = json.loads(cross.read_text(encoding="utf-8"))["project"]
    copies = saved["clips"]
    require(len(saved["assets"]) == 2 and copies[1]["assetID"] == target["assets"][0]["id"]
            and copies[0]["assetID"] == clips[1]["assetID"], "Paste did not reuse or transfer the right source media")
    require(len(saved["audioTracks"]) == 3 and copies[1]["trackID"] == saved["audioTracks"][2]["id"]
            and copies[0]["trackID"] == target["videoTracks"][1]["id"],
            "Cross-project paste used the wrong track positions or a locked track")
    require((copies[0]["start"], copies[1]["start"], plan["focusFrame"]) == (0.5, 0, 45)
            and plan["frames"] == 45 and saved["settingsLocked"],
            "Cross-project paste did not preserve alignment or establish project settings")
    require(not any(asset["offline"] for asset in plan["mediaAssets"])
            and blank.read_bytes() == target_before and room.read_bytes() == before,
            "Paste altered the sources or did not rebase their media")
    rejected = target_folder / "rejected.room"
    result = subprocess.run([*invocation[:-1], str(blank), "--paste-clips", "1", *source, "other",
                             "--save-copy", str(rejected)], capture_output=True)
    require(result.returncode != 0 and not rejected.exists(), "Paste accepted a frame past the timeline end")

    if melt is not None:
        rendered = cross.with_suffix(".mp4")
        subprocess.run([*invocation[:-1], str(cross), "--render", str(rendered), "--melt", melt], check=True)
        pixels = ffmpeg(tool, "-i", str(rendered), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        require(len(pixels) == 45 * 3, "Pasted media has the wrong duration")
        for index in range(45):
            verify_pixel(0 if index < 15 else 45, pixels[index * 3:index * 3 + 3])
        verify_audio(tool, rendered, seconds=1.5, expected_tones=((0.1, (True, False)), (1.1, (True, False))))


def verify_duplicate(room, invocation, tool, melt=None):
    before = room.read_bytes()
    project = json.loads(before)["project"]
    originals = project["clips"]
    duplicated = room.with_name("duplicated.room")
    duplicate = ["--duplicate", "--selected-clip"]
    result = json.loads(subprocess.check_output(
        [*invocation, *duplicate, originals[1]["id"], "--save-copy", str(duplicated)], encoding="utf-8"))
    clips = json.loads(duplicated.read_text(encoding="utf-8"))["project"]["clips"]
    require(len(clips) == 6 and clips[:4] == originals and room.read_bytes() == before,
            "Duplicating changed the source clips or the input project")
    copies = clips[4:]
    require(copies[0]["linkID"] == copies[1]["linkID"] != originals[1]["linkID"]
            and result["focusClip"] == copies[0]["id"], "Duplicated pair was not linked and selected")
    for source, copy in zip(originals[1:3], copies):
        require(copy["id"] != source["id"] and copy == dict(source, id=copy["id"], linkID=copy["linkID"],
                                                           start=source["start"] + 1.5),
                "Duplicating changed source trims, track, relative timing or clip settings")

    later = room.with_name("duplicate at a timeline time.room")
    result = json.loads(subprocess.check_output(
        [*invocation, "--duplicate-at", "3.25", "--selected-clip", originals[1]["id"], "--save-copy", str(later)]))
    clips = json.loads(later.read_text(encoding="utf-8"))["project"]["clips"]
    copies = result["editResult"]["clips"]
    earliest = min(clip["start"] for clip in originals[1:3])
    require(clips[:4] == originals and clips[4:] == copies and len(copies) == 2
            and all(abs((copy["start"] - 98 / FPS) - (original["start"] - earliest)) < 1e-9
                    for copy, original in zip(copies, originals[1:3]))
            and copies[0]["linkID"] == copies[1]["linkID"] != originals[1]["linkID"],
            "A copy placed at a supplied time changed the original group or did not snap to a frame")

    overwrite = room.with_name("duplicate-overwrite-source.room")
    group_end = dict(originals[3], start=1.8, duration=0.2, linkID=originals[1]["linkID"])
    short_video = dict(originals[1], start=0.5, duration=0.5)
    short_audio = dict(originals[2], start=0.5, duration=0.5)
    video = dict(originals[0], id=uid("overwritten video"), trackID=short_video["trackID"],
                 start=1.5, duration=1.5, fadeIn=0.3, fadeOut=0.25, linkID=uid("overwritten pair"))
    audio = dict(originals[2], id=uid("overwritten audio"), start=1.5, duration=1.5,
                 fadeIn=0.3, fadeOut=0.25, linkID=video["linkID"])
    project["audioTracks"][1]["locked"] = False
    project["clips"] = [short_video, short_audio, group_end, video, audio]
    overwrite.write_text(json.dumps(dict(version=1, project=project)), encoding="utf-8")
    output = room.with_name("duplicate-overwrite.room")
    subprocess.run([*invocation[:-1], str(overwrite), *duplicate, short_video["id"], "--save-copy", str(output)],
                   capture_output=True, check=True)
    clips = json.loads(output.read_text(encoding="utf-8"))["project"]["clips"]
    require(len(clips) == 10 and clips[:3] == project["clips"][:3],
            "Overwriting changed the source group or failed to split both existing clips")
    heads = clips[3:7:2]
    tails = clips[4:7:2]
    for head, tail, original in zip(heads, tails, (video, audio)):
        require(head == dict(original, duration=0.5, fadeOut=0)
                and tail["id"] != original["id"]
                and tail == dict(original, id=tail["id"], start=2.5, duration=0.5,
                                 sourceStart=1, fadeIn=0, linkID=tail["linkID"]),
                "Overwriting did not preserve source offsets, outer fades and unaffected portions")
    require(tails[0]["linkID"] == tails[1]["linkID"] != video["linkID"],
            "Right-hand audio and video lost their distinct link")

    invalid = room.with_name("locked-duplicate.room")
    result = subprocess.run([*invocation, *duplicate, originals[3]["id"], "--save-copy", str(invalid)],
                            capture_output=True)
    require(result.returncode != 0 and not invalid.exists(), "Duplicating a locked selection succeeded")
    if melt is not None:
        rendered = duplicated.with_suffix(".mp4")
        subprocess.run([*invocation[:-1], str(duplicated), "--render", str(rendered), "--melt", melt], check=True)
        pixels = ffmpeg(tool, "-i", str(rendered), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        require(len(pixels) == 105 * 3, "Duplicated video has the wrong duration")
        for index in range(105):
            verify_pixel(45 if index >= 75 else index, pixels[index * 3:index * 3 + 3])
        verify_audio(tool, rendered, seconds=3.5,
                     expected_tones=((0.70, (True, False)), (2.75, (True, True)), (3.2, (True, False))))


def verify_detach(room, invocation, tool, probe, melt=None):
    before = room.read_bytes()
    clips = json.loads(before)["project"]["clips"]
    output = room.with_name("detached.room")
    detach = ["--detach-audio", "--selected-clip"]
    plan = json.loads(subprocess.check_output(
        [*invocation, *detach, clips[1]["id"], "--save-copy", str(output)], encoding="utf-8"))
    detached = json.loads(output.read_text(encoding="utf-8"))["project"]["clips"]
    expected = [dict(clip) for clip in clips]
    for index in (1, 2):
        expected[index].pop("linkID")
    require(detached == expected and room.read_bytes() == before and plan["editResult"]["clips"] == expected[1:3],
            "Detaching changed clip timing, media or the original project, or reported the wrong clips")
    require(not any(clip["linked"] for track in plan["displayTracks"] for clip in track["clips"]),
            "Timeline still shows detached clips as linked")

    removed = room.with_name("detached-delete.room")
    subprocess.run([*invocation[:-1], str(output), "--delete", "--selected-clip", clips[1]["id"],
                    "--save-copy", str(removed)], capture_output=True, check=True)
    surviving = json.loads(removed.read_text(encoding="utf-8"))["project"]["clips"]
    require(surviving == [expected[0], expected[2], expected[3]],
            "Deleting detached video also changed the original audio")

    invalid = room.with_name("rejected-detach.room")
    result = subprocess.run([*invocation, *detach, clips[0]["id"], "--save-copy", str(invalid)],
                            capture_output=True)
    require(result.returncode != 0 and not invalid.exists(), "Detaching an unlinked clip succeeded")
    locked = room.with_name("locked-detach-source.room")
    saved = json.loads(before)
    saved["project"]["clips"][3]["linkID"] = clips[1]["linkID"]
    locked.write_text(json.dumps(saved), encoding="utf-8")
    result = subprocess.run([*invocation[:-1], str(locked), *detach, clips[3]["id"],
                             "--save-copy", str(invalid)], capture_output=True)
    require(result.returncode != 0 and not invalid.exists(), "Detaching from a locked track succeeded")

    if melt is not None:
        video = output.with_suffix(".mp4")
        subprocess.run([*invocation[:-1], str(output), "--render", str(video), "--melt", melt], check=True)
        verify_video(tool, probe, video)
        verify_audio(tool, video)


def verify_delete(room, invocation, tool, melt=None):
    before = room.read_bytes()
    original = json.loads(before)
    project = original["project"]
    clips = project["clips"]
    delete = ["--delete", "--selected-clip"]
    output = room.with_name("deleted.room")
    arguments = [*invocation, *delete, clips[1]["id"], "--save-copy", str(output)]
    plan = json.loads(subprocess.check_output(arguments, encoding="utf-8"))
    saved = json.loads(output.read_text(encoding="utf-8"))["project"]
    require(saved["clips"] == [clips[0], clips[3]], "Deletion affected unrelated clips or left a linked clip")
    require(len(saved["assets"]) == len(project["assets"]) and plan["frames"] == 90,
            "Deletion removed source media or shifted the timeline")
    require(room.read_bytes() == before, "Deleting changed the input project")

    invalid = room.with_name("locked-delete.room")
    locked = subprocess.run([*invocation, *delete, clips[3]["id"], "--save-copy", str(invalid)],
                            capture_output=True)
    require(locked.returncode != 0 and not invalid.exists(), "Deletion on a locked track succeeded")

    condition = room.with_name("locked-link.room")
    changed = json.loads(before)
    changed["project"]["clips"][3]["linkID"] = clips[1]["linkID"]
    condition.write_text(json.dumps(changed), encoding="utf-8")
    result = room.with_name("locked-link-result.room")
    subprocess.run([sys.executable, str(PROBE), str(condition), *delete, clips[1]["id"],
                    "--save-copy", str(result)], check=True, capture_output=True)
    survivors = json.loads(result.read_text(encoding="utf-8"))["project"]["clips"]
    require(survivors == [clips[0], changed["project"]["clips"][3]], "Deletion changed a locked link")

    single = room.with_name("single.room")
    changed["project"]["clips"] = clips[:1]
    single.write_text(json.dumps(changed), encoding="utf-8")
    empty = room.with_name("empty.room")
    plan = json.loads(subprocess.check_output([sys.executable, str(PROBE), str(single), *delete,
                                               clips[0]["id"], "--save-copy", str(empty)], encoding="utf-8"))
    require(plan["frames"] == 0 and not plan["tracks"], "Deleting the final clip did not create an empty timeline")
    reopened = json.loads(subprocess.check_output([sys.executable, str(PROBE), str(empty)], encoding="utf-8"))
    require(reopened == plan, "Could not reopen the empty project")
    rejected = subprocess.run([sys.executable, str(PROBE), str(empty), "--render",
                               str(room.with_name("empty.mp4"))], capture_output=True)
    require(rejected.returncode != 0 and b"timeline is empty" in rejected.stderr,
            "An empty timeline should not render")

    if melt is not None:
        video = output.with_suffix(".mp4")
        subprocess.run([sys.executable, str(PROBE), str(output), "--render", str(video),
                        "--melt", melt], check=True)
        pixels = ffmpeg(tool, "-i", str(video), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        require(len(pixels) == 90 * 3, "Deleting clips shifted the rendered timeline")
        for index in range(90):
            expected = 15 if 15 <= index < 75 else 0
            verify_pixel(expected, pixels[index * 3:index * 3 + 3])
        verify_audio(tool, video, expected_tones=((0.75, (False, False)), (1.2, (False, True))))


def verify_drag_trim(room, invocation):
    before = room.read_bytes()
    saved = json.loads(before)
    project = saved["project"]
    _, video, audio, locked = project["clips"]

    head = room.with_name("drag trim head.room")
    subprocess.run([*invocation, "--drag-trim", "start", "6", "--selected-clip", video["id"],
                    "--save-copy", str(head)], check=True, capture_output=True)
    changed = json.loads(head.read_text(encoding="utf-8"))["project"]["clips"]
    require(changed[1]["start"] == 1.2 and changed[2]["start"] == 0.7
            and changed[1]["sourceStart"] == 0.7 and changed[2]["sourceStart"] == 0.2
            and changed[3] == locked,
            "Dragging a linked start changed its offset, source timing or the locked track")

    video["duration"] = audio["duration"] = 0.6
    neighbor = dict(video, id=uid("drag trim neighbor"), start=1.8, duration=0.3, linkID=None)
    project["clips"].append(neighbor)
    adjacent = room.with_name("drag trim adjacent.room")
    adjacent.write_text(json.dumps(saved), encoding="utf-8")
    tail = room.with_name("drag trim tail.room")
    subprocess.run([sys.executable, str(PROBE), str(adjacent), "--drag-trim", "end", "90",
                    "--selected-clip", video["id"], "--save-copy", str(tail)], check=True, capture_output=True)
    changed = json.loads(tail.read_text(encoding="utf-8"))["project"]["clips"]
    require(changed[1]["duration"] == changed[2]["duration"] == 0.8
            and changed[1]["start"] == video["start"] and changed[2]["start"] == audio["start"]
            and changed[-1] == neighbor and room.read_bytes() == before,
            "Dragging a linked end extended past a neighbor or changed the source project")


def verify_clip_selection(room, invocation):
    before = room.read_bytes()
    project = json.loads(before)["project"]
    base, video, audio, locked = project["clips"]
    selection = room.with_name("boxed clip selection.json")
    selection.write_text(json.dumps([base["id"], video["id"], audio["id"]]), encoding="utf-8")

    def edit(name, *options, command=invocation):
        output = room.with_name(f"boxed {name}.room")
        subprocess.run([*command, *options, "--selection-file", str(selection), "--save-copy", str(output)],
                       check=True, capture_output=True)
        return json.loads(output.read_text(encoding="utf-8"))["project"]["clips"]

    split = edit("split", "--split-frame", "45")
    require(len(split) == 7 and split[3] == locked and all(item["start"] == 1.5 for item in split[4:])
            and split[5]["linkID"] == split[6]["linkID"] != video["linkID"],
            "Splitting the selection changed a locked clip or lost the linked right pieces")
    trim = edit("trim", "--trim-head", "45")
    require(len(trim) == 4 and trim[3] == locked and all(item["start"] == 1.5 for item in trim[:3]),
            "Trimming the selection did not move every selected head")
    heads = edit("drag heads", "--drag-trim", "start", "6")
    require([item["start"] for item in heads[:3]] == [0.7, 1.2, 0.7] and heads[3] == locked,
            "An edge drag did not trim all selected and linked heads by six frames")
    tails = edit("drag tails", "--drag-trim", "end", "-6")
    require([item["duration"] for item in tails[:3]] == [1.8, 0.8, 1.3] and tails[3] == locked,
            "An edge drag did not trim all selected and linked tails by six frames")
    pasted = edit("paste", "--paste-clips", "90", str(room), base["id"], "same")
    require(pasted[:4] == project["clips"] and [item["start"] for item in pasted[4:]] == [3, 3.5, 3]
            and pasted[5]["linkID"] == pasted[6]["linkID"] != video["linkID"],
            "Pasting the selection changed offsets, duplicated links or overwrote untouched clips")
    require(edit("delete", "--delete") == [locked], "Deleting the selection left an unlocked clip or deleted a locked one")

    moved = edit("move", "--move-to", "45", "--selected-clip", video["id"])
    require(moved == [dict(base, start=1), dict(video, start=1.5), dict(audio, start=1), locked],
            "Moving the selection changed a relative offset, link, or locked clip")

    higher = dict(project["videoTracks"][1], id=uid("boxed move V3"))
    source = room.with_name("boxed move source.room")
    saved = json.loads(before)
    saved["project"]["videoTracks"].append(higher)
    source.write_text(json.dumps(saved), encoding="utf-8")
    command = [*invocation[:-1], str(source)]
    moved = edit("move across tracks", "--move-to", "45", "--selected-clip", video["id"],
                 "--move-track", higher["id"], command=command)
    require(moved == [dict(base, trackID=video["trackID"], start=1),
                      dict(video, trackID=higher["id"], start=1.5), dict(audio, start=1), locked],
            "Moving the selection across tracks lost the relative track spacing")
    rejected = room.with_name("boxed rejected move.room")
    for anchor, frame, track, reason in ((video["id"], "0", video["trackID"], b"before the start"),
                                         (base["id"], "45", higher["id"], b"unlocked destination tracks")):
        process = subprocess.run([*command, "--move-to", frame, "--selected-clip", anchor, "--move-track", track,
                                  "--selection-file", str(selection), "--save-copy", str(rejected)], capture_output=True)
        require(process.returncode != 0 and reason in process.stderr and not rejected.exists(),
                "A group move outside the timeline or existing tracks wrote an edit")

    later = dict(base, id=uid("after boxed clips"), start=2.6, duration=0.3, sourceStart=0)
    source = room.with_name("boxed ripple source.room")
    saved = json.loads(before)
    saved["project"]["clips"].append(later)
    source.write_text(json.dumps(saved), encoding="utf-8")
    rippled = edit("ripple delete", "--ripple-delete", command=[*invocation[:-1], str(source)])
    require(rippled == [locked, dict(later, start=0.6)], "Ripple deletion shifted a locked track or moved a later clip twice")

    source = room.with_name("boxed neighboring trims.room")
    saved = json.loads(before)
    neighbor = dict(base, id=uid("boxed trim neighbor"), start=1.1, duration=0.5, sourceStart=0)
    saved["project"]["clips"] = [dict(base, duration=0.5), neighbor, locked]
    source.write_text(json.dumps(saved), encoding="utf-8")
    selection.write_text(json.dumps([base["id"], neighbor["id"]]), encoding="utf-8")
    trimmed = edit("adjacent tails", "--drag-trim", "end", "6", command=[*invocation[:-1], str(source)])
    require([item["duration"] for item in trimmed[:2]] == [0.6, 0.6] and trimmed[2] == locked,
            "Extending selected neighbors did not stop their shared trim at the first collision")

    selection.write_text(json.dumps([base["id"], locked["id"]]), encoding="utf-8")
    rejected = room.with_name("boxed locked delete.room")
    process = subprocess.run([*invocation, "--delete", "--selection-file", str(selection),
                              "--save-copy", str(rejected)], capture_output=True)
    require(process.returncode != 0 and not rejected.exists() and room.read_bytes() == before,
            "An invalid selection produced a partial edit or changed the input project")


def verify_sticky_trim(room):
    original = room.read_bytes()
    saved = json.loads(original)
    project = saved["project"]
    base, video, audio, locked = project["clips"]
    before = dict(video, id=uid("sticky previous"), start=0.5, duration=0.5, linkID=None)
    pair = uid("sticky following link")
    following = dict(video, id=uid("sticky following video"), start=2, duration=0.4, linkID=pair)
    partner = dict(audio, id=uid("sticky following audio"), start=2.1, duration=0.3, linkID=pair)
    chain = dict(video, id=uid("sticky chain"), start=2.4, duration=0.3, linkID=None)
    project["clips"].extend((before, following, partner, chain))

    def trim(name, selected, edge, frames):
        source = room.with_name(f"sticky {name}.room")
        source.write_text(json.dumps(saved), encoding="utf-8")
        output = room.with_name(f"trimmed sticky {name}.room")
        subprocess.run([sys.executable, str(PROBE), str(source), "--drag-trim", edge, str(frames),
                        "--sticky-edges", "--selected-clip", selected["id"], "--save-copy", str(output)],
                       check=True, capture_output=True)
        return {item["id"]: item for item in json.loads(output.read_text(encoding="utf-8"))["project"]["clips"]}

    changed = trim("attached head", video, "start", 6)
    require(changed[video["id"]]["start"] == 1 and changed[audio["id"]]["start"] == 0.5
            and changed[video["id"]]["sourceStart"] == 0.7 and changed[audio["id"]]["sourceStart"] == 0.2
            and changed[following["id"]]["start"] == 1.8 and changed[partner["id"]]["start"] == 1.9
            and changed[chain["id"]]["start"] == 2.2
            and changed[before["id"]] == before and changed[locked["id"]] == locked,
            "Sticky start trim did not keep attached heads, source range or the linked chain")

    video["duration"], audio["duration"] = 0.8, 1.3
    following["start"], chain["start"] = 1.9, 2.3
    changed = trim("growing tail", video, "end", 12)
    require(changed[video["id"]]["duration"] == 1 and changed[audio["id"]]["duration"] == 1.5
            and changed[following["id"]]["start"] == 2 and changed[partner["id"]]["start"] == 2.2
            and changed[chain["id"]]["start"] == 2.4,
            "Sticky tail trim did not carry clips met while growing")
    video["duration"], audio["duration"] = 1, 1.5
    following["start"], chain["start"] = 2, 2.4

    blocker = dict(audio, id=uid("sticky blocker"), start=61 / 30, duration=1 / 30, linkID=None)
    project["clips"].append(blocker)
    changed = trim("blocked tail", video, "end", -6)
    require(round(changed[following["id"]]["start"] * 30) == 59
            and round(changed[partner["id"]]["start"] * 30) == 62
            and changed[blocker["id"]] == blocker and changed[locked["id"]] == locked,
            "Sticky trim did not stop at the first overlap on a linked track")

    project["clips"].remove(blocker)
    locked["linkID"] = pair
    source = room.with_name("sticky locked link.room")
    source.write_text(json.dumps(saved), encoding="utf-8")
    outcome = room.with_name("trimmed sticky locked link.room")
    failed = subprocess.run([sys.executable, str(PROBE), str(source), "--drag-trim", "end", "-6",
                             "--sticky-edges", "--selected-clip", video["id"], "--save-copy", str(outcome)],
                            capture_output=True)
    require(failed.returncode != 0 and b"locked clip blocks the trim" in failed.stderr and not outcome.exists(),
            "Sticky trim moved through a locked linked partner or published a partial result")
    locked.pop("linkID")

    base.update(start=0.0, sourceStart=0.2, duration=1.0)
    changed = trim("start of timeline", base, "start", -6)
    require(changed[base["id"]]["start"] == 0.0 and changed[base["id"]]["sourceStart"] == 0
            and changed[base["id"]]["duration"] == 1.2 and room.read_bytes() == original,
            "Sticky trim at sequence start did not use the earlier source frames")


def verify_ripple_delete(room, tool, melt=None):
    saved = json.loads(room.read_text(encoding="utf-8"))
    project = saved["project"]
    base, selected, linked, locked = project["clips"]
    next_video = dict(selected, id=uid("next video"), start=2.2, duration=0.5, linkID=None)
    next_audio = dict(linked, id=uid("next audio"), start=2.2, duration=0.5, linkID=None)
    project["clips"].extend([next_video, next_audio])
    source = room.with_name("ripple.room")
    source.write_text(json.dumps(saved), encoding="utf-8")
    before = source.read_bytes()
    destination = room.with_name("ripple-result.room")
    args = [sys.executable, str(PROBE)]
    plan = json.loads(subprocess.check_output([*args, str(source), "--ripple-delete", "--selected-clip",
                                               selected["id"], "--save-copy", str(destination)],
                                              encoding="utf-8"))
    clips = json.loads(destination.read_text(encoding="utf-8"))["project"]["clips"]
    require(source.read_bytes() == before, "Ripple deletion changed the original project")
    require(clips == [base, locked, dict(next_video, start=1.2), dict(next_audio, start=0.7)],
            "Ripple deletion moved the wrong clips or changed source timing")
    require(plan["frames"] == 90, "Ripple deletion changed the unrelated ending")
    if melt is not None:
        output = destination.with_suffix(".mp4")
        subprocess.run([*args, str(destination), "--render", str(output), "--melt", melt], check=True)
        pixels = ffmpeg(tool, "-i", str(output), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        require(len(pixels) == 90 * 3, "Ripple deletion changed the rendered duration")
        for index in range(90):
            expected = 30 if 36 <= index < 51 else 15 if 15 <= index < 75 else 0
            verify_pixel(expected, pixels[index * 3:index * 3 + 3])
        verify_audio(tool, output, expected_tones=((0.55, (False, False)), (0.8, (True, False)),
                                                  (1.05, (True, True)), (1.3, (False, True))))


def verify_import(room, tool, probe, melt):
    original = room.with_name("new project.room")
    before = original.read_bytes()
    source = room.parent / "media & clips"
    video = source / "red with audio.mp4"
    ffmpeg(tool, "-i", str(source / "red.mp4"), "-i", str(source / "low.wav"),
           "-c:v", "copy", "-c:a", "aac", str(video))
    audio = source / "high.wav"
    result = room.with_name("imported project.room")
    args = [sys.executable, str(PROBE), str(original), "--ffprobe", probe]
    plan = json.loads(subprocess.check_output(
        [*args, "--append-media", str(video), "--append-media", str(audio), "--append-media",
         str(video), "--save-copy", str(result)], encoding="utf-8"))
    saved = json.loads(result.read_text(encoding="utf-8"))["project"]
    assets, clips = saved["assets"], saved["clips"]
    require(len(assets) == 2 and len(clips) == 5 and plan["frames"] == 180,
            "Repeated imports did not reuse source assets or append at the right position")
    require([clip["start"] for clip in clips] == [0, 0, 2, 4, 4], "Imported clips are out of order")
    require(clips[0]["linkID"] == clips[1]["linkID"] != clips[3]["linkID"] == clips[4]["linkID"],
            "Imported video and audio were not paired separately")
    require(all(asset["relativePath"].startswith("media & clips/") for asset in assets),
            "Imported media was not linked relative to the project")
    require(original.read_bytes() == before and saved["settingsLocked"], "Import changed the original project")

    locked = room.with_name("import-locked.room")
    blank = json.loads(before)
    for track in blank["project"]["audioTracks"]:
        track["locked"] = True
        track["solo"] = True
    locked.write_text(json.dumps(blank), encoding="utf-8")
    locked_result = room.with_name("import-locked-result.room")
    fallback = json.loads(subprocess.check_output(
        [sys.executable, str(PROBE), str(locked), "--ffprobe", probe, "--append-media",
         str(audio), "--save-copy", str(locked_result)], encoding="utf-8"))
    require(fallback["tracks"][0]["number"] == 3, "Import did not create an available audio track")
    locked_tracks = json.loads(locked_result.read_text(encoding="utf-8"))["project"]["audioTracks"]
    require(locked_tracks[:2] == blank["project"]["audioTracks"] and locked_tracks[2]["solo"],
            "Import changed locked tracks or created an inaudible track")

    rejected = room.with_name("invalid import.room")
    error = subprocess.run([*args, "--append-media", str(video), "--append-media", str(room),
                            "--save-copy", str(rejected)], capture_output=True)
    require(error.returncode != 0 and not rejected.exists(), "Invalid media published a partial batch")

    wav, still = result.with_suffix(".wav"), result.with_suffix(".png")
    invocation = [sys.executable, str(PROBE), str(result), "--melt", melt, "--render"]
    subprocess.run([*invocation, str(wav)], check=True)
    verify_audio(tool, wav, 6, ((0.2, (True, False)), (2.2, (False, True)), (4.2, (True, False))))
    subprocess.run([*invocation, str(still), "--frame", "15"], check=True)
    pixel = ffmpeg(tool, "-i", str(still), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                   "-f", "rawvideo", "-threads", "1", "-")
    verify_pixel(15, pixel)


def verify_source_pictures(room):
    before = room.read_bytes()
    assets = json.loads(before)["project"]["assets"]
    video = next(item for item in assets if item["name"] == "green then blue.mp4")
    command = [sys.executable, str(PROBE), str(room)]
    sampled = json.loads(subprocess.check_output([*command, "--look-at-media", video["id"].lower(),
        "--source-times", "0.1", "0.72"], timeout=30))
    frames = sampled["frames"]
    require(sampled["asset_id"] == video["id"] and not sampled["still"]
            and [picture["time"] for picture in frames] == [0.1, 0.733],
            "Source sampling did not preserve the original decoded picture times")
    for picture in frames:
        image = b64decode(picture["image"], validate=True)
        require(image.startswith(b"\x89PNG\r\n\x1a\n"), "A source picture was not a PNG")
    typical = json.loads(subprocess.check_output([*command, "--look-at-media", video["id"],
                                                 "--source-frame-count", "3"], timeout=30))
    require(len(typical["frames"]) == 3 and typical["frames"][0]["time"] < typical["frames"][2]["time"],
            "The requested number of preview frames was not sampled across the source")
    audio = next(item for item in assets if item["kind"] == "audio")
    invalid = subprocess.run([*command, "--look-at-media", audio["id"]], capture_output=True, timeout=30)
    require(invalid.returncode and room.read_bytes() == before, "Source pictures accepted audio or changed the project")


def verify_source_analysis(room, tool, probe):
    media = room.with_name("source-quality.mp4")
    ffmpeg(tool, "-f", "lavfi", "-i", "color=c=black:s=192x108:r=24:d=1",
           "-f", "lavfi", "-i", "testsrc2=s=192x108:r=24:d=2",
           "-f", "lavfi", "-i", "testsrc2=s=192x108:r=24:d=2", "-filter_complex",
           "[2:v]boxblur=8[blur];[0:v][1:v][blur]concat=n=3:v=1:a=0[v]",
           "-map", "[v]", "-c:v", "libx264", str(media))
    song = room.with_name("accented rhythm.wav")
    source = room.with_name("new project.room")
    project = room.with_name("source-analysis.room")
    subprocess.run([sys.executable, str(PROBE), str(source), "--ffprobe", probe,
                    "--import-media", str(media), "--import-media", str(song), "--save-copy", str(project)],
                   check=True, stdout=subprocess.DEVNULL)
    before = project.read_bytes()
    assets = json.loads(before)["project"]["assets"]
    args = [sys.executable, str(PROBE), str(project), "--ffmpeg", tool, "--analyze-media"]
    video = json.loads(subprocess.check_output([*args, assets[0]["id"], "--moment-length", "0.75"]))
    moments = video["best_moments"]
    require(video["duration"] == 5 and 1 <= moments[0]["start"] <= 2
            and moments[0]["score"] > moments[-1]["score"] + 0.2
            and all(0 <= item["start"] < item["end"] <= 5 for item in moments),
            "Picture analysis did not prefer the sharp, exposed portion")
    notes = json.loads(subprocess.check_output([*args, assets[1]["id"]]))
    require(abs(notes["bpm"] - 120) < 2 and notes["beat_count"] >= 12 and len(notes["bar_starts"]) >= 4,
            "Audio analysis did not detect the expected rhythm and bars")
    require(project.read_bytes() == before, "Source analysis modified the project")
    return project


def verify_library_cut(room, project, melt):
    before = project.read_bytes()
    original = json.loads(before)
    media = original["project"]["assets"]
    opts = room.with_name("rough cut options.json")
    opts.write_text(json.dumps(dict(seconds=4, pace="fast", music_id=media[1]["id"].lower(), title="Opening")),
                    encoding="utf-8")
    command = [sys.executable, str(PROBE), str(project)]
    cut_plan = room.with_name("rough cut plan.json")
    data = subprocess.check_output([*command, "--suggest-library-cut", str(opts)], timeout=30)
    cut_plan.write_bytes(data)
    steps = json.loads(data)["steps"]
    picture = [step for step in steps if step.get("asset_id") == media[0]["id"]]
    require(len(picture) == 4 and picture[0]["start"] == 0 and picture[0]["source_start"] >= 1
            and all(abs(step["start"] * 2 - round(step["start"] * 2)) <= 1 / 15 for step in picture)
            and steps[0].get("asset_id") == media[1]["id"] and steps[-1]["tool"] == "add_title",
            "Automatic cut did not choose the sharp source range, cut to the beat, or include the title")
    preview = json.loads(subprocess.check_output([*command, "--preview-magic-plan", str(cut_plan)], timeout=30))
    require(preview["beforeFrames"] == 0 and preview["afterFrames"] == 120 and project.read_bytes() == before,
            "Automatic cut preview changed the project or its expected length")
    output = room.with_name("rough cut.room")
    subprocess.run([*command, "--apply-magic-plan", str(cut_plan), "--save-copy", str(output)],
                   check=True, stdout=subprocess.DEVNULL, timeout=30)
    result = json.loads(output.read_bytes())["project"]
    require(sum(clip["kind"] == "video" for clip in result["clips"]) == 4
            and any(clip["kind"] == "text" and clip["text"]["string"] == "Opening" for clip in result["clips"])
            and len(result["assets"]) == len(media) and project.read_bytes() == before,
            "Applying the cut did not preserve the source library and original project")
    image = room.with_name("rough cut preview.png")
    subprocess.run([sys.executable, str(PROBE), str(output), "--melt", melt,
                    "--frame", "105", "--render", str(image)], check=True, timeout=30)
    require(image.stat().st_size > 0, "The automatic cut did not render")

    draft = json.loads(output.read_bytes())
    timeline = draft["project"]
    kept_track = next(track for track in timeline["videoTracks"]
                      if any(clip["kind"] == "video" and clip["trackID"] == track["id"] for clip in timeline["clips"]))
    kept_track["locked"] = True
    kept = [clip for clip in timeline["clips"] if clip["trackID"] == kept_track["id"]]
    locked = room.with_name("locked library cut.room")
    locked.write_text(json.dumps(draft), encoding="utf-8")
    locked_cli = [sys.executable, str(PROBE), str(locked)]
    opts.write_text(json.dumps(dict(seconds=2, pace="fast", music_id="")), encoding="utf-8")
    locked_plan = room.with_name("locked library plan.json")
    locked_plan.write_bytes(subprocess.check_output([*locked_cli, "--suggest-library-cut", str(opts)], timeout=30))
    table = json.loads(locked_plan.read_bytes())["steps"]
    require(all(step.get("asset_id") != media[1]["id"] for step in table), "No-music mode picked a soundtrack")
    locked_output = room.with_name("locked library result.room")
    subprocess.run([*locked_cli, "--apply-magic-plan", str(locked_plan), "--save-copy", str(locked_output)],
                   check=True, stdout=subprocess.DEVNULL, timeout=30)
    final_clips = json.loads(locked_output.read_bytes())["project"]["clips"]
    require([clip for clip in final_clips if clip["trackID"] == kept_track["id"]] == kept,
            "Automatic cut changed a locked track")


def verify_linked_folder_import(room, ffprobe):
    fixture = room.parent / "media & clips"
    project_dir = room.with_name("portable linked library")
    project_dir.mkdir()
    original = project_dir / "original.room"
    original.write_bytes(room.with_name("new project.room").read_bytes())
    sources = project_dir / "media folder"
    subfolder = sources / "nested"
    subfolder.mkdir(parents=True)
    (subfolder / "visible.wav").write_bytes((fixture / "high.wav").read_bytes())
    video = sources / "video.mp4"
    video.write_bytes((fixture / "red with audio.mp4").read_bytes())
    (sources / ".hidden.wav").write_bytes((fixture / "low.wav").read_bytes())
    omitted = subfolder / "user omitted.wav"
    omitted.write_bytes((fixture / "low.wav").read_bytes())
    (sources / "corrupt.mp4").write_bytes(b"not media")
    (sources / "notes.txt").write_text("not media", encoding="utf-8")
    bundle = sources / "Other app.photoslibrary"
    bundle.mkdir()
    (bundle / "unlisted.wav").write_bytes((fixture / "low.wav").read_bytes())
    saved = json.loads(original.read_text(encoding="utf-8"))
    saved["project"]["hiddenMedia"] = [str(omitted)]
    original.write_text(json.dumps(saved), encoding="utf-8")
    before = original.read_bytes()

    output = project_dir / "linked.room"
    command = [sys.executable, str(PROBE), str(original), "--ffprobe", ffprobe]
    linked = json.loads(subprocess.check_output([*command, "--link-media-folder", str(sources),
                                                 "--save-copy", str(output)]))
    project = json.loads(output.read_text(encoding="utf-8"))["project"]
    require(linked["folderCount"] == 1 and linked["frames"] == 0 and linked["skippedImport"] == 1
            and len(project["assets"]) == 2 and project["folders"][0]["relativePath"] == "media folder",
            "Linking changed the timeline or indexed skipped files")
    require({asset["name"] for asset in project["assets"]} == {"video", "visible"}
            and original.read_bytes() == before, "The linked library included a hidden file or touched the original")
    cancelled = project_dir / "cancelled folder scan.room"
    stopped = subprocess.run([sys.executable, str(PROBE), str(output), "--refresh-media-folders",
                              "--folder-scan-active", str(project_dir / "missing scan token"),
                              "--save-copy", str(cancelled)], capture_output=True)
    require(stopped.returncode and not cancelled.exists(), "A cancelled folder scan published a project")
    initial_stamp = next(asset["sourceStamp"] for asset in linked["mediaAssets"] if asset["name"] == "visible")
    visible = subfolder / "visible.wav"
    visible.write_bytes(visible.read_bytes() + b"changed")
    changed_stamp = json.loads(subprocess.check_output([sys.executable, str(PROBE), str(output)]))
    require(next(asset["sourceStamp"] for asset in changed_stamp["mediaAssets"] if asset["name"] == "visible")
            != initial_stamp, "Changing a source at the same path kept its previous file stamp")
    current = project_dir / "placed.room"
    chosen = next(asset for asset in project["assets"] if asset["kind"] == "video")
    subprocess.run([sys.executable, str(PROBE), str(output), "--place-source",
                    json.dumps({"asset_id": chosen["id"], "duration": 1}),
                    "--save-copy", str(current)], check=True, stdout=subprocess.DEVNULL)

    relocated = project_dir.with_name("relocated linked library")
    project_dir.rename(relocated)
    live = relocated / "media folder"
    (live / "video.mp4").unlink()
    (live / "nested" / "visible.wav").unlink()
    (live / "nested" / "newly added.wav").write_bytes((fixture / "high.wav").read_bytes())
    finish = relocated / "refreshed.room"
    report = json.loads(subprocess.check_output([sys.executable, str(PROBE), str(relocated / "placed.room"),
        "--ffprobe", ffprobe, "--refresh-media-folders", "--save-copy", str(finish)]))
    current_project = json.loads(finish.read_text(encoding="utf-8"))["project"]
    require({asset["name"] for asset in current_project["assets"]} == {"video", "newly added"}
            and all(clip["assetID"] == chosen["id"] for clip in current_project["clips"])
            and len(report["offlineClips"]) == 2 and report["frames"] == 30,
            "Refreshing did not preserve used offline clips or update the moved folder")
    repeated = relocated / "no folder changes.room"
    no_changes = json.loads(subprocess.check_output([sys.executable, str(PROBE), str(finish), "--ffprobe", ffprobe,
            "--refresh-media-folders", "--save-copy", str(repeated)]))
    require(no_changes["unchangedImport"] and current_project["folders"][0]["relativePath"] == "media folder",
            "An unchanged folder produced a new library result")


def verify_library_import(room, ffprobe):
    source = room.with_name("new project.room")
    before = source.read_bytes()
    media = room.parent / "media & clips"
    video = media / "red with audio.mp4"
    audio = media / "high.wav"
    copy = room.with_name("library-only.room")
    command = [sys.executable, str(PROBE), str(source), "--ffprobe", ffprobe]
    timeline = json.loads(subprocess.check_output(
        [*command, "--import-media", str(video), "--import-media", str(audio),
         "--import-media", str(video), "--save-copy", str(copy)]))
    original = json.loads(before)["project"]
    project = json.loads(copy.read_text(encoding="utf-8"))["project"]
    require(len(project["assets"]) == 2 and project["clips"] == original["clips"]
            and project["videoTracks"] == original["videoTracks"] and project["audioTracks"] == original["audioTracks"]
            and project["settingsLocked"] == original["settingsLocked"] and timeline["frames"] == 0
            and "sequenceSuggestion" not in timeline and not timeline["unchangedImport"],
            "Library import changed the timeline or duplicated a source")
    require(all(asset["relativePath"].startswith("media & clips/") for asset in project["assets"]),
            "Library import did not preserve portable media paths")

    repeated = room.with_name("library-repeat.room")
    no_change = json.loads(subprocess.check_output(
        [sys.executable, str(PROBE), str(copy), "--ffprobe", ffprobe, "--import-media", str(video),
         "--save-copy", str(repeated)]))
    require(no_change["unchangedImport"] and json.loads(repeated.read_text(encoding="utf-8"))["project"] == project,
            "Importing an existing source created a second library asset")
    rejected = room.with_name("rejected library import.room")
    invalid = subprocess.run([*command, "--import-media", str(video), "--import-media", str(source),
                              "--save-copy", str(rejected)], capture_output=True)
    require(invalid.returncode and not rejected.exists() and source.read_bytes() == before,
            "A failed library import left a partial edit")


def verify_downloaded_audio(room, ffprobe):
    before = room.read_bytes()
    original = json.loads(before)["project"]
    sample = room.parent / "media & clips" / "high.wav"
    destination = room.with_name("downloaded audio.room")
    folder = room.with_name("Downloaded Music")
    folder.mkdir(exist_ok=True)
    present = folder / "_CON.wav"
    present.write_bytes(b"existing")
    request = {"url": "https://example.test/music", "name": "CON",
               "source_page": "https://example.test/library", "licence": "Test attribution"}

    def transfer(url, temporary):
        require(url == request["url"], "Download changed its source URL")
        temporary.write_bytes(sample.read_bytes())
        return url

    with patch("room_probe.fetch_audio_file", side_effect=transfer):
        report = download_media_copy(room, destination, folder, request, ffprobe)["editResult"]
    downloaded = Path(report["saved_to"])
    record = json.loads(Path(report["source_record"]).read_text(encoding="utf-8"))
    updated = json.loads(destination.read_text(encoding="utf-8"))["project"]
    require(downloaded.name == "_CON 2.wav" and present.read_bytes() == b"existing"
            and downloaded.read_bytes() == sample.read_bytes() and report["added"]["kind"] == "audio"
            and updated["clips"] == original["clips"] and len(updated["assets"]) == len(original["assets"]) + 1
            and record["url"] == request["url"] and record["licence"] == request["licence"],
            "The download overwrote media, lost attribution or changed the timeline")
    files = sorted(folder.iterdir())
    for url in ("http://example.test/music", "https://127.0.0.1/music", "https://[::1]/music"):
        try:
            download_media_copy(room, room.with_name("rejected download.room"), folder, dict(request, url=url), ffprobe)
        except ValueError:
            pass
        else:
            raise ValueError("An invalid or local media URL was accepted")

    bad_output = room.with_name("not audio.room")
    with patch("room_probe.fetch_audio_file", side_effect=lambda url, file: (file.write_bytes(b"Bad audio"), url)[1]):
        try:
            download_media_copy(room, bad_output, folder, request, ffprobe)
        except ValueError:
            pass
        else:
            raise ValueError("Invalid media was imported")
    require(sorted(folder.iterdir()) == files and room.read_bytes() == before and not bad_output.exists(),
            "A rejected download wrote files or changed the project")


def verify_mixed_library_import(room, ffprobe):
    source = room.with_name("new project.room")
    before = source.read_bytes()
    media = room.parent / "media & clips"
    folder = room.parent / "batch linked sources"
    nested = folder / "Nested"
    nested.mkdir(parents=True, exist_ok=True)
    linked = nested / "linked clip.wav"
    linked.write_bytes((media / "high.wav").read_bytes())
    broken = room.with_name("broken audio.wav")
    broken.write_text("This is not audio", encoding="utf-8")
    video = media / "red with audio.mp4"
    output = room.with_name("mixed library import.room")
    command = [sys.executable, str(PROBE), str(source), "--ffprobe", ffprobe]
    files = ["--import-library-path", str(video), "--import-library-path", str(folder),
             "--import-library-path", str(linked), "--import-library-path", str(broken)]
    result = json.loads(subprocess.check_output([*command, *files, "--save-copy", str(output)]))
    original = json.loads(before)["project"]
    saved = json.loads(output.read_text(encoding="utf-8"))["project"]
    imported = {asset["name"] for asset in result["importedMedia"]}
    require(imported == {video.stem, linked.stem} and result["skippedImport"] == 1,
            "Batch import failed to report its added and unreadable files")
    require(len(saved["assets"]) == 2 and len(saved["folders"]) == 1
            and all(saved[key] == original[key] for key in ("clips", "videoTracks", "audioTracks", "settingsLocked")),
            "Batch import changed the timeline or duplicated a linked source")
    rejected = room.with_name("missing batch path.room")
    invalid = subprocess.run([*command, *files, "--import-library-path", str(folder / "missing"),
                              "--save-copy", str(rejected)], capture_output=True)
    require(invalid.returncode and not rejected.exists() and source.read_bytes() == before,
            "A missing batch path left a partial edit")


def verify_source_range_placement(room, tool, melt):
    source = room.with_name("imported project.room")
    before = source.read_bytes()
    saved = json.loads(before)
    project = saved["project"]
    video = next(asset for asset in project["assets"] if asset["kind"] == "video")
    first_audio = project["clips"][1]
    request = {"asset_id": video["id"].lower(), "start": 0.5, "source_start": 0.25, "duration": 0.75, "track": "V1"}
    output = room.with_name("placed source range.room")
    command = [sys.executable, str(PROBE), str(source)]
    timeline = json.loads(subprocess.check_output(
        [*command, "--place-source", json.dumps(request), "--save-copy", str(output)]))
    placed = json.loads(output.read_text(encoding="utf-8"))["project"]
    inserted = next(clip for clip in placed["clips"] if clip["id"] == timeline["focusClip"])
    linked = next(clip for clip in placed["clips"] if clip["kind"] == "audio" and clip.get("linkID") == inserted["linkID"])
    require(timeline["focusFrame"] == 15 and inserted["trackID"] == project["videoTracks"][0]["id"]
            and linked["trackID"] == project["audioTracks"][1]["id"],
            "Source placement ignored the requested track or overwrote sound when an audio track was free")
    require(all(clip["assetID"] == video["id"] and clip["start"] == 0.5
                and clip["sourceStart"] == 8 / 30 and clip["duration"] == 23 / 30
                for clip in (inserted, linked)), "The placed clips do not share the source range")
    require(first_audio in placed["clips"] and placed["assets"] == project["assets"],
            "Placing a source changed an untouched clip or duplicated the library entry")
    still = output.with_suffix(".png")
    subprocess.run([sys.executable, str(PROBE), str(output), "--melt", melt, "--render", str(still), "--frame", "17"],
                   check=True)
    pixel = ffmpeg(tool, "-i", str(still), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                   "-f", "rawvideo", "-threads", "1", "-")
    verify_pixel(17, pixel)

    plan = room.with_name("place source plan.json")
    plan.write_text(json.dumps({"steps": [{"tool": "add_clip", "asset_id": video["id"],
                                           "track": "V2", "duration": 0.5}]}), encoding="utf-8")
    added = room.with_name("placed from plan.room")
    subprocess.run([*command, "--apply-magic-plan", str(plan), "--save-copy", str(added)], check=True)
    planned = json.loads(added.read_text(encoding="utf-8"))["project"]
    require(any(clip.get("assetID") == video["id"] and clip["trackID"] == project["videoTracks"][1]["id"]
                and clip["start"] == 0 and clip["duration"] == 0.5 for clip in planned["clips"]),
            "A plan without a timeline start did not append to the chosen track")

    locked = room.with_name("locked source placement.room")
    project["videoTracks"][0]["locked"] = True
    locked.write_text(json.dumps(saved), encoding="utf-8")
    rejected = room.with_name("rejected source placement.room")
    for original, options, error in (
            (locked, request, b"locked"),
            (source, dict(request, track="A1"), b"video track"),
            (source, dict(request, source_start=video["duration"]), b"past the end")):
        process = subprocess.run([sys.executable, str(PROBE), str(original), "--place-source", json.dumps(options),
                                  "--save-copy", str(rejected)], capture_output=True)
        require(process.returncode and error in process.stderr and not rejected.exists(),
                "Invalid source placement left a partial edit")
    require(source.read_bytes() == before, "Source placement modified the original project")


def verify_move(room, invocation, tool, melt=None):
    before = room.read_bytes()
    saved = json.loads(before)
    base, selected, linked, locked = saved["project"]["clips"]
    output = room.with_name("moved.room")
    args = ["--selected-clip", selected["id"].lower(), "--move-to", "60"]
    plan = json.loads(subprocess.check_output([*invocation, *args, "--save-copy", str(output)],
                                              encoding="utf-8"))
    clips = json.loads(output.read_text(encoding="utf-8"))["project"]["clips"]
    require(clips == [base, dict(selected, start=2), dict(linked, start=1.5), locked],
            "Move changed a source offset, duration, link, or unrelated clip")
    require(plan["frames"] == 90 and room.read_bytes() == before, "Move changed the original project")

    no_copy = room.with_name("rejected-move.room")
    scenarios = [(room, selected["id"], "0", b"before the start"),
                 (room, selected["id"], "30", b"already starts"),
                 (room, locked["id"], "45", b"locked track")]
    locked_link = room.with_name("locked-move.room")
    saved["project"]["audioTracks"][0]["locked"] = True
    locked_link.write_text(json.dumps(saved), encoding="utf-8")
    scenarios.append((locked_link, selected["id"], "60", b"locked track"))
    saved["project"]["audioTracks"][0]["locked"] = False
    obstacle = dict(selected, id=uid("move obstacle"), start=2.1, duration=0.5, linkID=None)
    saved["project"]["clips"].append(obstacle)
    overlap = room.with_name("move-overlap.room")
    overlap.write_text(json.dumps(saved), encoding="utf-8")
    scenarios.append((overlap, selected["id"], "60", b"overlap"))
    for source, clip, target_frame, reason in scenarios:
        rejected = subprocess.run([sys.executable, str(PROBE), str(source), "--selected-clip", clip,
                                   "--move-to", target_frame, "--save-copy", str(no_copy)], capture_output=True)
        require(rejected.returncode != 0 and reason in rejected.stderr and not no_copy.exists(),
                f"Invalid move was accepted: {reason}")

    if melt is not None:
        video = output.with_suffix(".mp4")
        subprocess.run([sys.executable, str(PROBE), str(output), "--render", str(video),
                        "--melt", melt], check=True)
        pixels = ffmpeg(tool, "-i", str(video), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-threads", "1", "-")
        require(len(pixels) == 90 * 3, "Move changed the rendered duration")
        for index in range(90):
            expected = 30 if index >= 60 else 15 if index >= 15 else 0
            verify_pixel(expected, pixels[index * 3:index * 3 + 3])
        verify_audio(tool, video, expected_tones=((0.75, (False, False)), (1.2, (False, True)),
                                                  (1.6, (True, True)), (2.75, (True, True))))


def verify_first_video_profile(room, tool, probe, melt):
    blank = room.with_name("new project.room")
    audio = room.parent / "media & clips" / "low.wav"
    video = room.parent / "media & clips" / "first video.mp4"
    ffmpeg(tool, "-f", "lavfi", "-i", "color=blue:s=96x64:r=25:d=1",
           "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(video))
    command = [sys.executable, str(PROBE)]

    def add_media(source, file, output, *options):
        plan = json.loads(subprocess.check_output(
            [*command, str(source), "--ffprobe", probe, "--append-media", str(file),
             "--save-copy", str(output), *options], encoding="utf-8"))
        project = json.loads(output.read_text(encoding="utf-8"))["project"]
        return plan, project

    audio_only = room.with_name("sequence-audio-first.room")
    plan, project = add_media(blank, audio, audio_only)
    require(not project["settingsLocked"] and "sequenceSuggestion" not in plan,
            "Importing only audio offered a match or locked the sequence profile")
    keep = room.with_name("sequence-first-keep.room")
    plan, project = add_media(audio_only, video, keep)
    require(plan["sequenceSuggestion"] == dict(name=video.stem, width=96, height=64, fps="25")
            and (plan["width"], plan["height"], plan["fps"]) == (1920, 1080, "30") and project["settingsLocked"],
            "First video offered the wrong profile or changed the profile without acceptance")

    match = room.with_name("sequence-first-match.room")
    plan, project = add_media(audio_only, video, match, "--match-first-video")
    require((plan["width"], plan["height"], plan["fps"], plan["frames"], plan["focusFrame"])
            == (96, 64, "25", 75, 50) and "sequenceSuggestion" not in plan and project["settingsLocked"],
            "First video was not appended using the matched profile and existing sequence time")
    require([(clip["start"], clip["duration"]) for clip in project["clips"]] == [(0, 2), (2, 1)],
            "Matching the first video moved existing audio or shortened the video")

    locked = room.with_name("sequence-first-locked.room")
    plan, _ = add_media(keep, video, locked, "--match-first-video")
    require((plan["width"], plan["height"], plan["fps"]) == (1920, 1080, "30")
            and "sequenceSuggestion" not in plan, "A later import overrode the chosen sequence profile")

    still = match.with_suffix(".png")
    subprocess.run([*command, str(match), "--render", str(still), "--frame", "60", "--melt", melt], check=True)
    pixel = ffmpeg(tool, "-i", str(still), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                   "-f", "rawvideo", "-threads", "1", "-")
    verify_pixel(45, pixel)


def verify_track_settings(room, tool, melt=None):
    original = room.read_bytes()
    project = json.loads(original)["project"]
    args = [sys.executable, str(PROBE)]

    def change(source, target, track_id, setting, state):
        return json.loads(subprocess.check_output([*args, str(source), "--track-setting", track_id,
                                                   setting, state, "--save-copy", str(target)],
                                                  encoding="utf-8"))

    hidden, muted, solo = (room.with_name(f"track-{state}.room") for state in ("hidden", "muted", "solo"))
    video = project["videoTracks"][1]["id"]
    audio = project["audioTracks"][0]["id"]
    hidden_plan = change(room, hidden, video, "hidden", "on")
    muted_plan = change(room, muted, audio, "muted", "on")
    solo_plan = change(room, solo, audio, "solo", "on")
    for plan, track_id in ((hidden_plan, video), (muted_plan, audio)):
        track = next(track for track in plan["displayTracks"] if track["id"] == track_id)
        require(not track["enabled"] and track["clips"], "Disabled track vanished from the timeline")
        require(len(plan["displayTracks"]) == 4 and plan["frames"] == 90,
                "Changing track state removed tracks or shortened the timeline")
    require([track["number"] for track in solo_plan["tracks"] if track["kind"] == "audio"] == [1],
            "Solo did not isolate the selected track")
    reversed_hide = room.with_name("track-unhidden.room")
    visible_plan = change(hidden, reversed_hide, video.lower(), "hidden", "off")
    require(any(track["id"] == video and track["enabled"] for track in visible_plan["displayTracks"]),
            "Could not show a hidden video track")
    locked = room.with_name("track-locked.room")
    locked_plan = change(room, locked, video, "locked", "on")
    lock = next(track for track in locked_plan["displayTracks"] if track["id"] == video)
    require(lock["locked"] and lock["enabled"] and locked_plan["tracks"][3]["locked"],
            "Lock was not reflected in the timeline")
    selected = lock["clips"][0]["id"]
    rejected_copy = room.with_name("locked-edit.room")
    blocked = subprocess.run([*args, str(locked), "--delete", "--selected-clip", selected,
                              "--save-copy", str(rejected_copy)], capture_output=True)
    require(blocked.returncode != 0 and not rejected_copy.exists(), "A newly locked clip could be deleted")
    unlocked = room.with_name("track-unlocked.room")
    unlocked_plan = change(locked, unlocked, video, "locked", "off")
    unlocked_track = next(track for track in unlocked_plan["displayTracks"] if track["id"] == video)
    require(not unlocked_track["locked"] and unlocked_track["clips"] == lock["clips"],
            "Unlock changed track content or left the track locked")
    invalid = room.with_name("track-invalid.room")
    rejected = subprocess.run([*args, str(room), "--track-setting", audio, "hidden", "on",
                               "--save-copy", str(invalid)], capture_output=True)
    require(rejected.returncode != 0 and not invalid.exists(), "Invalid track setting was accepted")
    compound = room.with_name("track compound settings.room")
    patch = {"track": "a1", "muted": True, "solo": True, "locked": True, "gain_db": -9.3}
    result = json.loads(subprocess.check_output(
        [*args, str(room), "--set-track", json.dumps(patch), "--save-copy", str(compound)], encoding="utf-8"))
    require(result["editResult"]["id"] == audio and all(result["editResult"][key] for key in ("muted", "solo", "locked"))
            and result["editResult"]["gain_db"] == -9.3, "Compound settings did not update the intended audio track")
    rejected = subprocess.run([*args, str(room), "--set-track", json.dumps(dict(patch, hidden=True)),
                               "--save-copy", str(invalid)], capture_output=True)
    require(rejected.returncode != 0 and not invalid.exists(), "A partially invalid compound edit left a project copy")
    require(room.read_bytes() == original, "Changing track state overwrote the input project")

    if melt is not None:
        out = hidden.with_suffix(".png")
        subprocess.run([*args, str(hidden), "--frame", "45", "--render", str(out), "--melt", melt], check=True)
        pixel = ffmpeg(tool, "-i", str(out), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                       "-f", "rawvideo", "-threads", "1", "-")
        verify_pixel(15, pixel)
        for source, expected in ((muted, ((0.75, (False, False)), (1.2, (False, True)))),
                                 (solo, ((0.75, (True, False)), (1.2, (True, False)),
                                         (2.2, (False, False))))):
            out = source.with_suffix(".wav")
            subprocess.run([*args, str(source), "--render", str(out), "--melt", melt], check=True)
            verify_audio(tool, out, expected_tones=expected)


def verify_track_gain(room, tool, melt=None):
    saved = json.loads(room.read_text(encoding="utf-8"))
    track_id = saved["project"]["audioTracks"][0]["id"]
    output = room.with_name("track-gain.room")
    args = [sys.executable, str(PROBE), str(room), "--track-setting", track_id, "gainDB"]
    plan = json.loads(subprocess.check_output([*args, "-6", "--save-copy", str(output)],
                                              encoding="utf-8"))
    require(plan["tracks"][0]["clips"][0]["gainDB"] == -6, "Track gain was not applied to the mix plan")
    invalid = room.with_name("invalid-gain.room")
    failed = subprocess.run([*args, "13", "--save-copy", str(invalid)], capture_output=True)
    require(failed.returncode != 0 and not invalid.exists(), "Invalid gain changed the project")
    if melt is not None:
        gained = output.with_suffix(".wav")
        subprocess.run([sys.executable, str(PROBE), str(output), "--render", str(gained),
                        "--melt", melt], check=True)
        original = mono_samples(tool, room.with_suffix(".wav"))
        adjusted = mono_samples(tool, gained)
        ratios = [tone_amplitude(adjusted, 1.2, hz) / tone_amplitude(original, 1.2, hz)
                  for hz in (440, 880)]
        require(abs(ratios[0] - 10 ** (-6 / 20)) < 0.02 and abs(ratios[1] - 1) < 0.02,
                f"Track gain affected the wrong audio or amount: {ratios}")


def verify_clip_gain(room, tool, melt):
    source = room.with_name("track-gain.room")
    saved = json.loads(source.read_text(encoding="utf-8"))
    clips = saved["project"]["clips"]
    clip = clips[2]
    other = dict(clip, id=uid("unadjusted same-track tone"), start=2, duration=1, linkID=None)
    clips.append(other)
    source = room.with_name("two-clips-same-track.room")
    source.write_text(json.dumps(saved), encoding="utf-8")
    destination = room.with_name("clip-gain.room")
    args = [sys.executable, str(PROBE)]
    plan = json.loads(subprocess.check_output([*args, str(source), "--clip-gain", "-6", "--selected-clip",
                                               clip["id"], "--save-copy", str(destination)], encoding="utf-8"))
    gains = [rendered["gainDB"] for rendered in plan["tracks"][0]["clips"]]
    require(gains == [-12, -6], "Clip and track gain were not combined without changing other clips")
    records = json.loads(destination.read_text(encoding="utf-8"))["project"]["clips"]
    require(records == [*clips[:2], dict(clip, gainDB=-6), *clips[3:]],
            "Clip gain changed other clip properties or its linked partner")
    invalid = room.with_name("invalid-clip-gain.room")
    for target in (clips[1], clips[3]):
        check = subprocess.run([*args, str(source), "--clip-gain", "1", "--selected-clip", target["id"],
                                "--save-copy", str(invalid)], capture_output=True)
        require(check.returncode != 0 and not invalid.exists(), "Non-audio or locked clip gain was accepted")
    wav = destination.with_suffix(".wav")
    subprocess.run([*args, str(destination), "--render", str(wav), "--melt", melt], check=True)
    neutral = mono_samples(tool, room.with_suffix(".wav"))
    adjusted = mono_samples(tool, wav)
    reference = tone_amplitude(neutral, 1.2, 440)
    ratios = [tone_amplitude(adjusted, time, 440) / reference for time in (1.3, 2.3)]
    require(all(abs(ratio - 10 ** (db / 20)) < 0.02 for ratio, db in zip(ratios, (-12, -6))),
            f"Different clips on a track did not get their own gain: {ratios}")
    require(abs(tone_amplitude(adjusted, 1.3, 880) / tone_amplitude(neutral, 1.3, 880) - 1) < 0.02,
            "Clip gain changed the other track")


def verify_audio_fades(room, tool, melt):
    document = json.loads(room.read_text(encoding="utf-8"))
    clip = document["project"]["clips"][2]
    clip["sourceStart"] = 0.3
    source = room.with_name("fades-source.room")
    source.write_text(json.dumps(document), encoding="utf-8")
    destination = room.with_name("audio-fades.room")
    args = [sys.executable, str(PROBE)]
    edit = [*args, str(source), "--selected-clip", clip["id"]]
    subprocess.run([*edit, "--audio-fades", "0.5", "linear", "0.5", "smooth",
                    "--save-copy", str(destination)], check=True, capture_output=True)
    saved = json.loads(destination.read_text(encoding="utf-8"))["project"]["clips"]
    require(saved[2] == dict(clip, fadeIn=0.5, fadeInCurve="linear", fadeOut=0.5, fadeOutCurve="smooth"),
            "Fade edit did not preserve the clip or curves")
    rejected = room.with_name("bad-audio-fades.room")
    result = subprocess.run([*edit, "--audio-fades", "1", "linear", "1", "smooth",
                             "--save-copy", str(rejected)], capture_output=True)
    require(result.returncode != 0 and not rejected.exists(), "An oversized fade was accepted")

    split = room.with_name("split-audio-fades.room")
    subprocess.run([*args, str(destination), "--selected-clip", clip["id"], "--split-frame", "39",
                    "--save-copy", str(split)], check=True, capture_output=True)
    changes = json.loads(split.read_text(encoding="utf-8"))["project"]["clips"]
    require(changes[2]["fadeIn"] == 0.5 and changes[2]["fadeOut"] == 0
            and changes[-1]["fadeIn"] == 0 and changes[-1]["fadeOut"] == 0.5,
            "Splitting did not keep fades at the original outer edges")

    for project in (source, destination):
        subprocess.run([*args, str(project), "--render", str(project.with_suffix(".wav")), "--melt", melt],
                       check=True)
    reference = mono_samples(tool, source.with_suffix(".wav"))
    faded = mono_samples(tool, destination.with_suffix(".wav"))
    for seconds, expected in ((0.6, 0.27), (1.15, 1), (1.7, 0.55), (1.88, 0.05)):
        ratio = tone_amplitude(faded, seconds, 440) / tone_amplitude(reference, seconds, 440)
        require(abs(ratio - expected) < 0.09, f"Unexpected fade ratio {ratio:.3f} at {seconds}s")
    ratio = tone_amplitude(faded, 1.7, 880) / tone_amplitude(reference, 1.7, 880)
    require(abs(ratio - 1) < 0.02, "Fade on one clip changed a different track")
    combined = room.with_name("audio gain and fades.room")
    command = json.dumps({"gain_db": -6, "fade_in": 0.5, "fade_out": 0.5})
    combined_plan = json.loads(subprocess.check_output(
        [*edit, "--set-audio", command, "--save-copy", str(combined)]))
    require(combined_plan["editResult"]["clips"] == [dict(clip, gainDB=-6, fadeIn=0.5, fadeOut=0.5)],
            "Combining sound level and fades changed other clip properties")
    subprocess.run([*args, str(combined), "--render", str(combined.with_suffix(".wav")), "--melt", melt], check=True)
    rendered = mono_samples(tool, combined.with_suffix(".wav"))
    gain = tone_amplitude(rendered, 1.15, 440) / tone_amplitude(reference, 1.15, 440)
    require(abs(gain - 10 ** (-6 / 20)) < 0.04, "Rendered audio did not apply the gain within the fades")
    marked = room.with_name("cropped-audio-fades.wav")
    subprocess.run([*args, str(destination), "--render", str(marked), "--export-range", "18", "57",
                    "--melt", melt], check=True)
    middle = mono_samples(tool, marked)
    for seconds in (0, 0.55, 1.1):
        require(abs(tone_amplitude(middle, seconds, 440) -
                    tone_amplitude(faded, seconds + 0.6, 440)) < 35,
                "Export range restarted a fade at its crop boundary")


def verify_video_fades(room, tool, melt):
    document = json.loads(room.read_text(encoding="utf-8"))
    selected = document["project"]["clips"][1]
    output = room.with_name("video-fades.room")
    args = [sys.executable, str(PROBE)]
    subprocess.run([*args, str(room), "--selected-clip", selected["id"], "--video-fades", "0.4",
                    "linear", "0.4", "smooth", "--save-copy", str(output)], check=True, capture_output=True)
    saved = json.loads(output.read_text(encoding="utf-8"))["project"]["clips"]
    require(saved[1] == dict(selected, fadeIn=0.4, fadeInCurve="linear", fadeOut=0.4, fadeOutCurve="smooth")
            and saved[2] == document["project"]["clips"][2], "Video fade changed a linked audio clip")

    def render_pixels(target, *options):
        subprocess.run([*args, str(output), "--render", str(target), "--melt", melt, *options], check=True)
        return ffmpeg(tool, "-i", str(target), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                      "-f", "rawvideo", "-threads", "1", "-")

    movie = output.with_suffix(".mp4")
    pixels = render_pixels(movie)
    require(len(pixels) == 90 * 3, "Video opacity changed timeline duration")
    for frame_number, expected in ((30, (253, 0, 0)), (36, (126, 0, 126)), (42, (0, 0, 253)),
                                   (51, (40, 0, 213)), (59, (248, 0, 5)), (60, (253, 0, 0))):
        actual = pixels[frame_number * 3:frame_number * 3 + 3]
        require(max(abs(a - b) for a, b in zip(actual, expected)) <= 10,
                f"Video fade did not composite at frame {frame_number}: {tuple(actual)}")
    verify_audio(tool, movie)
    inner = render_pixels(output.with_name("cropped-video-fades.mp4"), "--export-range", "33", "57")
    require(len(inner) == 24 * 3, "The marked range has the wrong duration")
    for index, (actual, expected) in enumerate(zip(inner, pixels[33 * 3:57 * 3])):
        # The first decoded frame can use different color conversion at the encoder boundary.
        require(abs(actual - expected) <= (20 if index < 3 else 8),
                "The marked range changed the video fade phase")
    still = render_pixels(output.with_suffix(".png"), "--frame", "36")
    require(max(abs(a - b) for a, b in zip(still, pixels[36 * 3:37 * 3])) <= 16,
            "The still preview and playback used different fade positions")


def verify_solids(room, tool, melt=None):
    before = room.read_bytes()
    output = room.with_name("with-solid.room")
    args = [sys.executable, str(PROBE)]
    plan = json.loads(subprocess.check_output([*args, str(room), "--add-solid", "36", "0.5", "#00ff0080",
                                              "--save-copy", str(output)], encoding="utf-8"))
    saved = json.loads(output.read_text(encoding="utf-8"))["project"]
    solid = saved["clips"][-1]
    require(plan["focusFrame"] == 60 and solid["trackID"] == saved["videoTracks"][1]["id"]
            and solid["start"] == 2 and solid["duration"] == 0.5, "Solid did not use the earliest free track")
    require(solid["kind"] == "solid" and solid["color"] == dict(r=0, g=1, b=0, a=128 / 255)
            and "assetID" not in solid, "Solid created an asset or lost its color")
    exact = room.with_name("solid at an exact time.room")
    result = json.loads(subprocess.check_output(
        [*args, str(room), "--insert-solid", '{"start":1.2,"duration":0.5,"color":"ff5511"}', "--save-copy", str(exact)]))
    placed = result["editResult"]["clips"][0]
    require(placed["start"] == 1.2 and placed["duration"] == 0.5 and result["focusFrame"] == 36
            and len([track for track in result["displayTracks"] if track["kind"] == "video"]) == 3,
            "Precise placement moved when the existing tracks were full")
    require(placed["color"] == dict(r=1, g=85 / 255, b=17 / 255, a=1),
            "Solid did not decode its RGB color")
    recolored = room.with_name("recolored solid.room")
    changed = json.loads(subprocess.check_output(
        [*args, str(exact), "--solid-color=#5511FF80", "--selected-clip", placed["id"], "--save-copy", str(recolored)]))
    require(changed["editResult"]["clips"] == [dict(placed, color=dict(r=85 / 255, g=17 / 255, b=1, a=128 / 255))],
            "Recoloring a solid changed properties other than color")
    require(room.read_bytes() == before, "Inserting a solid changed the source project")

    split = room.with_name("split-solid.room")
    subprocess.run([*args, str(output), "--selected-clip", solid["id"], "--split-frame", "66",
                    "--save-copy", str(split)], capture_output=True, check=True)
    halves = json.loads(split.read_text(encoding="utf-8"))["project"]["clips"][-2:]
    require([part["sourceStart"] for part in halves] == [0, 0]
            and [part["duration"] for part in halves] == [0.2, 0.3],
            "Solid split acquired a source trim or the wrong duration")
    if melt is None:
        return

    still = output.with_suffix(".png")
    subprocess.run([*args, str(output), "--render", str(still), "--frame", "62", "--melt", melt], check=True)
    pixel = ffmpeg(tool, "-i", str(still), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                   "-f", "rawvideo", "-threads", "1", "-")
    require(100 <= pixel[0] <= 150 and 100 <= pixel[1] <= 150 and pixel[2] < 25,
            f"Solid transparency did not reveal the bottom track: {tuple(pixel)}")

    trimmed = room.with_name("cropped-solid.mp4")
    subprocess.run([*args, str(output), "--render", str(trimmed), "--export-range", "63", "72",
                    "--melt", melt], check=True)
    pixels = ffmpeg(tool, "-i", str(trimmed), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                    "-f", "rawvideo", "-threads", "1", "-")
    require(len(pixels) == 27 and all(pixels[i] > 100 for i in range(0, len(pixels), 3))
            and all(pixels[i] > 100 for i in range(1, len(pixels), 3)),
            "Range export did not keep the generated solid visible")


def verify_titles(room, tool, melt=None):
    original = room.read_bytes()
    document = json.loads(original)
    document["project"].update(width=320, height=180)
    source = room.with_name("title-input.room")
    source.write_text(json.dumps(document), encoding="utf-8")
    data = dict(string="Hello <&>\nEditroom", fontName="Sans", size=155, x=0.64, y=0.32,
                bold=True, color=dict(r=1, g=1, b=1, a=1))
    title = room.with_name("title.room")
    args = [sys.executable, str(PROBE)]
    plan = json.loads(subprocess.check_output([*args, str(source), "--insert-title", "15", "0.5",
                                              json.dumps(data), "--save-copy", str(title)], encoding="utf-8"))
    saved = json.loads(title.read_text(encoding="utf-8"))["project"]
    clip = saved["clips"][-1]
    require(clip["kind"] == "text" and clip["text"] == data and clip["start"] == 0.5
            and clip["trackID"] == saved["videoTracks"][1]["id"] and plan["focusFrame"] == 15,
            "Title did not use the free overlay track or preserve its settings")
    require(room.read_bytes() == original, "Title insertion changed the source project")

    updated = title.with_name("updated-title.room")
    subprocess.run([*args, str(title), "--selected-clip", clip["id"], "--update-title",
                    '{"string":"Saved title","y":0.68}', "--save-copy", str(updated)],
                   capture_output=True, check=True)
    replacement = json.loads(updated.read_text(encoding="utf-8"))["project"]["clips"][-1]
    require(replacement == dict(clip, text=dict(data, string="Saved title", y=0.68)),
            "Changing title content affected its other fields")
    outline = dict(on=True, color=dict(r=0, g=1, b=0, a=0.9), width=36)
    outlined = title.with_name("outlined-title.room")
    subprocess.run([*args, str(updated), "--selected-clip", clip["id"], "--update-title",
                    json.dumps(dict(outline=outline)), "--save-copy", str(outlined)], capture_output=True, check=True)
    restored = json.loads(outlined.read_text(encoding="utf-8"))["project"]["clips"][-1]
    require(restored == dict(replacement, text=dict(replacement["text"], outline=outline)),
            "Adding a title outline changed other title settings")
    styled = room.with_name("title mcp style.room")
    patch = dict(text="Style", font="System", size=144, color="#F0F0F0", outline_width=24,
                 shadow=True, shadow_opacity=0.4, shadow_blur=9)
    style_command = [*args, str(outlined), "--selected-clip", clip["id"], "--set-title-style"]
    report = json.loads(subprocess.check_output([*style_command, json.dumps(patch), "--save-copy", str(styled)]))
    style = report["editResult"]["clips"][0]["text"]
    require(style["string"] == "Style" and style["fontName"] == "" and style["size"] == 144
            and style["outline"] == dict(outline, width=24) and style["shadow"]["distance"] == 5
            and style["shadow"]["opacity"] == 0.4 and style["shadow"]["blur"] == 9
            and style["x"] == replacement["text"]["x"] and style["y"] == replacement["text"]["y"],
            "One title edit failed to preserve fields alongside outline and shadow")
    rejected = room.with_name("invalid title mcp style.room")
    invalid = subprocess.run([*style_command, '{"color":"invalid","size":200}', "--save-copy", str(rejected)],
                             capture_output=True)
    require(invalid.returncode and not rejected.exists(), "An invalid title edit was partially saved")
    if melt is None:
        return

    def glyph_positions(project, label):
        still = room.with_name(label + ".png")
        subprocess.run([*args, str(project), "--render", str(still), "--frame", "20", "--melt", melt],
                       check=True)
        pixels = ffmpeg(tool, "-i", str(still), "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-")
        require(len(pixels) == 320 * 180 * 3, "Title preview has the wrong canvas")
        verify_pixel(15, pixels[:3])
        positions = [(i % 320, i // 320) for i, pixel in enumerate(zip(
            pixels[0::3], pixels[1::3], pixels[2::3])) if min(pixel) > 175]
        require(len(positions) > 300, "Rendered title has no visible letters")
        return [sum(point[axis] for point in positions) / len(positions) for axis in (0, 1)]

    first, second = glyph_positions(title, "title-frame"), glyph_positions(updated, "updated-title-frame")
    require(first[0] > 175 and first[1] < 80 and second[1] - first[1] > 48,
            f"Title is not positioned at the selected anchor: {first}, {second}")
    outlined_frame = room.with_name("outlined-title-frame.png")
    subprocess.run([*args, str(outlined), "--render", str(outlined_frame), "--frame", "20",
                    "--melt", melt], check=True)
    pixels = ffmpeg(tool, "-i", str(outlined_frame), "-pix_fmt", "rgb24",
                    "-f", "rawvideo", "-threads", "1", "-")
    green = sum(1 for r, g, b in zip(pixels[0::3], pixels[1::3], pixels[2::3])
                if g > 165 and r < 95 and b < 95)
    white = sum(1 for pixel in zip(pixels[0::3], pixels[1::3], pixels[2::3]) if min(pixel) > 175)
    require(green > 300 and white > 300, "Title outline did not render around the glyph fill")
    verify_pixel(15, pixels[:3])
    verify_title_shadows(room, updated, clip["id"], args, tool, melt)


def verify_title_shadows(room, source, clip, command, tool, melt):
    def read_pixels(still):
        return ffmpeg(tool, "-i", str(still), "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-")

    base = read_pixels(room.with_name("updated-title-frame.png"))
    shadow = dict(on=True, color=dict(r=0, g=0, b=1, a=1), opacity=0.85, blur=0, distance=54)

    def render(label, **settings):
        style = dict(shadow, **settings)
        target = room.with_name(label + ".room")
        subprocess.run([*command, str(source), "--selected-clip", clip, "--update-title",
                        json.dumps(dict(shadow=style)), "--save-copy", str(target)], capture_output=True, check=True)
        saved = json.loads(target.read_text(encoding="utf-8"))["project"]["clips"][-1]["text"]
        require(saved["shadow"] == style and saved["string"] == "Saved title", "Title shadow settings were lost")
        still = target.with_suffix(".png")
        subprocess.run([*command, str(target), "--render", str(still), "--frame", "20", "--melt", melt],
                       check=True)
        pixels = read_pixels(still)
        require(len(pixels) == len(base), "Title shadow changed the sequence size")
        verify_pixel(15, pixels[:3])
        return pixels

    def contrast(pixels):
        return [int(b) - g - (int(original_b) - original_g)
                for g, b, original_g, original_b in zip(pixels[1::3], pixels[2::3], base[1::3], base[2::3])]

    sharp = contrast(render("sharp-title-shadow"))
    soft_pixels = render("soft-title-shadow", blur=36)
    soft = contrast(soft_pixels)
    faint = contrast(render("faint-title-shadow", opacity=0.36))
    tint_rows = [index // 320 for index, value in enumerate(sharp) if value > 35]
    bright = [index // 320 for index, pixel in enumerate(zip(soft_pixels[0::3], soft_pixels[1::3], soft_pixels[2::3]))
              if min(pixel) > 175]
    require(len(tint_rows) > 300 and len(bright) > 300
            and sum(tint_rows) / len(tint_rows) > sum(bright) / len(bright) + 3,
            "Shadow did not land below the unchanged title fill")
    require(sum(value > 18 for value in soft) > sum(value > 18 for value in sharp)
            and max(soft) < max(sharp) and max(faint) < max(sharp),
            "Title blur or opacity did not affect the shadow as expected")


def verify_track_structure(room):
    before = room.read_bytes()
    project = json.loads(before)["project"]
    args = [sys.executable, str(PROBE)]
    new_video = room.with_name("added-video.room")
    video_plan = json.loads(subprocess.check_output([*args, str(room), "--add-track", "video", "--save-copy",
                                                     str(new_video)], encoding="utf-8"))
    new_audio = room.with_name("added-audio.room")
    audio_plan = json.loads(subprocess.check_output([*args, str(new_video), "--add-track", "audio", "--save-copy",
                                                     str(new_audio)], encoding="utf-8"))
    for plan, kind in ((video_plan, "video"), (audio_plan, "audio")):
        tracks = [track for track in plan["displayTracks"] if track["kind"] == kind]
        require(len(tracks) == 3 and tracks[-1]["number"] == 3 and not tracks[-1]["clips"]
                and len({track["id"] for track in tracks}) == 3, "New track was not appended correctly")
        require(plan["frames"] == 90, "Creating an empty track changed the timeline")

    removed = room.with_name("removed-video.room")
    target = project["videoTracks"][1]["id"]
    subprocess.run([*args, str(room), "--remove-track", target, "--save-copy", str(removed)],
                   check=True, capture_output=True)
    result = json.loads(removed.read_text(encoding="utf-8"))["project"]
    require(result["videoTracks"] == project["videoTracks"][:1]
            and result["clips"] == [project["clips"][i] for i in (0, 2, 3)],
            "Removing a video track changed another track or removed linked audio")
    invalid = room.with_name("invalid-remove-track.room")
    for source, target, reason in ((removed, project["videoTracks"][0]["id"], b"at least one"),
                                   (room, project["audioTracks"][1]["id"], b"Unlock")):
        rejected = subprocess.run([*args, str(source), "--remove-track", target,
                                   "--save-copy", str(invalid)], capture_output=True)
        require(rejected.returncode != 0 and reason in rejected.stderr and not invalid.exists(),
                "Remove track bypassed a project constraint")
    require(room.read_bytes() == before, "Track management modified the input file")


def verify_offline_media(room, tool, melt=None):
    saved = json.loads(room.read_text(encoding="utf-8"))
    project = saved["project"]
    missing = project["assets"][1]
    unused = dict(project["assets"][0], id=uid("unused media"), name="Unused clip")
    project["assets"].append(unused)
    missing["relativePath"] = "media & clips/missing.mp4"
    source = room.with_name("offline.room")
    source.write_text(json.dumps(saved), encoding="utf-8")
    args = [sys.executable, str(PROBE), str(source)]
    plan = json.loads(subprocess.check_output(args, encoding="utf-8"))
    library = {asset["id"]: asset for asset in plan["mediaAssets"]}
    require(len(library) == 5 and library[unused["id"]]["firstFrame"] is None,
            "An unused asset was missing from the media library")
    require(library[missing["id"]]["offline"] and library[missing["id"]]["firstFrame"] == 30,
            "An offline asset lost its status or first frame")
    require(plan["frames"] == 90 and plan["displayTracks"][3]["clips"][0]["offline"],
            "The offline clip was removed from the timeline")
    rejected = source.with_suffix(".mp4")
    invalid = subprocess.run([*args, "--render", str(rejected)], capture_output=True)
    require(invalid.returncode != 0 and b"Relink offline media" in invalid.stderr and not rejected.exists(),
            "An export silently omitted offline media")
    copied = room.with_name("offline-copy.room")
    subprocess.run([*args, "--copy-project", str(copied)], capture_output=True, check=True)
    require(json.loads(subprocess.check_output([sys.executable, str(PROBE), str(copied)],
                                              encoding="utf-8"))["offlineClips"] == plan["offlineClips"],
            "A saved copy lost its offline media references")
    if melt is not None:
        still = source.with_suffix(".png")
        subprocess.run([*args, "--render", str(still), "--frame", "45", "--melt", melt], check=True)
        pixel = ffmpeg(tool, "-i", str(still), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                       "-f", "rawvideo", "-threads", "1", "-")
        verify_pixel(15, pixel)
        safe_range = room.with_name("offline-safe-range.wav")
        subprocess.run([*args, "--render", str(safe_range), "--export-range", "0", "30", "--melt", melt], check=True)
        verify_audio(tool, safe_range, 1, ((0.15, (False, False)), (0.75, (True, False))))


def verify_relink(room, tool, probe, melt):
    original = room.with_name("offline.room")
    before = original.read_bytes()
    saved = json.loads(before)
    asset = saved["project"]["assets"][1]
    media = room.parent / "media & clips"
    replacement = media / "green then blue.mp4"
    destination = room.parent / "project backups" / "relinked.room"
    args = [sys.executable, str(PROBE)]
    operation = [*args, str(original), "--ffprobe", probe, "--relink-media", asset["id"].lower()]
    plan = json.loads(subprocess.check_output([*operation, str(replacement), "--save-copy", str(destination)],
                                              encoding="utf-8"))
    updated = json.loads(destination.read_text(encoding="utf-8"))["project"]
    linked = updated["assets"][1]
    require(linked["id"] == asset["id"] and linked["name"] == asset["name"]
            and linked["relativePath"] == "../media & clips/green then blue.mp4"
            and "playablePath" not in linked, "Relink did not preserve identity or update source metadata")
    require(updated["clips"] == saved["project"]["clips"] and not plan["offlineClips"]
            and original.read_bytes() == before, "Relink changed the timeline or input")
    output = destination.with_suffix(".mp4")
    subprocess.run([*args, str(destination), "--render", str(output), "--melt", melt], check=True)
    verify_video(tool, probe, output)
    verify_audio(tool, output)

    short = media / "short relink.mp4"
    ffmpeg(tool, "-i", str(replacement), "-t", "0.5", "-c:v", "copy", str(short))
    invalid = room.with_name("invalid-relink.room")
    for source, expected in ((media / "high.wav", b"must be video"), (short, b"too short")):
        failure = subprocess.run([*operation, str(source), "--save-copy", str(invalid)], capture_output=True)
        require(failure.returncode != 0 and expected in failure.stderr and not invalid.exists(),
                "An incompatible relink published a project")
    audio_source = room.with_name("missing-linked-audio.room")
    saved["project"]["clips"][2]["assetID"] = asset["id"]
    asset["hasAudio"] = True
    audio_source.write_text(json.dumps(saved), encoding="utf-8")
    failure = subprocess.run([*args, str(audio_source), "--ffprobe", probe, "--relink-media", asset["id"],
                              str(replacement), "--save-copy", str(invalid)], capture_output=True)
    require(failure.returncode != 0 and b"needs an audio stream" in failure.stderr and not invalid.exists(),
            "Relink accepted a video with a missing linked audio stream")


def verify_cross_track_move(room):
    project = json.loads(room.read_text(encoding="utf-8"))["project"]
    selected = project["clips"][1]
    args = [sys.executable, str(PROBE)]
    added = room.with_name("added-video.room")
    extra = json.loads(added.read_text(encoding="utf-8"))["project"]["videoTracks"][-1]["id"]
    moved = room.with_name("moved-to-track.room")
    subprocess.run([*args, str(added), "--selected-clip", selected["id"], "--move-to", "30",
                    "--move-track", extra.lower(), "--save-copy", str(moved)], capture_output=True, check=True)
    clips = json.loads(moved.read_text(encoding="utf-8"))["project"]["clips"]
    require(clips[1] == dict(selected, trackID=extra) and clips[2] == project["clips"][2],
            "A vertical move changed timing or reassigned the linked audio track")
    original = room.with_name("moved-into-main.room")
    base = project["videoTracks"][0]["id"]
    subprocess.run([*args, str(room), "--selected-clip", selected["id"], "--move-to", "75",
                    "--move-track", base, "--save-copy", str(original)], capture_output=True, check=True)
    clips = json.loads(original.read_text(encoding="utf-8"))["project"]["clips"]
    require(clips[1] == dict(selected, trackID=base, start=2.5)
            and clips[2] == dict(project["clips"][2], start=2), "Cross-track move changed linked offsets")
    failure = room.with_name("invalid-track-move.room")
    scenarios = [(room, base, "55", b"overlap"),
                 (room, project["audioTracks"][0]["id"], "60", b"must be a video track"),
                 (room.with_name("track-locked.room"), project["videoTracks"][1]["id"], "75", b"locked")]
    for path, target, frame_number, reason in scenarios:
        clip_id = project["clips"][0]["id"] if path.name == "track-locked.room" else selected["id"]
        rejected = subprocess.run([*args, str(path), "--selected-clip", clip_id, "--move-to", frame_number,
                                   "--move-track", target, "--save-copy", str(failure)], capture_output=True)
        require(rejected.returncode != 0 and reason in rejected.stderr and not failure.exists(),
                f"Invalid track destination accepted: {reason}")


def verify_still_images(room, tool, probe, melt):
    source = room.parent / "media & clips" / "square% picture.png"
    ffmpeg(tool, "-f", "lavfi", "-i", "color=c=green@0.5:s=80x80:d=0.1,format=rgba",
           "-frames:v", "1", "-threads", "1", str(source))
    original = room.with_name("new project.room")
    project = room.with_name("still-image.room")
    args = [sys.executable, str(PROBE)]
    subprocess.run([*args, str(original), "--append-media", str(source), "--ffprobe", probe,
                    "--save-copy", str(project)], check=True, capture_output=True)
    document = json.loads(project.read_text(encoding="utf-8"))
    asset, = document["project"]["assets"]
    clip, = document["project"]["clips"]
    require(asset["kind"] == "image" and asset["duration"] == 0 and not asset["hasAudio"]
            and (asset["width"], asset["height"]) == (80, 80)
            and clip["kind"] == "image" and clip["duration"] == 5, "Still import produced incorrect .room data")

    trimmed = room.with_name("trimmed-image.room")
    subprocess.run([*args, str(project), "--selected-clip", clip["id"], "--trim-head", "30",
                    "--save-copy", str(trimmed)], check=True, capture_output=True)
    result = json.loads(trimmed.read_text(encoding="utf-8"))["project"]["clips"][0]
    require(result["start"] == 1 and result["duration"] == 4 and result["sourceStart"] == 0,
            "Trimming a still image changed its source offset")

    def color(project, position, label):
        output = room.with_name(label + ".png")
        subprocess.run([*args, str(project), "--render", str(output), "--frame",
                        str(position), "--melt", melt], check=True)
        return [ffmpeg(tool, "-i", str(output), "-vf", f"crop=2:2:{x}:{y},scale=1:1",
                       "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-")
                for x, y in (("(iw-2)/2", "(ih-2)/4"), ("iw/8", "(ih-2)/2"))]

    head, side = color(project, 0, "still-first")
    tail, tail_side = color(trimmed, 110, "still-tail")
    require(head == tail and side == tail_side and 45 < tail[1] < 95 and max(side) < 15,
            "The still image did not retain transparency, aspect ratio, or its held frame")

    replacement = source.with_name("yellow.jpg")
    ffmpeg(tool, "-f", "lavfi", "-i", "color=c=yellow:s=80x80:d=0.1", "-frames:v", "1",
           "-threads", "1", str(replacement))
    relinked = project.with_name("relinked-image.room")
    subprocess.run([*args, str(project), "--relink-media", asset["id"], str(replacement),
                    "--save-copy", str(relinked), "--ffprobe", probe], check=True, capture_output=True)
    center, _ = color(relinked, 149, "relinked-still-tail")
    require(center[0] > 205 and center[1] > 205 and center[2] < 40, "A relinked image was not visible at its tail")


def verify_range(room, invocation, tool, melt):
    start, end = 36, 66
    for extension in ("mp4", "wav"):
        output = room.with_name(f"marked.{extension}")
        subprocess.run([*invocation, "--export-range", str(start), str(end),
                        "--render", str(output), "--melt", melt], check=True)
        if extension == "mp4":
            pixels = ffmpeg(tool, "-i", str(output), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                            "-f", "rawvideo", "-threads", "1", "-")
            require(len(pixels) == (end - start) * 3, "Wrong MP4 range duration")
            for index in range(end - start):
                verify_pixel(start + index, pixels[index * 3:index * 3 + 3])
        verify_audio(tool, output, 1, ((0.1, (True, True)), (0.86, (False, True))))
    invalid = room.with_name("invalid-range.mp4")
    result = subprocess.run([*invocation, "--export-range", str(end), str(end),
                             "--render", str(invalid), "--melt", melt], capture_output=True)
    require(result.returncode != 0 and not invalid.exists(), "Empty export range created a file")


def verify_playback_preview(room, tool, probe, melt):
    project = room.with_name("large preview.room")
    document = json.loads(room.read_text(encoding="utf-8"))
    document["project"].update(width=1920, height=1080)
    project.write_text(json.dumps(document), encoding="utf-8")
    before = project.read_bytes()
    output = room.with_name("preview-cache.mp4")
    arguments = [sys.executable, str(PROBE), str(project), "--melt", melt, "--playback-preview", "--render"]
    subprocess.run([*arguments, str(output)], check=True)
    details = json.loads(subprocess.check_output(
        [probe, "-v", "error", "-show_streams", "-of", "json", str(output)]))
    streams = {stream["codec_type"]: stream for stream in details["streams"]}
    require((streams["video"]["width"], streams["video"]["height"]) == (960, 540),
            "Playback preview was not scaled to fit 960 by 540")
    require(streams["video"]["codec_name"] == "h264" and streams["audio"]["codec_name"] == "aac",
            "Playback cache lacks standard video or audio")
    pixels = ffmpeg(tool, "-i", str(output), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                    "-f", "rawvideo", "-threads", "1", "-")
    require(len(pixels) == 90 * 3, "Playback cache changed the timeline duration")
    for index in range(90):
        verify_pixel(index, pixels[index * 3:index * 3 + 3])
    verify_audio(tool, output)
    marked = room.with_name("preview-marked.mp4")
    subprocess.run([*arguments, str(marked), "--export-range", "30", "60"], check=True)
    pixels = ffmpeg(tool, "-i", str(marked), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                    "-f", "rawvideo", "-threads", "1", "-")
    require(len(pixels) == 30 * 3, "Marked playback cache did not end at the out point")
    for index in range(30):
        verify_pixel(index + 30, pixels[index * 3:index * 3 + 3])
    verify_audio(tool, marked, seconds=1, expected_tones=((0.1, (True, True)), (0.8, (True, True))))
    require(project.read_bytes() == before, "Playback modified the project settings")


def verify_desktop_preview(room, tool, probe, melt):
    project = room.with_name("4K desktop preview.room")
    document = json.loads(room.read_text(encoding="utf-8"))
    document["project"].update(width=3840, height=2160)
    project.write_text(json.dumps(document), encoding="utf-8")
    arguments = [sys.executable, str(PROBE), str(project), "--melt", melt]
    for frame, size, options in ((29, "960x540", ["--desktop-preview"]),
                                 (30, "960x540", ["--desktop-preview"]), (30, "3840x2160", [])):
        still = room.with_name(f"preview-{frame}-{size}.png")
        subprocess.run([*arguments, "--render", str(still), "--frame", str(frame), *options], check=True)
        actual_size = subprocess.check_output([probe, "-v", "error", "-select_streams", "v:0",
                                               "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x",
                                               str(still)], text=True).strip()
        require(actual_size == size, f"Frame {frame} rendered at {actual_size}, expected {size}")
        pixel = ffmpeg(tool, "-i", str(still), "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                       "-f", "rawvideo", "-threads", "1", "-")
        verify_pixel(frame, pixel)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="A new directory for the fixture and exports")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare-only", action="store_true", help="Generate and inspect without MLT")
    mode.add_argument("--preview-package", action="store_true", help="Verify the SDR editing and export preview")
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
        verify_new_project(room.parent)
        print("PASS: blank project defaults, reopening and overwrite protection", flush=True)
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
        verify_save_as(room, invocation)
        print("PASS: Save As retains mark positions, media relinking and source project", flush=True)
        verify_workspace_save(room)
        print("PASS: isolated working copy and atomic save with external change protection", flush=True)
        split = verify_split(room, invocation)
        print("PASS: all-track and selected splits, locked track, relocated copy and overwrite protection", flush=True)
        verify_trim(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: linked head/tail trims, preserved neighboring clips and cut frames", flush=True)
        verify_sequence(room, invocation, tool, None if args.prepare_only else probe,
                        None if args.prepare_only else melt)
        print("PASS: vertical fractional-rate sequence export and preserved timing", flush=True)
        verify_match_sequence(room, invocation, tool, None if args.prepare_only else probe,
                              None if args.prepare_only else melt)
        print("PASS: sequence settings matched to online or offline selected video", flush=True)
        if not args.prepare_only:
            verify_desktop_preview(room, tool, probe, melt)
            print("PASS: scaled desktop previews around a cut and full-resolution frame export", flush=True)
        if args.preview_package:
            print("PASS: preview package project editing, frame rendering and SDR H.264/AAC export", flush=True)
            return
        verify_framing(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: static clip framing, transparent stills, reset, seek and marked export", flush=True)
        verify_zoom(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: native zoom animations, split timing, seek and marked export", flush=True)
        verify_axis_motion(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: independent horizontal and vertical animation with zoom and marked exports", flush=True)
        verify_dip_to_black(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: dip-to-black picture and aligned audio through the cut and marked export", flush=True)
        verify_dissolve(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: dissolve using incoming or outgoing handles, linked audio and marked exports", flush=True)
        verify_wipe(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: eased left-to-right wipe, shifted framing, linked audio and marked exports", flush=True)
        verify_grade(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: clip correction, tonal wheels, bypass, alpha and marked export", flush=True)
        verify_builtin_looks(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: portable built-in looks, legacy Faded, intensity and correction order", flush=True)
        verify_custom_lut(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: custom LUT parsing, interpolation, intensity, move, Save As, paste and offline fallback", flush=True)
        verify_hue_saturation(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: clip Hue/Saturation ranges, bypass, grade order and still alpha", flush=True)
        verify_levels(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: clip Levels black and white points, gamma, bypass and effect order", flush=True)
        verify_green_screen(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: green and blue screen, retained image transparency, bypass and project format", flush=True)
        verify_mask(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: rotated, rounded and feathered masks, keep outside, framing and image alpha", flush=True)
        verify_drop_shadow(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: colored and blurred clip shadows, mask override and bypass", flush=True)
        verify_speed_ramp(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: variable speed, linked split and trim, reversal, marks and pitch", flush=True)
        verify_local_magic(room)
        print("PASS: generate and preview an edit from local model context without modifying the project", flush=True)
        verify_magic_plan(room)
        print("PASS: reviewed multi-step edit plans and rollback on late failure", flush=True)
        verify_background_scene_index(room)
        print("PASS: background visual source indexing, cache reuse and cancellation", flush=True)
        verify_transcript_index(room)
        print("PASS: background transcript cache, timeline search, cancellation and changed media", flush=True)
        verify_transcript_search(room)
        verify_source_transcript(room)
        print("PASS: source transcript sentences, pauses, word times and on-demand cache")
        print("PASS: transcript phrase search, repeated matches, source previews and timeline locations", flush=True)
        verify_whisper_input(room)
        print("PASS: Whisper timed-word conversion and unavailable model handling", flush=True)
        verify_captions(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: timed transcript captions, highlights, linked trims, corrections and marked export", flush=True)
        verify_caption_style(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: caption style colors, text size, placement, highlighting and visibility", flush=True)
        verify_caption_text(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: caption text edits, source-level fixes, merged timing and redraw", flush=True)
        verify_hlg_sequence(room, tool, probe, None if args.prepare_only else melt)
        print("PASS: HLG sequence and SDR playback, with 10-bit masters checked on modern MLT", flush=True)
        verify_source_colors(room, tool, probe, None if args.prepare_only else melt)
        print("PASS: SDR processing of tagged HLG/PQ and Apple Log, legacy sources and Rec.709 encoding", flush=True)
        verify_voice_isolation(room, tool, None if args.prepare_only else melt)
        print("PASS: voice isolation bypass, percent blend, linked audio and marked preview", flush=True)
        verify_audio_ducking(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: waveform-driven audio ducking, gain ramps, track states and marked release", flush=True)
        verify_loudness(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: integrated loudness, sample and true peaks, ducking, marked range and silence", flush=True)
        verify_loudness_export(room, invocation, tool, None if args.prepare_only else probe,
                               None if args.prepare_only else melt)
        print("PASS: target LUFS, true peak limiting, WAV and marked MP4 timing", flush=True)
        verify_export_encoding(room, invocation, tool, probe, None if args.prepare_only else melt)
        print("PASS: silent SDR HEVC, web quality, custom normalized WAV and export metadata", flush=True)
        verify_waveforms(room, invocation, tool)
        print("PASS: source waveform peaks, move cache, trim, reverse and speed ramps", flush=True)
        verify_playback_meter(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: stereo playback peaks, silence and marked meter alignment", flush=True)
        verify_fcpxml(room, invocation, tool)
        print("PASS: FCPXML timeline, media paths, connected clips, titles, markers and time maps", flush=True)
        verify_export_framing(room, invocation, tool, None if args.prepare_only else probe,
                              None if args.prepare_only else melt)
        print("PASS: MP4 shape, crop center, resolution, captions and marked playback duration", flush=True)
        verify_paste_grade(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: copy clip grade across projects, custom LUT path and empty grade", flush=True)
        verify_ripple_trim(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: ripple head/tail scopes, split links, locks, seek and rendered sync", flush=True)
        verify_close_gap(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: leading and linked track gaps, partial travel, locks and rendered timing", flush=True)
        verify_close_all_gaps(room, invocation)
        print("PASS: close every movable gap on a selected track or across unlocked tracks", flush=True)
        verify_reverse(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: reversed linked sound and picture, legacy restore, split, marked export and freeze", flush=True)
        verify_speed(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: linked speed changes, source trims, pitch, split playback and marked export", flush=True)
        verify_sticky_speed(room, invocation)
        print("PASS: sticky fixed speed and speed ramps keep touching linked clips attached", flush=True)
        verify_freeze(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: freeze frame ripple, trimmed source, linked audio, fades and marked export", flush=True)
        verify_music_beats(room, tool, None if args.prepare_only else melt)
        print("PASS: music beats, bar markers, linked rolling edits and isolated music", flush=True)
        verify_markers(room, invocation)
        print("PASS: marker import, add, rename, move, recolor, delete and clear", flush=True)
        verify_paste(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: clipboard paste within and between projects, locked tracks and reused media", flush=True)
        verify_duplicate(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: linked duplicate and overwrite trims, source offsets and rendered tracks", flush=True)
        verify_detach(room, invocation, tool, None if args.prepare_only else probe,
                      None if args.prepare_only else melt)
        print("PASS: detach audio preserves rendered timing and allows independent clip editing", flush=True)
        verify_delete(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: deletion, linked and locked clips, and reopening an empty project", flush=True)
        verify_clip_selection(room, invocation)
        print("PASS: split, trim, move, paste and ripple delete for multiple linked groups in one edit", flush=True)
        verify_drag_trim(room, invocation)
        print("PASS: timeline edge drags preserve linked offsets and stop at neighboring clips", flush=True)
        verify_sticky_trim(room)
        print("PASS: sticky trims carry touching clips and linked partners up to the nearest blocker", flush=True)
        verify_ripple_delete(room, tool, None if args.prepare_only else melt)
        print("PASS: ripple deletion moves following clips on the affected tracks", flush=True)
        verify_move(room, invocation, tool, None if args.prepare_only else melt)
        print("PASS: linked moves, overlaps, locks and timeline boundaries", flush=True)
        verify_track_settings(room, tool, None if args.prepare_only else melt)
        print("PASS: video visibility, audio mute and solo, track lock, and inactive tracks remain visible", flush=True)
        verify_track_structure(room)
        print("PASS: add/remove tracks, clip scope and locked/last track protection", flush=True)
        verify_cross_track_move(room)
        print("PASS: vertical and diagonal moves, linked timing, destination types and locks", flush=True)
        verify_solids(room, tool, None if args.prepare_only else melt)
        print("PASS: solid insertion, splitting, transparency and marked export", flush=True)
        verify_titles(room, tool, None if args.prepare_only else melt)
        print("PASS: title editing, outline, soft shadow, positioning and transparent compositing", flush=True)
        verify_offline_media(room, tool, None if args.prepare_only else melt)
        print("PASS: media library, offline placeholder preview and range-aware export checks", flush=True)
        if not args.prepare_only:
            mp4, wav = room.with_suffix(".mp4"), room.with_suffix(".wav")
            for output in (mp4, wav):
                subprocess.run([*invocation, "--render", str(output), "--melt", melt], check=True)
            verify_video(tool, probe, mp4)
            verify_audio(tool, mp4)
            verify_audio(tool, wav)
            print("PASS: all 90 video frames, H.264/AAC output, WAV duration and audio mixing/sync")
            verify_track_gain(room, tool, melt)
            print("PASS: per-track dB gain measured against an unchanged track")
            verify_clip_gain(room, tool, melt)
            print("PASS: selected clip dB gain combines with track gain without changing other clips")
            verify_audio_fades(room, tool, melt)
            print("PASS: audio fade curves, nonzero source trims, splits and marked ranges")
            verify_video_fades(room, tool, melt)
            print("PASS: video fade transparency, lower tracks, still seeks and marked ranges")
            for index in (29, 30, 60, 75):
                still = room.with_name(f"frame-{index}.png")
                subprocess.run([*invocation, "--render", str(still), "--frame", str(index),
                                "--melt", melt], check=True)
                pixel = ffmpeg(tool, "-i", str(still), "-vf", "scale=1:1",
                               "-pix_fmt", "rgb24", "-f", "rawvideo", "-threads", "1", "-")
                verify_pixel(index, pixel)
            print("PASS: direct frame seeks at four cut boundaries")
            split_mp4 = split.with_suffix(".mp4")
            subprocess.run([sys.executable, str(PROBE), str(split), "--render", str(split_mp4),
                            "--melt", melt], check=True)
            verify_video(tool, probe, split_mp4)
            verify_audio(tool, split_mp4)
            print("PASS: split copy preserves rendered video and audio timing")
            verify_range(room, invocation, tool, melt)
            print("PASS: marked MP4/WAV range has the expected frames, duration and audio mix")
            verify_import(room, tool, probe, melt)
            print("PASS: blank project to imported timeline, linked video/audio, locked tracks and export")
            verify_source_pictures(room)
            print("PASS: timed original-source pictures, image transport and audio rejection")
            analyzed = verify_source_analysis(room, tool, probe)
            print("PASS: picture quality windows and music tempo analysis without timeline edits")
            verify_library_cut(room, analyzed, melt)
            print("PASS: automatic library cut previews, aligns to music, renders and preserves locked tracks")
            verify_linked_folder_import(room, probe)
            print("PASS: recursive linked library refresh, hidden files, relocation and used offline sources")
            verify_library_import(room, probe)
            print("PASS: library-only import, repeated files and rollback of invalid imports")
            verify_downloaded_audio(room, probe)
            print("PASS: downloaded audio import, provenance, no overwrite and URL validation")
            verify_mixed_library_import(room, probe)
            print("PASS: batch import of files and linked folders, duplicates and unreadable media")
            verify_source_range_placement(room, tool, melt)
            print("PASS: library source range, protected audio, rendered placement and transactional rejection")
            verify_first_video_profile(room, tool, probe, melt)
            print("PASS: first-video sequence offer, keep and match choices, and audio before video")
            verify_playback_preview(room, tool, probe, melt)
            print("PASS: 960x540 playback cache for the full timeline and marked range")
            verify_relink(room, tool, probe, melt)
            print("PASS: relink restores export and rejects incompatible or too-short sources")
            verify_still_images(room, tool, probe, melt)
            print("PASS: still image import, held alpha, aspect fit, trim and relink")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
