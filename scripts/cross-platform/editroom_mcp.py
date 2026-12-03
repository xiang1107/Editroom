"""Expose the open Editroom project to local MCP clients over stdio."""

import argparse
import json
import socket
import sys
from pathlib import Path


VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_MESSAGE = 1 << 20
MAX_REPLY = 16 << 20


def tool(name, description, properties=None, required=(), *, read_only=False):
    return dict(name=name, description=description,
                inputSchema=dict(type="object", properties=properties or {}, required=list(required),
                                 additionalProperties=False),
                outputSchema={"type": "object"}, annotations=dict(readOnlyHint=read_only))


def plan_step(name, fields, optional=()):
    return {"type": "object", "properties": {"tool": {"const": name}, **fields},
            "required": ["tool", *(key for key in fields if key not in optional)],
            "additionalProperties": False}


CLIP = {"type": "string", "description": "Clip ID from get_project."}
SECONDS = {"type": "number", "minimum": 0, "description": "Timeline time or duration in seconds."}
TEXT = {"type": "string", "minLength": 1}
FLAG = {"type": "boolean"}
ADD_CLIP_FIELDS = {"asset_id": {"type": "string", "description": "ID from list_media."},
                   "start": SECONDS, "track": TEXT,
                   "source_start": {"type": "number", "minimum": 0, "description": "Seconds from the source start."},
                   "duration": SECONDS}
PLAN = {
    "type": "array", "minItems": 1, "maxItems": 100,
    "items": {"oneOf": [
        plan_step("add_clip", ADD_CLIP_FIELDS, ("start", "track", "source_start", "duration")),
        plan_step("split_clip", {"clip_id": CLIP, "at": SECONDS}),
        plan_step("trim_clip", {"clip_id": CLIP, "start": SECONDS, "end": SECONDS}, ("start", "end")),
        plan_step("move_clip", {"clip_id": CLIP, "start": SECONDS, "track": TEXT}, ("track",)),
        plan_step("set_speed", {"clip_id": CLIP, "speed": {"type": "number", "exclusiveMinimum": 0}}),
        plan_step("delete_clips", {"clip_ids": {"type": "array", "items": CLIP, "minItems": 1},
                                   "ripple": FLAG}, ("ripple",)),
        plan_step("set_transition", {"clip_id": CLIP, "kind": {"enum": ["none", "dipToBlack", "dissolve", "wipe"]},
                                     "duration": SECONDS}, ("kind", "duration")),
        plan_step("add_marker", {"at": SECONDS}),
        plan_step("add_title", {"text": TEXT, "start": SECONDS, "duration": SECONDS, "track": TEXT},
                  ("start", "duration", "track")),
        plan_step("set_sequence", {"width": {"type": "integer"}, "height": {"type": "integer"},
                                   "fps": {"type": "number"}, "hdr": FLAG}, ("width", "height", "fps", "hdr")),
    ]},
}
REVISION = {"type": "string", "description": "Revision received from get_project or preview_edit_plan."}
TOOLS = (
    tool("get_project", "Read the open Editroom sequence, including its unsaved edits and revision.", read_only=True),
    tool("list_media", "List source media in the open project and any saved source notes.", read_only=True),
    tool("download_media", "Download a direct HTTPS audio file, record its source and licence, and add it to the library.",
         {"url": TEXT, "name": TEXT, "source_page": TEXT, "licence": TEXT, "revision": REVISION}, ("url",)),
    tool("import_media", "Add files and linked folders to the library without changing the timeline.",
         {"paths": {"type": "array", "items": TEXT, "minItems": 1}}, ("paths",)),
    tool("note_media", "Save or replace a local note about a library source. Include source times when useful.",
         {"asset_id": ADD_CLIP_FIELDS["asset_id"], "notes": TEXT}, ("asset_id", "notes")),
    tool("look_at_media", "View a still or a contact sheet of a library video, with each picture labeled in source seconds.",
         {"asset_id": ADD_CLIP_FIELDS["asset_id"], "frames": {"type": "integer", "minimum": 1, "maximum": 12},
          "times": {"type": "array", "minItems": 1, "maxItems": 12,
                    "items": {"type": "number", "minimum": 0}}}, ("asset_id",), read_only=True),
    tool("get_frame", "Render a PNG of the current timeline at the playhead or a time in seconds.",
         {"time": SECONDS}, read_only=True),
    tool("search_media", "Find library items by pictured content, spoken phrases, or both. Returns source times.",
         {"shows": {"type": "string", "maxLength": 512}, "said": {"type": "string", "maxLength": 512}}, read_only=True),
    tool("get_transcript", "Read timed speech, sentences and pauses in a source. Uses the configured local Whisper model if needed.",
         {"asset_id": ADD_CLIP_FIELDS["asset_id"], "words": FLAG}, ("asset_id",), read_only=True),
    tool("analyze_media", "Rate visual moments by detail, exposure, color and steadiness, or measure music beats.",
         {"asset_id": ADD_CLIP_FIELDS["asset_id"],
          "moment_length": {"type": "number", "exclusiveMinimum": 0, "default": 2}},
         ("asset_id",), read_only=True),
    tool("auto_edit", "Build and apply an undoable cut from the library. Use preview to get its plan and revision without editing.",
         {"seconds": {"type": "number", "exclusiveMinimum": 0},
          "pace": {"type": "string", "enum": ["calm", "normal", "fast"]},
          "music_id": {"type": "string", "description": "Audio asset ID. An empty string disables music."},
          "title": {"type": "string"}, "preview": FLAG, "revision": REVISION}),
    tool("add_clip", "Place a library source range with linked audio. Track names are V1, A1, and so on. Returns the added clips.",
         {**ADD_CLIP_FIELDS, "revision": REVISION}, ("asset_id",)),
    tool("preview_edit_plan", "Validate and describe a list of editing steps without applying them.",
         {"steps": PLAN}, ("steps",), read_only=True),
    tool("apply_edit_plan", "Apply the edits as one undoable change to the specified open revision.",
         {"steps": PLAN, "revision": REVISION}, ("steps", "revision")),
    tool("export", "Queue an MP4 or WAV export. The file is saved beside the project or in the last export folder.",
         {"name": {"type": "string", "maxLength": 120}, "format": {"enum": ["video", "audio"]},
          "shape": {"enum": ["original", "vertical", "square", "portrait"]},
          "height": {"type": "integer", "minimum": 144, "maximum": 4320},
          "codec": {"enum": ["h264", "hevc"]}, "quality": {"enum": ["high", "web"]},
          "include_audio": FLAG, "range_only": FLAG, "wait": FLAG,
          "loudness": {"type": "number", "minimum": -40, "maximum": -5},
          "reframe_x": {"type": "number", "minimum": 0, "maximum": 1},
          "reframe_y": {"type": "number", "minimum": 0, "maximum": 1}}),
    tool("export_status", "Read queued, running and recent exports and their results.", read_only=True),
    tool("set_speed", "Set playback speed for a source clip and linked sound while retaining its source span.",
         {"clip_id": CLIP, "speed": {"type": "number", "minimum": 0.05, "maximum": 100}, "revision": REVISION},
         ("clip_id", "speed")),
    tool("delete_clips", "Delete clips and their linked items, optionally closing gaps on the affected tracks.",
         {"clip_ids": {"type": "array", "items": CLIP, "minItems": 1}, "ripple": FLAG, "revision": REVISION},
         ("clip_ids",)),
    tool("move_clip", "Move a clip and its linked clips to a timeline time, optionally changing the selected clip’s track.",
         {"clip_id": CLIP, "start": SECONDS, "track": TEXT, "revision": REVISION}, ("clip_id", "start")),
    tool("add_title", "Insert a title at a timeline time on an overlay or a specified video track.",
         {"text": TEXT, "start": SECONDS, "duration": SECONDS, "track": TEXT, "revision": REVISION}, ("text",)),
    tool("set_transition", "Set or remove a transition from the touching clip before the selected video clip.",
         {"clip_id": CLIP, "kind": {"enum": ["dissolve", "dipToBlack", "wipe", "none"]},
          "duration": SECONDS, "revision": REVISION}, ("clip_id",)),
    tool("set_sequence", "Change the sequence dimensions, frame rate or HDR mode in one edit.",
         {"width": {"type": "integer", "description": "Even sequence width in pixels."},
          "height": {"type": "integer", "description": "Even sequence height in pixels."},
          "fps": {"type": "number", "exclusiveMinimum": 0}, "hdr": FLAG, "revision": REVISION}),
    tool("trim_clip", "Adjust one or both timeline edges of a clip and its linked clips within their source limits.",
         {"clip_id": CLIP, "start": SECONDS, "end": SECONDS, "revision": REVISION}, ("clip_id",)),
    tool("split_clip", "Split a clip and its linked clips at a timeline time. Returns the left and right pieces.",
         {"clip_id": CLIP, "at": SECONDS, "revision": REVISION}, ("clip_id", "at")),
    tool("set_effects", "Apply, bypass or remove hue and saturation, levels, masks, chroma key, and voice isolation.",
         {"clip_id": CLIP, "revision": REVISION,
          **{key: {"type": ["object", "boolean"], "description": description} for key, description in {
              "hue_saturation": "range, hue, saturation, lightness, on or remove.",
              "levels": "black, white, midtones, on or remove.",
              "mask": "x, y, width, height, corners, feather, shadow, rotation, keep_outside, on or remove.",
              "green_screen": "screen (green or blue), threshold, feather, on or remove.",
              "voice_isolation": "amount from 0 to 100, on or remove.",
          }.items()}}, ("clip_id",)),
    tool("set_title_style", "Update title text, font, placement, outline and shadow.",
         {"clip_id": CLIP, "text": TEXT, "font": TEXT, "color": TEXT, "bold": FLAG, "size": {"type": "number"},
          "x": {"type": "number"}, "y": {"type": "number"}, "outline": FLAG, "outline_color": TEXT,
          "outline_width": {"type": "number"}, "shadow": FLAG, "shadow_color": TEXT, "shadow_opacity": {"type": "number"},
          "shadow_blur": {"type": "number"}, "shadow_distance": {"type": "number"}, "revision": REVISION}, ("clip_id",)),
    tool("set_transform", "Set framing, zoom, pan or tilt on a video, photo or solid.",
         {"clip_id": CLIP, "scale": {"type": "number", "minimum": 0.05, "maximum": 10}, "reset": FLAG,
          **{key: {"type": "number"} for key in ("x", "y", "focus_x", "focus_y", "zoom_from", "zoom_seconds",
                                                "zoom_start", "x_from", "x_seconds", "x_start", "from_focus_x",
                                                "y_from", "y_seconds", "y_start", "from_focus_y")},
          **{key: {"enum": ["in", "in_out", "out", "off"]} for key in ("zoom", "x_move", "y_move")},
          "zoom_smooth": FLAG, "x_smooth": FLAG, "y_smooth": FLAG, "revision": REVISION}, ("clip_id",)),
    tool("set_solid_color", "Change the color of a solid clip.",
         {"clip_id": CLIP, "color": TEXT, "revision": REVISION}, ("clip_id", "color")),
    tool("add_solid", "Place a solid color on a video track. Automatically finds space at the requested time.",
         {"color": TEXT, "start": SECONDS, "duration": SECONDS, "track": TEXT, "revision": REVISION}),
    tool("set_captions", "Create captions from a clip’s sound, style or correct captions, or remove them.",
         {"clip_ids": {"type": "array", "items": CLIP}, "remove": FLAG, "hidden": FLAG, "highlight": FLAG,
          "size": {"type": "number", "minimum": 28, "maximum": 140},
          "position": {"type": "number", "minimum": 0.1, "maximum": 0.95},
          "edit": {"type": "array", "items": {"type": "object", "properties": {"at": SECONDS, "text": TEXT},
                                                "required": ["at", "text"], "additionalProperties": False}},
          "revision": REVISION}),
    tool("set_audio", "Set a clip’s sound level or fades. Fades on visual clips fade the picture.",
         {"clip_id": CLIP, "gain_db": {"type": "number", "minimum": -60, "maximum": 12},
          "fade_in": SECONDS, "fade_out": SECONDS, "revision": REVISION}, ("clip_id",)),
    tool("set_speed_ramp", "Ease into and out of a different speed over a range of source seconds.",
         {"clip_id": CLIP, "speed": {"type": "number", "minimum": 0.05, "maximum": 100},
          "from": SECONDS, "to": SECONDS, "ease": SECONDS, "around": {"type": "number", "minimum": 0.05, "maximum": 100},
          "remove": FLAG, "revision": REVISION}, ("clip_id",)),
    tool("set_grade", "Update a color grade or look on one or more video or photo clips as one edit.",
         {"clip_ids": {"type": "array", "items": CLIP, "minItems": 1}, "clip_id": CLIP, "look": TEXT,
          "look_intensity": {"type": "number", "minimum": 0, "maximum": 1}, "enabled": FLAG,
          "exposure": {"type": "number", "minimum": -2, "maximum": 2},
          "contrast": {"type": "number", "minimum": -50, "maximum": 50},
          "saturation": {"type": "number", "minimum": -100, "maximum": 100},
          "temperature": {"type": "number", "minimum": -50, "maximum": 50}, "tint": {"type": "number", "minimum": -50, "maximum": 50},
          "shadows_level": {"type": "number", "minimum": -100, "maximum": 100},
          "midtones_level": {"type": "number", "minimum": -100, "maximum": 100},
          "highlights_level": {"type": "number", "minimum": -100, "maximum": 100}, "revision": REVISION}),
    tool("list_looks", "List the built-in color looks available in the desktop color menu.", read_only=True),
    tool("freeze_frame", "Insert a held video frame, shifting following material as needed. Defaults to the clip midpoint.",
         {"clip_id": CLIP, "at": SECONDS, "seconds": SECONDS, "revision": REVISION}, ("clip_id",)),
    tool("duplicate_clip", "Copy a clip and its linked clips after the selection or at an explicit timeline time.",
         {"clip_id": CLIP, "start": SECONDS, "revision": REVISION}, ("clip_id",)),
    tool("detach_audio", "Unlink a video and its sound so they can be edited separately.",
         {"clip_id": CLIP, "revision": REVISION}, ("clip_id",)),
    tool("reverse_clip", "Toggle playback direction for a source clip and its linked sound.",
         {"clip_id": CLIP, "revision": REVISION}, ("clip_id",)),
    tool("add_track", "Add an empty audio or video track and return its name and ID.",
         {"kind": {"enum": ["video", "audio"]}, "revision": REVISION}, ("kind",)),
    tool("set_track", "Set track switches or gain in one undoable edit. Use a track name such as V1 or its ID.",
         {"track": TEXT, "hidden": FLAG, "muted": FLAG, "solo": FLAG, "locked": FLAG, "revision": REVISION,
          "gain_db": {"type": "number", "minimum": -60, "maximum": 12}}, ("track",)),
    tool("set_marker", "Add a timeline marker or update its time, name or color by ID.",
         {"marker_id": TEXT, "time": SECONDS, "name": TEXT, "revision": REVISION,
          "color": {"enum": ["white", "yellow", "green", "blue", "purple", "red"]}}),
    tool("delete_markers", "Delete the specified markers or clear all markers in one edit.",
         {"marker_ids": {"type": "array", "items": TEXT}, "all": FLAG, "revision": REVISION}),
    tool("set_in_out", "Set or clear the edit range used for loop playback and range exports.",
         {"in": SECONDS, "out": SECONDS, "clear": FLAG, "revision": REVISION}),
    tool("save_project", "Save the working edits to the open project file. Fails if the file changed on disk.",
         {"revision": REVISION}),
    tool("history", "Undo or redo one change in the open project.",
         {"action": {"type": "string", "enum": ["undo", "redo"]}}, ("action",)),
    tool("playback", "Play, pause, or seek the desktop viewer.",
         {"action": {"type": "string", "enum": ["play", "pause", "seek"]}, "time": {"type": "number", "minimum": 0}},
         ("action",)),
)
TOOLS_BY_NAME = {entry["name"]: entry for entry in TOOLS}


def read_line(stream, limit):
    payload = stream.readline(limit + 1)
    if len(payload) > limit:
        raise ValueError("The message exceeds the local Editroom limit")
    if payload and not payload.endswith(b"\n"):
        raise ValueError("The message is missing its terminator")
    return payload


def encode_message(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")


def desktop_request(endpoint_file, action, arguments):
    try:
        if endpoint_file.stat().st_size > 4096:
            raise ValueError("Invalid endpoint file")
        endpoint = json.loads(endpoint_file.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ValueError("Open Editroom and enable its local MCP connection first") from error
    if not isinstance(endpoint, dict) or type(endpoint.get("port")) is not int or not 1 <= endpoint["port"] <= 65535:
        raise ValueError("Invalid Editroom endpoint")
    token = endpoint.get("token")
    if not isinstance(token, str) or not 32 <= len(token) <= 128:
        raise ValueError("Invalid Editroom endpoint token")
    request = encode_message(dict(tool=action, arguments=arguments, token=token))
    if len(request) > MAX_MESSAGE:
        raise ValueError("The tool request is too large")
    with socket.create_connection(("127.0.0.1", endpoint["port"]), timeout=65) as server:
        if action in ("auto_edit", "download_media", "export", "get_transcript", "import_media", "look_at_media", "search_media", "set_captions", "set_effects"):
            server.settimeout(305)
        server.sendall(request)
        with server.makefile("rb") as replies:
            payload = read_line(replies, MAX_REPLY)
    if not payload:
        raise ValueError("Editroom closed the connection")
    reply = json.loads(payload)
    if not isinstance(reply, dict) or ("error" in reply) == ("result" in reply):
        raise ValueError("Invalid response from Editroom")
    if "error" in reply:
        raise ValueError(str(reply["error"]))
    result = reply["result"]
    if not isinstance(result, dict):
        raise ValueError("Editroom returned an invalid tool result")
    return result


def rpc_error(identifier, code, message):
    return dict(jsonrpc="2.0", id=identifier, error=dict(code=code, message=message))


def handle_request(request, ask_desktop):
    if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)):
        return rpc_error(None, -32600, "Invalid Request")
    if "id" not in request:
        return None
    identifier = request["id"]
    if type(identifier) not in (str, int, float):
        return rpc_error(None, -32600, "Invalid Request")
    method = request["method"]
    params = request.get("params", {})
    if not isinstance(params, dict):
        return rpc_error(identifier, -32602, "Invalid params")

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in VERSIONS else VERSIONS[0]
        result = dict(protocolVersion=version, capabilities=dict(tools=dict(listChanged=False)),
                      serverInfo=dict(name="editroom", version="1.0"),
                      instructions="Inspect the project, preview edits, and pass its revision when applying a plan.")
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = dict(tools=TOOLS)
    elif method in ("resources/list", "resources/templates/list", "prompts/list"):
        result = {{"resources/list": "resources", "resources/templates/list": "resourceTemplates",
                   "prompts/list": "prompts"}[method]: []}
    elif method == "tools/call":
        action = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(action, str) or action not in TOOLS_BY_NAME or not isinstance(arguments, dict):
            return rpc_error(identifier, -32602, "Unknown tool or invalid arguments")
        try:
            schema = TOOLS_BY_NAME[action]["inputSchema"]
            if arguments.keys() - schema["properties"].keys() or set(schema["required"]) - arguments.keys():
                raise ValueError("The tool arguments do not match its schema")
            desktop = ask_desktop(action, arguments)
            content = []
            if action in ("get_frame", "look_at_media"):
                image = desktop.pop("image", None)
                if not isinstance(image, str) or not image:
                    raise ValueError("Editroom did not return the requested image")
                content.append(dict(type="image", mimeType="image/png", data=image))
            content.append(dict(type="text", text=json.dumps(desktop, ensure_ascii=False)))
            result = dict(content=content, structuredContent=desktop)
        except (OSError, ValueError) as error:
            result = dict(content=[dict(type="text", text=str(error))], isError=True)
    else:
        return rpc_error(identifier, -32601, "Method not found")
    return dict(jsonrpc="2.0", id=identifier, result=result)


def serve(source, sink, ask_desktop):
    while True:
        try:
            data = read_line(source, MAX_MESSAGE)
        except ValueError as error:
            sink.write(encode_message(rpc_error(None, -32600, str(error))))
            sink.flush()
            return
        if not data:
            return
        try:
            request = json.loads(data.decode("utf-8"))
            response = handle_request(request, ask_desktop)
            if response is None:
                continue
            output = encode_message(response)
        except (UnicodeError, ValueError) as error:
            output = encode_message(rpc_error(None, -32700, str(error)))
        sink.write(output)
        sink.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", type=Path, required=True, help="Endpoint file displayed by Editroom")
    options = parser.parse_args()
    serve(sys.stdin.buffer, sys.stdout.buffer, lambda action, args: desktop_request(options.endpoint, action, args))


if __name__ == "__main__":
    main()
