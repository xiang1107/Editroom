"""Read and render a basic Editroom timeline with MLT's melt command."""

import argparse
from array import array
from base64 import b64encode
from bisect import bisect_left, bisect_right
from contextlib import closing
from datetime import datetime, timezone
import colorsys
from hashlib import sha256
from heapq import heappop, heappush
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import ipaddress
from itertools import chain
import json
import math
import mimetypes
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from fractions import Fraction
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory
from time import monotonic
import unicodedata
from urllib.parse import unquote, urljoin, urlsplit
from uuid import uuid4
from xml.etree import ElementTree as ET


def relative_media(entry, folder):
    relative = entry.get("relativePath")
    if relative and not Path(relative).is_absolute() and not PureWindowsPath(relative).anchor:
        return folder / relative
    return None


def media_location(asset, folder):
    candidate = relative_media(asset, folder)
    if candidate is not None and candidate.is_file():
        return candidate.resolve()
    original = Path(asset["path"])
    if original.is_absolute() and original.is_file():
        return original.resolve()
    return None


def media_view_stamp(location):
    if location is None:
        return ""
    try:
        return json.dumps(media_file_stamp(location), separators=(",", ":"), sort_keys=True)
    except OSError:
        return ""


def frame(seconds, fps):
    time = Fraction(str(seconds))
    if time < 0:
        raise ValueError(f"Negative timeline or source time: {seconds}")
    return int(time * fps + Fraction(1, 2))


FADE_CURVES = ("linear", "easeIn", "easeOut", "smooth")
MARKER_TINTS = ("white", "yellow", "green", "blue", "purple", "red")
SEQUENCE_RATES = tuple(Fraction(rate) for rate in (
    "24000/1001", "24", "25", "30000/1001", "30", "50", "60000/1001", "60", "100", "120000/1001", "120"
))


def sequence_for_asset(asset):
    if asset is None or asset["kind"] != "video":
        return None
    width, height = asset.get("width", 0), asset.get("height", 0)
    if any(type(size) is not int or size < 2 for size in (width, height)):
        return None
    rate = float(asset.get("fps") or 0)
    fps = Fraction(30)
    if math.isfinite(rate) and rate > 1:
        fps = min(SEQUENCE_RATES, key=lambda value: abs(float(value) - rate))
    return width // 2 * 2, height // 2 * 2, fps


def fade_factor(progress, curve):
    x = f"clip({progress},0,1)"
    if curve == "easeIn":
        return f"pow({x},3)"
    if curve == "easeOut":
        return f"1-pow(1-{x},3)"
    if curve == "smooth":
        return f"pow({x},2)*(3-2*{x})"
    return x


def fade_value(progress, curve):
    x = min(1, max(0, progress))
    if curve == "easeIn":
        return x ** 3
    if curve == "easeOut":
        return 1 - (1 - x) ** 3
    if curve == "smooth":
        return x * x * (3 - 2 * x)
    return x


def opacity_keyframes(length, fps, fade_in, in_curve, fade_out, out_curve, transitions=(), fade_bounds=None):
    in_frames, out_frames = fade_in * fps, fade_out * fps
    fade_start, fade_end = fade_bounds or (0, length)
    first_end = min(length - 1, math.ceil(fade_start + in_frames))
    last_start = max(0, math.floor(fade_end - out_frames))
    positions = {0, length - 1, first_end}
    if last_start < length:
        positions.add(last_start)
    for start, end in ((0, first_end), (last_start, length - 1)):
        step = max(1, math.ceil((end - start) / 256))
        positions.update(range(start, end, step))

    for _, start, end in transitions:
        first, last = max(0, math.floor(start)), min(length - 1, math.ceil(end))
        if first <= last:
            positions.update(range(first, last + 1, max(1, math.ceil((last - first) / 256))))
            positions.add(last)

    def opacity(frame_number):
        head = fade_value((frame_number - fade_start) / in_frames, in_curve) if in_frames else 1
        tail = fade_value((fade_end - frame_number) / out_frames, out_curve) if out_frames else 1
        value = min(head, tail)
        for rising, start, end in transitions:
            progress = min(1, max(0, (frame_number - start) / (end - start)))
            value *= progress if rising else 1 - progress
        return value

    return ";".join(f"{position}={opacity(position):.8f}" for position in sorted(positions))


def audio_volume_options(clip):
    gain = clip.get("gainDB", 0)
    fades = clip.get("audioFades")
    transitions = clip.get("audioTransitionFades", [])
    if not fades and not transitions:
        return {"av.volume": f"{gain}dB"} if gain else {}
    factors = []
    if fades:
        start, end, fade_in, in_curve, fade_out, out_curve = fades
        if fade_in:
            factors.append(fade_factor(f"(t-{start})/{fade_in}", in_curve))
        if fade_out:
            factors.append(fade_factor(f"({end}-t)/{fade_out}", out_curve))
    envelope = [f"min({factors[0]},{factors[1]})"] if len(factors) == 2 else factors
    transition_factors = []
    for rising, start, end, power in transitions:
        delta = f"(t-{start})" if rising else f"({end}-t)"
        progress = fade_factor(f"{delta}/{end - start}", "linear")
        transition_factors.append(f"sin(PI/2*{progress})" if power else progress)
    if transition_factors:
        envelope.append(f"min({transition_factors[0]},{transition_factors[1]})"
                        if len(transition_factors) == 2 else transition_factors[0])
    envelope = "*".join(envelope)
    return {"position": "source", "av.eval": "frame",
            "av.volume": f"pow(10,{gain}/20)*({envelope})"}


def limit_fades(clip):
    duration = clip["duration"]
    fade_in = min(max(0, clip.get("fadeIn", 0)), duration)
    fade_out = min(max(0, clip.get("fadeOut", 0)), duration - fade_in)
    if "fadeIn" in clip or fade_in:
        clip["fadeIn"] = fade_in
    if "fadeOut" in clip or fade_out:
        clip["fadeOut"] = fade_out


def plays_source(clip):
    return clip["kind"] in ("video", "audio") and not clip.get("freeze")


GRADE_RANGES = ("shadows", "midtones", "highlights")
GRADE_LIMITS = dict(exposure=2, contrast=50, saturation=100, temperature=50, tint=50,
                    shadowsLevel=100, midtonesLevel=100, highlightsLevel=100)


def grade_recipe(exposure=0, contrast=0, saturation=0, temperature=0, tint=0,
                 shadows=(0, 0, 0), midtones=(0, 0, 0), highlights=(0, 0, 0)):
    return (2 ** exposure, contrast * 0.012 + 1, saturation / 100 + 1,
            temperature * 0.0024, tint * 0.002, shadows, midtones, highlights)


SIMPLE_LOOKS = {
    "Warm film": (grade_recipe(contrast=8, saturation=-8, temperature=18), (0.02, 0, -0.02), 0.03),
    "Teal and orange": (grade_recipe(contrast=12, saturation=10, shadows=(-0.05, 0.01, 0.05),
                                     highlights=(0.06, 0.01, -0.05)), (0, 0, 0), 0),
    "Mono": (grade_recipe(contrast=14, saturation=-100), (0, 0, 0), 0),
    "Cool night": (grade_recipe(exposure=-0.25, contrast=6, saturation=-15, temperature=-22), (0, 0, 0), 0),
    "Faded": (grade_recipe(contrast=-18, saturation=-20), (0, 0, 0), 0.07),
}
BUILTIN_LOOKS = frozenset(SIMPLE_LOOKS) | {"Golden hour", "Film print", "Pastel", "Bleach bypass"}


def grade_lut_location(grade, folder, *, include_missing=False):
    look = grade.get("look")
    if not isinstance(look, str) or not look or look in BUILTIN_LOOKS:
        return None
    entry = {"path": look, "relativePath": grade.get("lookRelativePath") or look}
    location = media_location(entry, folder)
    if location is None and include_missing:
        location = relative_media(entry, folder)
    return location


def read_cube(path):
    size = None
    samples = array("f")
    # Latin-1 keeps ASCII keywords and numbers intact even in files with legacy comments.
    with path.open(encoding="latin-1") as cube:
        for number, line in enumerate(cube, 1):
            if number == 1:
                line = line.removeprefix("\xef\xbb\xbf")
            parts = line.partition("#")[0].split()
            if not parts:
                continue
            if parts[0] == "LUT_3D_SIZE":
                try:
                    size = int(parts[1]) if size is None and len(parts) == 2 else 0
                except ValueError:
                    size = 0
                if not 2 <= size <= 256:
                    raise ValueError(f"{path.name}: LUT_3D_SIZE must be between 2 and 256")
            elif len(parts) == 3:
                try:
                    rgb = tuple(float(part) for part in parts)
                except ValueError:
                    continue
                if not all(math.isfinite(channel) and abs(channel) < 3.4e38 for channel in rgb):
                    raise ValueError(f"{path.name}: invalid sample on line {number}")
                if len(samples) >= 3 * (size or 256) ** 3:
                    raise ValueError(f"{path.name}: too many samples")
                samples.extend(rgb)
    if size is None or len(samples) != 3 * size ** 3:
        raise ValueError(f"{path.name}: the number of RGB samples must match LUT_3D_SIZE")
    return size, samples


def sample_cube(rgb, size, samples):
    red, green, blue = (unit(value) * (size - 1) for value in rgb)
    r, g, b = (min(size - 2, int(value)) for value in (red, green, blue))
    fr, fg, fb = red - r, green - g, blue - b
    start = 3 * ((b * size + g) * size + r)
    row, layer = 3 * size, 3 * size ** 2
    corners = (0, 3, row, row + 3, layer, layer + 3, layer + row, layer + row + 3)
    weights = tuple(wb * wg * wr for wb in (1 - fb, fb) for wg in (1 - fg, fg) for wr in (1 - fr, fr))
    return tuple(sum(samples[start + offset + channel] * weight for offset, weight in zip(corners, weights))
                 for channel in range(3))


def grade_settings(grade, folder):
    if grade is None:
        return None
    if not isinstance(grade, dict):
        raise ValueError("Clip grade must be an object")
    off = grade.get("off", False)
    if not isinstance(off, bool):
        raise ValueError("Choose whether the color grade is enabled")
    look = grade.get("look") or None
    intensity = float(grade.get("lookIntensity", 1))
    if not math.isfinite(intensity) or not 0 <= intensity <= 1:
        raise ValueError("Look intensity must be between 0% and 100%")
    if off or not intensity:
        look = None
    if look is not None:
        if not isinstance(look, str):
            raise ValueError("Choose a built-in look or a .cube file")
        if look not in BUILTIN_LOOKS:
            location = grade_lut_location(grade, folder)
            look = str(location) if location else None
    values = {key: float(grade.get(key, 0)) for key in GRADE_LIMITS}
    if any(not -limit <= values[key] <= limit for key, limit in GRADE_LIMITS.items()):
        raise ValueError("Color adjustments must be within their supported ranges")
    offsets = []
    for tonal_range in GRADE_RANGES:
        point = grade.get(tonal_range) or {}
        if not isinstance(point, dict):
            raise ValueError("Color wheel positions must be objects")
        x, y = float(point.get("x", 0)), float(point.get("y", 0))
        if not math.isfinite(x) or not math.isfinite(y):
            raise ValueError("Choose finite color wheel positions")
        angle = math.atan2(y, x)
        magnitude = min(1, math.hypot(x, y)) * 0.22
        level = values[tonal_range + "Level"] * 0.002
        offsets.append(tuple(math.cos(angle + turn) * magnitude + level
                             for turn in (0, -2 * math.pi / 3, 2 * math.pi / 3)))
    if off or (look is None and not any(values.values()) and not any(channel for offset in offsets for channel in offset)):
        return None
    user = grade_recipe(*(values[key] for key in ("exposure", "contrast", "saturation", "temperature", "tint")),
                        *offsets)
    return user, look, intensity if look else 0


def color_luma(rgb):
    red, green, blue = rgb
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def grade_color(rgb, settings, lift=(0, 0, 0), fade=0):
    gain, contrast, saturation, temperature, tint, shadows, midtones, highlights = settings
    red, green, blue = rgb
    exposed = (red * gain + temperature, green * gain - tint, blue * gain - temperature)
    luma = min(1, max(0, color_luma(exposed)))
    middle = 4 * luma * (1 - luma)
    adjusted = tuple((channel + shadow * (1 - luma) + mid * middle + high * luma + raise_level - 0.5)
                     * contrast + 0.5
                     for channel, shadow, mid, high, raise_level in zip(exposed, shadows, midtones, highlights, lift))
    if fade:
        adjusted = tuple(channel * (1 - fade) + fade for channel in adjusted)
    luma = color_luma(adjusted)
    return tuple(luma + (channel - luma) * saturation for channel in adjusted)


def unit(value):
    return min(1, max(0, value))


def tint_rgb(rgb, tint, amount=1):
    return tuple(unit(channel + shift * amount) for channel, shift in zip(rgb, tint))


def split_tone(rgb, shadows, highlights):
    luma = unit(color_luma(rgb))
    return tint_rgb(tint_rgb(rgb, shadows, (1 - luma) ** 2), highlights, luma ** 2)


def look_contrast(rgb, strength):
    def adjust(value):
        x = unit(value)
        return unit(x + strength * (x * x * (3 - 2 * x) - x) * 2)
    return tuple(adjust(value) for value in rgb)


def look_saturation(rgb, strength):
    luma = color_luma(rgb)
    return tuple(unit(luma + strength * (value - luma)) for value in rgb)


def hue_band(rgb, center, width, shift, saturation, value=1):
    hue, chroma, brightness = colorsys.rgb_to_hsv(*rgb)
    hue *= 360
    distance = abs((hue - center + 180) % 360 - 180)
    if distance >= width:
        return rgb
    weight = (0.5 + 0.5 * math.cos(distance / width * math.pi)) * min(1, chroma * 2.5)
    hue = (hue + shift * weight) % 360
    return colorsys.hsv_to_rgb(hue / 360, unit(chroma * (1 + (saturation - 1) * weight)),
                               unit(brightness * (1 + (value - 1) * weight)))


def builtin_look(rgb, name):
    if name in SIMPLE_LOOKS:
        return grade_color(rgb, *SIMPLE_LOOKS[name])
    if name == "Golden hour":
        color = split_tone(rgb, (-0.012, 0, 0.03), (0.085, 0.04, -0.06))
        return look_saturation(look_contrast(color, 0.08), 1.08)
    if name == "Bleach bypass":
        color = look_saturation(rgb, 0.42)
        return tint_rgb(look_contrast(color, 0.42), (-0.01, 0, 0.008))
    if name == "Pastel":
        color = look_contrast(tuple(value ** 0.8 for value in rgb), -0.36)
        color = tuple(0.14 + 0.86 * value for value in color)
        color = split_tone(color, (0.03, 0, 0.05), (0.01, 0, 0.012))
        return look_saturation(color, 0.8)
    if name == "Film print":
        color = tint_rgb(rgb, (0.1260, 0.0872, 0.1130))
        color = tuple(value ** 0.9273 for value in color)
        color = hue_band(color, 28, 22, 4.3723, 1.1754)
        color = hue_band(color, 110, 60, -6.7912, 0.8993)
        color = hue_band(color, 210, 45, -3.0058, 1.0943)
        color = split_tone(color, (-0.2338, -0.1982, -0.2908), (-0.1016, -0.0275, -0.0710))
        color = look_saturation(look_contrast(color, 0.1846), 0.8248)
        color = hue_band(color, 356, 20, 0, 1.0324, 1.0304)
        return tuple(0.035 + 0.965 * value for value in color)
    raise ValueError("Unknown built-in look")


def write_cube(path, transform):
    size = 32
    samples = [value / (size - 1) for value in range(size)]
    with path.open("w", encoding="ascii", newline="\n") as lut:
        lut.write(f"LUT_3D_SIZE {size}\n")
        for blue in samples:
            for green in samples:
                for red in samples:
                    rgb = transform((red, green, blue))
                    lut.write("{:.8f} {:.8f} {:.8f}\n".format(*rgb))


def write_grade_cube(path, settings):
    user, look, intensity = settings
    external = read_cube(Path(look)) if look and look not in BUILTIN_LOOKS else None

    def transform(rgb):
        if look:
            styled = sample_cube(rgb, *external) if external else builtin_look(rgb, look)
            rgb = tuple(source + (target - source) * intensity for source, target in zip(rgb, styled))
        return tuple(unit(value) for value in grade_color(rgb, user))

    write_cube(path, transform)


HUE_CENTERS = dict(master=None, reds=0, yellows=60, greens=120, cyans=180, blues=240, magentas=300)
HUE_LIMITS = dict(hue=180, saturation=100, lightness=100)


def hue_saturation_settings(effect):
    if effect is None:
        return ()
    if not isinstance(effect, dict) or not isinstance(effect.get("on", True), bool):
        raise ValueError("Hue/Saturation must be an object with a valid enable setting")
    shifts = effect.get("shifts", {})
    if not isinstance(shifts, dict) or shifts.keys() - HUE_CENTERS.keys():
        raise ValueError("Choose a supported Hue/Saturation range")
    settings = []
    for name, shift in shifts.items():
        if not isinstance(shift, dict):
            raise ValueError("Hue/Saturation shifts must be objects")
        values = tuple(float(shift.get(key, 0)) for key in HUE_LIMITS)
        if not all(-limit <= value <= limit for value, limit in zip(values, HUE_LIMITS.values())):
            raise ValueError("Hue/Saturation shifts must be within their supported ranges")
        if any(values):
            hue, saturation, lightness = values
            settings.append((HUE_CENTERS[name], hue, saturation / 100, lightness / 100))
    return tuple(settings) if effect.get("on", True) else ()


def apply_hue_saturation(rgb, settings):
    hue, lightness, saturation = colorsys.rgb_to_hls(*rgb)
    position = hue * 360
    dh = ds = dl = 0
    for center, shift, sat, light in settings:
        weight = 1
        if center is not None:
            distance = abs((position - center + 180) % 360 - 180)
            weight = unit((45 - distance) / 30)
        dh += weight * shift
        ds += weight * sat
        dl += weight * light
    ds, dl = max(-1, min(1, ds)), max(-1, min(1, dl))
    saturation += ds * (saturation if ds < 0 else 1 - saturation)
    lightness += dl * (lightness if dl < 0 else 1 - lightness)
    return colorsys.hls_to_rgb((hue + dh / 360) % 1, unit(lightness), unit(saturation))


def levels_settings(effect):
    if effect is None:
        return None
    if not isinstance(effect, dict) or not isinstance(effect.get("on", True), bool):
        raise ValueError("Levels must be an object with a valid enable setting")
    black, white = float(effect.get("black", 0)), float(effect.get("white", 255))
    midtones = effect.get("midtones")
    gamma = 1 if midtones is None else float(midtones)
    if not (0 <= black <= white - 1 and white <= 255 and 0.01 <= gamma <= 9.99):
        raise ValueError("Levels need black and white points at least one step apart, and gamma from 0.01 to 9.99")
    if not effect.get("on", True) or (black == 0 and white == 255 and abs(gamma - 1) < 0.005):
        return None
    return black / 255, 255 / (white - black), 1 / gamma


def apply_color_adjustment(rgb, hue_saturation, levels):
    if hue_saturation:
        rgb = apply_hue_saturation(rgb, hue_saturation)
    if levels:
        black, scale, power = levels
        rgb = tuple(unit((channel - black) * scale) ** power for channel in rgb)
    return rgb


def green_screen_settings(effect):
    if effect is None:
        return None
    if not isinstance(effect, dict) or not all(isinstance(effect.get(key, False), bool) for key in ("on", "blue")):
        raise ValueError("Green screen needs valid enable and screen color settings")
    threshold, feather = float(effect.get("threshold", 40)), float(effect.get("feather", 10))
    if not all(0 <= value <= 100 for value in (threshold, feather)):
        raise ValueError("Green screen threshold and feather must be between 0% and 100%")
    return (effect.get("blue", False), threshold, feather) if effect.get("on", True) else None


def green_screen_filter(chain, blue, threshold, feather):
    # geq reads and writes RGB samples and multiplies an existing alpha channel.
    low = 255 * (0.32 * (1 - threshold / 100) + 0.02)
    width = 255 * (0.01 + feather / 100 * 0.3)
    screen = "b" if blue else "g"
    other = "g" if blue else "b"
    amount = f"{screen}(X,Y)-max(r(X,Y),{other}(X,Y))"
    alpha = f"st(0,clip(({amount}-{low:.9g})/{width:.9g},0,1));alpha(X,Y)*(1-ld(0)*ld(0)*(3-2*ld(0)))"
    cleaned = (f"st(0,max(0,{amount}));st(1,min(1,ld(0)/{low + width:.9g}));"
               f"{screen}(X,Y)-ld(0)*ld(1)*ld(1)*(3-2*ld(1))")
    channels = {c: f"{c}(X,Y)" for c in "rgb"}
    channels[screen] = cleaned
    rgba_equations_filter(chain, channels, alpha)


def mask_settings(effect):
    if effect is None:
        return None
    if not isinstance(effect, dict) or not all(isinstance(effect.get(key, False), bool)
                                               for key in ("on", "keepOutside")):
        raise ValueError("Mask needs valid enable and keep-outside settings")
    x, y, width, height, rotation, feather, corners = tuple(
        float(effect.get(key, default)) for key, default in
        (("x", 0.5), ("y", 0.5), ("width", 0.6), ("height", 0.6), ("rotation", 0),
         ("feather", 0), ("corners", 0)))
    if not (all(math.isfinite(value) for value in (x, y, rotation))
            and width > 0 and height > 0 and math.isfinite(width) and math.isfinite(height)
            and 0 <= feather <= 200 and 0 <= corners <= 100):
        raise ValueError("Mask needs finite placement, positive dimensions and valid corner and feather values")
    return (x, y, width, height, rotation, feather, corners, effect.get("keepOutside", False)) if effect.get("on", True) else None


def mask_filter(chain, canvas_width, canvas_height, x, y, width, height, rotation, feather, corners, outside):
    # Use canvas-height units so the angle and radius stay the same on non-square frames.
    aspect = canvas_width / canvas_height
    half_width, half_height = width * aspect / 2, height / 2
    radius = min(half_width, half_height) * corners / 100
    angle = math.radians(rotation % 360)
    cosine, sine = math.cos(angle), math.sin(angle)
    placed_x = f"((X+0.5)/W-0.5)*min({aspect:.9g},W/H)+{(0.5 - x) * aspect:.9g}"
    placed_y = f"((Y+0.5)/H-0.5)*min(1,{aspect:.9g}*H/W)+{0.5 - y:.9g}"
    local_x = f"abs(ld(0)*{cosine:.9g}+ld(1)*{sine:.9g})-{half_width - radius:.9g}"
    local_y = f"abs(ld(1)*{cosine:.9g}-ld(0)*{sine:.9g})-{half_height - radius:.9g}"
    edge = f"hypot(max(ld(2),0),max(ld(3),0))+min(max(ld(2),ld(3)),0)-{radius:.9g}"
    inside = edge if outside else f"-({edge})"
    if feather > 0:
        coverage = f"st(4,clip(({inside})/{feather / 1080:.9g},0,1));ld(4)*ld(4)*(3-2*ld(4))"
    else:
        coverage = f"clip(0.5+({inside})*{canvas_height},0,1)"
    alpha = f"st(0,{placed_x});st(1,{placed_y});st(2,{local_x});st(3,{local_y});alpha(X,Y)*({coverage})"
    rgba_equations_filter(chain, {c: f"{c}(X,Y)" for c in "rgb"}, alpha)


def rgba_equations_filter(chain, channels, alpha):
    effect = ET.SubElement(chain, "filter")
    properties(effect, mlt_service="avfilter.geq", **{"av." + c: expression for c, expression in channels.items()},
               **{"av.a": alpha, "av.i": "nearest"})


def require_rgba(chain):
    # The final composite normally asks for YUV. Request RGBA from the equation filters first.
    rgba = ET.SubElement(chain, "filter")
    properties(rgba, mlt_service="qtblend", compositing=3, background_color=0)


def drop_shadow_settings(effect):
    if effect is None:
        return None
    if not isinstance(effect, dict) or not isinstance(effect.get("on", True), bool):
        raise ValueError("Drop shadow needs a valid enable setting")
    opacity, blur, distance = (float(effect.get(key, default)) for key, default in
                               (("opacity", 0.6), ("blur", 14), ("distance", 5)))
    if not (0 <= opacity <= 1 and 0 <= blur <= 120 and 0 <= distance <= 120):
        raise ValueError("Drop shadow needs opacity from 0 to 1 and blur and distance from 0 to 120")
    color = effect.get("color", dict(r=0, g=0, b=0, a=1))
    solid_color(color)
    rgb = tuple(round(255 * float(color[key])) for key in "rgb")
    return (rgb, opacity, blur, distance) if effect.get("on", True) and opacity else None


def mask_shadow(effect):
    value = effect.get("shadow")
    amount = 0 if value is None else float(value)
    if not 0 <= amount <= 100:
        raise ValueError("Mask shadow must be from 0% to 100%")
    if not amount:
        return None
    intensity = amount / 100
    return (0, 0, 0), 0.8 * intensity, 12 + 48 * intensity, 4 + 14 * intensity


def shadow_filters(chain, canvas_height, settings):
    rgb, opacity, blur, _ = settings
    if blur:
        smooth = ET.SubElement(chain, "filter")
        properties(smooth, mlt_service="avfilter.gblur",
                   **{"av.sigma": blur * canvas_height / 2160, "av.steps": 3, "av.planes": 8})
    rgba_equations_filter(chain, dict(zip("rgb", map(str, rgb))), f"alpha(X,Y)*{opacity:.9g}")


FRAMING_MOTIONS = ("zoom", "xMove", "yMove")


def framing_settings(transform):
    values = transform or {}
    scale, x, y = (float(values.get(key, default)) for key, default in (("scale", 1), ("x", 0), ("y", 0)))
    if not all(math.isfinite(value) for value in (scale, x, y)) or not 0.05 <= scale <= 10:
        raise ValueError("Clip framing needs finite positions and a scale from 5% to 1,000%")
    animated = any(values.get(key) is not None for key in FRAMING_MOTIONS)
    return (scale, x, y) if animated or (scale, x, y) != (1, 0, 0) else None


def framing_motion(move, field):
    if not isinstance(move, dict) or move.get("mode") not in ("in", "out", "inOut"):
        raise ValueError("Choose a framing animation mode")
    points = [float(move[key]) for key in ("p1", "p2", "p3", "p4")]
    if any(not math.isfinite(value) or value < 0 for value in points) or points != sorted(points):
        raise ValueError("Animation times must be finite, nonnegative and in order")
    smooth = move.get("smooth", True)
    if not isinstance(smooth, bool):
        raise ValueError("Choose a valid easing setting")
    if field == "zoom":
        start = 1 if move.get("from") is None else float(move["from"])
        if not 0.05 <= start <= 10:
            raise ValueError("Zoom needs a starting scale from 5% to 1,000%")
    else:
        start = float(move["from"])
        if not math.isfinite(start):
            raise ValueError("An axis move needs a finite starting position")
    return dict(mode=move["mode"], start=start, points=points, smooth=smooth)


def fit_framing(clip, removed=0):
    transform = clip.get("transform")
    if not transform:
        return
    fitted = dict(transform)
    for key in FRAMING_MOTIONS:
        if transform.get(key) is not None:
            move = dict(transform[key])
            for point in ("p1", "p2", "p3", "p4"):
                move[point] = min(max(0, float(move[point]) - removed), clip["duration"])
            fitted[key] = move
    clip["transform"] = fitted


def playback_rate(value):
    rate = Fraction(1) if value is None else Fraction(str(value))
    if not Fraction(1, 20) <= rate <= 100:
        raise ValueError("Clip speed must be between 5% and 10,000%")
    return rate


class SpeedRamp:
    fields = ("inFrom", "inTo", "outFrom", "outTo")

    def __init__(self, effect, middle):
        if not isinstance(effect, dict):
            raise ValueError("Speed ramp must be an object")
        self.marks = tuple(float(effect[key]) for key in self.fields)
        if any(not math.isfinite(value) for value in self.marks) or list(self.marks) != sorted(self.marks):
            raise ValueError("Speed ramp points must be finite and in order")
        self.start = float(playback_rate(effect["startSpeed"]))
        self.middle = float(middle)
        self.end = float(playback_rate(effect["endSpeed"]))

    @staticmethod
    def blend(first, second, progress):
        eased = progress * progress * (3 - 2 * progress)
        return first * (second / first) ** eased

    def speed_at(self, seconds):
        in_start, in_end, out_start, out_end = self.marks
        if seconds < in_end:
            if seconds <= in_start:
                return self.start
            return self.blend(self.start, self.middle, (seconds - in_start) / (in_end - in_start))
        if seconds > out_start:
            if seconds >= out_end:
                return self.end
            return self.blend(self.middle, self.end, (seconds - out_start) / (out_end - out_start))
        return self.middle

    def timeline_piece(self, first, last):
        length = last - first
        low = self.speed_at(first + length * 1e-10)
        high = self.speed_at(last - length * 1e-10)
        middle = self.speed_at((first + last) / 2)
        if abs(low - high) < 1e-12 and abs(low - middle) < 1e-12:
            return length / low
        step = length / 24
        total = 1 / low + 1 / high
        total += sum((4 if index % 2 else 2) / self.speed_at(first + index * step)
                     for index in range(1, 24))
        return total * step / 3

    def span(self, first, last):
        if last < first:
            return -self.span(last, first)
        stops = [first, *(point for point in self.marks if first < point < last), last]
        return sum(self.timeline_piece(a, b) for a, b in zip(stops, stops[1:]) if a < b)

    def source(self, first, elapsed):
        if not elapsed:
            return first
        forward = elapsed > 0
        left = abs(elapsed)
        stops = (self.marks if forward else reversed(self.marks))
        for last in stops:
            if (forward and last <= first) or (not forward and last >= first):
                continue
            duration = abs(self.span(first, last))
            if left < duration:
                low, high = 0, 1
                for _ in range(34):
                    fraction = (low + high) / 2
                    position = first + (last - first) * fraction
                    if abs(self.span(first, position)) < left:
                        low = fraction
                    else:
                        high = fraction
                return first + (last - first) * (low + high) / 2
            left -= duration
            first = last
        return first + math.copysign(left, elapsed) * self.speed_at(first + math.copysign(1e-9, elapsed))


def clip_ramp(clip, speed):
    effect = clip.get("ramp")
    return SpeedRamp(effect, speed) if effect is not None and plays_source(clip) else None


def clip_source_after(clip, elapsed, speed=None):
    speed = playback_rate(clip.get("speed")) if speed is None else speed
    source = Fraction(str(clip["sourceStart"]))
    ramp = clip_ramp(clip, speed)
    return Fraction(str(ramp.source(float(source), float(elapsed)))) if ramp else source + elapsed * speed


def validate_clip(clip, kind):
    if clip["kind"] != kind and not (kind == "video" and clip["kind"] in ("solid", "image", "text")):
        raise ValueError(f"Unsupported clip kind on {kind} track: {clip['kind']}")
    voice = voice_isolation_settings(clip.get("voiceIsolation"))
    if voice and kind != "audio":
        raise ValueError("Voice isolation can only be applied to an audio clip")
    transition = clip.get("transitionIn")
    if transition is not None:
        valid = (kind == "video" and isinstance(transition, dict) and transition.get("kind") in ("dipToBlack", "dissolve", "wipe"))
        if not valid:
            raise ValueError(f"Clip {clip['id']} uses an unsupported transition")
        duration = float(transition["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Transition duration must be finite and positive")
    if clip.get("freeze") and clip["kind"] != "video":
        raise ValueError(f"Only video clips can freeze a source frame: {clip['id']}")
    rate = playback_rate(clip.get("speed"))
    if (rate != 1 or clip.get("reversed") or clip.get("reversedFrom")) and not plays_source(clip):
        raise ValueError(f"Clip {clip['id']} does not play through a source")
    if kind != "audio" and clip.get("gainDB") not in (None, 0):
        raise ValueError(f"Clip {clip['id']} uses unsupported feature: gainDB")
    return rate


def read_room(room):
    with room.open(encoding="utf-8-sig") as document:
        return json.load(document)


def transition_neighbors(project, fps):
    tracks = {}
    for clip in project["clips"]:
        if clip["kind"] != "audio":
            tracks.setdefault(clip["trackID"].lower(), []).append(clip)
    neighbors = {}
    for clips in tracks.values():
        clips.sort(key=lambda clip: clip["start"])
        for previous, current in zip(clips, clips[1:]):
            end = Fraction(str(previous["start"])) + Fraction(str(previous["duration"]))
            start = Fraction(str(current["start"]))
            if abs(end - start) <= 1 / (2 * fps) and frame(end, fps) == frame(start, fps):
                neighbors[current["id"]] = previous
    return neighbors


def clip_frames(clip, fps):
    start = Fraction(str(clip["start"]))
    return frame(start, fps), frame(start + Fraction(str(clip["duration"])), fps)


def media_handles(clip, length, assets, fps):
    if not plays_source(clip):
        return math.inf, math.inf
    asset = assets.get((clip.get("assetID") or "").lower())
    if asset is None:
        return 0, 0
    speed = playback_rate(clip.get("speed"))
    ramp = clip_ramp(clip, speed)
    if ramp:
        initial = float(clip["sourceStart"])
        end = ramp.source(initial, float(length / fps))
        return (frame(max(0, ramp.span(0, initial)), fps),
                frame(max(0, ramp.span(end, float(asset["duration"]))), fps))
    head = frame(Fraction(str(clip["sourceStart"])) / speed, fps)
    available = frame(Fraction(str(asset["duration"])) / speed, fps)
    return head, max(0, available - head - length)


def transition_layout(project, neighbors, assets, fps):
    layout = {}
    if not any(isinstance(clip.get("transitionIn"), dict) for clip in project["clips"]):
        return layout
    audio = {}
    for clip in project["clips"]:
        if clip["kind"] == "audio" and clip.get("linkID") and not clip.get("reversed"):
            audio.setdefault(clip["linkID"].lower(), {})[clip["trackID"].lower()] = clip

    def plan(clip):
        return layout.setdefault(clip["id"], dict(lead=0, tail=0, fades=[]))

    for incoming in project["clips"]:
        transition = incoming.get("transitionIn")
        outgoing = neighbors.get(incoming["id"])
        if not outgoing or not isinstance(transition, dict):
            continue
        kind, seconds = transition.get("kind"), float(transition["duration"])
        if not math.isfinite(seconds) or seconds <= 0:
            continue
        out_start, cut = clip_frames(outgoing, fps)
        _, in_end = clip_frames(incoming, fps)
        out_length, in_length = cut - out_start, in_end - cut
        lead = tail = 0
        if kind == "dipToBlack":
            half = min(seconds * float(fps) / 2, out_length, in_length)
            if half < 0.5:
                continue
            first, last = cut - half, cut + half
            plan(outgoing)["fades"].append((False, first, cut, False))
            plan(incoming)["fades"].append((True, cut, last, False))
        elif kind in ("dissolve", "wipe"):
            want = frame(min(seconds, float(min(out_length, in_length) / fps)), fps)
            head, _ = media_handles(incoming, in_length, assets, fps)
            _, end_room = media_handles(outgoing, out_length, assets, fps)
            if want <= 0 or max(head, end_room) < 1:
                continue
            if head >= want or (end_room < want and head >= end_room):
                lead = min(want, head)
                plan(incoming)["lead"] = lead
            else:
                tail = min(want, end_room)
                plan(outgoing)["tail"] = tail
            first, last = cut - lead, cut + tail
            if kind == "wipe":
                plan(incoming)["wipe"] = (first, last)
            else:
                plan(incoming)["fades"].append((True, first, last, False))
        else:
            continue

        if outgoing["kind"] != "video" or incoming["kind"] != "video":
            continue
        outgoing_audio = audio.get((outgoing.get("linkID") or "").lower(), {})
        incoming_audio = audio.get((incoming.get("linkID") or "").lower(), {})
        for track in outgoing_audio.keys() & incoming_audio.keys():
            before, after = outgoing_audio[track], incoming_audio[track]
            before_start, before_end = clip_frames(before, fps)
            after_start, after_end = clip_frames(after, fps)
            if before_end != cut or after_start != cut:
                continue
            outgoing_plan, incoming_plan = plan(before), plan(after)
            if kind != "dipToBlack":
                head, _ = media_handles(after, after_end - cut, assets, fps)
                _, end_room = media_handles(before, cut - before_start, assets, fps)
                outgoing_plan["tail"] = min(tail, end_room)
                incoming_plan["lead"] = min(lead, head)
                out_end, in_start = cut + outgoing_plan["tail"], cut - incoming_plan["lead"]
            else:
                out_end, in_start = cut, cut
            out_begin, in_end = max(first, before_start), min(last, after_end)
            power = kind != "dipToBlack"
            if out_begin < out_end:
                outgoing_plan["fades"].append((False, out_begin, out_end, power))
            if in_start < in_end:
                incoming_plan["fades"].append((True, in_start, in_end, power))
    return layout


CAPTION_COLORS = {
    "textColor": dict(r=1, g=1, b=1, a=1),
    "highlightColor": dict(r=1, g=0.84, b=0.25, a=1),
    "outlineColor": dict(r=0, g=0, b=0, a=1),
}


def transcript_data(value):
    if not isinstance(value, dict) or not isinstance(value.get("words"), list):
        raise ValueError("A transcript must contain a list of timed words")
    language = value.get("language", "und")
    if not isinstance(language, str):
        raise ValueError("The transcript language must be text")
    words = []
    for item in value["words"]:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            raise ValueError("Each transcript word needs text and source times")
        start, end = (float(item[key]) for key in ("start", "end"))
        if not (0 <= start < end and math.isfinite(end)):
            raise ValueError("Transcript word times must be finite and in source order")
        if any(ord(char) < 32 and char not in "\t\r\n" for char in item["text"]):
            raise ValueError("Transcript words must not contain control characters")
        text = item["text"].strip()
        if text:
            words.append(dict(start=start, end=end, text=text))
    return dict(language=language, words=sorted(words, key=lambda item: item["start"]))


def caption_style(raw):
    if not isinstance(raw, dict):
        raise ValueError("Caption style must be an object")
    style = dict(size=float(raw.get("size", 64)), y=float(raw.get("y", 0.78)),
                 highlight=raw.get("highlight", True), outline=raw.get("outline", True))
    if not (28 <= style["size"] <= 140 and 0 <= style["y"] <= 1
            and all(isinstance(style[key], bool) for key in ("highlight", "outline"))):
        raise ValueError("Caption size, placement, or visibility options are invalid")
    for key, default in CAPTION_COLORS.items():
        color = raw.get(key, default)
        solid_color(color)
        style[key] = color
    return style


def fixed_caption_words(clip, words, fixes):
    source_start, timeline_start, length = (float(clip[key]) for key in ("sourceStart", "start", "duration"))
    speed = playback_rate(clip.get("speed"))
    ramp = clip_ramp(clip, speed)
    source_end = float(clip_source_after(clip, Fraction(str(clip["duration"])), speed))
    edits = sorted((float(fix["start"]), index, fix) for index, fix in enumerate(fixes))
    entries = []
    previous = None

    def timeline_time(source):
        offset = ramp.span(source_start, source) if ramp else (source - source_start) / float(speed)
        return timeline_start + min(length, max(0, offset))

    for word in words:
        a, b = word["start"], word["end"]
        if not source_start <= (a + b) / 2 < source_end:
            continue
        index = bisect_left(edits, (a - 0.0005,))
        fix = edits[index][2] if index < len(edits) and abs(edits[index][0] - a) < 0.0005 else {}
        start, end = timeline_time(a), timeline_time(b)
        if fix.get("merged"):
            if entries and entries[-1]["covers"][-1] == previous:
                entries[-1]["end"] = max(entries[-1]["end"], end)
                entries[-1]["covers"].append(a)
        else:
            text = fix.get("text", word["text"])
            if isinstance(text, str) and text.strip() and end > start:
                entries.append(dict(text=text, source=a, covers=[a], start=start, end=end))
        previous = a

    for entry in entries:
        parts = entry["text"].split()
        weights = [len(part) + 1 for part in parts]
        seconds = (entry["end"] - entry["start"]) / sum(weights)
        at = entry["start"]
        for part, weight in zip(parts, weights):
            end = at + seconds * weight
            yield dict(text=part, source=entry["source"], covers=entry["covers"], start=at, end=end)
            at = end


def caption_phrases(run):
    ends = []
    size = -1
    for word in run:
        size += 1 + len(word["text"])
        ends.append(size)
    count = min(len(run), max(1, math.ceil(size / 26), math.ceil((run[-1]["end"] - run[0]["start"]) / 2.6)))
    first = 0
    for part in range(1, count):
        target = size * part / count
        candidates = [index for index in range(first, len(run) - (count - part))
                      if run[index]["source"] != run[index + 1]["source"]]
        if not candidates:
            break
        edge = min(candidates, key=lambda index: abs(ends[index] - target)
                   - (6 if run[index]["text"].endswith(",") else 0)) + 1
        yield run[first:edge]
        first = edge
    yield run[first:]


def caption_fixes(project):
    raw_fixes = project.get("captionFixes") or {}
    if isinstance(raw_fixes, list):
        raw_fixes = dict(zip(raw_fixes[::2], raw_fixes[1::2]))
    return {key.lower(): value for key, value in raw_fixes.items()}


def set_caption_fixes(project, fixes):
    if isinstance(project.get("captionFixes"), dict):
        project["captionFixes"] = fixes
    else:
        project["captionFixes"] = [item for pair in fixes.items() for item in pair]


def caption_blocks(project, assets):
    fixes = caption_fixes(project)
    scripts = {}
    blocks = []
    for clip in project["clips"]:
        if (clip["kind"] != "audio" or not clip.get("captioned") or not plays_source(clip)
                or clip.get("reversed") or clip.get("reversedFrom")):
            continue
        asset_id = (clip.get("assetID") or "").lower()
        asset = assets.get(asset_id)
        if asset is None or asset.get("transcript") is None:
            continue
        if asset_id not in scripts:
            scripts[asset_id] = transcript_data(asset["transcript"])["words"]
        runs = []
        for word in fixed_caption_words(clip, scripts[asset_id], fixes.get(asset_id, [])):
            previous = runs[-1][-1] if runs else None
            if previous and word["start"] - previous["end"] < 0.5 and not previous["text"].endswith((".", "?", "!")):
                runs[-1].append(word)
            else:
                runs.append([word])
        phrases = [phrase for run in runs for phrase in caption_phrases(run)]
        clip_end = float(clip["start"]) + float(clip["duration"])
        starts = [phrase[0]["start"] for phrase in phrases] + [clip_end]
        for index, words in enumerate(phrases):
            start, spoken_end = starts[index], words[-1]["end"]
            end = max(spoken_end, min(starts[index + 1], clip_end, max(spoken_end + 0.25, start + 0.6)))
            identifier = f"{clip['id']}@{int(words[0]['source'] * 1000)}"
            blocks.append(dict(id=identifier, assetID=asset_id, start=start, end=end, words=words))
    blocks.sort(key=lambda block: block["start"])
    for block, following in zip(blocks, blocks[1:]):
        block["end"] = min(block["end"], following["start"])
    return blocks


def caption_segments(blocks, track, fps):
    style = caption_style(track.get("style") or {})
    segments = []
    for block in blocks:
        words = block["words"]
        texts = [word["text"] for word in words]
        if style["highlight"]:
            starts = [word["start"] for word in words] + [block["end"]]
            intervals = [(start, stop, index) for index, (start, stop) in enumerate(zip(starts, starts[1:]))]
        else:
            intervals = [(block["start"], block["end"], None)]
        for start, stop, lit in intervals:
            start, stop = frame(start, fps), frame(min(stop, block["end"]), fps)
            if start < stop:
                segments.append(dict(start=start, end=stop, caption=dict(texts=texts, lit=lit, style=style)))
    return segments


def waveform_key(clip, path, asset_duration):
    media = path.stat()
    recipe = [path.as_posix(), media.st_size, media.st_mtime_ns, asset_duration]
    recipe.extend(clip.get(key) for key in ("sourceStart", "duration", "speed", "ramp", "reversed"))
    return sha256(json.dumps(recipe, sort_keys=True).encode("utf-8")).hexdigest()


def clip_waveform(clip, media, asset_duration, ffmpeg):
    duration = float(clip["duration"])
    speed = playback_rate(clip.get("speed"))
    ramp = clip_ramp(clip, speed)
    start = float(clip["sourceStart"])
    buckets = min(384, max(1, math.ceil(duration * 45)))
    positions = (duration * index / buckets for index in range(buckets + 1))
    bounds = [ramp.source(start, offset) if ramp else start + offset * float(speed) for offset in positions]
    backwards = bool(clip.get("reversed"))
    if backwards:
        bounds = [asset_duration - bound for bound in reversed(bounds)]
    rate = 48000
    first = max(0, round(bounds[0] * rate))
    stops = [max(first, round(time * rate)) for time in bounds[1:]]
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-ss", str(first / rate),
               "-i", str(media), "-map", "0:a:0", "-ac", "2", "-ar", str(rate),
               "-t", str(max(1, stops[-1] - first) / rate), "-f", "s16le", "pipe:1"]
    peaks = []
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as decoding:
        cursor = first
        for stop in stops:
            pending = stop - cursor
            peak = 0
            while pending > 0:
                chunk = decoding.stdout.read(min(pending, 8192) * 4)
                if not chunk:
                    break
                samples = array("h", chunk)
                if sys.byteorder == "big":
                    samples.byteswap()
                peak = max(peak, max(abs(value) for value in samples))
                pending -= len(samples) // 2
            peaks.append(round(peak * 255 / 32768))
            cursor = stop
        while decoding.stdout.read(8192):
            pass
    if decoding.returncode:
        return []
    return peaks[::-1] if backwards else peaks


def read_waveforms(room, selected, ffmpeg):
    project = read_room(room)["project"]
    assets = {asset["id"].lower(): asset for asset in project["assets"]}
    wanted = {identifier.lower() for identifier in selected}
    ffmpeg = find_tool(ffmpeg)
    waveforms = {}
    for clip in project["clips"]:
        if clip["kind"] != "audio" or (wanted and clip["id"].lower() not in wanted):
            continue
        asset = assets.get((clip.get("assetID") or "").lower())
        if asset is None:
            continue
        media = media_location(asset, room.parent)
        if media is None:
            continue
        try:
            key = waveform_key(clip, media, asset["duration"])
        except OSError:
            continue
        if key not in waveforms:
            waveforms[key] = clip_waveform(clip, media, float(asset["duration"]), ffmpeg)
    return waveforms


def beat_onset_envelopes(media, start, duration, ffmpeg):
    rate, size = 11025, 512
    hop = size // 2
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-ss", str(start),
               "-i", str(media), "-map", "0:a:0", "-ac", "1", "-ar", str(rate),
               "-t", str(duration), "-f", "f32le", "pipe:1"]
    window = [0.5 - 0.5 * math.cos(math.tau * i / size) for i in range(size)]
    bits = size.bit_length() - 1
    indices = [int(f"{i:0{bits}b}"[::-1], 2) for i in range(size)]
    stages = []
    for power in range(1, bits + 1):
        width = 1 << power
        phases = [-math.tau * i / width for i in range(width // 2)]
        stages.append((width, [complex(math.cos(angle), math.sin(angle)) for angle in phases]))

    previous = [0.0] * (size // 2)
    flux, bass = [], []
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as decoding:
        first = decoding.stdout.read(hop * 4)
        while len(first) == hop * 4:
            second = decoding.stdout.read(hop * 4)
            if len(second) != hop * 4:
                break
            samples = array("f", first + second)
            if sys.byteorder == "big":
                samples.byteswap()
            spectrum = [samples[i] * window[i] for i in indices]
            for width, roots in stages:
                half = width // 2
                for base in range(0, size, width):
                    for index, root in enumerate(roots, base):
                        even = spectrum[index]
                        odd = spectrum[index + half] * root
                        spectrum[index], spectrum[index + half] = even + odd, even - odd
            total, low = 0.0, 0.0
            for index in range(1, len(previous)):
                magnitude = math.log1p(abs(spectrum[index]) * 20 / size)
                change = max(0.0, magnitude - previous[index])
                total += change
                if index * rate < 150 * size:
                    low += change
                previous[index] = magnitude
            flux.append(total)
            bass.append(low)
            first = second
        if decoding.wait():
            raise ValueError("Could not decode the selected music clip")
    return flux, bass, rate / hop


def local_onsets(envelope, radius):
    prefix = [0.0]
    for value in envelope:
        prefix.append(prefix[-1] + value)
    result = []
    for index, value in enumerate(envelope):
        left, right = max(0, index - radius), min(len(envelope), index + radius + 1)
        result.append(max(0.0, value - (prefix[right] - prefix[left]) / (right - left)))
    return result


def detect_music_beats(media, start, duration, ffmpeg):
    if duration < 6:
        raise ValueError("Select a music clip with at least six seconds of source audio")
    flux, bass, analysis_rate = beat_onset_envelopes(media, start, duration, ffmpeg)
    if len(flux) < 5.8 * analysis_rate or max(flux, default=0) < 0.015:
        raise ValueError("No steady beat was found in the selected music")
    radius = max(1, int(analysis_rate / 4))
    onsets, low = local_onsets(flux, radius), local_onsets(bass, radius)
    power = sum(value * value for value in onsets)
    if power <= 1e-8:
        raise ValueError("No steady beat was found in the selected music")

    # Search the same range and tempo preference as the macOS music analyzer.
    first_lag, last_lag = int(60 * analysis_rate / 180), math.ceil(60 * analysis_rate / 70)
    scores = {}
    for lag in range(first_lag - 1, last_lag + 2):
        correlation = sum(a * b for a, b in zip(onsets, onsets[lag:])) / power
        scores[lag] = correlation * math.exp(-0.5 * (math.log2(analysis_rate / (2 * lag)) / 0.9) ** 2)
    lag = max(range(first_lag, last_lag + 1), key=scores.__getitem__)
    if scores[lag] < 0.16:
        raise ValueError("No steady beat was found in the selected music")
    lower, middle, upper = (scores[lag + shift] for shift in (-1, 0, 1))
    curvature = lower - 2 * middle + upper
    period = lag + max(-0.5, min(0.5, (lower - upper) / (2 * curvature))) if curvature < 0 else float(lag)

    flux_peak, bass_peak = max(onsets), max(low)
    bass_scale = max(bass_peak, flux_peak * 0.04)
    pulse = [value / flux_peak + bottom / bass_scale for value, bottom in zip(onsets, low)]
    phase_bins = [0.0] * math.ceil(period * 2)
    for i, value in enumerate(pulse):
        phase_bins[min(len(phase_bins) - 1, int((i % period) * 2))] += value
    phase = max(range(len(phase_bins)), key=lambda i: (phase_bins[i] + 0.5 * (
        phase_bins[i - 1] + phase_bins[(i + 1) % len(phase_bins)]))) / 2

    # Track nearby attacks individually so edits also follow recordings with small tempo changes.
    tracked = []
    predicted = phase
    search = max(1, math.ceil(period * 0.10))
    threshold = max(pulse) * 0.08
    while predicted < len(pulse):
        expected = round(predicted)
        candidates = range(max(0, expected - search), min(len(pulse), expected + search + 1))
        strongest = max(candidates, key=pulse.__getitem__)
        hit = pulse[strongest] >= threshold
        tracked.append((float(strongest) if hit else predicted, hit))
        predicted += period + ((strongest - predicted) * 0.45 if hit else 0)
    hits = [index for index, (_, hit) in enumerate(tracked) if hit]
    if len(hits) < 5 or len(hits) * 2 < hits[-1] - hits[0] + 1:
        raise ValueError("No steady beat was found in the selected music")
    grid = [point for point, _ in tracked[hits[0]:hits[-1] + 1]]

    def bar_strength(phase):
        accents = [low[round(point)] / bass_scale + 0.25 * onsets[round(point)] / flux_peak
                   for point in grid[phase::4]]
        return sum(accents) / len(accents)

    bar = max(range(4), key=bar_strength)
    tempo = 60 * analysis_rate * (len(grid) - 1) / (grid[-1] - grid[0])
    # An onset lies near the center of the window, one hop after its first sample.
    return tempo, [(start + (point + 1) / analysis_rate, i % 4 == bar) for i, point in enumerate(grid)]


def timeline_beats(room, project, selected_clip, fps, ffmpeg):
    reference = next((clip for clip in project["clips"] if clip["id"].lower() == selected_clip.lower()), None)
    if reference is None or reference["kind"] != "audio":
        raise ValueError("Select the music clip on an audio track")
    asset = next((item for item in project["assets"]
                  if item["id"].lower() == (reference.get("assetID") or "").lower()), None)
    media = media_location(asset, room.parent) if asset is not None else None
    if media is None:
        raise ValueError("Locate the music file before detecting beats")

    speed = playback_rate(reference.get("speed"))
    ramp = clip_ramp(reference, speed)
    source_start = float(reference["sourceStart"])
    duration = Fraction(str(reference["duration"]))
    source_end = float(clip_source_after(reference, duration, speed))
    backwards = bool(reference.get("reversed"))
    asset_duration = float(asset["duration"])
    first, last = (asset_duration - source_end, asset_duration - source_start) if backwards else (
        source_start, source_end)
    tempo, beats = detect_music_beats(media, max(0.0, first), min(asset_duration, last) - max(0.0, first), ffmpeg)
    start_frame, end_frame = clip_frames(reference, fps)
    timeline_start = float(reference["start"])
    points = {}
    for source, bar in beats:
        position = asset_duration - source if backwards else source
        offset = ramp.span(source_start, position) if ramp else (position - source_start) / float(speed)
        beat_frame = frame(timeline_start + offset, fps)
        if start_frame <= beat_frame < end_frame:
            points[beat_frame] = points.get(beat_frame, False) or bar
    if not points:
        raise ValueError("No detected beats fall within the selected clip")
    return reference, tempo, dict(sorted(points.items()))


def load_timeline(room, saved=None):
    if saved is None:
        saved = read_room(room)
    if saved["version"] != 1:
        raise ValueError(f"Unsupported .room version: {saved['version']}")
    project = saved["project"]
    hdr = project.get("hdr", False)
    if hdr is None:
        hdr = False
    if not isinstance(hdr, bool):
        raise ValueError("Choose a valid sequence color mode")
    captions = project.get("captions")
    if captions is not None and (not isinstance(captions, dict) or not isinstance(captions.get("hidden", False), bool)):
        raise ValueError("Caption track must have a valid visibility setting")
    fps = Fraction(str(project["fps"])).limit_denominator(1001)
    width, height = project["width"], project["height"]
    if fps <= 0 or any(type(size) is not int or size <= 0 or size % 2 for size in (width, height)):
        raise ValueError("Expected a positive frame rate and even, positive dimensions")
    assets = {asset["id"].lower(): asset for asset in project["assets"]}
    library = {}
    for asset_id, asset in assets.items():
        location = media_location(asset, room.parent)
        library[asset_id] = dict(id=asset["id"], name=asset["name"], kind=asset["kind"],
                                 path=location.as_posix() if location is not None else asset["path"],
                                 offline=location is None, firstFrame=None, duration=asset.get("duration", 0),
                                 sourceStamp=media_view_stamp(location))
    offline_clips = []
    tracks = {}
    display_tracks = {}
    solo = any(track.get("solo") for track in project["audioTracks"])
    for kind, entries in (("audio", project["audioTracks"]), ("video", project["videoTracks"])):
        for number, track in enumerate(entries, 1):
            if kind == "audio":
                enabled = not track.get("muted") and (not solo or track.get("solo"))
            else:
                enabled = not track.get("hidden")
            track_id = track["id"].lower()
            tracks[track_id] = (kind, number, enabled, track, [])
            display_tracks[track_id] = dict(id=track["id"], kind=kind, number=number, enabled=bool(enabled),
                                            removable=len(entries) > 1 and not track.get("locked"),
                                            locked=bool(track.get("locked")), hidden=bool(track.get("hidden")),
                                            muted=bool(track.get("muted")), solo=bool(track.get("solo")),
                                            gainDB=track.get("gainDB", 0), clips=[],
                                            duckUnder=track.get("duckUnder"), duckDB=track.get("duckDB", -12))

    neighbors = transition_neighbors(project, fps)
    transitions = transition_layout(project, neighbors, assets, fps)
    length = 0
    for clip in project["clips"]:
        track_id = clip["trackID"].lower()
        kind, _, enabled, track, entries = tracks[track_id]
        start_time = Fraction(str(clip["start"]))
        start = frame(start_time, fps)
        clip_duration = Fraction(str(clip["duration"]))
        if clip_duration <= 0:
            raise ValueError(f"Clip {clip['id']} must have a positive duration")
        end = frame(start_time + clip_duration, fps)
        length = max(length, end)
        asset_id = (clip.get("assetID") or "").lower()
        asset = assets.get(asset_id)
        media = library.get(asset_id)
        if media is not None:
            if media["firstFrame"] is None or start < media["firstFrame"]:
                media["firstFrame"] = start
            shown = dict(name=media["name"], path=media["path"], offline=media["offline"])
        else:
            name = "Solid" if clip["kind"] == "solid" else (clip.get("text") or {}).get("string", clip["kind"])
            shown = dict(name=name, path="", offline=False)
        shown.update(id=clip["id"], kind=clip["kind"], start=start, end=end, duration=clip["duration"],
                     gainDB=clip.get("gainDB", 0), linked=bool(clip.get("linkID")), linkID=clip.get("linkID"),
                     freeze=bool(clip.get("freeze")), speed=clip.get("speed") or 1,
                     ramp=clip.get("ramp") if plays_source(clip) else None,
                     reversed=bool(clip.get("reversed") or clip.get("reversedFrom")),
                     fadeIn=clip.get("fadeIn", 0), fadeOut=clip.get("fadeOut", 0),
                     fadeInCurve=clip.get("fadeInCurve") or "linear",
                     fadeOutCurve=clip.get("fadeOutCurve") or "linear")
        if clip["kind"] == "video" and asset is not None:
            source_override = asset.get("sourceColorMode", "auto")
            if source_override not in SOURCE_COLOR_MODES:
                raise ValueError("Choose a valid source color profile")
            shown["sourceColorMode"] = source_override
        if plays_source(clip):
            shown["sourceStart"] = clip["sourceStart"]
            shown["sourceEnd"] = float(clip["sourceStart"]) + float(clip["duration"]) * float(shown["speed"])
        if clip["kind"] in ("video", "image", "solid"):
            shown["framing"] = clip.get("transform")
        if clip["kind"] == "text":
            shown["textStyle"] = clip.get("text")
        elif clip["kind"] == "video":
            matched = sequence_for_asset(asset)
            if matched is not None:
                shown["canMatchSequence"] = (matched[:2] != (width, height) or abs(float(matched[2] - fps)) >= 0.001)
        voice = voice_isolation_settings(clip.get("voiceIsolation")) if kind == "audio" else {}
        stem = None
        if kind == "audio" and media is not None and not media["offline"]:
            if asset.get("voiceStem") is not None:
                stem = voice_stem_location(asset, room.parent, Path(media["path"]))
            shown.update(voiceIsolation=voice, voiceIsolationReady=stem is not None)
            try:
                shown["waveformKey"] = waveform_key(clip, Path(media["path"]), asset["duration"])
            except OSError:
                pass
        if kind == "video":
            shown["grade"] = clip.get("grade")
            shown["hueSaturation"] = clip.get("hueSaturation")
            shown["levels"] = clip.get("levels")
            shown["greenScreen"] = clip.get("greenScreen")
            shown["mask"] = clip.get("mask")
            shown["dropShadow"] = clip.get("dropShadow")
            shown["transition"] = clip.get("transitionIn")
            shown["canTransition"] = clip["id"] in neighbors
        display_tracks[track_id]["clips"].append(shown)
        if not enabled or start == end:
            continue
        speed = validate_clip(clip, kind)
        ramp = clip_ramp(clip, speed)
        grade = grade_settings(clip.get("grade"), room.parent)
        adjustment = None
        if clip["kind"] in ("video", "image"):
            hue_saturation = hue_saturation_settings(clip.get("hueSaturation"))
            levels = levels_settings(clip.get("levels"))
            if hue_saturation or levels:
                adjustment = (hue_saturation, levels)
        if grade and kind != "video":
            raise ValueError(f"Clip {clip['id']} cannot use a color grade")
        supports_alpha_effects = clip["kind"] in ("video", "image", "solid")
        green_screen = green_screen_settings(clip.get("greenScreen")) if supports_alpha_effects else None
        mask = mask_settings(clip.get("mask")) if supports_alpha_effects else None
        shadow = drop_shadow_settings(clip.get("dropShadow")) if supports_alpha_effects else None
        if mask:
            shadow = mask_shadow(clip["mask"]) or shadow
        transform = clip.get("transform") or {}
        framing = framing_settings(transform)
        motions = {key: framing_motion(transform[key], key)
                   for key in FRAMING_MOTIONS if transform.get(key) is not None}
        if framing and clip["kind"] not in ("video", "image", "solid"):
            raise ValueError(f"Clip {clip['id']} cannot use clip framing")
        solid, still, title = (clip["kind"] == kind for kind in ("solid", "image", "text"))
        if not (solid or title) and asset is None:
            raise ValueError(f"Clip {clip['id']} references a missing asset")
        if still and asset["kind"] != "image":
            raise ValueError(f"Image clip {clip['id']} does not reference an image")
        source, source_limit, frozen_frame = 0, None, None
        if not (solid or still or title):
            source_time = Fraction(str(clip["sourceStart"]))
            asset_duration = Fraction(str(asset["duration"]))
            source = 0 if ramp else frame(source_time / speed, fps)
            available = max(1, frame(asset_duration / speed, fps))
            tolerance = Fraction(1, 1_000_000)
            if speed != 1:
                tolerance += speed / (2 * fps)
            if shown["freeze"]:
                if source_time > asset_duration:
                    raise ValueError(f"Freeze clip {clip['id']} is past its source")
                frozen_frame, source = min(source, available - 1), 0
            elif ramp:
                reach = ramp.source(float(source_time), float(clip_duration))
                shown["sourceEnd"] = reach
                tolerance = 1e-6 + ramp.speed_at(reach) / (2 * float(fps))
                if source_time < 0 or source_time >= asset_duration or reach > float(asset_duration) + tolerance:
                    raise ValueError(f"Clip {clip['id']} extends past its ramped source")
            elif source + end - start > available:
                # Timeline boundaries and source times snap independently when changing frame rate.
                # Retain the intended edit and fill a single rounded tail frame when necessary.
                within_source = source_time + speed * clip_duration <= asset_duration + tolerance
                if source + end - start != available + 1 or not within_source:
                    raise ValueError(f"Clip {clip['id']} extends past its source")
                source_limit = available
        transition_plan = transitions.get(clip["id"], {})
        lead, tail = transition_plan.get("lead", 0), transition_plan.get("tail", 0)
        render_start, render_end = start - lead, end + tail
        if shown["offline"]:
            offline_clips.append(dict(name=shown["name"], kind=kind, start=render_start, end=render_end))
        else:
            render_source = source - lead if plays_source(clip) and not ramp else source
            render_length = render_end - render_start
            entry = dict(id=clip["id"], start=render_start, end=render_end, source=render_source, path=shown["path"])
            if clip["kind"] == "video" and asset is not None:
                entry.update(sourceColor=asset.get("sourceColor"), sourceColorMode=source_override)
            if lead or tail:
                entry.update(cutStart=start, cutEnd=end)
            if "wipe" in transition_plan:
                first, last = transition_plan["wipe"]
                origin = render_source - render_start
                entry["wipe"] = (first + origin, last + origin)
                if asset and asset.get("width", 0) > 0 and asset.get("height", 0) > 0:
                    entry["wipeAspect"] = asset["width"] / asset["height"]
            if lead and motions:
                entry["framingOffset"] = -lead
            if grade:
                entry["grade"] = grade
            if adjustment:
                entry["colorAdjustment"] = adjustment
            if green_screen:
                entry["greenScreen"] = green_screen
            if mask:
                entry["mask"] = mask
            if shadow:
                entry["dropShadow"] = shadow
            if framing:
                entry["framing"] = framing
            entry.update(motions)
            if source_limit is not None:
                entry["sourceLimit"] = source_limit
            if frozen_frame is not None:
                entry.update(frozenFrame=frozen_frame, generatorLength=render_length)
            if ramp:
                entry["timeRamp"] = dict(effect=clip["ramp"], speed=float(speed), sourceStart=float(source_time),
                                         phase=-lead, assetDuration=float(asset_duration), duration=render_length,
                                         reversed=bool(clip.get("reversed")))
            if speed != 1 or clip.get("reversed"):
                entry["speed"] = -float(speed) if clip.get("reversed") else float(speed)
            fade_in, fade_out = float(shown["fadeIn"]), float(shown["fadeOut"])
            if any(not math.isfinite(value) or value < 0 for value in (fade_in, fade_out)):
                raise ValueError(f"Clip {clip['id']} uses an invalid fade duration")
            in_curve, out_curve = shown["fadeInCurve"], shown["fadeOutCurve"]
            if any(curve not in FADE_CURVES for curve in (in_curve, out_curve)):
                raise ValueError(f"Clip {clip['id']} uses an invalid fade curve")
            if solid:
                entry.update(color=solid_color(clip["color"]), generatorLength=render_length)
            if still:
                entry.update(still=True, generatorLength=render_length)
            if title:
                entry.update(title=title_style(clip["text"]), generatorLength=render_length)
            transition_fades = transition_plan.get("fades", ())
            if kind == "audio":
                if voice.get("on") and voice["amount"]:
                    entry["voiceIsolation"] = (entry["path"], str(stem) if stem is not None else None,
                                               voice["amount"], float(asset["duration"]), shown["name"])
                gain = float(track.get("gainDB", 0)) + float(clip.get("gainDB", 0))
                if not math.isfinite(gain):
                    raise ValueError(f"Audio clip {clip['id']} or its track has invalid gain")
                if gain:
                    entry["gainDB"] = gain
                if fade_in or fade_out:
                    entry["audioFades"] = (float(source / fps), float((source + end - start) / fps),
                                           fade_in, in_curve, fade_out, out_curve)
                if transition_fades:
                    origin = render_source - render_start
                    entry["audioTransitionFades"] = [
                        (rising, float((origin + first) / fps), float((origin + last) / fps), power)
                        for rising, first, last, power in transition_fades]
            elif fade_in or fade_out or transition_fades:
                fades = [(rising, first - render_start, last - render_start)
                         for rising, first, last, _ in transition_fades]
                entry["videoFades"] = (render_source, render_length, fade_in, in_curve, fade_out, out_curve,
                                       fades, (lead, lead + end - start))
            entries.append(entry)

    active_tracks = []
    for kind, number, _, track, entries in tracks.values():
        if not entries:
            continue
        entries.sort(key=lambda entry: entry.get("cutStart", entry["start"]))
        if any(a.get("cutEnd", a["end"]) > b.get("cutStart", b["start"]) for a, b in zip(entries, entries[1:])):
            raise ValueError(f"Overlapping clips on track {track['id']}")
        item = dict(id=track["id"].lower(), kind=kind, number=number, locked=bool(track.get("locked")), clips=entries)
        if kind == "audio":
            voice = track.get("duckUnder")
            amount = float(track.get("duckDB", -12))
            if voice and not -60 <= amount <= 0:
                raise ValueError("Ducking must be between -60 and 0 dB")
            item.update(duckUnder=voice.lower() if voice else None, duckDB=amount,
                        gainDB=float(track.get("gainDB", 0)))
        active_tracks.append(item)
    points = {key: min(length, frame(project[key], fps)) for key in ("inPoint", "outPoint")
              if project.get(key) is not None}
    if len(points) == 2 and points["inPoint"] > points["outPoint"]:
        points["inPoint"], points["outPoint"] = points["outPoint"], points["inPoint"]
    for track in display_tracks.values():
        track["clips"].sort(key=lambda clip: clip["start"])
    blocks = caption_blocks(project, assets) if captions is not None else []
    segments = caption_segments(blocks, captions, fps) if captions is not None and not captions.get("hidden") else []
    caption_texts = [dict(id=block["id"], start=frame(block["start"], fps), end=frame(block["end"], fps),
                          text=" ".join(word["text"] for word in block["words"])) for block in blocks]
    composite = any("videoFades" in clip or "generatorLength" in clip or "framing" in clip or "wipe" in clip
                    or "greenScreen" in clip or "mask" in clip or "dropShadow" in clip
                    for track in active_tracks for clip in track["clips"])
    markers = [dict(id=marker["id"], frame=frame(marker["time"], fps), name=marker["name"],
                    tint=marker.get("tint", "yellow"))
               for marker in sorted(project.get("markers") or [], key=lambda marker: marker["time"])]
    return dict(width=width, height=height, fps=str(fps), hdr=hdr, frames=length, tracks=active_tracks, markers=markers,
                composite=composite, captions=captions, captionSegments=segments, captionTexts=caption_texts,
                displayTracks=list(display_tracks.values()), mediaAssets=list(library.values()),
                folderCount=len(project.get("folders") or ()),
                offlineClips=offline_clips, **points)


def rebase_grade_lut(grade, original_dir, destination_dir):
    location = grade_lut_location(grade, original_dir, include_missing=True) if grade else None
    if location is None:
        return
    grade["look"] = str(location)
    try:
        grade["lookRelativePath"] = Path(os.path.relpath(location, destination_dir)).as_posix()
    except ValueError:
        grade.pop("lookRelativePath", None)


def rebase_media(project, original_dir, destination_dir):
    moved = []
    stems = [asset["voiceStem"] for asset in project["assets"] if isinstance(asset.get("voiceStem"), dict)]
    for entries, exists in ((project.get("folders") or [], Path.is_dir),
                            (project["assets"], Path.is_file), (stems, Path.is_file)):
        for entry in entries:
            candidate = relative_media(entry, original_dir)
            original = Path(entry["path"])
            if candidate is not None and exists(candidate):
                location = candidate
            elif original.is_absolute() and exists(original):
                location = original
            else:
                location = candidate
            if location is None:
                continue
            location = location.resolve()
            moved.append((entry["path"].replace("\\", "/").rstrip("/"), location))
            entry["path"] = str(location)
            try:
                relative = os.path.relpath(location, destination_dir)
            except ValueError:
                entry.pop("relativePath", None)
            else:
                entry["relativePath"] = Path(relative).as_posix()

    for clip in project["clips"]:
        rebase_grade_lut(clip.get("grade"), original_dir, destination_dir)

    if project.get("hiddenMedia"):
        moved.sort(key=lambda pair: len(pair[0]), reverse=True)

        def rebase_hidden(value):
            normalized = value.replace("\\", "/")
            for before, after in moved:
                if normalized == before:
                    return str(after)
                if normalized.startswith(before + "/"):
                    return str(after / normalized[len(before) + 1:])
            return value

        project["hiddenMedia"] = [rebase_hidden(value) for value in project["hiddenMedia"]]


def edit_copy(room, destination, frame_number, selected_clip=None, operation="split", *, selection=None):
    saved = read_room(room)
    timeline = load_timeline(room, saved)
    if not 0 <= frame_number < timeline["frames"]:
        raise ValueError("The edit frame must be on the timeline")
    validate_copy_path(destination)

    project = saved["project"]
    fps = Fraction(timeline["fps"])
    cut = Fraction(frame_number, 1) / fps
    locked = locked_tracks(project)
    targets = [clip for clip in project["clips"]
               if clip["trackID"].lower() not in locked and crosses_cut(clip, cut, fps)]
    if selection is not None:
        ids = {clip["id"] for clip in selected_groups(project, selection)}
        targets = [clip for clip in targets if clip["id"] in ids]
    elif selected_clip is not None:
        selected = next((clip for clip in targets if clip["id"].lower() == selected_clip.lower()), None)
        if selected is None:
            raise ValueError("The selected clip is locked or does not cross the edit frame")
        link = selected.get("linkID")
        targets = [clip for clip in targets if clip is selected
                   or same_link(clip, link)]

    if not targets:
        raise ValueError("No unlocked clips cross the edit frame")

    original_count = len(project["clips"])
    edit_clips(project, targets, cut, fps, operation)
    result = {"left": targets, "right": project["clips"][original_count:]} if operation == "split" else {"clips": targets}
    return dict(write_project_copy(saved, room, destination), editResult=result)


def trim_source_bounds(clip, assets, fps):
    if not plays_source(clip):
        return -2_147_483_647, 2_147_483_647
    asset = assets[clip["assetID"].lower()]
    source = Fraction(str(clip["sourceStart"]))
    limit = Fraction(str(asset["duration"]))
    start = Fraction(str(clip["start"]))
    speed = playback_rate(clip.get("speed"))
    ramp = clip_ramp(clip, speed)
    headroom, remaining = ((ramp.span(0, float(source)), ramp.span(float(source), float(limit)))
                           if ramp else (source / speed, (limit - source) / speed))
    return (math.ceil(float((start - headroom) * fps) - 1e-7),
            min(2_147_483_647, math.floor(float((start + remaining) * fps) + 1e-7)))


def resize_trimmed_clip(clip, old_head, start, end, fps):
    delta = Fraction(start - old_head, 1) / fps
    if start != old_head:
        clip["start"] = float(start / fps)
        if plays_source(clip):
            clip["sourceStart"] = float(max(0, clip_source_after(clip, delta)))
    clip["duration"] = float((end - start) / fps)
    fit_framing(clip, float(delta))
    limit_fades(clip)


def carry_sticky_edges(project, edited, fps):
    clips = {clip["id"]: clip for clip in project["clips"]}
    frames = {key: clip_frames(clip, fps) for key, clip in clips.items()}
    tracks = {}
    linked = {}
    for key, clip in clips.items():
        track = clip["trackID"].lower()
        tracks.setdefault(track, []).append((frames[key][0], key))
        if clip.get("linkID"):
            linked.setdefault(clip["linkID"].lower(), []).append(key)
    for order in tracks.values():
        order.sort()
    locked = locked_tracks(project)
    pending = []
    for key, clip in edited.items():
        shift = clip_frames(clip, fps)[1] - frames[key][1]
        if shift:
            heappush(pending, (-shift, key))
    carried = {}
    while pending:
        priority, key = heappop(pending)
        order = tracks[clips[key]["trackID"].lower()]
        old_end = frames[key][1]
        index = bisect_left(order, (old_end,))
        if index == len(order):
            continue
        start, next_key = order[index]
        gap = start - old_end
        shift = -priority - gap
        if next_key in edited or (gap and shift <= 0):
            continue
        link = (clips[next_key].get("linkID") or "").lower()
        # Each step subtracts a nonnegative gap, so the first request for a clip is its largest shift.
        for member in linked.get(link, (next_key,)):
            if member in edited or member in carried:
                continue
            clip = clips[member]
            if clip["trackID"].lower() in locked:
                return None
            start_at = float(Fraction(str(clip["start"])) + Fraction(shift, 1) / fps)
            carried[member] = dict(clip, start=start_at)
            heappush(pending, (-shift, member))

    changed = {**edited, **carried}
    for order in tracks.values():
        placed = []
        for _, key in order:
            clip = changed.get(key, clips[key])
            start = Fraction(str(clip["start"]))
            end = start + Fraction(str(clip["duration"]))
            if key in changed and (start < 0 or frame(end, fps) > 2_147_483_647):
                return None
            placed.append((start, end, key in changed))
        placed.sort()
        for (_, end, moved), (start, _, next_moved) in zip(placed, placed[1:]):
            if (moved or next_moved) and end > start + Fraction(1, 1_000_000):
                return None
    return changed


def drag_trim_copy(room, destination, selected_clip, edge, offset, *, sticky=False, selection=None):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    targets = selected_groups(project, selection or [selected_clip])
    if edge not in ("start", "end"):
        raise ValueError("Choose the start or end edge to trim")
    fps = Fraction(load_timeline(room, saved)["fps"])
    assets = {asset["id"].lower(): asset for asset in project["assets"]}
    target_ids = {clip["id"] for clip in targets}
    neighbors = {}
    for clip in project["clips"]:
        if clip["id"] not in target_ids:
            neighbors.setdefault(clip["trackID"].lower(), []).append(clip_frames(clip, fps))
    bounds = [clip_frames(clip, fps) for clip in targets]
    if sticky and edge == "start":
        sticky = any(head == 0 or any(end == head for _, end in neighbors.get(clip["trackID"].lower(), ()))
                     for clip, (head, _) in zip(targets, bounds))
    minimum = math.ceil(fps / 60) if sticky else 1
    if not sticky and selection is not None:
        # The opposite edge of each selected neighbor also stays fixed during a group trim.
        for clip, span in zip(targets, bounds):
            neighbors.setdefault(clip["trackID"].lower(), []).append(span)
    lower, upper = -2_147_483_647, 2_147_483_647
    for clip, (head, tail) in zip(targets, bounds):
        earliest, latest = trim_source_bounds(clip, assets, fps)
        track = neighbors.get(clip["trackID"].lower(), ())
        if edge == "start":
            blocker = earliest if sticky else max((end for _, end in track if end <= head), default=0)
            lower = max(lower, max(earliest, blocker) - head)
            upper = min(upper, tail - head - minimum)
        else:
            blocker = latest if sticky else min((start for start, _ in track if start >= tail),
                                                default=2_147_483_647)
            lower = max(lower, head - tail + minimum)
            upper = min(upper, min(latest, blocker) - tail)
    delta = min(max(offset, min(0, lower)), max(0, upper))
    if not delta:
        raise ValueError("The clip edge cannot move any farther")

    def trim(displacement):
        edited = {}
        for clip, (head, tail) in zip(targets, bounds):
            update = dict(clip)
            start, end = (head + displacement, tail) if edge == "start" else (head, tail + displacement)
            resize_trimmed_clip(update, head, start, end, fps)
            if sticky and edge == "start":
                update["start"] = clip["start"]
            edited[clip["id"]] = update
        return carry_sticky_edges(project, edited, fps) if sticky else edited

    changed = trim(delta)
    if changed is None:
        direction = 1 if delta > 0 else -1
        good, blocked = 0, abs(delta)
        while blocked - good > 1:
            mid = (good + blocked) // 2
            candidate = trim(direction * mid)
            if candidate is None:
                blocked = mid
            else:
                good, changed = mid, candidate
        if changed is None:
            raise ValueError("A neighboring or locked clip blocks the trim")
    project["clips"] = [changed.get(clip["id"], clip) for clip in project["clips"]]
    result = write_project_copy(saved, room, destination)
    if selection is not None:
        return dict(result, focusClips=[clip["id"] for clip in targets])
    return dict(result, focusClip=editable_clip(project, selected_clip)["id"])


def trim_group_copy(room, destination, selected_clip, request):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    targets = selected_group(project, selected_clip)
    if not isinstance(request, dict) or not ({"start", "end"} & request.keys()):
        raise ValueError("Choose a start or end edge to trim")
    for key in ("start", "end"):
        if key in request and (type(request[key]) not in (int, float)
                               or not math.isfinite(request[key]) or request[key] < 0):
            raise ValueError(f"Choose a nonnegative timeline {key}")
    fps = Fraction(load_timeline(room, saved)["fps"])
    assets = {asset["id"].lower(): asset for asset in project["assets"]}
    head = frame(request["start"], fps) if "start" in request else None
    tail = frame(request["end"], fps) if "end" in request else None
    earliest = 0
    latest = 2_147_483_647
    for clip in targets:
        first, last = trim_source_bounds(clip, assets, fps)
        earliest = max(earliest, first)
        latest = min(latest, last)
    if head is not None:
        head = max(head, earliest)
    if tail is not None:
        tail = min(tail, latest)

    expanded = False
    for clip in targets:
        old_head, old_tail = clip_frames(clip, fps)
        start = old_head if head is None else head
        end = old_tail if tail is None else tail
        if start >= end or end > 2_147_483_647:
            raise ValueError("The clip must retain at least one timeline frame")
        if start == old_head and end == old_tail:
            continue
        if start < old_head or end > old_tail:
            expanded = True
        resize_trimmed_clip(clip, old_head, start, end, fps)
    if expanded:
        target_ids = {clip["id"] for clip in targets}
        project["clips"] = [clip for clip in project["clips"] if clip["id"] not in target_ids]
        overwrite_clips(project, targets)
    return dict(write_project_copy(saved, room, destination), editResult={"clips": targets})


def crosses_cut(clip, cut, fps):
    minimum = Fraction(1, 2) / fps
    start = Fraction(str(clip["start"]))
    end = start + Fraction(str(clip["duration"]))
    return start + minimum < cut < end - minimum


def edit_clips(project, targets, cut, fps, operation):
    frame_number = frame(cut, fps)
    new_links = {}
    right_clips = []
    for clip in targets:
        start = Fraction(str(clip["start"]))
        end = start + Fraction(str(clip["duration"]))
        if clip["kind"] not in ("video", "audio", "solid", "image", "text"):
            raise ValueError(f"Cannot edit unsupported clip kind: {clip['kind']}")
        speed = validate_clip(clip, "audio" if clip["kind"] == "audio" else "video")
        if operation == "trim-tail":
            clip["duration"] = float(cut - start)
            fit_framing(clip)
            limit_fades(clip)
            continue
        right_edge = dict(start=float(cut), duration=float(end - cut))
        if plays_source(clip):
            shift = Fraction(frame_number - frame(start, fps), 1) / fps
            right_edge["sourceStart"] = float(clip_source_after(clip, shift, speed))
        if operation == "trim-head":
            clip.update(right_edge)
            fit_framing(clip, float(cut - start))
            limit_fades(clip)
            continue
        right = dict(clip, id=new_id(), **right_edge)
        right.pop("transitionIn", None)
        link = clip.get("linkID")
        if link:
            key = link.lower()
            if key not in new_links:
                new_links[key] = new_id()
            right["linkID"] = new_links[key]
        clip["duration"] = float(cut - start)
        fit_framing(clip)
        fit_framing(right, float(cut - start))
        if clip.get("fadeOut"):
            clip["fadeOut"] = 0
        if right.get("fadeIn"):
            right["fadeIn"] = 0
        limit_fades(clip)
        limit_fades(right)
        right_clips.append(right)

    project["clips"].extend(right_clips)
    return new_links


def locked_tracks(project):
    return {track["id"].lower() for track in project["videoTracks"] + project["audioTracks"]
            if track.get("locked")}


def same_link(clip, link):
    return bool(link) and (clip.get("linkID") or "").lower() == link.lower()


def sequence_copy(room, destination, width=None, height=None, rate=None, *, selected_clip=None):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    if selected_clip is not None:
        clip = next((item for item in project["clips"] if item["id"].lower() == selected_clip.lower()), None)
        asset_id = (clip.get("assetID") or "").lower() if clip and clip["kind"] == "video" else ""
        asset = next((item for item in project["assets"] if item["id"].lower() == asset_id), None)
        matched = sequence_for_asset(asset)
        if matched is None:
            raise ValueError("Select a video clip with known dimensions")
        width, height, rate = matched
    if any(size <= 0 or size % 2 for size in (width, height)):
        raise ValueError("Width and height must be even and positive")
    try:
        fps = float(Fraction(rate))
    except (ValueError, OverflowError, ZeroDivisionError) as error:
        raise ValueError("Enter a finite, positive frame rate") from error
    if fps <= 0 or not math.isfinite(fps):
        raise ValueError("Enter a finite, positive frame rate")
    project.update(width=width, height=height, fps=fps, settingsLocked=True)
    return write_project_copy(saved, room, destination)


def sequence_color_copy(room, destination, mode):
    validate_copy_path(destination)
    saved = read_room(room)
    saved["project"]["hdr"] = mode == "hlg"
    return write_project_copy(saved, room, destination)


def source_color_copy(room, destination, selected_clip, mode):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    clip = editable_clip(project, selected_clip)
    if clip["kind"] != "video":
        raise ValueError("Select a clip with a video source")
    asset = next(item for item in project["assets"] if item["id"].lower() == clip["assetID"].lower())
    if mode == "auto":
        asset.pop("sourceColorMode", None)
    else:
        asset["sourceColorMode"] = mode
    return dict(write_project_copy(saved, room, destination), focusClip=clip["id"])


def marker_copy(room, destination, *, add=None, edit=None, remove=None):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    markers = project.get("markers") or []
    if add is None and edit is None and remove is None:
        project.pop("markers", None)
        return write_project_copy(saved, room, destination)

    timeline = load_timeline(room, saved)
    fps = Fraction(timeline["fps"])
    if add is not None:
        if not 0 <= add <= timeline["frames"]:
            raise ValueError("Place the marker within the timeline")
        if any(marker["frame"] == add for marker in timeline["markers"]):
            raise ValueError("There is already a marker on this frame")
        markers.append(dict(id=new_id(), time=float(add / fps), name=f"Marker {len(markers) + 1}", tint="yellow"))
    else:
        marker_id = edit[0] if edit is not None else remove
        marker = next((marker for marker in markers if marker["id"].lower() == marker_id.lower()), None)
        if marker is None:
            raise ValueError("The marker is no longer in the project")
        if edit is None:
            markers.remove(marker)
        else:
            settings = json.loads(edit[1])
            position, name, tint = settings["frame"], settings["name"], settings["tint"]
            old_frame = frame(marker["time"], fps)
            if type(position) is not int or (position != old_frame and not 0 <= position <= timeline["frames"]):
                raise ValueError("Place the marker within the timeline")
            if not isinstance(name, str) or tint not in MARKER_TINTS:
                raise ValueError("Choose a marker name and color")
            if position != old_frame:
                marker["time"] = float(position / fps)
            marker.update(name=name, tint=tint)
    if markers:
        project["markers"] = markers
    else:
        project.pop("markers", None)
    return write_project_copy(saved, room, destination)


def timeline_marker_request(room, destination, request, delete=False):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    markers = project.get("markers") or []
    if not isinstance(request, dict):
        raise ValueError("Give marker settings as an object")
    if delete:
        all_markers = request.get("all", False)
        identifiers = request.get("marker_ids", [])
        if type(all_markers) is not bool or not isinstance(identifiers, list):
            raise ValueError("Give marker_ids or all: true")
        if not all_markers and (not identifiers or not all(isinstance(value, str) and value.strip() for value in identifiers)):
            raise ValueError("Give one or more marker IDs")
        wanted = {value.lower() for value in identifiers if isinstance(value, str)}
        remaining = [] if all_markers else [marker for marker in markers if marker["id"].lower() not in wanted]
        if len(remaining) == len(markers):
            raise ValueError("No matching markers are in the project")
        changes = {"removed": len(markers) - len(remaining), "remaining": len(remaining)}
        markers = remaining
    else:
        identifier = request.get("marker_id")
        label = request.get("name")
        tint = request.get("color")
        time = request.get("time")
        if ("marker_id" in request and (not isinstance(identifier, str) or not identifier.strip())
                or "name" in request and not isinstance(label, str)
                or "color" in request and tint not in MARKER_TINTS):
            raise ValueError("Choose a marker ID, name and color")
        if "time" in request:
            if type(time) not in (int, float) or not math.isfinite(time) or time < 0:
                raise ValueError("Choose a nonnegative marker time")
            timeline = load_timeline(room, saved)
            fps = Fraction(timeline["fps"])
            position = frame(time, fps)
            if position > timeline["frames"]:
                raise ValueError("Place the marker within the timeline")
            time = float(position / fps)
        if identifier is not None:
            marker = next((item for item in markers if item["id"].lower() == identifier.lower()), None)
            if marker is None:
                raise ValueError("The marker is no longer in the project")
        else:
            if time is None:
                raise ValueError("Give a time for the new marker")
            marker = dict(id=new_id(), time=time, name=f"Marker {len(markers) + 1}", tint="yellow")
            markers.append(marker)
        for key, value in (("time", time), ("name", label), ("tint", tint)):
            if value is not None:
                marker[key] = value
        changes = dict(id=marker["id"], time=marker["time"], name=marker.get("name", ""), color=marker.get("tint", "yellow"))

    if markers:
        project["markers"] = markers
    else:
        project.pop("markers", None)
    return dict(write_project_copy(saved, room, destination), editResult=changes)


def align_music_cuts(project, track_id, reference, beats, fps):
    track = next((entry for entry in project["videoTracks"] if entry["id"].lower() == track_id.lower()), None)
    if track is None or track.get("locked") or track.get("hidden"):
        raise ValueError("Choose a visible, unlocked video track")
    assets = {asset["id"].lower(): asset for asset in project["assets"]}
    locked = locked_tracks(project)
    lanes, groups = {}, {}
    for clip in project["clips"]:
        lanes.setdefault(clip["trackID"].lower(), []).append(clip)
        if clip.get("linkID"):
            groups.setdefault(clip["linkID"].lower(), []).append(clip)
    neighbors = {}
    for lane in lanes.values():
        lane.sort(key=lambda clip: clip["start"])
        for index, clip in enumerate(lane):
            neighbors[clip["id"]] = (lane[index - 1] if index else None,
                                     lane[index + 1] if index + 1 < len(lane) else None)
    shots = lanes.get(track_id.lower(), [])
    beat_frames = list(beats)
    tolerance = int(Fraction(4, 25) * fps)
    aligned = []

    def roll_targets(shot):
        return groups.get((shot.get("linkID") or "").lower(), [shot])

    def can_roll(clip, other_group, cut, beat, outgoing):
        first, last = clip_frames(clip, fps)
        if clip is reference or clip["trackID"].lower() in locked or clip.get("transitionIn"):
            return False
        before, after = neighbors[clip["id"]]
        if outgoing:
            if last != cut or beat <= first or (after is not None and after.get("transitionIn")):
                return False
            if after is not None and after not in other_group and clip_frames(after, fps)[0] < beat:
                return False
            if beat <= cut or not plays_source(clip):
                return True
            asset = assets.get((clip.get("assetID") or "").lower())
            if asset is None:
                return False
            source_end = clip_source_after(clip, Fraction(beat - first, 1) / fps)
            return float(source_end) <= float(asset["duration"]) + 1e-7
        if first != cut or beat >= last:
            return False
        if before is not None and before not in other_group and clip_frames(before, fps)[1] > beat:
            return False
        return (beat >= cut or not plays_source(clip)
                or clip_source_after(clip, Fraction(beat - cut, 1) / fps) >= -1e-7)

    for earlier, later in zip(shots, shots[1:]):
        cut = clip_frames(earlier, fps)[1]
        if cut != clip_frames(later, fps)[0]:
            continue
        left, right = roll_targets(earlier), roll_targets(later)
        if any(clip in right for clip in left):
            continue
        near = beat_frames[bisect_left(beat_frames, cut - tolerance):bisect_right(beat_frames, cut + tolerance)]
        if cut in near:
            continue
        for beat in sorted(near, key=lambda point: (abs(point - cut), point)):
            if not all(can_roll(clip, right, cut, beat, True) for clip in left):
                continue
            if not all(can_roll(clip, left, cut, beat, False) for clip in right):
                continue
            at = Fraction(beat, 1) / fps
            for clip in left:
                clip["duration"] = float(at - Fraction(str(clip["start"])))
                fit_framing(clip)
                limit_fades(clip)
            for clip in right:
                first = Fraction(str(clip["start"]))
                end = first + Fraction(str(clip["duration"]))
                if plays_source(clip):
                    source = clip_source_after(clip, Fraction(beat - cut, 1) / fps)
                    clip["sourceStart"] = max(0.0, float(source))
                clip.update(start=float(at), duration=float(end - at))
                fit_framing(clip, float(at - first))
                limit_fades(clip)
            aligned.append(beat)
            break
    return aligned


def music_edit_copy(room, destination, selected_clip, ffmpeg, track=None):
    validate_copy_path(destination)
    saved = read_room(room)
    timeline = load_timeline(room, saved)
    fps = Fraction(timeline["fps"])
    project = saved["project"]
    reference, _, beats = timeline_beats(room, project, selected_clip, fps, ffmpeg)
    if track is not None:
        aligned = align_music_cuts(project, track, reference, beats, fps)
        if not aligned:
            raise ValueError("No movable video cuts are close to a detected beat")
        return dict(write_project_copy(saved, room, destination), focusFrame=aligned[0])

    used = {marker["frame"] for marker in timeline["markers"]}
    markers = project.get("markers") or []
    additions = [dict(id=new_id(), time=float(position / fps), name="Bar start" if bar else "Beat",
                      tint="purple" if bar else "blue")
                 for position, bar in beats.items() if position not in used]
    if not additions:
        raise ValueError("The detected beats already have timeline markers")
    project["markers"] = markers + additions
    return write_project_copy(saved, room, destination)


def track_structure_copy(room, destination, *, kind=None, track_to_remove=None):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    if kind is not None:
        tracks = project[kind + "Tracks"]
        track = new_track(kind)
        tracks.append(track)
        result = dict(id=track["id"], kind=kind, track=f"{kind[0].upper()}{len(tracks)}")
        return dict(write_project_copy(saved, room, destination), editResult=result)

    remove = track_to_remove.lower()
    for tracks in (project["videoTracks"], project["audioTracks"]):
        for index, track in enumerate(tracks):
            if track["id"].lower() != remove:
                continue
            if len(tracks) <= 1:
                raise ValueError("Keep at least one track of each kind")
            if track.get("locked"):
                raise ValueError("Unlock the track before removing it")
            tracks.pop(index)
            for audio in project["audioTracks"]:
                if (audio.get("duckUnder") or "").lower() == remove:
                    audio.pop("duckUnder")
            project["clips"] = [clip for clip in project["clips"] if clip["trackID"].lower() != remove]
            return write_project_copy(saved, room, destination)
    raise ValueError(f"Track does not exist: {track_to_remove}")


def edit_gain(value):
    gain = float(value)
    if not -60 <= gain <= 12:
        raise ValueError("Audio gain must be between -60 and +12 dB")
    return round(gain, 1)


def editable_clip(project, clip_id, kind=None):
    selected = next((clip for clip in project["clips"] if clip["id"].lower() == clip_id.lower()), None)
    if selected is None:
        raise ValueError("The selected clip is no longer in the project")
    if kind is not None and selected["kind"] != kind and not (
            kind == "video" and selected["kind"] in ("solid", "image", "text")):
        raise ValueError(f"Select a {kind} clip to edit")
    if selected["trackID"].lower() in locked_tracks(project):
        raise ValueError("The selected clip is on a locked track")
    return selected


def clip_gain_copy(room, destination, clip_id, gain):
    validate_copy_path(destination)
    saved = read_room(room)
    editable_clip(saved["project"], clip_id, "audio")["gainDB"] = gain
    return write_project_copy(saved, room, destination)


def make_transition_room(project, incoming, outgoing, seconds, fps):
    if not plays_source(incoming):
        return
    assets = {asset["id"].lower(): asset for asset in project["assets"]}
    before, cut = clip_frames(outgoing, fps)
    _, end = clip_frames(incoming, fps)
    out_length, in_length = cut - before, end - cut
    if out_length < 1 or in_length <= 1:
        return
    want = frame(min(seconds, float(min(out_length, in_length - 1) / fps)), fps)
    head, _ = media_handles(incoming, in_length, assets, fps)
    _, tail = media_handles(outgoing, out_length, assets, fps)
    if want <= max(head, tail):
        return
    linked = [clip for clip in selected_group(project, incoming["id"]) if plays_source(clip)]
    shortest = min(frame(clip["duration"], fps) for clip in linked)
    space = min(want - head, shortest - 1)
    if space < 1:
        return
    removed = Fraction(space, 1) / fps
    previous_end = Fraction(str(incoming["start"])) + Fraction(str(incoming["duration"]))
    for clip in linked:
        clip["sourceStart"] = float(clip_source_after(clip, removed))
        clip["duration"] = float(Fraction(str(clip["duration"])) - removed)
        fit_framing(clip)
        limit_fades(clip)
    pull_track_left(project, incoming["trackID"].lower(), previous_end, removed)


def paste_grade_copy(room, destination, source, source_id, destination_id):
    validate_copy_path(destination)
    source_clip = editable_clip(read_room(source)["project"], source_id, "video")
    saved = read_room(room)
    target = editable_clip(saved["project"], destination_id, "video")
    if any(clip["kind"] not in ("video", "image") for clip in (source_clip, target)):
        raise ValueError("Select a video or image clip to copy or paste a color grade")
    for key in ("grade", "hueSaturation", "levels"):
        settings = source_clip.get(key)
        if settings is None:
            target.pop(key, None)
        else:
            target[key] = dict(settings)
    rebase_grade_lut(target.get("grade"), source.parent, room.parent)
    return dict(write_project_copy(saved, room, destination), focusClip=target["id"])


def apply_clip_grade(clip, updates, folder):
    previous = clip.get("grade") or {}
    grade = dict(previous, **updates)
    if grade.get("look") != previous.get("look"):
        grade.pop("lookRelativePath", None)
        look = grade.get("look")
        if isinstance(look, str) and look and look not in BUILTIN_LOOKS:
            location = grade_lut_location(grade, folder)
            if location is None:
                raise ValueError("Choose an existing .cube file")
            read_cube(location)
    grade_settings(grade, folder)
    clip["grade"] = grade


def clip_grade_copy(room, destination, clip_id, value):
    validate_copy_path(destination)
    saved = read_room(room)
    clip = editable_clip(saved["project"], clip_id, "video")
    updates = json.loads(value)
    if not isinstance(updates, dict):
        raise ValueError("Clip grade must be an object")
    apply_clip_grade(clip, updates, room.parent)
    return dict(write_project_copy(saved, room, destination), focusClip=clip["id"])


def set_grades_copy(room, destination, request):
    validate_copy_path(destination)
    saved = read_room(room)
    if not isinstance(request, dict):
        raise ValueError("Give clip IDs and color settings")
    ids = request.get("clip_ids", [request.get("clip_id")])
    if not isinstance(ids, list) or not ids or not all(isinstance(clip, str) and clip.strip() for clip in ids):
        raise ValueError("Select one or more clips to grade")
    clips = [editable_clip(saved["project"], identifier, "video") for identifier in dict.fromkeys(s.lower() for s in ids)]
    if any(clip["kind"] not in ("image", "video") for clip in clips):
        raise ValueError("Color grading applies to video and photos")

    numeric_keys = {"look_intensity": "lookIntensity", "exposure": "exposure", "contrast": "contrast",
                    "saturation": "saturation", "temperature": "temperature", "tint": "tint",
                    "shadows_level": "shadowsLevel", "midtones_level": "midtonesLevel",
                    "highlights_level": "highlightsLevel"}
    updates = {}
    for name, field in numeric_keys.items():
        if name not in request:
            continue
        value = request[name]
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"Choose a numeric value for {name}")
        low, high = (0, 1) if field == "lookIntensity" else (-GRADE_LIMITS[field], GRADE_LIMITS[field])
        updates[field] = max(low, min(high, value))
    if "look" in request:
        look = request["look"]
        if not isinstance(look, str) or not look.strip():
            raise ValueError("Choose a built-in look, a .cube file, or none")
        look = look.strip()
        if look.lower() == "none":
            updates["look"] = None
        else:
            if look not in BUILTIN_LOOKS:
                lut = Path(look).expanduser()
                if lut.suffix.lower() != ".cube":
                    raise ValueError(f"No built-in look called {look}")
                look = str(lut)
            updates["look"] = look
    if "enabled" in request:
        if type(request["enabled"]) is not bool:
            raise ValueError("Choose whether the grade is enabled")
        updates["off"] = not request["enabled"]
    if not updates:
        raise ValueError("Give at least one color setting")
    for clip in clips:
        apply_clip_grade(clip, updates, room.parent)
    return dict(write_project_copy(saved, room, destination), focusClip=clips[0]["id"], editResult={"clips": clips})


def clip_effect_copy(room, destination, clip_id, value, key, validate, kinds, label):
    validate_copy_path(destination)
    saved = read_room(room)
    clip = editable_clip(saved["project"], clip_id, "video")
    if clip["kind"] not in kinds:
        raise ValueError(f"{label} cannot be applied to this kind of clip")
    effect = json.loads(value)
    validate(effect)
    if effect is None:
        clip.pop(key, None)
    else:
        clip[key] = effect
    return dict(write_project_copy(saved, room, destination), focusClip=clip["id"])


def effect_request_values(name, request, existing):
    if request is False:
        return None
    if not isinstance(request, dict):
        raise ValueError(f"Give {name} settings as an object or false")
    for flag in ("on", "remove"):
        if flag in request and type(request[flag]) is not bool:
            raise ValueError(f"Choose true or false for {name}.{flag}")
    if request.get("remove"):
        return None
    value = dict(existing or {}, on=request.get("on", True))

    def numbers(target, fields):
        for field, low, high in fields:
            if field in request:
                number = request[field]
                if type(number) not in (int, float) or not math.isfinite(number):
                    raise ValueError(f"Choose a finite value for {name}.{field}")
                target[field] = max(low, min(high, number))

    if name == "hue_saturation":
        band = request.get("range", "master")
        if not isinstance(band, str) or band.lower() not in HUE_CENTERS:
            raise ValueError("Choose a supported Hue/Saturation range")
        band = band.lower()
        shifts = dict(value.get("shifts") or {})
        shift = dict(shifts.get(band) or {})
        numbers(shift, [(key, -limit, limit) for key, limit in HUE_LIMITS.items()])
        if any(shift.values()):
            shifts[band] = shift
        else:
            shifts.pop(band, None)
        value["shifts"] = shifts
    elif name == "levels":
        numbers(value, (("black", 0, 254), ("white", 1, 255)))
        black, white = value.get("black", 0), value.get("white", 255)
        white = max(black + 1, white)
        value["white"] = white
        middle = {}
        numbers(middle, (("midtones", 0, 255),))
        if middle:
            gap = min(2, (white - black) / 4)
            point = min(white - gap, max(black + gap, middle["midtones"]))
            if abs(point - (black + white) / 2) <= 0.5:
                value.pop("midtones", None)
            else:
                gamma = math.log((point - black) / (white - black)) / math.log(0.5)
                value["midtones"] = max(0.01, min(9.99, gamma))
    elif name == "mask":
        numbers(value, (("x", -1, 2), ("y", -1, 2), ("width", 0.02, 2), ("height", 0.02, 2),
                        ("corners", 0, 100), ("feather", 0, 200), ("shadow", 0, 100), ("rotation", -360, 360)))
        if "keep_outside" in request:
            if type(request["keep_outside"]) is not bool:
                raise ValueError("Choose whether the mask keeps the outside")
            value["keepOutside"] = request["keep_outside"]
    elif name == "green_screen":
        numbers(value, (("threshold", 0, 100), ("feather", 0, 100)))
        if "screen" in request:
            if request["screen"] not in ("green", "blue"):
                raise ValueError("Choose a green or blue screen")
            value["blue"] = request["screen"] == "blue"
    else:
        numbers(value, (("amount", 0, 100),))
    return value


def clip_effects_request_copy(room, destination, clip_id, request, model, separator, cache, ffmpeg):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    selected = editable_clip(project, clip_id)
    if not isinstance(request, dict):
        raise ValueError("Give effect settings as an object")
    effects = {
        "hue_saturation": ("hueSaturation", hue_saturation_settings, ("video", "image")),
        "levels": ("levels", levels_settings, ("video", "image")),
        "mask": ("mask", mask_settings, ("video", "image", "solid")),
        "green_screen": ("greenScreen", green_screen_settings, ("video", "image")),
    }
    if not any(key in request for key in (*effects, "voice_isolation")):
        raise ValueError("Give one or more effects to change")
    if selected["kind"] == "text":
        raise ValueError("Use title style for title effects")
    for name, (field, validate, kinds) in effects.items():
        if name not in request:
            continue
        if selected["kind"] not in kinds:
            raise ValueError(f"{name} cannot be applied to this kind of clip")
        value = effect_request_values(name, request[name], selected.get(field))
        validate(value)
        if value is None:
            selected.pop(field, None)
        else:
            selected[field] = value

    changed = [selected]
    if "voice_isolation" in request:
        targets = [clip for clip in selected_group(project, clip_id) if clip["kind"] == "audio" and plays_source(clip)]
        if not targets:
            raise ValueError("Choose a clip with sound on an unlocked track")
        for target in targets:
            value = effect_request_values("voice_isolation", request["voice_isolation"], target.get("voiceIsolation"))
            if value is None:
                target.pop("voiceIsolation", None)
            else:
                effect = voice_isolation_settings(value)
                prepare_voice_effect(room, project, target, effect, model, separator, cache, ffmpeg)
                target["voiceIsolation"] = effect
            if target is not selected:
                changed.append(target)
    return dict(write_project_copy(saved, room, destination), focusClip=selected["id"], editResult={"clips": changed})


def clip_transition_copy(room, destination, clip_id, kind, seconds):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    clip = editable_clip(project, clip_id, "video")
    if kind == "none":
        clip.pop("transitionIn", None)
    elif kind in ("dipToBlack", "dissolve", "wipe"):
        duration = float(seconds)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Transition duration must be finite and positive")
        fps = Fraction(str(project["fps"])).limit_denominator(1001)
        previous = transition_neighbors(project, fps).get(clip["id"])
        if previous is None:
            raise ValueError("The selected clip needs a touching clip before it on the same track")
        clip["transitionIn"] = dict(clip.get("transitionIn") or {}, kind=kind, duration=duration)
        if kind != "dipToBlack":
            make_transition_room(project, clip, previous, duration, fps)
    else:
        raise ValueError("Choose a supported transition")
    return dict(write_project_copy(saved, room, destination), focusClip=clip["id"],
                editResult={"clips": [clip]})


def clip_framing_copy(room, destination, clip_id, values):
    validate_copy_path(destination)
    saved = read_room(room)
    clip = editable_clip(saved["project"], clip_id)
    if clip["kind"] not in ("video", "image", "solid"):
        raise ValueError("Select a video, still image, or solid clip")
    framing = dict(zip(("scale", "x", "y"), map(float, values)))
    settings = framing_settings(framing)
    existing = dict(clip.get("transform") or {})
    if settings or existing.keys() - framing.keys():
        clip["transform"] = dict(existing, **framing)
    else:
        clip.pop("transform", None)
    return dict(write_project_copy(saved, room, destination), focusClip=clip["id"])


def clip_motion_copy(room, destination, clip_id, field, value):
    validate_copy_path(destination)
    saved = read_room(room)
    clip = editable_clip(saved["project"], clip_id)
    if clip["kind"] not in ("video", "image", "solid"):
        raise ValueError("Select a video, still image, or solid clip")
    move = json.loads(value)
    transform = dict({"scale": 1, "x": 0, "y": 0}, **(clip.get("transform") or {}))
    if move is None:
        transform.pop(field, None)
    else:
        settings = framing_motion(move, field)
        if settings["points"][-1] > clip["duration"] + 1e-6:
            raise ValueError("Animation times must fall within the clip")
        if field == "zoom" and transform.get(field) is None and float(transform["scale"]) <= 1.01:
            transform["scale"] = 2
        points = {key: min(time, clip["duration"])
                  for key, time in zip(("p1", "p2", "p3", "p4"), settings["points"])}
        animation = dict(transform.get(field) or {}, **move)
        animation.update(points, smooth=settings["smooth"])
        if move.get("from") is None:
            animation.pop("from", None)
        else:
            animation["from"] = settings["start"]
        transform[field] = animation
    if framing_settings(transform) or transform.keys() - {"scale", "x", "y"}:
        clip["transform"] = transform
    else:
        clip.pop("transform", None)
    return dict(write_project_copy(saved, room, destination), focusClip=clip["id"])


def transform_request_copy(room, destination, clip_id, request):
    validate_copy_path(destination)
    saved = read_room(room)
    clip = editable_clip(saved["project"], clip_id)
    if clip["kind"] not in ("video", "image", "solid"):
        raise ValueError("Choose a video, photo or solid to transform")
    if not isinstance(request, dict):
        raise ValueError("Give transform settings as an object")

    def number(key):
        if key not in request:
            return None
        value = request[key]
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"Choose a finite number for {key}")
        return value

    def bound(value, low, high):
        return min(high, max(low, value))

    reset = request.get("reset", False)
    if type(reset) is not bool:
        raise ValueError("Choose whether to reset the transform")
    transform = dict(scale=1, x=0, y=0)
    if not reset:
        transform.update(clip.get("transform") or {})
    scale = number("scale")
    zoom_mode = request.get("zoom")
    if scale is not None:
        transform["scale"] = bound(scale, 0.05, 10)
    elif zoom_mode in ("in", "in_out", "out") and float(transform["scale"]) <= 1.01:
        transform["scale"] = 2

    def focus_offset(point):
        return bound((0.5 - bound(point, 0, 1)) * float(transform["scale"]), -5, 5)

    for axis in ("x", "y"):
        position = number(axis)
        focus = number(f"focus_{axis}")
        if focus is not None:
            transform[axis] = focus_offset(focus)
        elif position is not None:
            transform[axis] = bound(position, -5, 5)

    duration = float(clip["duration"])
    modes = {"in": "in", "out": "out", "in_out": "inOut", "off": None}
    for prefix, field in (("zoom", "zoom"), ("x", "xMove"), ("y", "yMove")):
        is_zoom = field == "zoom"
        selector = prefix if is_zoom else f"{prefix}_move"
        requested_mode = request.get(selector)
        if selector in request and (not isinstance(requested_mode, str) or requested_mode not in modes):
            raise ValueError(f"Choose in, in_out, out or off for {selector}")
        if requested_mode == "off":
            transform.pop(field, None)
            continue
        current = transform.get(field)
        origin = number(f"{prefix}_from")
        focus = None if is_zoom else number(f"from_focus_{prefix}")
        if focus is not None:
            origin = focus_offset(focus)
        if origin is not None:
            origin = bound(origin, 0.05, 10) if is_zoom else bound(origin, -5, 5)
        seconds = number(f"{prefix}_seconds")
        start_at = number(f"{prefix}_start")
        smooth = request.get(f"{prefix}_smooth")
        if f"{prefix}_smooth" in request and type(smooth) is not bool:
            raise ValueError(f"Choose whether {prefix} motion is eased")
        if requested_mode is None and not current and (is_zoom or origin is None):
            continue
        mode = modes[requested_mode] if requested_mode is not None else current["mode"] if current else "in"
        motion = dict(current or {})
        motion["mode"] = mode
        if origin is not None:
            motion["from"] = origin
        elif is_zoom and requested_mode is not None:
            motion.pop("from", None)
        elif not is_zoom:
            motion.setdefault("from", 0)
        if smooth is not None or "smooth" not in motion:
            motion["smooth"] = True if smooth is None else smooth

        if requested_mode is not None or not current or seconds is not None or start_at is not None:
            if seconds is not None:
                span = max(0.05, seconds)
            elif current and requested_mode is None:
                start_key, stop_key = ("p3", "p4") if mode == "out" else ("p1", "p2")
                span = float(current[stop_key]) - float(current[start_key])
            elif not is_zoom and requested_mode is None:
                span = duration
            else:
                span = min(max(duration / 4, 0.5), 2, duration / 2)
            span = min(span, duration / 2 if mode == "inOut" else duration)
            if mode == "out":
                start = duration - span if start_at is None else start_at
                points = (0, 0, start, start + span)
            else:
                start = 0 if start_at is None else start_at
                if current and requested_mode is None and start_at is None:
                    start = float(current["p1"])
                end = start + span
                points = (start, end, max(end, duration - span) if mode == "inOut" else duration, duration)
            fitted = []
            for point in points:
                fitted.append(max(fitted[-1] if fitted else 0, bound(point, 0, duration)))
            motion.update(zip(("p1", "p2", "p3", "p4"), fitted))
        framing_motion(motion, field)
        transform[field] = motion

    if framing_settings(transform) or transform.keys() - {"scale", "x", "y"}:
        clip["transform"] = transform
    else:
        clip.pop("transform", None)
    return dict(write_project_copy(saved, room, destination), focusClip=clip["id"], editResult={"clips": [clip]})


def clip_fades_copy(room, destination, clip_id, fade_options, kind="audio"):
    validate_copy_path(destination)
    saved = read_room(room)
    selected = editable_clip(saved["project"], clip_id, kind)
    fade_in, in_curve, fade_out, out_curve = fade_options
    values = [float(fade_in), float(fade_out)]
    if any(not math.isfinite(value) or value < 0 for value in values):
        raise ValueError("Fade durations must be finite and nonnegative")
    if sum(values) > selected["duration"] + 1e-6:
        raise ValueError("The fades are longer than the selected clip")
    if in_curve not in FADE_CURVES or out_curve not in FADE_CURVES:
        raise ValueError("Unknown fade curve")
    selected.update(fadeIn=values[0], fadeInCurve=in_curve, fadeOut=values[1], fadeOutCurve=out_curve)
    limit_fades(selected)
    return write_project_copy(saved, room, destination)


def clip_audio_settings_copy(room, destination, clip_id, request):
    validate_copy_path(destination)
    saved = read_room(room)
    clip = editable_clip(saved["project"], clip_id)
    if not isinstance(request, dict):
        raise ValueError("Give sound level or fade settings")
    keys = {"gain_db": "gainDB", "fade_in": "fadeIn", "fade_out": "fadeOut"}
    changes = {}
    for name, field in keys.items():
        if name not in request:
            continue
        value = request[name]
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"Choose a numeric value for {name}")
        changes[field] = edit_gain(min(12, max(-60, value))) if name == "gain_db" else value
    if not changes:
        raise ValueError("Give gain_db, fade_in or fade_out")
    clip.update(changes)
    if "fadeIn" in changes or "fadeOut" in changes:
        limit_fades(clip)
    return dict(write_project_copy(saved, room, destination), focusClip=clip["id"], editResult={"clips": [clip]})


def track_duck_copy(room, destination, track_id, voice_id, amount):
    validate_copy_path(destination)
    saved = read_room(room)
    tracks = {track["id"].lower(): track for track in saved["project"]["audioTracks"]}
    track = tracks.get(track_id.lower())
    if track is None:
        raise ValueError("Select an audio track to duck")
    if voice_id == "none":
        track.pop("duckUnder", None)
    else:
        voice = tracks.get(voice_id.lower())
        if voice is None or voice is track:
            raise ValueError("Choose another audio track to drive the ducking")
        decibels = float(amount)
        if not -60 <= decibels <= 0:
            raise ValueError("Ducking must be between -60 and 0 dB")
        track.update(duckUnder=voice["id"], duckDB=decibels)
    return write_project_copy(saved, room, destination)


def track_settings_copy(room, destination, reference, updates):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    alias = re.fullmatch(r"([va])([1-9][0-9]*)", reference.strip().lower())
    for kind, choices in (("video", ("hidden",)), ("audio", ("muted", "solo", "gainDB"))):
        tracks = project[kind + "Tracks"]
        for number, track in enumerate(tracks, 1):
            if track["id"].lower() != reference.lower() and (
                    alias is None or alias[1] != kind[0] or alias[2] != str(number)):
                continue
            for setting in updates:
                if setting != "locked" and setting not in choices:
                    raise ValueError(f"The {setting} setting is unavailable on a {kind} track")
            track.update(updates)
            result = dict(id=track["id"], track=f"{kind[0].upper()}{number}", kind=kind,
                          hidden=bool(track.get("hidden")), muted=bool(track.get("muted")),
                          solo=bool(track.get("solo")), locked=bool(track.get("locked")), gain_db=track.get("gainDB", 0))
            return dict(write_project_copy(saved, room, destination), editResult=result)
    raise ValueError(f"Track does not exist: {reference}")


def track_settings_request(room, destination, request):
    if not isinstance(request, dict) or not isinstance(request.get("track"), str) or not request["track"].strip():
        raise ValueError("Choose a track by name or ID")
    updates = {name: request[name] for name in ("hidden", "muted", "solo", "locked") if name in request}
    if any(type(value) is not bool for value in updates.values()):
        raise ValueError("Track switches must be true or false")
    if "gain_db" in request:
        gain = request["gain_db"]
        if type(gain) not in (int, float):
            raise ValueError("Choose a numeric track gain")
        updates["gainDB"] = edit_gain(gain)
    if not updates:
        raise ValueError("Give a track switch or gain to update")
    return track_settings_copy(room, destination, request["track"], updates)


def move_copy(room, destination, selected_clip, destination_frame, destination_track=None, *, overwrite=False,
              selection=None):
    validate_copy_path(destination)
    saved = read_room(room)
    timeline = load_timeline(room, saved)
    last_frame = 2_147_483_647 if overwrite else timeline["frames"]
    if not 0 <= destination_frame <= last_frame:
        raise ValueError("Choose a destination frame within the timeline limits")

    project = saved["project"]
    selected = next((clip for clip in project["clips"]
                     if clip["id"].lower() == selected_clip.lower()), None)
    if selected is None:
        raise ValueError("The selected clip is no longer in the project")
    link = selected.get("linkID")
    if selection is None:
        moving = [clip for clip in project["clips"] if clip is selected or same_link(clip, link)]
    else:
        moving = selected_groups(project, selection)
        if selected not in moving:
            raise ValueError("The move anchor must be part of the selection")
    moving_tracks = {clip["trackID"].lower() for clip in moving}
    locked = locked_tracks(project)
    if any(clip["trackID"].lower() in locked for clip in moving):
        raise ValueError("The selection includes a clip on a locked track")

    same_track = True
    if destination_track is not None:
        target_id = destination_track.lower()
        kind = "audio" if selected["kind"] == "audio" else "video"
        target = next((track for track in project[kind + "Tracks"] if track["id"].lower() == target_id), None)
        if target is None:
            raise ValueError(f"The destination must be a {kind} track")
        if target_id in locked:
            raise ValueError("The destination track is locked")
        same_track = selected["trackID"].lower() == target_id
        if selection is None:
            selected["trackID"] = target["id"]
        else:
            tracks = project[kind + "Tracks"]
            indices = {track["id"].lower(): index for index, track in enumerate(tracks)}
            track_shift = indices[target_id] - indices[selected["trackID"].lower()]
            for clip in moving:
                index = indices.get(clip["trackID"].lower())
                if index is None:
                    continue
                index += track_shift
                if not 0 <= index < len(tracks) or tracks[index]["id"].lower() in locked:
                    raise ValueError("The group must fit on unlocked destination tracks")
                clip["trackID"] = tracks[index]["id"]

    fps = Fraction(timeline["fps"])
    at_same_frame = frame(selected["start"], fps) == destination_frame
    if at_same_frame and same_track:
        raise ValueError("The selected clip already starts at that frame")
    delta = 0 if at_same_frame else destination_frame / fps - Fraction(str(selected["start"]))
    epsilon = Fraction(1, 1_000_000)
    for clip in moving:
        start = Fraction(str(clip["start"])) + delta
        if start < -epsilon:
            raise ValueError("The move would place a clip before the start of the timeline")
        if overwrite and (start + Fraction(str(clip["duration"]))) * fps > last_frame:
            raise ValueError("The moved clip must fit within the timeline")
        clip["start"] = float(max(0, start))

    if overwrite:
        moving_ids = {clip["id"] for clip in moving}
        project["clips"] = [clip for clip in project["clips"] if clip["id"] not in moving_ids]
        overwrite_clips(project, moving)
    moving_tracks.update(clip["trackID"].lower() for clip in moving)
    intervals = {track: [] for track in moving_tracks}
    for clip in project["clips"]:
        track = clip["trackID"].lower()
        if track in intervals:
            start = Fraction(str(clip["start"]))
            intervals[track].append((start, start + Fraction(str(clip["duration"]))))
    for track in intervals.values():
        track.sort()
        if any(end > next_start + epsilon for (_, end), (next_start, _) in zip(track, track[1:])):
            raise ValueError("The move would overlap another clip on the same track")
    result = dict(write_project_copy(saved, room, destination), editResult={"clips": moving})
    if selection is not None:
        result["focusClips"] = [clip["id"] for clip in moving]
    return result


def overwrite_clips(project, inserted):
    """Trim, split or remove old clips that intersect an inserted clip on the same track."""
    remaining = project["clips"]
    right_pieces = {}
    epsilon = Fraction(1, 1_000_000)
    for new_clip in inserted:
        track = new_clip["trackID"].lower()
        first = Fraction(str(new_clip["start"]))
        last = first + Fraction(str(new_clip["duration"]))
        updated = []
        for clip in remaining:
            if clip["trackID"].lower() != track:
                updated.append(clip)
                continue
            start = Fraction(str(clip["start"]))
            end = start + Fraction(str(clip["duration"]))
            if end <= first + epsilon or start >= last - epsilon:
                updated.append(clip)
                continue
            keep_head = start < first - epsilon
            keep_tail = end > last + epsilon
            if keep_head:
                head = dict(clip, duration=float(first - start))
                if keep_tail and head.get("fadeOut"):
                    head["fadeOut"] = 0
                fit_framing(head)
                limit_fades(head)
                updated.append(head)
            if keep_tail:
                tail = dict(clip, start=float(last), duration=float(end - last))
                tail.pop("transitionIn", None)
                if plays_source(tail):
                    tail["sourceStart"] = float(clip_source_after(clip, last - start))
                if keep_head:
                    tail["id"] = new_id()
                    if tail.get("fadeIn"):
                        tail["fadeIn"] = 0
                    link = tail.pop("linkID", None)
                    if link:
                        key = (link.lower(), frame(first, 1000), frame(last, 1000))
                        right_pieces.setdefault(key, []).append(tail["id"])
                fit_framing(tail, float(last - start))
                limit_fades(tail)
                updated.append(tail)
        remaining = updated

    by_id = {clip["id"]: clip for clip in remaining}
    for group in right_pieces.values():
        pieces = [by_id[clip_id] for clip_id in group if clip_id in by_id]
        if len({clip["kind"] == "audio" for clip in pieces}) == 2:
            link = new_id()
            for clip in pieces:
                clip["linkID"] = link
    project["clips"] = [*remaining, *inserted]


def selected_group(project, selected_clip):
    return selected_groups(project, [selected_clip])


def selected_groups(project, selected_ids):
    selected = [editable_clip(project, key) for key in selected_ids]
    ids = {clip["id"] for clip in selected}
    links = {clip["linkID"].lower() for clip in selected if clip.get("linkID")}
    locked = locked_tracks(project)
    return [clip for clip in project["clips"] if clip["trackID"].lower() not in locked
            and (clip["id"] in ids or (clip.get("linkID") or "").lower() in links)]


def placed_clips(clips, offset):
    links = {}
    copies = []
    for clip in clips:
        copy = dict(clip, id=new_id(), start=float(Fraction(str(clip["start"])) + offset))
        if clip.get("linkID"):
            link = clip["linkID"].lower()
            if link not in links:
                links[link] = new_id()
            copy["linkID"] = links[link]
        copies.append(copy)
    return copies


def speed_copy(room, destination, selected_clip, rate, *, sticky=False):
    return retime_copy(room, destination, selected_clip, {"speed": float(playback_rate(rate))}, sticky=sticky)


def speed_ramp_copy(room, destination, selected_clip, value, *, sticky=False):
    effect = json.loads(value)
    if effect is not None:
        SpeedRamp(effect, 1)
    return retime_copy(room, destination, selected_clip, {"ramp": effect}, sticky=sticky)


def source_ramp_settings(clip, request):
    remove = request.get("remove", False)
    if type(remove) is not bool:
        raise ValueError("Choose whether to remove the ramp")
    if remove:
        return {"ramp": None}, None
    names = ("speed", "from", "to", "ease", "around")
    if any(type(request[key]) not in (int, float) or not math.isfinite(request[key])
           for key in names if key in request):
        raise ValueError("Ramp speeds, positions and ease must be finite numbers")
    if "speed" not in request or not ({"from", "to"} & request.keys()):
        raise ValueError("Give a speed and at least one source time, or remove the ramp")
    first = float(clip["sourceStart"])
    last = float(clip_source_after(clip, Fraction(str(clip["duration"]))))
    length = max(1e-6, last - first)
    ease = max(0.04, request.get("ease", 0.4))
    start = min(last, max(first, request.get("from", first)))
    end = min(last, max(start, request.get("to", last)))
    in_start, in_end = 0.0, 0.0
    out_start, out_end = 1.0, 1.0
    if start > first + 0.001:
        in_start, in_end = (max(first, start - ease) - first) / length, (start - first) / length
    if end < last - 0.001:
        out_start, out_end = (end - first) / length, (min(last, end + ease) - first) / length
    if in_end - in_start < 0.001 and out_end - out_start < 0.001:
        raise ValueError(f"Choose a ramp inside the clip's source span ({first:.2f} to {last:.2f} seconds)")
    around = min(100, max(0.05, request.get("around", 1)))
    speed = min(100, max(0.05, request["speed"]))
    return {"speed": speed, "ramp": {"startSpeed": around, "endSpeed": around}}, (in_start, in_end, out_start, out_end)


def retime_copy(room, destination, selected_clip, settings=None, *, ramp_request=None, sticky=False):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    group = selected_group(project, selected_clip)
    selected = next(clip for clip in group if clip["id"].lower() == selected_clip.lower())
    edit_ids = {clip["id"] for clip in group if plays_source(clip)}
    if selected["id"] not in edit_ids:
        raise ValueError("Select a moving video or audio clip")
    points = None
    if ramp_request is not None:
        settings, points = source_ramp_settings(selected, ramp_request)
    fps = Fraction(load_timeline(room, saved)["fps"])
    affected = {clip["trackID"].lower() for clip in group if clip["id"] in edit_ids}
    edited = {}
    for track in affected:
        ordered = sorted((clip for clip in project["clips"] if clip["trackID"].lower() == track),
                         key=lambda clip: clip["start"])
        offset, previous_end = 0, 0
        for clip in ordered:
            if sticky:
                clip = dict(clip)
            start, duration = (Fraction(str(clip[key])) for key in ("start", "duration"))
            if clip["id"] in edit_ids:
                start += offset
                updates = dict(settings)
                source = Fraction(str(clip["sourceStart"]))
                last = clip_source_after(clip, duration)
                if points is not None:
                    marks = (float(source) + point * float(last - source) for point in points)
                    updates["ramp"] = dict(updates["ramp"], **dict(zip(SpeedRamp.fields, marks)))
                elif updates.get("ramp") is not None:
                    shift = float(clip["sourceStart"]) - float(selected["sourceStart"])
                    updates["ramp"] = dict(updates["ramp"])
                    for key in SpeedRamp.fields:
                        updates["ramp"][key] = float(updates["ramp"][key]) + shift
                if any(clip.get(key) != value for key, value in updates.items()):
                    clip.update(updates)
                    speed = playback_rate(clip.get("speed"))
                    ramp = clip_ramp(clip, speed)
                    span = ramp.span(float(source), float(last)) if ramp else (last - source) / speed
                    snapped = Fraction(max(1, frame(span, fps)), 1) / fps
                    offset += snapped - duration
                    duration = snapped
                    clip["duration"] = float(duration)
                    if clip.get("ramp") is None:
                        clip.pop("ramp", None)
                    fit_framing(clip)
                    limit_fades(clip)
            start = max(start, previous_end)
            clip["start"] = float(start)
            previous_end = start + duration
            if clip["id"] in edit_ids:
                edited[clip["id"]] = clip
    if sticky:
        changed = carry_sticky_edges(project, edited, fps)
        if changed is None:
            raise ValueError("A neighboring or locked clip blocks the speed change")
        project["clips"] = [changed.get(clip["id"], clip) for clip in project["clips"]]
    return dict(write_project_copy(saved, room, destination), focusClip=selected["id"],
                editResult={"clips": [edited[clip["id"]] for clip in group if clip["id"] in edit_ids]})


def reverse_copy(room, destination, selected_clip):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    group = selected_group(project, selected_clip)
    selected = next(clip for clip in group if clip["id"].lower() == selected_clip.lower())
    if not plays_source(selected):
        raise ValueError("Select a moving video or audio clip")
    if selected.get("reversedFrom"):
        for clip in group:
            original = clip.pop("reversedFrom", None)
            if original:
                clip.update(assetID=original["assetID"], sourceStart=original["sourceStart"])
    else:
        backwards = not selected.get("reversed", False)
        durations = {asset["id"].lower(): Fraction(str(asset["duration"])) for asset in project["assets"]}
        for clip in group:
            if not plays_source(clip) or clip.get("reversedFrom") or bool(clip.get("reversed")) == backwards:
                continue
            duration = durations[clip["assetID"].lower()]
            source_end = clip_source_after(clip, Fraction(str(clip["duration"])))
            clip["sourceStart"] = float(max(0, duration - source_end))
            effect = clip.get("ramp")
            if effect:
                original = [float(effect[key]) for key in SpeedRamp.fields]
                mirror = dict(zip(SpeedRamp.fields, (float(duration) - point for point in reversed(original))))
                clip["ramp"] = dict(effect, **mirror, startSpeed=effect["endSpeed"], endSpeed=effect["startSpeed"])
            if backwards:
                clip["reversed"] = True
            else:
                clip.pop("reversed", None)
    return dict(write_project_copy(saved, room, destination), focusClip=selected["id"],
                editResult={"clips": group})


def freeze_copy(room, destination, selected_clip, position, seconds, *, at=None):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    timeline = load_timeline(room, saved)
    fps = Fraction(timeline["fps"])
    group = selected_group(project, selected_clip)
    selected = next(clip for clip in group if clip["id"].lower() == selected_clip.lower())
    start = Fraction(str(selected["start"]))
    finish = start + Fraction(str(selected["duration"]))
    length = frame(seconds, fps)
    if position is None:
        position = frame((start + finish) / 2 if at is None else at, fps)
        if position <= frame(start, fps):
            raise ValueError("Choose a time inside the moving video clip")
        length = max(1, length)
    if not 0 <= position < timeline["frames"]:
        raise ValueError("Place the playhead on a video clip")
    if length < 1:
        raise ValueError("A freeze frame must last at least one timeline frame")
    cut, hold = Fraction(position, 1) / fps, Fraction(length, 1) / fps
    if selected["kind"] != "video" or selected.get("freeze") or not frame(start, fps) <= position < frame(finish, fps):
        raise ValueError("Select a moving video clip at the playhead")
    speed = playback_rate(selected.get("speed"))
    displacement = Fraction(position - frame(start, fps), 1) / fps
    if clip_ramp(selected, speed):
        clock = clip_source_after(selected, displacement, speed)
        if selected.get("reversed"):
            asset = next(asset for asset in project["assets"] if asset["id"].lower() == selected["assetID"].lower())
            clock = max(0, Fraction(str(asset["duration"])) - 1 / fps - clock)
    else:
        source = frame(Fraction(str(selected["sourceStart"])) / speed, fps) + position - frame(start, fps)
        if selected.get("reversed"):
            asset = next(asset for asset in project["assets"] if asset["id"].lower() == selected["assetID"].lower())
            available = frame(Fraction(str(asset["duration"])) / speed, fps)
            source = max(0, available - 1 - source)
        clock = source * speed / fps
    frozen = dict(make_clip("video", selected["trackID"], float(cut), float(hold)),
                  assetID=selected["assetID"], sourceStart=float(clock), freeze=True)
    for key in ("grade", "transform"):
        if key in selected:
            frozen[key] = selected[key]

    tracks = {clip["trackID"].lower() for clip in group}
    targets = [clip for clip in group if crosses_cut(clip, cut, fps)]
    new_links = edit_clips(project, targets, cut, fps, "split")
    boundary = [clip for clip in group if frame(clip["start"], fps) >= position]
    for clip in boundary:
        old_link = (clip.get("linkID") or "").lower()
        if old_link in new_links:
            clip["linkID"] = new_links[old_link]
    locked = locked_tracks(project)
    candidates = [clip for clip in project["clips"] if clip["trackID"].lower() not in locked]
    shifting = [clip for clip in candidates
                if clip["trackID"].lower() in tracks and frame(clip["start"], fps) >= position]
    moving_ids = {clip["id"] for clip in shifting}
    moving_links = {clip["linkID"].lower() for clip in shifting if clip.get("linkID")}
    moving = [clip for clip in candidates if clip["id"] in moving_ids
              or (clip.get("linkID") or "").lower() in moving_links]
    moving_ids = {clip["id"] for clip in moving}
    for clip in moving:
        clip["start"] = float(Fraction(str(clip["start"])) + hold)
    project["clips"] = [clip for clip in project["clips"] if clip["id"] not in moving_ids]
    overwrite_clips(project, [*moving, frozen])
    return dict(write_project_copy(saved, room, destination), focusClip=frozen["id"], focusFrame=position,
                editResult={"clips": [frozen]})


def duplicate_copy(room, destination, selected_clip, start=None):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    originals = selected_group(project, selected_clip)
    first = min(Fraction(str(clip["start"])) for clip in originals)
    last = max(Fraction(str(clip["start"])) + Fraction(str(clip["duration"])) for clip in originals)
    at = last
    if start is not None:
        if not math.isfinite(start) or start < 0:
            raise ValueError("Choose a nonnegative time for the copy")
        fps = Fraction(str(project["fps"])).limit_denominator(1001)
        at = frame(start, fps) / fps
    copies = placed_clips(originals, at - first)
    focus = next(copy["id"] for clip, copy in zip(originals, copies) if clip["id"].lower() == selected_clip.lower())
    overwrite_clips(project, copies)
    return dict(write_project_copy(saved, room, destination), focusClip=focus, editResult={"clips": copies})


def clipboard_tracks(project, source, clips, same_project):
    track_ids = {}
    used = set()
    required = {clip["trackID"].lower() for clip in clips}
    for kind in ("video", "audio"):
        tracks = project[kind + "Tracks"]
        original_tracks = source[kind + "Tracks"]
        for index, original in enumerate(original_tracks):
            key = original["id"].lower()
            if key not in required:
                continue
            if same_project:
                preferred = next((track for track in tracks if track["id"].lower() == key), None)
            else:
                preferred = tracks[index] if index < len(tracks) else None
            if preferred and not preferred.get("locked") and preferred["id"] not in used:
                track_ids[key] = preferred["id"]
                used.add(preferred["id"])

        for original in original_tracks:
            key = original["id"].lower()
            if key in track_ids or key not in required:
                continue
            free = next((track for track in tracks if not track.get("locked") and track["id"] not in used),
                        None) if same_project else None
            if free is None:
                free = new_track(kind)
                tracks.append(free)
            track_ids[key] = free["id"]
            used.add(free["id"])
    return track_ids


def clipboard_assets(project, source, clips, folder):
    required = {clip["assetID"].lower() for clip in clips if clip.get("assetID")}
    required.update(clip["reversedFrom"]["assetID"].lower() for clip in clips if clip.get("reversedFrom"))
    existing = {asset["id"].lower(): asset for asset in project["assets"]}
    assets = {key: asset["id"] for key, asset in existing.items()}
    by_path = {media_location(asset, folder): asset for asset in existing.values()}
    by_path.pop(None, None)
    for asset in source["assets"]:
        key = asset["id"].lower()
        if key not in required:
            continue
        location = media_location(asset, folder)
        target = existing.get(key) or by_path.get(location)
        if target is None:
            target = asset
            project["assets"].append(asset)
            if location is not None:
                by_path[location] = asset
        elif (target.get("voiceStem") is None and asset.get("voiceStem") is not None
              and location is not None and location == media_location(target, folder)):
            target["voiceStem"] = asset["voiceStem"]
        assets[key] = target["id"]
    return assets


def paste_captions(source, project, originals, copies):
    pairs = [(before, after) for before, after in zip(originals, copies)
             if before.get("captioned") and before["kind"] == "audio"]
    if source.get("captions") is None or not pairs:
        return
    if project.get("captions") is None:
        project["captions"] = source["captions"]
    source_assets = {asset["id"].lower(): asset for asset in source["assets"]}
    target_assets = {asset["id"].lower(): asset for asset in project["assets"]}
    fixes = caption_fixes(project)
    source_fixes = caption_fixes(source)
    changed = False
    for before, after in pairs:
        old, new = before["assetID"].lower(), after["assetID"].lower()
        transcript = source_assets[old].get("transcript")
        if transcript is not None and target_assets[new].get("transcript") is None:
            target_assets[new]["transcript"] = transcript
        if old in source_fixes and new not in fixes and target_assets[new].get("transcript") == transcript:
            fixes[new] = source_fixes[old]
            changed = True
    if changed:
        set_caption_fixes(project, fixes)


def paste_copy(room, destination, source_room, selected_clip, position, same_project, *, selection=None):
    validate_copy_path(destination)
    saved = read_room(room)
    timeline = load_timeline(room, saved)
    if not 0 <= position <= timeline["frames"]:
        raise ValueError("Place the playhead within the timeline")
    fps = Fraction(timeline["fps"])
    source_saved = read_room(source_room)
    if source_saved["version"] != 1:
        raise ValueError("The clipboard requires a version 1 project")
    source = source_saved["project"]
    project = saved["project"]
    rebase_media(source, source_room.parent, room.parent)
    originals = selected_groups(source, selection or [selected_clip])
    if not any(clip["id"].lower() == selected_clip.lower() for clip in originals):
        raise ValueError("The clipboard selection does not contain its primary clip")
    first = min(Fraction(str(clip["start"])) for clip in originals)
    copies = placed_clips(originals, position / fps - first)
    tracks = clipboard_tracks(project, source, copies, same_project)
    assets = clipboard_assets(project, source, copies, room.parent)
    for clip in copies:
        clip["trackID"] = tracks[clip["trackID"].lower()]
        if clip.get("assetID"):
            clip["assetID"] = assets[clip["assetID"].lower()]
        if clip.get("reversedFrom"):
            previous = clip["reversedFrom"]
            clip["reversedFrom"] = dict(previous, assetID=assets[previous["assetID"].lower()])
    paste_captions(source, project, originals, copies)
    overwrite_clips(project, copies)
    project["settingsLocked"] = True
    focus = next(copy["id"] for clip, copy in zip(originals, copies) if clip["id"].lower() == selected_clip.lower())
    end = max(frame(Fraction(str(clip["start"])) + Fraction(str(clip["duration"])), fps) for clip in copies)
    result = dict(write_project_copy(saved, room, destination), focusClip=focus, focusFrame=end)
    if selection is not None:
        result["focusClips"] = [copy["id"] for copy in copies]
    return result


def pull_track_left(project, track, first, distance):
    epsilon = Fraction(1, 1_000_000)
    locked = locked_tracks(project)
    if track in locked:
        return 0
    clips = project["clips"]
    starts = {clip["id"]: Fraction(str(clip["start"])) for clip in clips}
    following = [clip for clip in clips if clip["trackID"].lower() == track
                 and starts[clip["id"]] >= first - epsilon]
    ids = {clip["id"] for clip in following}
    links = {clip["linkID"].lower() for clip in following if clip.get("linkID")}
    moving = [clip for clip in clips if clip["trackID"].lower() not in locked
              and (clip["id"] in ids or (clip.get("linkID") or "").lower() in links)]
    if not moving:
        return 0

    moving_ids = {clip["id"] for clip in moving}
    stationary_ends = {}
    for clip in clips:
        if clip["id"] in moving_ids:
            continue
        end = starts[clip["id"]] + Fraction(str(clip["duration"]))
        stationary_ends.setdefault(clip["trackID"].lower(), []).append(end)
    for ends in stationary_ends.values():
        ends.sort()
    for clip in moving:
        start = starts[clip["id"]]
        ends = stationary_ends.get(clip["trackID"].lower(), ())
        previous = bisect_right(ends, start + epsilon)
        boundary = ends[previous - 1] if previous else 0
        distance = min(distance, start - boundary)
    if distance <= epsilon:
        return 0
    for clip in moving:
        clip["start"] = float(starts[clip["id"]] - distance)
    return distance


def close_gap_copy(room, destination, track_id, position):
    validate_copy_path(destination)
    saved = read_room(room)
    timeline = load_timeline(room, saved)
    if not 0 <= position < timeline["frames"]:
        raise ValueError("Choose a gap within the timeline")
    project = saved["project"]
    track = track_id.lower()
    if track in locked_tracks(project):
        raise ValueError("Unlock the track before closing its gaps")
    fps = Fraction(timeline["fps"])
    boundary = []
    for clip in project["clips"]:
        if clip["trackID"].lower() == track:
            start = Fraction(str(clip["start"]))
            boundary.append((start, start + Fraction(str(clip["duration"]))))
    if any(frame(start, fps) <= position < frame(end, fps) for start, end in boundary):
        raise ValueError("Choose an empty part of the track")
    before = max((end for _, end in boundary if frame(end, fps) <= position), default=Fraction(0))
    after = min((start for start, _ in boundary if frame(start, fps) > position), default=None)
    if after is None or after <= before:
        raise ValueError("There is no gap with a following clip on this track")
    if not pull_track_left(project, track, after, after - before):
        raise ValueError("A linked clip is blocked by an earlier clip or the start of the timeline")
    return write_project_copy(saved, room, destination)


def close_all_gaps_copy(room, destination, selected_clip):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    if selected_clip is None:
        locked = locked_tracks(project)
        tracks = [track["id"].lower() for track in project["videoTracks"] + project["audioTracks"]
                  if track["id"].lower() not in locked]
    else:
        tracks = [editable_clip(project, selected_clip)["trackID"].lower()]

    moved = False
    for track in tracks:
        clips = sorted((clip for clip in project["clips"] if clip["trackID"].lower() == track),
                       key=lambda clip: clip["start"])
        for previous, following in zip(clips, clips[1:]):
            end = Fraction(str(previous["start"])) + Fraction(str(previous["duration"]))
            start = Fraction(str(following["start"]))
            if start > end and pull_track_left(project, track, start, start - end):
                moved = True
    if not moved:
        raise ValueError("There are no gaps that can be closed on the chosen tracks")
    return write_project_copy(saved, room, destination)


def ripple_trim_copy(room, destination, position, selected_clip, head):
    validate_copy_path(destination)
    saved = read_room(room)
    timeline = load_timeline(room, saved)
    if not 0 <= position < timeline["frames"]:
        raise ValueError("Put the playhead inside a clip")
    fps = Fraction(timeline["fps"])
    cut = Fraction(position, 1) / fps
    project = saved["project"]
    locked = locked_tracks(project)
    tracks = {track["id"].lower() for track in project["videoTracks"] + project["audioTracks"]} - locked

    under = []
    for clip in project["clips"]:
        if clip["trackID"].lower() in tracks:
            start = Fraction(str(clip["start"]))
            end = start + Fraction(str(clip["duration"]))
            if frame(start, fps) < position < frame(end, fps):
                under.append((clip, start, end))
    if selected_clip is not None:
        key = selected_clip.lower()
        if not any(clip["id"].lower() == key for clip in project["clips"]):
            raise ValueError("The selected clip is no longer in the project")
        if any(clip["id"].lower() == key for clip, _, _ in under):
            tracks = {clip["trackID"].lower() for clip in selected_group(project, selected_clip)}
    edges = [(start, end) for clip, start, end in under if clip["trackID"].lower() in tracks]
    if not edges:
        raise ValueError("Put the playhead inside an unlocked clip")
    first = max(start for start, _ in edges) if head else cut
    last = cut if head else min(end for _, end in edges)
    if last - first < Fraction(1, 2) / fps:
        raise ValueError("The ripple trim must remove at least half a timeline frame")

    original_links = {clip["linkID"].lower(): clip["linkID"] for clip in project["clips"] if clip.get("linkID")}
    split_links = {}
    for edge in (first, last):
        crossing = [clip for clip in project["clips"]
                    if clip["trackID"].lower() in tracks and crosses_cut(clip, edge, fps)]
        for old, new in edit_clips(project, crossing, edge, fps, "split").items():
            split_links[new.lower()] = split_links.get(old, old)

    kept, shifted = [], []
    tolerance = Fraction(1, 2) / fps
    for clip in project["clips"]:
        if clip["trackID"].lower() in tracks:
            start = Fraction(str(clip["start"]))
            end = start + Fraction(str(clip["duration"]))
            if start >= first - tolerance and end <= last + tolerance:
                continue
            if start >= last - tolerance:
                clip["start"] = float(max(0, start - (last - first)))
                shifted.append(clip)
                continue
        kept.append(clip)

    # Reconnect surviving audio and video across staggered original boundaries.
    split_groups = set(split_links.values())
    earlier_links = {(clip.get("linkID") or "").lower() for clip in kept}
    replacement = {key: new_id() if key in earlier_links else original_links[key] for key in split_groups}
    for clip in shifted:
        link = (clip.get("linkID") or "").lower()
        original = split_links.get(link, link)
        if original in replacement:
            clip["linkID"] = replacement[original]
    project["clips"] = [*kept, *shifted]
    return dict(write_project_copy(saved, room, destination), focusFrame=frame(first, fps))


def unlink_copy(room, destination, selected_clip):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    selected = next((clip for clip in project["clips"]
                     if clip["id"].lower() == selected_clip.lower()), None)
    if selected is None or not selected.get("linkID"):
        raise ValueError("Select a linked clip")
    if selected["trackID"].lower() in locked_tracks(project):
        raise ValueError("The selected clip is on a locked track")
    link = selected["linkID"]
    group = [clip for clip in project["clips"] if same_link(clip, link)]
    for clip in group:
        clip.pop("linkID")
    return dict(write_project_copy(saved, room, destination), editResult={"clips": group})


def delete_copy(room, destination, selected_clip, ripple=False):
    result = delete_clips_copy(room, destination, [selected_clip], ripple=ripple)
    result.pop("editResult")
    return result


def delete_clips_copy(room, destination, selected_ids, *, ripple=False):
    validate_copy_path(destination)
    saved = read_room(room)
    load_timeline(room, saved)
    project = saved["project"]
    removed = selected_groups(project, selected_ids)
    removed_ids = [clip["id"] for clip in removed]
    removed_set = set(removed_ids)
    remaining = [clip for clip in project["clips"] if clip["id"] not in removed_set]
    if ripple:
        close_deleted_intervals(remaining, removed)
    project["clips"] = remaining
    return dict(write_project_copy(saved, room, destination),
                editResult={"deleted_ids": removed_ids, "count": len(removed_ids)})


def close_deleted_intervals(remaining, removed):
    # Work from right to left so earlier original edit boundaries remain valid.
    epsilon = Fraction(1, 1_000_000)
    for cut in sorted(removed, key=lambda clip: Fraction(str(clip["start"])), reverse=True):
        duration = Fraction(str(cut["duration"]))
        end = Fraction(str(cut["start"])) + duration
        track_id = cut["trackID"].lower()
        for clip in remaining:
            if clip["trackID"].lower() == track_id:
                start = Fraction(str(clip["start"]))
                if start >= end - epsilon:
                    clip["start"] = float(max(0, start - duration))


def media_number(value):
    try:
        number = Fraction(str(value))
        return number if number > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


SOURCE_COLOR_MODES = ("auto", "sdr", "hlg", "pq", "apple-log", "apple-log-2")
BT2020_TO_709 = ((1.6604910021, -0.5876411388, -0.0728498633),
                (-0.1245504745, 1.1328998971, -0.0083494226),
                (-0.0181507634, -0.1005788980, 1.1187296614))
APPLE_WIDE_TO_709 = ((1.7072803772, -0.5190199199, -0.1882604572),
                    (-0.1250107461, 1.3146623655, -0.1896516194),
                    (-0.0436243334, -0.1912143717, 1.2348387051))
SOURCE_MATRICES = {"bt709": "bt709", "smpte170m": "bt601", "bt470bg": "bt601",
                   "bt2020nc": "bt2020", "bt2020c": "bt2020"}


def detected_source_color(stream, container_tags):
    transfer = stream.get("color_transfer", "")
    mode = {"arib-std-b67": "hlg", "smpte2084": "pq"}.get(transfer, "sdr")
    tags = {**container_tags, **stream.get("tags", {})}
    for key, value in tags.items():
        key, value = key.casefold(), str(value).casefold()
        if "apple-log" in value or ("logtransferfunction" in key and "apple" in value):
            mode = "apple-log-2" if "apple-log2" in value or "wide-gamut" in value or value.endswith(" 2") else "apple-log"
            break
    pixel_format = stream.get("pix_fmt", "")
    return dict(mode=mode, matrix=SOURCE_MATRICES.get(stream.get("color_space")),
                range={"pc": "full", "tv": "limited"}.get(stream.get("color_range"), "auto"),
                alpha=pixel_format.startswith(("yuva", "gbrap")) or pixel_format in ("rgba", "bgra", "argb", "abgr"),
                stream=stream["index"])


def linear_source_value(value, mode):
    if mode == "hlg":
        light = value * value / 3 if value <= 0.5 else (math.exp((value - 0.55991073) / 0.17883277) + 0.28466892) / 12
        return light / 0.2647
    if mode == "pq":
        power = value ** (1 / 78.84375)
        return (max(0, power - 0.8359375) / (18.8515625 - 18.6875 * power)) ** (1 / 0.1593017578125) * 10000 / 203
    r0, knee, c = -0.05641088, 0.01, 47.28711236
    if value >= c * (knee - r0) ** 2:
        return 2 ** ((value - 0.69336945) / 0.08550479) - 0.00964052
    return math.sqrt(value / c) + r0


def rec709_signal(value):
    value = min(1, max(0, value))
    return 4.5 * value if value < 0.018 else 1.099 * value ** 0.45 - 0.099


def make_source_color_lut(mode, destination, target):
    if target == "hlg":
        matrix = (REC709_TO_BT2020 if mode == "sdr" else APPLE_WIDE_TO_BT2020 if mode == "apple-log-2"
                  else ((1, 0, 0), (0, 1, 0), (0, 0, 1)))
    else:
        matrix = APPLE_WIDE_TO_709 if mode == "apple-log-2" else BT2020_TO_709
    hdr = mode in ("hlg", "pq")
    knee = 0.85 if hdr else 0.9
    size = 64
    # Match the SDR normalization curves and highlight shoulder of the original Editroom.
    levels = [rec709_linear(i / (size - 1)) if mode == "sdr" else linear_source_value(i / (size - 1), mode)
              for i in range(size)]
    with destination.open("w", encoding="ascii", newline="\n") as cube:
        cube.write(f"LUT_3D_SIZE {size}\n")
        for blue in levels:
            for green in levels:
                for red in levels:
                    converted = [max(0, x * red + y * green + z * blue) for x, y, z in matrix]
                    if target == "hlg":
                        cube.write("{:.8f} {:.8f} {:.8f}\n".format(*(hlg_signal(value) for value in converted)))
                        continue
                    if hdr:
                        light = sum(component * weight for component, weight in zip(converted, (0.2126, 0.7152, 0.0722)))
                        if light > 1e-6:
                            mapped = 0.317 * light ** 0.88 + 0.0143 * min(1, light / 0.02)
                            converted = [mapped + (value / light * mapped - mapped) * 0.88 for value in converted]
                    peak = max(converted)
                    if peak > knee:
                        scale = (knee + (1 - knee) * -math.expm1(-(peak - knee) / (1 - knee))) / peak
                        converted = [value * scale for value in converted]
                    cube.write("{:.8f} {:.8f} {:.8f}\n".format(*(rec709_signal(value) for value in converted)))


REC709_TO_BT2020 = ((0.6274038959, 0.3292830384, 0.0433130657),
                   (0.0690972893, 0.9195403951, 0.0113623156),
                   (0.0163914389, 0.0880133079, 0.8955952532))
APPLE_WIDE_TO_BT2020 = ((1.0281009382, 0.0989788177, -0.1270797558),
                       (0.0025203419, 1.1708496434, -0.1733699856),
                       (-0.0220875732, -0.0640503834, 1.0861379566))


def rec709_linear(value):
    return value / 4.5 if value < 0.081 else ((value + 0.099) / 1.099) ** (1 / 0.45)


def hlg_signal(linear):
    scene = max(0.0, linear) * 0.2647
    if scene <= 1 / 12:
        return math.sqrt(3 * scene)
    return min(1.0, 0.17883277 * math.log(12 * scene - 0.28466892) + 0.55991073)


def hlg_graphic_color(color):
    values = [rec709_linear(float(color[key])) for key in "rgb"]
    channels = [hlg_signal(sum(component * coefficient for component, coefficient in zip(values, row)))
                for row in REC709_TO_BT2020]
    return dict(zip("rgba", [*channels, color["a"]]))


def hlg_graphic(style):
    converted = dict(style, color=hlg_graphic_color(style["color"]))
    for key in ("outline", "shadow"):
        effect = style.get(key)
        if effect and effect.get("on"):
            converted[key] = dict(effect, color=hlg_graphic_color(effect["color"]))
    return converted


def hlg_caption_segments(segments):
    result = []
    for segment in segments:
        caption = segment["caption"]
        settings = caption["style"]
        mapped = {key: hlg_graphic_color(settings[key]) for key in CAPTION_COLORS}
        result.append(dict(segment, caption=dict(caption, style=dict(settings, **mapped))))
    return result


def color_cache_directory():
    override = os.environ.get("EDITROOM_COLOR_CACHE")
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return (base / "Editroom" / "source-color").resolve()


def color_key(source, settings):
    return sha256(json.dumps([1, source.as_posix(), media_file_stamp(source), settings], sort_keys=True)
                  .encode("utf-8")).hexdigest()


def with_color_cache_file(cache, name, produce):
    path = cache / name
    if path.is_file():
        return path
    cache.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="editroom-color-", dir=cache) as directory:
        generated = Path(directory) / name
        produce(generated)
        try:
            publish_new_file(generated, path)
        except FileExistsError:
            if not path.is_file():
                raise
    return path


def source_color_normalized(source, settings, ffmpeg, cache, target):
    mode = settings["mode"]
    key = color_key(source, [target, settings])

    def make_proxy(destination):
        cube = with_color_cache_file(cache, f"{target}-{mode}-v1.cube",
                                     lambda path: make_source_color_lut(mode, path, target))
        # Run against a fixed, relative LUT path to avoid escaping Windows drive-letter paths in the filter.
        alpha = settings.get("alpha")
        rgb, output = ("gbrap16le", "yuva444p10le") if alpha else ("gbrp16le", "yuv444p10le")
        matrix = settings.get("matrix") or ("bt709" if mode == "sdr" else "bt2020")
        range_name = settings.get("range") or "auto"
        space, primaries, transfer = ("bt2020", "bt2020", "arib-std-b67") if target == "hlg" else (
            "bt709", "bt709", "bt709")
        signal_matrix = "bt2020nc" if target == "hlg" else "bt709"
        filters = (f"scale=in_color_matrix={matrix}:in_range={range_name}:out_range=full,format={rgb},"
                   f"lut3d=file={cube.name}:interp=tetrahedral,"
                   f"scale=out_color_matrix={space}:out_range=limited,format={output},"
                   f"setparams=range=limited:color_primaries={primaries}:color_trc={transfer}:colorspace={signal_matrix}")
        command = [find_tool(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-copyts",
                   "-start_at_zero", "-i", str(source), "-map", f"0:{settings['stream']}", "-map_metadata", "-1",
                   "-an", "-sn", "-dn", "-filter_threads", "2", "-vf", filters, "-fps_mode", "passthrough",
                   "-c:v", "ffv1", "-threads", "2", str(destination)]
        result = subprocess.run(command, cwd=cache, capture_output=True)
        if result.returncode:
            raise ValueError(f"Could not normalize the source colors of {source.name}: {process_details(result)}")

    return with_color_cache_file(cache, f"{target}-{key}.mkv", make_proxy)


def prepare_picture_sources(timeline, ffmpeg, ffprobe, seek_frame=None, *, hdr=False):
    cache = color_cache_directory()
    prepared = {}
    target = "hlg" if hdr else "sdr"

    def normalize(clip):
        if hdr and clip.get("still"):
            source = Path(clip["path"])
            settings = dict(mode="sdr", matrix="bt709", range="full", alpha=True, stream=0)
            converted = source_color_normalized(source, settings, ffmpeg, cache, target)
            return dict(clip, path=str(converted), frozenFrame=0)
        if "sourceColorMode" not in clip:
            return clip
        if seek_frame is not None and not clip["start"] <= seek_frame < clip["end"]:
            return clip
        source = Path(clip["path"])
        override = clip["sourceColorMode"]
        if not hdr and override == "sdr":
            return clip
        key = source, override
        if key not in prepared:
            known = clip.get("sourceColor")
            if known is None:
                metadata = with_color_cache_file(cache, f"{color_key(source, 'metadata')}.json", lambda target:
                    target.write_text(json.dumps(probe_source(find_tool(ffprobe), source).get("sourceColor")),
                                      encoding="utf-8"))
                known = json.loads(metadata.read_text(encoding="utf-8"))
                if known is None:
                    raise ValueError(f"No video color metadata was found in {source.name}")
            settings = dict(known, mode=override) if override != "auto" else known
            passthrough = (not hdr and settings["mode"] == "sdr") or (
                hdr and settings["mode"] == known["mode"] == "hlg" and known.get("matrix") == "bt2020")
            prepared[key] = clip["path"] if passthrough else str(
                source_color_normalized(source, settings, ffmpeg, cache, target))
        return dict(clip, path=prepared[key])

    return dict(timeline, tracks=[dict(track, clips=[normalize(clip) for clip in track["clips"]])
                                  if track["kind"] == "video" else track for track in timeline["tracks"]])


def probe_source(tool, source, active_file=None, *, download_audio=False):
    allowed = ["-format_whitelist", "aac,mov,mp3,wav,aiff,caf,flac,ogg"] if download_audio else []
    try:
        data = run_index_tool([tool, "-v", "error", "-protocol_whitelist", "file", *allowed, "-show_streams",
                               "-show_format", "-of", "json", "-i", str(source)], active_file, timeout=30)
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"Could not read media metadata: {source}") from error
    if data.returncode:
        raise ValueError(f"Could not read media metadata: {source}")
    info = json.loads(data.stdout)
    format_info = info.get("format", {})
    format_names = set(format_info.get("format_name", "").split(","))
    if format_names & {"hls", "dash", "concat"}:
        raise ValueError(f"Unsupported media format: {source}")
    video, audio = None, None
    for stream in info.get("streams", []):
        disposition = stream.get("disposition", {})
        if any(disposition.get(key) for key in ("attached_pic", "timed_thumbnails", "still_image")):
            continue
        kind = stream.get("codec_type")
        if kind == "video" and video is None:
            video = stream
        elif kind == "audio" and audio is None:
            audio = stream
    if download_audio and (video or not audio or format_info.get("format_name") not in DOWNLOAD_AUDIO_FORMATS):
        raise ValueError("The download must be a supported audio file")
    if not (video or audio):
        raise ValueError(f"No playable video or audio in: {source}")
    image_types = {"png_pipe", "jpeg_pipe", "webp_pipe", "bmp_pipe", "tiff_pipe", "image2"}
    image_extensions = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}
    if video and not audio and source.suffix.lower() in image_extensions and format_names & image_types:
        return dict(id=new_id(), path=str(source), name=source.stem, kind="image", duration=0,
                    hasAudio=False, width=video.get("width", 0), height=video.get("height", 0), fps=0)
    if format_names & image_types:
        raise ValueError(f"Unsupported still image format: {source}")

    container_duration = media_number(format_info.get("duration"))
    durations = [media_number(stream.get("duration")) or container_duration
                 for stream in (video, audio) if stream is not None]
    if any(duration is None for duration in durations):
        raise ValueError(f"Could not determine media duration: {source}")
    video = video or {}
    rate = media_number(video.get("avg_frame_rate")) or media_number(video.get("r_frame_rate"))
    result = dict(id=new_id(), path=str(source), name=source.stem, kind="video" if video else "audio",
                  duration=float(min(durations)), hasAudio=bool(audio), width=video.get("width", 0),
                  height=video.get("height", 0), fps=float(rate or 0))
    if video:
        result["sourceColor"] = detected_source_color(video, format_info.get("tags") or {})
    if download_audio:
        result["downloadFormat"] = DOWNLOAD_AUDIO_FORMATS[format_info["format_name"]]
    return result


def append_track(project, kind):
    tracks = project[kind + "Tracks"]
    solo = kind == "audio" and any(track.get("solo") for track in tracks)
    for track in tracks:
        if track.get("locked"):
            continue
        if kind == "video" and not track.get("hidden"):
            return track["id"]
        if kind == "audio" and not track.get("muted") and (not solo or track.get("solo")):
            if not track.get("duckUnder"):
                return track["id"]
    track = new_track(kind)
    track["solo"] = solo
    tracks.append(track)
    return track["id"]


def make_clip(kind, track_id, start, duration):
    return dict(id=new_id(), kind=kind, trackID=track_id,
                start=start, duration=duration, sourceStart=0, speed=1, fadeIn=0, fadeOut=0,
                gainDB=0, color=dict(r=0.16, g=0.16, b=0.2, a=1),
                text=dict(string="Text", fontName="Helvetica", bold=True, size=110,
                          color=dict(r=1, g=1, b=1, a=1), x=0.5, y=0.5))


def solid_color(color):
    channels = [float(color[key]) for key in "rgba"]
    if any(not math.isfinite(value) or not 0 <= value <= 1 for value in channels):
        raise ValueError("Solid color channels must be between 0 and 1")
    return "0x" + "".join(f"{round(value * 255):02x}" for value in channels)


def visual_spot(project, start_frame, length, fps, *, above_primary=False):
    best = None
    for track in project["videoTracks"][int(above_primary):]:
        if track.get("locked") or track.get("hidden"):
            continue
        intervals = []
        for clip in project["clips"]:
            if clip["trackID"].lower() == track["id"].lower():
                start = Fraction(str(clip["start"]))
                intervals.append((frame(start, fps), frame(start + Fraction(str(clip["duration"])), fps)))
        candidate = start_frame
        for head, tail in sorted(intervals):
            if candidate + length <= head:
                break
            candidate = max(candidate, tail)
        if best is None or candidate < best[1]:
            best = (track["id"], candidate)
    if best is not None:
        return best
    track = new_track("video")
    project["videoTracks"].append(track)
    return track["id"], start_frame


def title_style(style):
    text = style["string"]
    if not isinstance(text, str) or not text.strip():
        raise ValueError("A title needs text")
    x, y, size = (float(style[key]) for key in ("x", "y", "size"))
    if not all(math.isfinite(value) for value in (x, y, size)) or size <= 0:
        raise ValueError("Title position and size must be finite, with a positive size")
    solid_color(style["color"])
    outline = style.get("outline") or {}
    if outline.get("on"):
        outline_width = float(outline["width"])
        if not math.isfinite(outline_width) or outline_width < 0:
            raise ValueError("Title outline width must be finite and nonnegative")
        solid_color(outline["color"])
    shadow = style.get("shadow") or {}
    if shadow.get("on"):
        opacity, blur, distance = (float(shadow[key]) for key in ("opacity", "blur", "distance"))
        if not all(math.isfinite(value) for value in (opacity, blur, distance)) or not 0 <= opacity <= 1 or blur < 0:
            raise ValueError("Title shadow needs a finite distance, nonnegative blur, and opacity from 0 to 1")
        solid_color(shadow["color"])
    return style


def title_copy(room, destination, data, *, position=None, seconds=None, selected_clip=None,
               overlay=False, requested_track=None):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    style = json.loads(data)
    if not isinstance(style, dict):
        raise ValueError("Title style must be a JSON object")
    if selected_clip is not None:
        clip = editable_clip(project, selected_clip, "text")
        clip["text"] = title_style(dict(clip["text"], **style))
        return write_project_copy(saved, room, destination)

    timeline = load_timeline(room, saved)
    if position < 0 or (not overlay and position > timeline["frames"]):
        raise ValueError("Place the playhead within the timeline")
    fps = Fraction(timeline["fps"])
    length = frame(seconds, fps)
    if length < 1 or position + length > 2_147_483_647:
        raise ValueError("The title must occupy at least one frame and fit within the timeline")
    if requested_track is not None:
        track = media_placement_track(project, "video", requested_track)
        start = position
    else:
        track, start = visual_spot(project, position, length, fps, above_primary=overlay)
        if overlay and start != position:
            overlay_track = new_track("video")
            project["videoTracks"].append(overlay_track)
            track, start = overlay_track["id"], position
    clip = make_clip("text", track, float(start / fps), float(length / fps))
    clip["text"] = title_style(dict(clip["text"], **style))
    if requested_track is None:
        project["clips"].append(clip)
    else:
        overwrite_clips(project, [clip])
    project["settingsLocked"] = True
    track_number = next(index for index, item in enumerate(project["videoTracks"], 1) if item["id"] == track)
    added = dict(id=clip["id"], track=f"V{track_number}", start=clip["start"], end=float((start + length) / fps))
    return dict(write_project_copy(saved, room, destination), focusFrame=start, focusClip=clip["id"],
                editResult={"added": added, "clips": [clip]})


def title_style_request_copy(room, destination, clip_id, request):
    validate_copy_path(destination)
    saved = read_room(room)
    clip = editable_clip(saved["project"], clip_id, "text")
    if not isinstance(request, dict):
        raise ValueError("Give title style settings")
    updates = {}

    def set_number(target, key, field, low, high):
        if key in request:
            value = request[key]
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"Choose a numeric value for {key}")
            target[field] = min(high, max(low, value))

    def set_flag(target, key, field):
        if key in request:
            if type(request[key]) is not bool:
                raise ValueError(f"Choose true or false for {key}")
            target[field] = request[key]

    if "text" in request:
        updates["string"] = request["text"]
    if "font" in request:
        font = request["font"]
        if not isinstance(font, str):
            raise ValueError("Choose a font name")
        updates["fontName"] = "" if font.strip().lower() == "system" else font.strip()
    if "color" in request:
        updates["color"] = hexadecimal_color(request["color"])
    for key, low, high in (("size", 12, 600), ("x", 0, 1), ("y", 0, 1)):
        set_number(updates, key, key, low, high)
    set_flag(updates, "bold", "bold")

    black = dict(r=0, g=0, b=0, a=1)
    for effect, defaults, fields in (
            ("outline", dict(color=black, width=6), (("width", 1, 40),)),
            ("shadow", dict(color=black, opacity=0.6, blur=14, distance=5),
             (("opacity", 0, 1), ("blur", 0, 60), ("distance", 0, 60)))):
        changes = {}
        set_flag(changes, effect, "on")
        key = f"{effect}_color"
        if key in request:
            changes["color"] = hexadecimal_color(request[key])
        for field, low, high in fields:
            set_number(changes, f"{effect}_{field}", field, low, high)
        if changes:
            changes.setdefault("on", True)
            nested = dict(defaults, **(clip["text"].get(effect) or {}))
            nested.update(changes)
            updates[effect] = nested
    if not updates:
        raise ValueError("Give at least one title setting")
    clip["text"] = title_style(dict(clip["text"], **updates))
    return dict(write_project_copy(saved, room, destination), focusClip=clip["id"], editResult={"clips": [clip]})


def title_producer(root, identifier, style, length, width, height):
    duration = {"in": "0", "out": str(length - 1)}
    base, words = identifier + "_transparent", identifier + "_glyphs"
    scale = height / 1080
    x = round((float(style["x"]) - 0.5) * width)
    y = round((float(style["y"]) - 0.5) * height)
    blank = ET.SubElement(root, "producer", id=base, **duration)
    properties(blank, mlt_service="color", resource="0x00000000", length=length, eof="pause")
    glyphs = ET.SubElement(root, "producer", id=words, **duration)
    settings = dict(mlt_service="pango", resource="+", text=style["string"],
                    family=style["fontName"] or "Sans", align="centre",
                    size=max(1, round(float(style["size"]) * scale)),
                    weight=700 if style.get("bold") else 400,
                    fgcolour=solid_color(style["color"]), bgcolour="0x00000000", length=length)
    outline = style.get("outline") or {}
    if outline.get("on"):
        settings.update(outline=max(0, round(float(outline["width"]) * scale)),
                        olcolour=solid_color(outline["color"]))
    properties(glyphs, **settings)

    def composite_layer(tractor, layer, offset_x, offset_y, full_frame=False):
        blend = ET.SubElement(tractor, "transition", **duration)
        properties(blend, mlt_service="composite", a_track=0, b_track=layer, fill=int(full_frame), progressive=1,
                   geometry=f"{offset_x}/{offset_y}:{width}x{height}:100", halign="centre", valign="middle")

    layers = [base]
    shadow = style.get("shadow") or {}
    if shadow.get("on") and float(shadow["opacity"]) > 0:
        mask_id, background_id, shadow_id = (identifier + suffix for suffix in (
            "_shadow_glyphs", "_shadow_background", "_shadow"))
        color = shadow["color"]
        transparent = solid_color(dict(color, a=0))
        background = ET.SubElement(root, "producer", id=background_id, **duration)
        properties(background, mlt_service="color", resource=transparent, length=length, eof="pause")
        opacity = float(shadow["opacity"])
        mask_settings = dict(settings, fgcolour=solid_color(dict(color, a=opacity * style["color"].get("a", 1))),
                             bgcolour=transparent)
        if outline.get("on"):
            mask_settings["olcolour"] = solid_color(dict(color, a=opacity * outline["color"].get("a", 1)))
        mask = ET.SubElement(root, "producer", id=mask_id, **duration)
        properties(mask, **mask_settings)
        shadow_canvas = ET.SubElement(root, "tractor", id=shadow_id, **duration)
        for source in (background_id, mask_id):
            ET.SubElement(shadow_canvas, "track", producer=source, hide="audio")
        composite_layer(shadow_canvas, 1, x, y + round(float(shadow["distance"]) * scale))
        if float(shadow["blur"]) > 0:
            blur = ET.SubElement(shadow_canvas, "filter", **duration)
            radius = float(shadow["blur"]) * scale * 1000 / width
            properties(blur, mlt_service="box_blur", hradius=radius, vradius=radius, preserve_alpha=0)
        layers.append(shadow_id)

    layers.append(words)
    title = ET.SubElement(root, "tractor", id=identifier, **duration)
    for source in layers:
        ET.SubElement(title, "track", producer=source, hide="audio")
    if len(layers) == 3:
        composite_layer(title, 1, 0, 0, full_frame=True)
    composite_layer(title, len(layers) - 1, x, y)
    return title


def whisper_transcript(recognition):
    segments = recognition.get("transcription") if isinstance(recognition, dict) else None
    if not isinstance(segments, list):
        raise ValueError("Whisper did not return a timed transcript")
    words = []
    for segment in segments:
        text = segment["text"].strip()
        if not text:
            continue
        if words and re.fullmatch(r"[^\w\s]+", text):
            words[-1]["text"] += text
            continue
        offsets = segment["offsets"]
        start, end = (float(offsets[edge]) / 1000 for edge in ("from", "to"))
        if not (0 <= start < end and math.isfinite(end)):
            continue
        parts = text.split()
        width = (end - start) / len(parts)
        for index, part in enumerate(parts):
            words.append(dict(text=part, start=start + width * index, end=start + width * (index + 1)))
    return dict(language=recognition.get("result", {}).get("language", "und"), words=words)


def run_index_tool(arguments, active_file, timeout=None):
    if active_file is None:
        return subprocess.run(arguments, capture_output=True, timeout=timeout)
    if not active_file.is_file():
        raise InterruptedError("Background media indexing stopped")
    deadline = monotonic() + timeout if timeout is not None else None
    with subprocess.Popen(arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        while True:
            interval = min(0.4, max(0.01, deadline - monotonic())) if deadline is not None else 0.4
            try:
                stdout, stderr = process.communicate(timeout=interval)
                return subprocess.CompletedProcess(arguments, process.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                stopped = not active_file.is_file()
                expired = deadline is not None and monotonic() >= deadline
                if stopped or expired:
                    process.kill()
                    stdout, stderr = process.communicate()
                    if stopped:
                        raise InterruptedError("Background media indexing stopped")
                    raise subprocess.TimeoutExpired(arguments, timeout, output=stdout, stderr=stderr)


def recognize_transcript(room, asset, model, whisper, language, ffmpeg, active_file=None):
    media = media_location(asset, room.parent)
    if media is None:
        raise ValueError("Locate the original media before transcribing")
    if not model.is_file():
        raise ValueError(f"Whisper model not found: {model}")
    whisper = find_tool(whisper)

    with TemporaryDirectory(prefix="editroom-speech-") as directory:
        wav = Path(directory) / "speech.wav"
        output = Path(directory) / "transcript"
        decode = run_index_tool([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(media),
                                  "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)],
                                 active_file)
        if decode.returncode:
            raise ValueError("Could not decode the selected media's speech: " + process_details(decode))
        inference = run_index_tool([whisper, "--model", str(model), "--file", str(wav), "--language", language,
                                     "--max-len", "1", "--split-on-word", "--output-json", "--output-file", str(output)],
                                    active_file)
        result = output.with_suffix(".json")
        if inference.returncode or not result.is_file():
            raise ValueError("Whisper could not transcribe the selected media: " + process_details(inference))
        return whisper_transcript(json.loads(result.read_text(encoding="utf-8")))


def transcript_stamp(path):
    resolved = path.resolve(strict=True)
    info = resolved.stat()
    return (os.path.normcase(str(resolved)), info.st_size, info.st_mtime_ns)


def indexed_transcript_path(cache, source, model_stamp, language):
    stamp = json.dumps([1, transcript_stamp(source), model_stamp, language]).encode("utf-8")
    return cache / (sha256(stamp).hexdigest() + ".json")


def read_indexed_transcript(path):
    try:
        return transcript_data(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, KeyError, TypeError, ValueError):
        return None


def ensure_indexed_transcript(room, asset, cache, model, model_stamp, whisper, language, ffmpeg, active_file):
    source = media_location(asset, room.parent)
    if source is None:
        raise ValueError("Locate the original media before transcribing")
    destination = indexed_transcript_path(cache, source, model_stamp, language)
    existing = read_indexed_transcript(destination)
    if existing is not None:
        return existing, False
    data = transcript_data(recognize_transcript(room, asset, model, whisper, language, ffmpeg, active_file))
    current = media_location(asset, room.parent)
    if current is None or indexed_transcript_path(cache, current, transcript_stamp(model), language) != destination:
        raise ValueError("The media or speech model changed during recognition")
    cache.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="transcript-", dir=cache) as working:
        draft = Path(working) / "words.json"
        draft.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(draft, destination)
    return data, True


def source_transcript(room, identifier, include_words, cache, model, whisper, language, ffmpeg, active_file=None):
    project = read_room(room)["project"]
    asset = next((item for item in project["assets"] if item["id"].lower() == identifier.lower()), None)
    if asset is None:
        raise ValueError("The selected source is no longer in the library")
    duration = float(asset["duration"])
    result = dict(asset_id=asset["id"], name=asset["name"], duration=round(duration, 3))
    raw = asset.get("transcript")
    if raw is not None:
        transcript = transcript_data(raw)
    elif asset["kind"] == "image" or (asset["kind"] == "video" and not asset.get("hasAudio", True)):
        return dict(result, status="no_sound", note="The source has no sound.")
    elif media_location(asset, room.parent) is None:
        return dict(result, status="unavailable", note="Locate the original media before transcribing.")
    elif cache is None or model is None or not model.is_file():
        return dict(result, status="unavailable", note="Configure a local Whisper model in Editroom.")
    else:
        try:
            transcript, _ = ensure_indexed_transcript(room, asset, cache, model, transcript_stamp(model), whisper,
                                                       language, ffmpeg, active_file)
        except (OSError, ValueError) as error:
            return dict(result, status="failed", note=str(error))
    words = transcript["words"]
    if not words:
        return dict(result, status="no_speech", note="No speech was found in the source.")

    sentences, pauses = [], []
    sentence = None
    last_end = 0
    for index, word in enumerate(words):
        start, end, text = word["start"], word["end"], word["text"]
        if start - last_end >= 0.5:
            pauses.append(dict(start=round(last_end, 3), end=round(start, 3)))
        last_end = max(last_end, end)
        if sentence is None:
            sentence = dict(start=start, end=end, words=[text])
        else:
            sentence["end"] = max(sentence["end"], end)
            sentence["words"].append(text)
        if text.rstrip("\"'»”’)]").endswith((".", "?", "!", "。", "？", "！")):
            sentences.append(sentence)
            sentence = None
        elif index == len(words) - 1 or words[index + 1]["start"] - sentence["end"] >= 0.8:
            sentences.append(sentence)
            sentence = None
    if duration - last_end >= 0.5:
        pauses.append(dict(start=round(last_end, 3), end=round(duration, 3)))
    result.update(status="ready", language=transcript["language"], times="Seconds in the source file.",
                  sentences=[dict(start=round(s["start"], 3), end=round(s["end"], 3), text=" ".join(s["words"]))
                             for s in sentences], pauses=pauses)
    if include_words:
        result["words"] = [[round(word["start"], 3), round(word["end"], 3), word["text"]] for word in words]
    return result


def index_library_transcripts(room, cache, model, whisper, language, ffmpeg, active_file=None):
    cache.mkdir(parents=True, exist_ok=True)
    stamp = transcript_stamp(model)
    executable = find_tool(whisper)
    ready = created = failed = 0
    first_error = ""
    for asset in read_room(room)["project"]["assets"]:
        if active_file is not None and not active_file.is_file():
            break
        if asset["kind"] != "audio" and not (asset["kind"] == "video" and asset.get("hasAudio", True)):
            continue
        if asset.get("transcript") is not None:
            ready += 1
            continue
        source = media_location(asset, room.parent)
        if source is None:
            continue
        try:
            _, added = ensure_indexed_transcript(room, asset, cache, model, stamp, executable,
                                                   language, ffmpeg, active_file)
            if added:
                created += 1
            ready += 1
        except InterruptedError:
            break
        except (OSError, KeyError, TypeError, ValueError) as error:
            failed += 1
            if not first_error:
                first_error = f"{asset.get('name', source.name)}: {error}"
    return dict(indexed=ready, created=created, failed=failed, error=first_error)


def process_details(result):
    details = result.stderr.decode("utf-8", errors="replace").strip()
    if not details:
        details = result.stdout.decode("utf-8", errors="replace").strip()
    return "\n".join(details.splitlines()[-4:]) if details else f"exit code {result.returncode}"


def voice_isolation_settings(effect):
    if effect is None:
        return {}
    if not isinstance(effect, dict) or not isinstance(effect.get("on", True), bool):
        raise ValueError("Voice isolation needs a valid on or off setting")
    amount = float(effect.get("amount", 100))
    if not 0 <= amount <= 100:
        raise ValueError("Voice isolation must be between 0 and 100 percent")
    return dict(on=effect.get("on", True), amount=amount)


def media_file_stamp(source):
    details = source.stat()
    return [details.st_size, details.st_mtime_ns]


def voice_stem_location(asset, directory, source):
    stem = asset.get("voiceStem")
    if stem is None:
        return None
    if not isinstance(stem, dict) or not isinstance(stem.get("path"), str):
        raise ValueError("Invalid voice isolation cache reference")
    if stem.get("source") != media_file_stamp(source):
        return None
    return media_location(stem, directory)


def voice_source_filter(duration, rate):
    return f"aresample={rate}:async=1:first_pts=0,apad,atrim=duration={duration:.12g},asetpts=PTS-STARTPTS"


def run_audio_tool(command, failure):
    result = subprocess.run(command, capture_output=True)
    if result.returncode:
        raise ValueError(failure + ": " + process_details(result))


def separate_voice(source, duration, model, executable, cache, ffmpeg):
    ffmpeg, separator = find_tool(ffmpeg), find_tool(executable)
    if not model.is_file():
        raise ValueError(f"Voice separation model not found: {model}")
    source_stamp = media_file_stamp(source)
    recipe = [1, source.as_posix(), source_stamp, duration, model.as_posix(), media_file_stamp(model),
              separator, media_file_stamp(Path(separator))]
    key = sha256(json.dumps(recipe).encode("utf-8")).hexdigest()
    cache.mkdir(parents=True, exist_ok=True)
    destination = cache / f"vocals-{key}.wav"
    if destination.is_file():
        return dict(path=str(destination), source=source_stamp)

    with TemporaryDirectory(prefix="editroom-voice-", dir=cache) as directory:
        work = Path(directory)
        mix, vocals, rest = (work / f"{name}.wav" for name in ("input", "vocals", "accompaniment"))
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
        run_audio_tool([*command, "-copyts", "-start_at_zero", "-i", str(source), "-map", "0:a:0",
                        "-af", voice_source_filter(duration, 44100), "-ac", "2", "-c:a", "pcm_s16le", str(mix)],
                       "Could not decode audio for voice separation")
        threads = min(os.cpu_count() or 1, 4)
        run_audio_tool([separator, f"--num-threads={threads}", f"--uvr-model={model}", f"--input-wav={mix}",
                        f"--output-vocals-wav={vocals}", f"--output-accompaniment-wav={rest}"],
                       "Could not separate the voice")
        if not vocals.is_file():
            raise ValueError("The voice separation tool did not produce a vocal track")
        padded = work / "padded.wav"
        run_audio_tool([*command, "-i", str(vocals), "-map", "0:a:0", "-af", voice_source_filter(duration, 48000),
                        "-ac", "2", "-c:a", "pcm_s24le", str(padded)], "Could not read the isolated voice")
        if media_file_stamp(source) != source_stamp:
            raise ValueError("The source changed while voice isolation was running")
        try:
            publish_new_file(padded, destination)
        except FileExistsError:
            if not destination.is_file():
                raise
    return dict(path=str(destination), source=source_stamp)


def prepare_isolated_audio(timeline, working, ffmpeg, cache):
    def audio_path(clip):
        spec = clip.get("voiceIsolation")
        if not spec:
            return clip
        original, stem, amount, duration, name = spec
        if not stem:
            raise ValueError(f"Prepare voice isolation again for {name}, or turn it off before rendering audio")
        if amount == 100:
            return dict(clip, path=stem)
        key = original, stem, amount, duration
        if key not in cache:
            mixed = working / f"voice-mix-{len(cache)}.wav"
            ratio = amount / 100
            filters = (f"[0:a]{voice_source_filter(duration, 48000)},aformat=channel_layouts=stereo[original];"
                       f"[1:a]aformat=channel_layouts=stereo[voice];[original][voice]amix=inputs=2:"
                       f"weights='{1 - ratio:.12g} {ratio:.12g}':normalize=0:duration=first")
            run_audio_tool([find_tool(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-copyts",
                            "-start_at_zero", "-i", original, "-i", stem, "-filter_complex", filters,
                            "-c:a", "pcm_f32le", str(mixed)], "Could not mix the isolated voice")
            cache[key] = str(mixed)
        return dict(clip, path=cache[key])

    return dict(timeline, tracks=[dict(track, clips=[audio_path(clip) for clip in track["clips"]])
                                  if track["kind"] == "audio" else track for track in timeline["tracks"]])


def voice_isolation_copy(room, destination, selected_clip, enabled, amount, model, separator, cache, ffmpeg):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    selected, target = selected_sound(project, selected_clip)
    effect = voice_isolation_settings(dict(on=enabled, amount=float(amount)))
    prepare_voice_effect(room, project, target, effect, model, separator, cache, ffmpeg)
    target["voiceIsolation"] = effect
    return dict(write_project_copy(saved, room, destination), focusClip=selected["id"])


def prepare_voice_effect(room, project, target, effect, model, separator, cache, ffmpeg):
    asset = next(item for item in project["assets"] if item["id"].lower() == target["assetID"].lower())
    if effect["on"] and effect["amount"]:
        location = media_location(asset, room.parent)
        if location is None:
            raise ValueError("Locate the original media before preparing voice isolation")
        if voice_stem_location(asset, room.parent, location) is None:
            if model is None or cache is None:
                raise ValueError("Choose a voice separation model and a cache directory")
            asset["voiceStem"] = separate_voice(location, float(asset["duration"]), model.resolve(),
                                                separator, cache.resolve(), ffmpeg)


def transcript_tokens(value):
    normalized = unicodedata.normalize("NFKD", value.casefold())
    plain = "".join(char for char in normalized if not unicodedata.combining(char))
    spaced = re.sub(r"([\u3040-\u30ff\u3400-\u9fff\U00020000-\U0003134f])", r" \1 ", plain)
    return re.findall(r"[^\W_]+", spaced)


def source_transcript_matches(words, query):
    tokens = [(token, index) for index, word in enumerate(words) for token in transcript_tokens(word["text"])]
    width = len(query)
    for start in range(len(tokens) - width + 1):
        last = start + width - 1
        if not tokens[last][0].startswith(query[-1]):
            continue
        if all(tokens[start + offset][0] == token for offset, token in enumerate(query[:-1])):
            yield tokens[start][1], tokens[last][1]


def transcript_timeline_location(clips, asset_length, start, end, fps):
    locations = []
    for clip in clips:
        source_start = float(clip["sourceStart"])
        duration = Fraction(str(clip["duration"]))
        speed = playback_rate(clip.get("speed"))
        ramp = clip_ramp(clip, speed)
        source_end = float(clip_source_after(clip, duration, speed))
        first, last = (asset_length - end, asset_length - start) if clip.get("reversed") else (start, end)
        source = max(first, source_start)
        if source >= min(last, source_end):
            continue
        offset = ramp.span(source_start, source) if ramp else (source - source_start) / float(speed)
        index = frame(float(clip["start"]) + offset, fps)
        clip_start, clip_end = clip_frames(clip, fps)
        if clip_end > clip_start:
            locations.append((min(max(index, clip_start), clip_end - 1), clip["id"]))
    if not locations:
        return {}
    position, clip_id = min(locations)
    return dict(frame=position, clip=clip_id)


def decode_picture_samples(source, image, ffmpeg, width, height, interval, maximum, active_file=None):
    filters = (f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=bicubic,"
               f"crop={width}:{height},setsar=1,format=rgb24,showinfo")
    if not image:
        filters = f"select=isnan(prev_selected_t)+gte(t-prev_selected_t\\,{interval:.10g})," + filters
    options = ["-hide_banner", "-loglevel", "info", "-nostdin", "-copyts", "-start_at_zero",
               "-threads", "2", "-i", str(source), "-map", "0:V:0", "-an", "-sn", "-dn",
               "-filter_threads", "2", "-vf", filters, "-fps_mode", "passthrough",
               "-threads", "1", "-frames:v", str(1 if image else maximum), "-f", "rawvideo", "pipe:1"]
    result = run_index_tool([ffmpeg, *options], active_file)
    if result.returncode:
        raise ValueError(f"Could not sample {source.name}: {process_details(result)}")
    times = [float(m.group(1)) for m in re.finditer(rb"\bn:\s*\d+\s+pts:\s*-?\d+\s+pts_time:([-\d.eE+]+)",
                                                   result.stderr)]
    pixels = width * height * 3
    if not times or len(result.stdout) != len(times) * pixels:
        raise ValueError(f"Could not recover sample times for {source.name}")
    return times, result.stdout


def picture_quality(picture, width, height, previous):
    lights = []
    chroma = 0
    for red, green, blue in zip(picture[::3], picture[1::3], picture[2::3]):
        lights.append((54 * red + 183 * green + 19 * blue) >> 8)
        chroma += max(red, green, blue) - min(red, green, blue)
    count = len(lights)
    average = sum(lights) / (count * 255)
    clipped = sum(value <= 8 or value >= 247 for value in lights) / count
    edges = (4 * lights[index] - lights[index - 1] - lights[index + 1]
             - lights[index - width] - lights[index + width]
             for row in range(1, height - 1)
             for index in range(row * width + 1, (row + 1) * width - 1))
    detail = min(1, math.sqrt(sum(edge * edge for edge in edges) / ((width - 2) * (height - 2))) / 50)
    exposure = (1 - abs(average - 0.5) * 2) * (1 - clipped)
    color = min(1, chroma / (count * 90))
    motion = 0 if previous is None else sum(abs(a - b) for a, b in zip(lights, previous)) / (count * 255)
    steady = 1 - min(1, motion * 4)
    score = 0.43 * detail + 0.38 * exposure + 0.10 * color + 0.09 * steady
    return dict(brightness=average, detail=detail, steady=steady, score=score), lights


def picture_samples(source, image, duration, ffmpeg):
    width, height = 96, 54
    times, pixels = decode_picture_samples(source, image, ffmpeg, width, height, max(0.5, duration / 95), 96)
    size = width * height * 3
    previous = None
    samples = []
    for index, time in enumerate(times):
        quality, previous = picture_quality(pixels[index * size:(index + 1) * size], width, height, previous)
        samples.append(dict(quality, time=max(0, time)))
    return samples


def best_picture_moments(samples, duration, length):
    if duration <= 0:
        return [dict(start=0, end=0, score=round(samples[0]["score"], 3))]
    width = min(length, duration)
    starts = {min(sample["time"], duration - width) for sample in samples} | {0}
    candidates = []
    for start in starts:
        nearby = [sample["score"] for sample in samples if start <= sample["time"] < start + width]
        if nearby:
            candidates.append((sum(nearby) / len(nearby), start))
    moments = []
    for score, start in sorted(candidates, key=lambda candidate: (-candidate[0], candidate[1])):
        if any(abs(start - moment["start"]) < width / 2 for moment in moments):
            continue
        moments.append(dict(start=round(start, 3), end=round(start + width, 3), score=round(score, 3)))
        if len(moments) == 12:
            break
    return moments


def inspect_library_source(room, identifier, count, requested, ffmpeg):
    project = read_room(room)["project"]
    asset = next((item for item in project["assets"] if item["id"].lower() == identifier.lower()), None)
    if asset is None:
        raise ValueError("The selected source is no longer in the library")
    if asset["kind"] == "audio":
        raise ValueError("Choose a video or still image to view its pictures")
    source = media_location(asset, room.parent)
    if source is None:
        raise ValueError("Locate the source media before inspecting it")
    duration = max(0, float(asset["duration"]))
    rate = media_number(asset.get("fps")) or Fraction(30)
    latest = max(0, duration - float(1 / rate))
    still = asset["kind"] == "image"
    if still:
        times = [0]
    elif requested is not None:
        if not 1 <= len(requested) <= 12 or any(not math.isfinite(at) or at < 0 for at in requested):
            raise ValueError("Choose one to twelve non-negative source times")
        times = [min(at, latest) for at in requested]
    else:
        if not 1 <= count <= 12:
            raise ValueError("Choose one to twelve source frames")
        times = [min(latest, (index + 0.5) * duration / count) for index in range(count)]

    ffmpeg = find_tool(ffmpeg)
    maximum = "'min(iw,640)':'min(ih,640)'" if still else "320:180"
    pixel_format = "rgba" if still else "rgb24"
    filters = f"scale={maximum}:force_original_aspect_ratio=decrease,setsar=1,format={pixel_format},showinfo"
    frames, decoded = [], {}
    for at in times:
        if at not in decoded:
            args = [ffmpeg, "-hide_banner", "-loglevel", "info", "-nostdin", "-copyts", "-start_at_zero",
                    "-ss", f"{math.floor(at * 1_000_000) / 1_000_000:.6f}", "-i", str(source), "-map", "0:V:0", "-an", "-sn", "-dn", "-vf", filters,
                    "-frames:v", "1", "-fps_mode", "passthrough", "-threads", "1", "-c:v", "png",
                    "-f", "image2pipe", "pipe:1"]
            try:
                result = subprocess.run(args, capture_output=True, timeout=25)
            except subprocess.TimeoutExpired as error:
                raise ValueError(f"Timed out decoding a source frame from {source.name}") from error
            if result.returncode or not result.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError(f"Could not decode a source frame from {source.name}: {process_details(result)}")
            stamp = re.search(rb"\bn:\s*0\s+pts:\s*-?\d+\s+pts_time:([-\d.eE+]+)", result.stderr)
            if stamp is None:
                raise ValueError(f"Could not recover the source time from {source.name}")
            decoded[at] = dict(time=round(max(0, float(stamp.group(1))), 3),
                               image=b64encode(result.stdout).decode("ascii"))
        frames.append(decoded[at])
    return dict(asset_id=asset["id"], name=asset["name"], duration=round(duration, 3), still=still, frames=frames)


def analyze_library_media(room, identifier, moment_length, ffmpeg):
    if not math.isfinite(moment_length) or moment_length <= 0:
        raise ValueError("Choose a positive moment length")
    project = read_room(room)["project"]
    asset = next((asset for asset in project["assets"] if asset["id"].lower() == identifier.lower()), None)
    if asset is None:
        raise ValueError("The selected source is no longer in the library")
    source = media_location(asset, room.parent)
    if source is None:
        raise ValueError("Locate the source media before analyzing it")
    ffmpeg = find_tool(ffmpeg)
    duration = float(asset["duration"])
    cache = color_cache_directory().parent / "source-analysis"
    image = asset["kind"] == "image"
    mode = "beats" if asset["kind"] == "audio" else "pictures"
    recipe = color_key(source, ["source-analysis", 1, mode, image, duration])

    def prepare(destination):
        if mode == "beats":
            tempo, beats = detect_music_beats(source, 0, duration, ffmpeg)
            result = dict(bpm=round(tempo, 3), beat_length=round(60 / tempo, 3), beat_count=len(beats),
                          first_beat=round(beats[0][0], 3),
                          bar_starts=[round(at, 3) for at, bar in beats if bar][:80])
        else:
            result = picture_samples(source, image, duration, ffmpeg)
        destination.write_text(json.dumps(result), encoding="utf-8")

    indexed = with_color_cache_file(cache, recipe + ".json", prepare)
    result = json.loads(indexed.read_text(encoding="utf-8"))
    if mode == "beats":
        return result
    average = sum(sample["brightness"] for sample in result) / len(result)
    return dict(duration=round(duration, 3), average_brightness=round(average, 3),
                best_moments=best_picture_moments(result, duration, moment_length))


class SceneMatcher:
    side = 224
    embed_size = 512

    def __init__(self, folder):
        try:
            import numpy
            import onnxruntime
            from tokenizers import Tokenizer
        except ImportError as error:
            raise ValueError("Scene search needs a Python with NumPy, ONNX Runtime and Tokenizers") from error

        tokenizer_path = folder / "tokenizer.json"
        model_path = folder / "onnx" / "model_quantized.onnx"
        if not model_path.is_file():
            model_path = folder / "model_quantized.onnx"
        if not model_path.is_file() or not tokenizer_path.is_file():
            raise ValueError("Choose the TinyCLIP folder containing model_quantized.onnx and tokenizer.json")
        self.np = numpy
        self.recipe = [1, sha256(model_path.read_bytes()).hexdigest()]
        self.mean = numpy.asarray([0.48145466, 0.4578275, 0.40821073], dtype=numpy.float32)
        self.std = numpy.asarray([0.26862954, 0.26130258, 0.27577711], dtype=numpy.float32)
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = min(os.cpu_count() or 1, 4)
        try:
            self.tokenizer = Tokenizer.from_file(str(tokenizer_path))
            self.tokenizer.enable_truncation(max_length=77)
            end_token = "<|endoftext|>"
            self.tokenizer.enable_padding(pad_id=self.tokenizer.token_to_id(end_token), pad_token=end_token)
            self.session = onnxruntime.InferenceSession(str(model_path), sess_options=options,
                                                        providers=["CPUExecutionProvider"])
        except Exception as error:
            raise ValueError(f"Could not open the TinyCLIP model: {error}") from error

    def encode(self, texts):
        encoded = self.tokenizer.encode_batch(texts)
        return dict(input_ids=self.np.asarray([part.ids for part in encoded], dtype=self.np.int64),
                    attention_mask=self.np.asarray([part.attention_mask for part in encoded], dtype=self.np.int64))

    def vector(self, query):
        blank = self.np.zeros((1, 3, self.side, self.side), dtype=self.np.float32)
        inputs = self.encode([query, "a photo of " + query])
        rows, = self.session.run(["text_embeds"], dict(inputs, pixel_values=blank))
        unit = rows.mean(axis=0)
        return unit / self.np.linalg.norm(unit)

    def video_samples(self, source, image, duration, ffmpeg, active_file=None):
        return decode_picture_samples(source, image, ffmpeg, self.side, self.side,
                                      max(2, duration / 95), 96, active_file)

    def image_vectors(self, source, image, duration, ffmpeg, cache, active_file=None):
        if active_file is not None and not active_file.is_file():
            raise InterruptedError("Background media indexing stopped")
        settings = [self.recipe, image, duration]
        key = color_key(source, settings)
        created = False

        def make_vectors(destination):
            nonlocal created
            times, raw = self.video_samples(source, image, duration, ffmpeg, active_file)
            detector = self.encode([""])
            pixels = self.np.frombuffer(raw, dtype=self.np.uint8).reshape(-1, self.side, self.side, 3)
            chunks = []
            for first in range(0, len(times), 8):
                if active_file is not None and not active_file.is_file():
                    raise InterruptedError("Background media indexing stopped")
                floating = pixels[first:first + 8].astype(self.np.float32) / 255
                normal = (floating - self.mean) / self.std
                inputs = dict(detector, pixel_values=self.np.ascontiguousarray(normal.transpose(0, 3, 1, 2)))
                rows, = self.session.run(["image_embeds"], inputs)
                if rows.shape != (len(floating), self.embed_size):
                    raise ValueError("The scene model did not return valid image embeddings")
                normalized = rows / self.np.maximum(self.np.linalg.norm(rows, axis=1, keepdims=True), 1e-8)
                chunks.append(normalized)
            self.np.savez_compressed(destination, times=self.np.asarray(times), vectors=self.np.concatenate(chunks))
            created = True

        prepared = with_color_cache_file(cache, f"scene-{key}.npz", make_vectors)
        with self.np.load(prepared, allow_pickle=False) as archive:
            return archive["times"], archive["vectors"], created


def scene_sources(room, project):
    for asset in project["assets"]:
        if asset["kind"] in ("video", "image"):
            source = media_location(asset, room.parent)
            if source is not None:
                yield asset, source, asset["kind"] == "image", float(asset["duration"])


def index_project_scenes(room, model_folder, ffmpeg, active_file=None):
    project = read_room(room)["project"]
    sources = list(scene_sources(room, project))
    indexed = created = failed = 0
    first_error = ""
    if sources and (active_file is None or active_file.is_file()):
        model = SceneMatcher(model_folder)
        ffmpeg = find_tool(ffmpeg)
        cache = color_cache_directory().parent / "scene-search"
        for asset, source, image, duration in sources:
            try:
                _times, _vectors, new_entry = model.image_vectors(source, image, duration, ffmpeg, cache, active_file)
            except InterruptedError:
                break
            except (OSError, ValueError) as error:
                failed += 1
                if not first_error:
                    first_error = f"{asset.get('name', source.name)}: {error}"
            else:
                indexed += 1
                created += new_entry
    return dict(indexed=indexed, created=created, failed=failed, error=first_error)


def search_project_scenes(room, text, model_folder, ffmpeg, *, asset_ids=None):
    saved = read_room(room)
    project = saved["project"]
    if not text.strip():
        return dict(indexed=0, matches=[], truncated=False)
    model = SceneMatcher(model_folder)
    ffmpeg = find_tool(ffmpeg)
    query = model.vector(text.strip())
    fps = Fraction(str(project["fps"])).limit_denominator(1001)
    cache = color_cache_directory().parent / "scene-search"
    by_asset = {}
    for clip in project["clips"]:
        if clip["kind"] in ("video", "image") and clip.get("assetID"):
            by_asset.setdefault(clip["assetID"].lower(), []).append(clip)

    matches, failures = [], []
    indexed = 0
    for asset, source, image, duration in scene_sources(room, project):
        if asset_ids is not None and asset["id"].lower() not in asset_ids:
            continue
        try:
            times, vectors, _created = model.image_vectors(source, image, duration, ffmpeg, cache)
        except (OSError, ValueError) as error:
            failures.append(str(error))
            continue
        indexed += 1
        scores = vectors @ query
        # Nearby frames of a scene contribute one result.
        chosen = []
        for index in model.np.argsort(-scores, kind="stable"):
            position = max(0.0, float(times[index]))
            score = float(scores[index])
            if score < 0.16 or len(chosen) >= 4:
                break
            if any(abs(position - earlier) < 3.5 for earlier in chosen):
                continue
            chosen.append(position)
            clips = by_asset.get(asset["id"].lower(), [])
            if image:
                first = min((clip_frames(clip, fps)[0], clip["id"]) for clip in clips) if clips else None
                placement = dict(frame=first[0], clip=first[1]) if first is not None else {}
            else:
                placement = transcript_timeline_location([clip for clip in clips if plays_source(clip)],
                                                         duration, position, position + 1 / float(fps), fps)
            matches.append(dict(asset=asset["id"], name=asset["name"], path=source.as_posix(),
                                start=position, video=not image, image=image, score=score, **placement))
    if not indexed and failures:
        raise ValueError(failures[0])
    matches.sort(key=lambda item: (-item["score"], item["name"].casefold(), item["start"]))
    if matches:
        minimum = matches[0]["score"] - 0.10
        matches = [match for match in matches if match["score"] >= minimum]
    return dict(indexed=indexed, matches=matches[:60], truncated=len(matches) > 60, skipped=len(failures))


def search_project_transcripts(room, text, cache=None, model=None, language="auto", *, max_matches=200, per_asset=None):
    project = read_room(room)["project"]
    query = transcript_tokens(text)
    try:
        model_stamp = transcript_stamp(model) if model is not None else None
    except OSError:
        model_stamp = None
    assets = []
    for asset in project["assets"]:
        raw = asset.get("transcript")
        if raw is not None:
            assets.append((asset, transcript_data(raw)))
        elif model_stamp is not None:
            source = media_location(asset, room.parent)
            if source is None:
                continue
            try:
                cached = read_indexed_transcript(indexed_transcript_path(cache, source, model_stamp, language))
            except OSError:
                continue
            if cached is not None:
                assets.append((asset, cached))
    if not query:
        return dict(indexed=len(assets), matches=[], truncated=False)
    fps = Fraction(str(project["fps"])).limit_denominator(1001)
    by_asset = {}
    for clip in project["clips"]:
        if plays_source(clip) and clip.get("assetID"):
            by_asset.setdefault(clip["assetID"].lower(), []).append(clip)

    matches = []
    for asset, transcript in assets:
        identifier = asset["id"]
        words = transcript["words"]
        clips = by_asset.get(identifier.lower(), ())
        source = media_location(asset, room.parent)
        seen = set()
        for first, last in source_transcript_matches(words, query):
            if (first, last) in seen:
                continue
            seen.add((first, last))
            if per_asset is not None and len(seen) > per_asset:
                break
            if max_matches is not None and len(matches) == max_matches:
                return dict(indexed=len(assets), matches=matches, truncated=True)
            start, end = words[first]["start"], words[last]["end"]
            before, after = max(0, first - 3), min(len(words), last + 5)
            excerpt = " ".join(word["text"] for word in words[before:after])
            if before:
                excerpt = "…" + excerpt
            if after < len(words):
                excerpt += "…"
            location = transcript_timeline_location(clips, float(asset["duration"]), start, end, fps)
            matches.append(dict(asset=identifier, name=asset["name"], path=source.as_posix() if source else None,
                                video=asset["kind"] == "video", start=start, end=end, excerpt=excerpt, **location))
    return dict(indexed=len(assets), matches=matches, truncated=False)


def search_library(room, queries, scene_model, ffmpeg, cache, transcript_model, language):
    if not isinstance(queries, dict):
        raise ValueError("Give shows and/or said as text")
    shows, said = (queries.get(field, "") for field in ("shows", "said"))
    if not all(isinstance(query, str) and len(query) <= 512 for query in (shows, said)):
        raise ValueError("Use a short query for shows or said")
    shows, said = shows.strip(), said.strip()
    if not (shows or said):
        raise ValueError("Give shows and/or said")

    speech = {}
    picture = {}
    indexed = {}
    notes = []
    visual_truncated = False
    if said:
        spoken = search_project_transcripts(room, said, cache, transcript_model, language,
                                             max_matches=None, per_asset=10)
        indexed["speech"] = spoken["indexed"]
        for match in spoken["matches"]:
            result = {key: match[key] for key in ("start", "end", "frame", "clip") if key in match}
            result["words"] = match["excerpt"]
            speech.setdefault(match["asset"].lower(), []).append(result)
        if not spoken["indexed"]:
            notes.append("No speech transcripts are available yet.")
    if shows and scene_model is None:
        notes.append("Configure picture search in Editroom to search the images as well as file names.")
    if shows and scene_model is not None:
        indexed["pictures"] = 0
        if not said or speech:
            visual = search_project_scenes(room, shows, scene_model, ffmpeg,
                                           asset_ids=speech.keys() if said else None)
            indexed["pictures"] = visual["indexed"]
            visual_truncated = visual["truncated"]
            for match in visual["matches"]:
                picture.setdefault(match["asset"].lower(), []).append(
                    {"time": round(match["start"], 3), "score": round(match["score"], 4)})

    words = [word for word in transcript_tokens(shows) if word not in {"a", "an", "the", "of", "in", "on", "at", "with"}]
    found = []
    for asset in read_room(room)["project"]["assets"]:
        identifier = asset["id"].lower()
        if said and identifier not in speech:
            continue
        frames = picture.get(identifier)
        name = " ".join(transcript_tokens(asset["name"]))
        name_match = bool(words) and all(word in name for word in words)
        if shows and not (frames or name_match):
            continue
        hit = {"asset_id": asset["id"], "name": asset["name"]}
        if frames:
            hit["shows"] = frames
        if shows and name_match:
            hit["name_match"] = True
        if said:
            hit["said"] = speech[identifier]
        found.append(hit)
    if shows:
        found.sort(key=lambda hit: (-max((frame["score"] for frame in hit.get("shows", [])), default=0),
                                    not hit.get("name_match"), hit["name"].casefold()))
    result = dict(found=found[:100], indexed=indexed,
                  times="Seconds in each source file.", truncated=visual_truncated or len(found) > 100)
    if notes:
        result["note"] = " ".join(notes)
    return result


def attach_transcript_copy(room, destination, selected_clip, path):
    return caption_transcript_copy(room, destination, selected_clip,
                                   lambda _asset: json.loads(path.read_text(encoding="utf-8-sig")))


def selected_sound(project, selected_clip):
    group = selected_group(project, selected_clip)
    selected = next(clip for clip in group if clip["id"].lower() == selected_clip.lower())
    targets = [selected] if selected["kind"] == "audio" else [clip for clip in group if clip["kind"] == "audio"]
    if len(targets) != 1 or not plays_source(targets[0]):
        raise ValueError("Select a moving audio clip or a video with one linked audio clip")
    return selected, targets[0]


def caption_transcript_copy(room, destination, selected_clip, read_transcript):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    selected, target = selected_sound(project, selected_clip)
    asset = next(item for item in project["assets"] if item["id"].lower() == target["assetID"].lower())
    data = transcript_data(read_transcript(asset))
    if not data["words"]:
        raise ValueError("The transcript has no timed words")
    asset["transcript"] = data
    target["captioned"] = True
    if project.get("captions") is None:
        project["captions"] = dict(hidden=False, style={})
    return dict(write_project_copy(saved, room, destination), focusClip=selected["id"])


def caption_visibility_copy(room, destination, visible):
    validate_copy_path(destination)
    saved = read_room(room)
    track = saved["project"].get("captions")
    if not isinstance(track, dict):
        raise ValueError("This project has no caption track")
    track["hidden"] = not visible
    return write_project_copy(saved, room, destination)


def edit_caption_copy(room, destination, value):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    arguments = json.loads(value)
    if (project.get("captions") is None or not isinstance(arguments, dict)
            or not all(isinstance(arguments.get(key), str) for key in ("id", "text"))):
        raise ValueError("Choose a caption and enter its revised text")
    assets = {asset["id"].lower(): asset for asset in project["assets"]}
    block = next((block for block in caption_blocks(project, assets) if block["id"] == arguments["id"]), None)
    if block is None:
        raise ValueError("This caption is no longer in the project")
    apply_caption_text(project, block, arguments["text"])
    return write_project_copy(saved, room, destination)


def apply_caption_text(project, block, text):
    if any(ord(char) < 32 and char not in "\t\r\n" for char in text):
        raise ValueError("Caption text must not contain control characters")
    words = text.split()
    covered = list(dict.fromkeys(source for word in block["words"] for source in word["covers"]))
    fixes = caption_fixes(project)
    existing = [fix for fix in fixes.get(block["assetID"], [])
                if all(abs(float(fix["start"]) - source) >= 0.0005 for source in covered)]
    if len(words) == len(covered) or not words:
        existing.extend(dict(start=source, text=words[index] if words else "")
                        for index, source in enumerate(covered))
    else:
        existing.append(dict(start=covered[0], text=" ".join(words)))
        existing.extend(dict(start=source, text="", merged=True) for source in covered[1:])
    fixes[block["assetID"]] = sorted(existing, key=lambda fix: float(fix["start"]))
    set_caption_fixes(project, fixes)


def caption_summary(project):
    track = project.get("captions")
    if track is None:
        return None
    assets = {asset["id"].lower(): asset for asset in project["assets"]}
    blocks = caption_blocks(project, assets)
    style = caption_style(track.get("style") or {})
    return dict(hidden=track.get("hidden", False), size=style["size"], position=style["y"],
                highlight=style["highlight"], count=len(blocks),
                clip_ids=[clip["id"] for clip in project["clips"] if clip["kind"] == "audio"
                          and clip.get("captioned") and plays_source(clip)
                          and not (clip.get("reversed") or clip.get("reversedFrom"))],
                captions=[dict(start=round(block["start"], 3), end=round(block["end"], 3),
                               text=" ".join(word["text"] for word in block["words"])) for block in blocks[:60]])


def caption_request_copy(room, destination, request, read_transcript):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    if not isinstance(request, dict):
        raise ValueError("Give a caption request object")
    ids = request.get("clip_ids", [])
    if not isinstance(ids, list) or not all(isinstance(identifier, str) for identifier in ids):
        raise ValueError("Choose caption clips by ID")
    selected = {identifier.lower() for identifier in ids}
    clips = {clip["id"].lower(): clip for clip in project["clips"]}
    if selected - clips.keys():
        raise ValueError("A selected caption clip is no longer in the project")
    links = {(clips[identifier].get("linkID") or "").lower() for identifier in selected} - {""}
    sounds = [clip for clip in clips.values() if clip["kind"] == "audio" and plays_source(clip)]
    targets = [clip for clip in sounds
               if clip["id"].lower() in selected or (clip.get("linkID") or "").lower() in links]
    remove = request.get("remove", False)
    if type(remove) is not bool:
        raise ValueError("Choose whether to remove captions")
    if remove:
        for clip in targets if selected else clips.values():
            clip.pop("captioned", None)
        remaining = {(clip.get("assetID") or "").lower() for clip in sounds if clip.get("captioned")}
        if not remaining:
            project.pop("captions", None)
            project.pop("captionFixes", None)
        else:
            fixes = {key: value for key, value in caption_fixes(project).items() if key in remaining}
            if fixes:
                set_caption_fixes(project, fixes)
            else:
                project.pop("captionFixes", None)
        return dict(write_project_copy(saved, room, destination), editResult={"captions": caption_summary(project)})

    style = {}
    for name, key, low, high in (("size", "size", 28, 140), ("position", "y", 0.1, 0.95)):
        if name not in request:
            continue
        value = request[name]
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"Choose a numeric caption {name}")
        style[key] = min(high, max(low, value))
    for name in ("highlight", "hidden"):
        if name in request and type(request[name]) is not bool:
            raise ValueError(f"Choose true or false for caption {name}")
    if "highlight" in request:
        style["highlight"] = request["highlight"]
    corrections = request.get("edit", [])
    if not isinstance(corrections, list) or any(
            not isinstance(item, dict) or type(item.get("at")) not in (int, float)
            or not math.isfinite(item["at"]) or item["at"] < 0 or not isinstance(item.get("text"), str)
            for item in corrections):
        raise ValueError("Each caption correction needs a time and replacement text")

    assets = {asset["id"].lower(): asset for asset in project["assets"]}
    if not selected and project.get("captions") is None:
        voice_tracks = {(track.get("duckUnder") or "").lower() for track in project["audioTracks"]} - {""}
        targets = [clip for clip in sounds if clip["trackID"].lower() in voice_tracks
                   or assets.get((clip.get("assetID") or "").lower(), {}).get("kind") == "video"]
    locked = locked_tracks(project)
    targets = [clip for clip in targets if clip["trackID"].lower() not in locked]
    if not targets and (selected or project.get("captions") is None):
        raise ValueError("Choose clips with sound on unlocked tracks to generate captions")

    for target in targets:
        asset = assets[(target.get("assetID") or "").lower()]
        if asset.get("transcript") is None:
            asset["transcript"] = transcript_data(read_transcript(asset))
        target["captioned"] = True
    track = project.get("captions")
    if track is None:
        track = project["captions"] = dict(hidden=False, style={})
    if style:
        track["style"] = dict(track.get("style") or {}, **style)
    if "hidden" in request:
        track["hidden"] = request["hidden"]

    if corrections:
        blocks = caption_blocks(project, assets)
        for item in corrections:
            at = item["at"]
            block = next((block for block in blocks if block["start"] <= at < block["end"]), None)
            if block is None:
                block = min(blocks, key=lambda cue: abs(at - (cue["start"] + cue["end"]) / 2), default=None)
                if block is None or not block["start"] - 0.5 <= at < block["end"] + 0.5:
                    raise ValueError(f"No caption at {at:.2f} seconds")
            apply_caption_text(project, block, item["text"])
    return dict(write_project_copy(saved, room, destination), editResult={"captions": caption_summary(project)})


def caption_style_copy(room, destination, value):
    validate_copy_path(destination)
    saved = read_room(room)
    track = saved["project"].get("captions")
    if not isinstance(track, dict):
        raise ValueError("This project has no caption track")
    changes = json.loads(value)
    if not isinstance(changes, dict):
        raise ValueError("Caption style must be an object")
    style = dict(track.get("style") or {}, **changes)
    caption_style(style)
    track["style"] = style
    return write_project_copy(saved, room, destination)


def ass_color(color):
    red, green, blue, alpha = (round(255 * float(color[key])) for key in "rgba")
    return f"{255 - alpha:02X}", f"{blue:02X}{green:02X}{red:02X}"


def ass_timestamp(position, fps):
    centiseconds = int(position * 100 / fps)
    minutes, remainder = divmod(centiseconds, 6000)
    hours, minutes = divmod(minutes, 60)
    seconds, centiseconds = divmod(remainder, 100)
    return f"{hours}:{minutes:02}:{seconds:02}.{centiseconds:02}"


def ass_text(text):
    return text.replace("\\", "\\\u2060").replace("{", "\\{").replace("}", "\\}")


def write_captions(path, segments, width, height, fps):
    style = segments[0]["caption"]["style"]
    size = max(1, round(style["size"] * min(width, height) / 1080))
    border = max(1, round(size * 0.16)) if style["outline"] else 0
    margin = round(width * 0.07)
    x = round(width / 2)
    y = round(max(size * 0.7, min(height - size * 0.7, height * style["y"])))
    outline_alpha, outline_rgb = ass_color(style["outlineColor"])
    rows = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {width}", f"PlayResY: {height}",
        "WrapStyle: 0", "YCbCr Matrix: TV.709", "", "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Caption,Arial,{size},&H00FFFFFF,&H00FFFFFF,&H{outline_alpha}{outline_rgb},&H00000000,"
        f"-1,0,0,0,100,100,0,0,1,{border},0,5,{margin},{margin},0,1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    colors = {key: ass_color(style[key]) for key in ("textColor", "highlightColor")}
    for segment in segments:
        caption = segment["caption"]
        words = [rf"{{\pos({x},{y})}}"]
        for index, word in enumerate(caption["texts"]):
            alpha, rgb = colors["highlightColor" if index == caption["lit"] else "textColor"]
            words.append(rf"{{\1c&H{rgb}&\1a&H{alpha}&}}{ass_text(word)}")
        start, end = (ass_timestamp(segment[key], fps) for key in ("start", "end"))
        rows.append(f"Dialogue: 0,{start},{end},Caption,,0,0,0,,{words[0]}{' '.join(words[1:])}")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def hexadecimal_color(value):
    if not isinstance(value, str):
        raise ValueError("Choose a hexadecimal color such as #1A1A1A")
    text = value.strip().removeprefix("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?", text):
        raise ValueError("Use a hexadecimal color such as #1A1A1A")
    if len(text) == 6:
        text += "ff"
    return {key: int(text[index:index + 2], 16) / 255 for key, index in zip("rgba", (0, 2, 4, 6))}


def insert_solid_copy(room, destination, placement):
    validate_copy_path(destination)
    if not isinstance(placement, dict):
        raise ValueError("Give solid placement settings")
    start, duration = placement.get("start", 0), placement.get("duration", 3)
    if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in (start, duration)):
        raise ValueError("Choose a nonnegative start and duration")
    color = hexadecimal_color(placement.get("color", "#000000"))
    saved = read_room(room)
    project = saved["project"]
    fps = Fraction(load_timeline(room, saved)["fps"])
    position = frame(start, fps)
    length = max(1, frame(duration, fps))
    if position + length > 2_147_483_647:
        raise ValueError("The solid must fit within the timeline")
    if "track" in placement:
        track = placement["track"]
        if not isinstance(track, str) or not track.strip():
            raise ValueError("Choose a video track")
        track_id = media_placement_track(project, "video", track.strip())
    else:
        track_id, available = visual_spot(project, position, length, fps)
        if available != position:
            track = new_track("video")
            project["videoTracks"].append(track)
            track_id = track["id"]
    clip = make_clip("solid", track_id, float(position / fps), float(length / fps))
    clip["color"] = color
    overwrite_clips(project, [clip])
    project["settingsLocked"] = True
    return dict(write_project_copy(saved, room, destination), focusFrame=position, focusClip=clip["id"],
                editResult={"clips": [clip]})


def add_solid_copy(room, destination, position, length_seconds, color_text):
    validate_copy_path(destination)
    saved = read_room(room)
    timeline = load_timeline(room, saved)
    if not 0 <= position <= timeline["frames"]:
        raise ValueError("Place the playhead within the timeline")
    if not re.fullmatch(r"#[0-9a-fA-F]{8}", color_text):
        raise ValueError("Solid color must use #RRGGBBAA")
    color = hexadecimal_color(color_text)
    fps = Fraction(timeline["fps"])
    length = frame(length_seconds, fps)
    if length < 1:
        raise ValueError("A solid must last at least one frame")
    project = saved["project"]
    track_id, start = visual_spot(project, position, length, fps)
    clip = make_clip("solid", track_id, float(start / fps), float(length / fps))
    clip["color"] = color
    project["clips"].append(clip)
    project["settingsLocked"] = True
    result = write_project_copy(saved, room, destination)
    return dict(result, focusFrame=start)


def recolor_solid_copy(room, destination, clip_id, value):
    validate_copy_path(destination)
    saved = read_room(room)
    clip = editable_clip(saved["project"], clip_id, "solid")
    clip["color"] = hexadecimal_color(value)
    return dict(write_project_copy(saved, room, destination), focusClip=clip["id"], editResult={"clips": [clip]})


def relink_media_copy(room, destination, asset_id, replacement, ffprobe):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    key = asset_id.lower()
    asset = next((entry for entry in project["assets"] if entry["id"].lower() == key), None)
    if asset is None:
        raise ValueError("The selected asset is no longer in the project")
    replacement = replacement.resolve()
    if not replacement.is_file():
        raise ValueError(f"Media file does not exist: {replacement}")
    fresh = probe_source(find_tool(ffprobe), replacement)
    if fresh["kind"] != asset["kind"]:
        raise ValueError(f"The replacement must be {asset['kind']} media")
    clips = [clip for clip in project["clips"] if (clip.get("assetID") or "").lower() == key]
    if any(clip["kind"] == "audio" for clip in clips) and not fresh["hasAudio"]:
        raise ValueError("The replacement needs an audio stream for existing clips")
    duration = Fraction(str(fresh["duration"]))
    tolerance = Fraction(1, 1_000_000)
    for clip in clips:
        if clip.get("reversed") or clip.get("reversedFrom"):
            required = Fraction(str(asset["duration"]))
        else:
            required = Fraction(str(clip.get("sourceStart", 0)))
            if not clip.get("freeze"):
                required = clip_source_after(clip, Fraction(str(clip["duration"])))
        if asset["kind"] != "image" and required > duration + tolerance:
            raise ValueError("The replacement is too short for an existing timeline clip")

    for key in ("path", "duration", "width", "height", "fps", "hasAudio"):
        asset[key] = fresh[key]
    if "sourceColor" in fresh:
        asset["sourceColor"] = fresh["sourceColor"]
    for key in ("relativePath", "playablePath", "bookmark", "voiceStem"):
        asset.pop(key, None)
    return write_project_copy(saved, room, destination)


def make_asset_clips(asset, track, start, duration, audio_track=None, source_start=0):
    clips = [dict(make_clip(asset["kind"], track, start, duration), assetID=asset["id"], sourceStart=source_start)]
    if audio_track is not None:
        audio = dict(make_clip("audio", audio_track, start, duration), assetID=asset["id"], sourceStart=source_start)
        clips[0]["linkID"] = audio["linkID"] = new_id()
        clips.append(audio)
    return clips


def media_placement_track(project, kind, requested):
    if requested is None:
        return append_track(project, kind)
    if isinstance(requested, str):
        tracks = project[kind + "Tracks"]
        numbered = next((track for index, track in enumerate(tracks, 1)
                         if requested.upper() == f"{kind[0].upper()}{index}"
                         or requested.lower() == track["id"].lower()), None)
        if numbered is not None:
            if numbered.get("locked"):
                raise ValueError("The destination track is locked")
            return numbered["id"]
    raise ValueError(f"Choose a {kind} track for this media")


def companion_audio_track(project, first, length, fps):
    solo = any(track.get("solo") for track in project["audioTracks"])
    clips = {}
    for clip in project["clips"]:
        if clip["kind"] == "audio":
            clips.setdefault(clip["trackID"].lower(), []).append(clip_frames(clip, fps))
    for track in project["audioTracks"]:
        identifier = track["id"]
        if track.get("locked") or track.get("muted") or track.get("duckUnder") or (solo and not track.get("solo")):
            continue
        if all(end <= first or start >= first + length for start, end in clips.get(identifier.lower(), ())):
            return identifier
    track = new_track("audio")
    track["solo"] = solo
    project["audioTracks"].append(track)
    return track["id"]


def place_media_copy(room, destination, placement):
    validate_copy_path(destination)
    if not isinstance(placement, dict) or placement.keys() - {"asset_id", "start", "source_start", "duration", "track"}:
        raise ValueError("Choose media and its source range")
    asset_id = placement.get("asset_id")
    if not isinstance(asset_id, str) or not asset_id:
        raise ValueError("Choose a library item")
    for key in ("start", "source_start", "duration"):
        if key in placement:
            value = placement[key]
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"{key} must be a finite, non-negative time")

    saved = read_room(room)
    project = saved["project"]
    timeline = load_timeline(room, saved)
    fps = Fraction(timeline["fps"])
    asset = next((item for item in project["assets"] if item["id"].lower() == asset_id.lower()), None)
    if asset is None or asset["kind"] not in ("audio", "video", "image"):
        raise ValueError("The selected source is no longer in the library")
    track = media_placement_track(project, "audio" if asset["kind"] == "audio" else "video", placement.get("track"))
    if "start" in placement:
        first = frame(placement["start"], fps)
    else:
        first = max((clip_frames(item, fps)[1] for item in project["clips"]
                     if item["trackID"].lower() == track.lower()), default=0)

    if asset["kind"] == "image":
        source = 0
        length = frame(placement.get("duration", 5), fps)
    else:
        source = frame(placement.get("source_start", 0), fps)
        remaining = int(Fraction(str(asset["duration"])) * fps + Fraction(1, 1_000_000)) - source
        if remaining < 1:
            raise ValueError("The source in point is past the end of the media")
        length = min(frame(placement["duration"], fps), remaining) if "duration" in placement else remaining
    if length < 1 or first + length > 2_147_483_647:
        raise ValueError("The placement must fit within the timeline and last at least one frame")

    audio = None
    if asset["kind"] == "video" and asset.get("hasAudio"):
        audio = companion_audio_track(project, first, length, fps)
    clips = make_asset_clips(asset, track, float(first / fps), float(length / fps), audio, float(source / fps))
    overwrite_clips(project, clips)
    project["settingsLocked"] = True
    result = write_project_copy(saved, room, destination)
    labels = {item["id"]: f"{kind[0].upper()}{index}" for kind in ("video", "audio")
              for index, item in enumerate(project[kind + "Tracks"], 1)}
    added = [dict(id=clip["id"], track=labels[clip["trackID"]], start=clip["start"],
                  end=clip["start"] + clip["duration"]) for clip in clips]
    return dict(result, focusFrame=first, focusClip=clips[0]["id"], addedClips=added)


DOWNLOAD_AUDIO_FORMATS = {
    "aac": "aac", "mov,mp4,m4a,3gp,3g2,mj2": "m4a", "mp3": "mp3", "wav": "wav",
    "aiff": "aiff", "caf": "caf", "flac": "flac", "ogg": "ogg",
}
DOWNLOAD_MAX_BYTES = 200 * 1024 * 1024


class PublicMediaConnection(HTTPSConnection):
    def connect(self):
        addresses = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        last_error = None
        for family, kind, protocol, _, address in addresses:
            ip = ipaddress.ip_address(address[0].split("%", 1)[0])
            mapped = ip.ipv4_mapped if ip.version == 6 else None
            if not (mapped or ip).is_global or ip.is_multicast:
                continue
            raw = socket.socket(family, kind, protocol)
            raw.settimeout(self.timeout)
            try:
                raw.connect(address)
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
            except OSError as error:
                raw.close()
                last_error = error
        if last_error is not None:
            raise last_error
        raise ValueError("The media URL must resolve to a public address")


def fetch_audio_file(url, destination):
    deadline = monotonic() + 120
    for _ in range(6):
        target = urlsplit(url)
        if (target.scheme != "https" or not target.hostname or target.username is not None
                or target.password is not None or (target.port or 443) != 443):
            raise ValueError("Use a direct HTTPS audio URL")
        steps = target.path or "/"
        if target.query:
            steps += "?" + target.query
        timeout = min(15, deadline - monotonic())
        if timeout <= 0:
            raise ValueError("The audio download timed out")
        with closing(PublicMediaConnection(target.hostname, timeout=timeout)) as connection:
            connection.request("GET", steps, headers={"User-Agent": "Editroom", "Accept-Encoding": "identity"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                url = urljoin(url, response.getheader("Location"))
                continue
            if response.status != 200:
                raise ValueError(f"The audio download site returned HTTP {response.status}")
            mime = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
            if mime.startswith("text/") or mime in ("application/json", "application/xhtml+xml"):
                raise ValueError("Use a direct audio file link instead of a web page")
            expected = response.getheader("Content-Length", "")
            if expected.isdecimal() and int(expected) > DOWNLOAD_MAX_BYTES:
                raise ValueError("The audio file exceeds 200 MiB")
            received = 0
            with destination.open("wb") as output:
                while chunk := response.read1(65536):
                    received += len(chunk)
                    if received > DOWNLOAD_MAX_BYTES:
                        raise ValueError("The audio file exceeds 200 MiB")
                    if monotonic() > deadline:
                        raise ValueError("The audio download timed out")
                    output.write(chunk)
            if not received or (expected.isdecimal() and received != int(expected)):
                raise ValueError("The site sent empty or incomplete audio")
            return url
    raise ValueError("The audio URL redirects too many times")


def download_media_copy(room, destination, folder, request, ffprobe):
    validate_copy_path(destination)
    if not isinstance(request, dict):
        raise ValueError("Give an audio download request")
    source = request.get("url")
    if not isinstance(source, str) or not source.strip() or len(source) > 4096:
        raise ValueError("Enter a direct HTTPS audio URL")
    source = source.strip()
    metadata = {}
    for key, limit in (("name", 120), ("source_page", 4096), ("licence", 1024)):
        if key in request:
            value = request[key]
            if not isinstance(value, str) or len(value) > limit:
                raise ValueError(f"Choose a short text value for {key}")
            metadata[key] = value.strip()

    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".editroom-download-", dir=folder) as staging:
        audio = Path(staging) / "download"
        try:
            resolved = fetch_audio_file(source, audio)
        except (OSError, HTTPException) as error:
            raise ValueError(f"Could not download the audio: {error}") from error
        asset = probe_source(find_tool(ffprobe), audio, download_audio=True)
        if asset["duration"] < 1:
            raise ValueError("The audio file must play for at least one second")
        extension = asset.pop("downloadFormat")
        name = metadata.pop("name", "") or Path(unquote(urlsplit(resolved).path)).stem
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", name).strip(". ")[:80].rstrip(". ") or "Music"
        if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", name, re.IGNORECASE):
            name = "_" + name
        provenance = Path(staging) / "source.json"
        provenance.write_text(json.dumps(dict(metadata, url=source, downloaded_from=resolved,
                                               downloaded_at=datetime.now(timezone.utc).isoformat()),
                                         ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        saved = read_room(room)
        serial = 1
        while True:
            label = name if serial == 1 else f"{name} {serial}"
            output = folder / f"{label}.{extension}"
            note = output.with_suffix(output.suffix + ".source.json")
            if note.exists() or note.is_symlink():
                serial += 1
                continue
            try:
                publish_new_file(audio, output)
            except FileExistsError:
                serial += 1
                continue
            break
        note_written = False
        try:
            publish_new_file(provenance, note)
            note_written = True
            asset.update(name=output.stem, path=str(output))
            saved["project"]["assets"].append(asset)
            result = write_project_copy(saved, room, destination)
        except Exception:
            if note_written:
                note.unlink(missing_ok=True)
            output.unlink(missing_ok=True)
            raise
    return dict(result, editResult={"added": asset, "saved_to": str(output), "source_record": str(note)})


def collect_imported_assets(room, project, files, ffprobe, *, library_only=False, skip_unreadable=False,
                            active_file=None):
    ffprobe = find_tool(ffprobe)
    known_assets = {}
    for asset in project["assets"]:
        location = media_location(asset, room.parent)
        if location is not None:
            known_assets.setdefault(location, asset)

    imported, unreadable = [], []
    for source in files:
        source = source.resolve()
        try:
            if not source.is_file():
                raise ValueError(f"Media file does not exist: {source}")
            asset = known_assets.get(source)
            if library_only and asset is not None:
                continue
            metadata = probe_source(ffprobe, source, active_file)
        except InterruptedError:
            raise
        except (OSError, ValueError):
            if not skip_unreadable:
                raise
            unreadable.append(source)
            continue
        if asset is None:
            asset = known_assets[source] = metadata
            project["assets"].append(asset)
        if (asset["kind"], asset["hasAudio"]) != (metadata["kind"], metadata["hasAudio"]):
            raise ValueError(f"Media streams have changed since the project imported: {source}")
        imported.append((source, asset, metadata))
    return imported, unreadable


FOLDER_MEDIA_EXTENSIONS = {".mkv", ".webm", ".avi", ".flv", ".wmv", ".mts", ".m2ts", ".ts", ".mxf", ".ogv",
                           ".ogg", ".opus", ".flac", ".3gp", ".mpg", ".mpeg", ".vob", ".f4v", ".m4a", ".aiff",
                           ".heic", ".heif", ".tif", ".tiff"}
FOLDER_PACKAGE_EXTENSIONS = {".app", ".photoslibrary", ".photolibrary", ".fcpbundle", ".imovielibrary"}


def folder_media_paths(root, hidden, active_file=None):
    def available(entry):
        if entry.name.startswith(".") or entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
            return False
        try:
            attributes = getattr(entry.stat(), "st_file_attributes", 0)
        except OSError:
            return False
        return not attributes & stat.FILE_ATTRIBUTE_HIDDEN and not any(entry.is_relative_to(path) for path in hidden)

    for directory, subfolders, files in os.walk(root):
        if active_file is not None and not active_file.is_file():
            raise InterruptedError("Folder scan stopped")
        parent = Path(directory)
        subfolders[:] = sorted((name for name in subfolders
                                if Path(name).suffix.lower() not in FOLDER_PACKAGE_EXTENSIONS
                                and available(parent / name)), key=str.casefold)
        for name in sorted(files, key=str.casefold):
            source = parent / name
            media_type = mimetypes.guess_type(name, strict=False)[0] or ""
            supported = (source.suffix.lower() in FOLDER_MEDIA_EXTENSIONS
                         or media_type.startswith(("audio/", "video/", "image/")))
            if supported and available(source) and source.is_file():
                yield source


def linked_folder_import_copy(room, destination, selected_folders, ffprobe, active_file=None, *,
                              selected_files=(), scan_linked=True):
    validate_copy_path(destination)
    if active_file is not None and not active_file.is_file():
        raise InterruptedError("Folder scan stopped")
    saved = read_room(room)
    project = saved["project"]
    rebase_media(project, room.parent, room.parent)
    folders = list(project.get("folders") or ())
    before = tuple(folders)
    for selected in selected_folders:
        folder = selected.resolve()
        if not folder.is_dir():
            raise ValueError(f"Could not find the media folder: {selected}")
        if any(folder.is_relative_to(Path(entry["path"])) for entry in folders):
            continue
        folders = [entry for entry in folders if not Path(entry["path"]).is_relative_to(folder)]
        folders.append(dict(id=new_id(), path=str(folder)))
    if folders:
        project["folders"] = folders

    roots = [Path(entry["path"]) for entry in folders if Path(entry["path"]).is_dir()] if scan_linked else []
    hidden = [Path(value) for value in project.get("hiddenMedia") or ()]
    used = {(clip.get("assetID") or "").lower() for clip in project["clips"]}
    used.update((clip.get("reversedFrom", {}).get("assetID") or "").lower()
                for clip in project["clips"] if clip.get("reversedFrom"))
    missing = [asset for asset in project["assets"] if asset["id"].lower() not in used
               and media_location(asset, room.parent) is None
               and any(Path(asset["path"]).is_relative_to(root) for root in roots)]
    if missing:
        missing_ids = {asset["id"] for asset in missing}
        project["assets"] = [asset for asset in project["assets"] if asset["id"] not in missing_ids]

    files = (file for root in roots for file in folder_media_paths(root, hidden, active_file))
    imported, unreadable = collect_imported_assets(room, project, chain(selected_files, files), ffprobe,
                                                  library_only=True, skip_unreadable=True, active_file=active_file)
    if active_file is not None and not active_file.is_file():
        raise InterruptedError("Folder scan stopped")
    result = write_project_copy(saved, room, destination)
    return dict(result, unchangedImport=not (tuple(folders) != before or imported or missing),
                importedMedia=[asset for _, asset, _ in imported], skippedImport=len(unreadable))



def import_library_paths_copy(room, destination, paths, ffprobe):
    files, folders = [], []
    for path in paths:
        source = path.expanduser()
        if not source.is_absolute():
            raise ValueError(f"Use an absolute media path: {path}")
        if source.is_file():
            files.append(source)
        elif source.is_dir():
            folders.append(source)
        else:
            raise ValueError(f"No file or folder at {source}")
    return linked_folder_import_copy(room, destination, folders, ffprobe, selected_files=files,
                                     scan_linked=bool(folders))


def append_media_copy(room, destination, files, ffprobe, *, match_first_video=False, library_only=False):
    validate_copy_path(destination)
    saved = read_room(room)
    project = saved["project"]
    imported, _unreadable = collect_imported_assets(room, project, files, ffprobe, library_only=library_only)

    if library_only:
        return dict(write_project_copy(saved, room, destination), unchangedImport=not imported)

    suggestion = None
    if not project.get("settingsLocked"):
        for _, _, metadata in imported:
            matched = sequence_for_asset(metadata)
            if matched is None:
                continue
            project["settingsLocked"] = True
            width, height, rate = matched
            if (width, height) != (project["width"], project["height"]) or abs(float(rate) - project["fps"]) >= 0.001:
                if match_first_video:
                    project.update(width=width, height=height, fps=float(rate))
                else:
                    suggestion = dict(name=metadata["name"], width=width, height=height, fps=str(rate))
            break

    timeline = load_timeline(room, saved)
    fps = Fraction(timeline["fps"])
    start = first_frame = timeline["frames"]
    for source, asset, metadata in imported:
        if asset["kind"] == "image":
            length = frame(5, fps)
        else:
            duration = min(asset["duration"], metadata["duration"])
            length = int(Fraction(str(duration)) * fps + Fraction(1, 1_000_000))
        if length < 1:
            raise ValueError(f"Media is shorter than one project frame: {source}")
        start_time, clip_duration = float(start / fps), float(length / fps)
        track = append_track(project, "audio" if asset["kind"] == "audio" else "video")
        audio = append_track(project, "audio") if asset["kind"] == "video" and asset["hasAudio"] else None
        project["clips"].extend(make_asset_clips(asset, track, start_time, clip_duration, audio))
        start += length

    result = dict(write_project_copy(saved, room, destination), focusFrame=first_frame)
    if suggestion is not None:
        result["sequenceSuggestion"] = suggestion
    return result


def validate_copy_path(destination):
    if destination.suffix.lower() != ".room":
        raise ValueError("The edited copy must use the .room extension")
    if destination.exists():
        raise ValueError(f"Output already exists: {destination}")


def new_track(kind):
    return dict(id=new_id(), kind=kind, hidden=False, muted=False, gainDB=0,
                solo=False, locked=False, duckDB=-12)


def new_project(destination):
    validate_copy_path(destination)
    project = dict(width=1920, height=1080, fps=30, settingsLocked=False,
                   videoTracks=[new_track("video") for _ in range(2)],
                   audioTracks=[new_track("audio") for _ in range(2)], clips=[], assets=[])
    return write_room(dict(version=1, project=project), destination)


def working_copy(room, destination):
    validate_copy_path(destination)
    data = room.read_bytes()
    saved = json.loads(data.decode("utf-8-sig"))
    result = write_project_copy(saved, room, destination)
    return dict(result, documentHash=sha256(data).hexdigest())


def save_project_as(room, destination, in_frame=None, out_frame=None, *,
                    expected_hash=None, report_hash=False):
    if expected_hash is None:
        validate_copy_path(destination)
    elif destination.suffix.lower() not in (".room", ".cutplay"):
        raise ValueError("The project must have a .room or .cutplay extension")
    saved = read_room(room)
    timeline = load_timeline(room, saved)
    project = saved["project"]
    fps = Fraction(timeline["fps"])
    for key, position in (("inPoint", in_frame), ("outPoint", out_frame)):
        if position == -1:
            project.pop(key, None)
        elif position is not None:
            if not 0 <= position <= timeline["frames"]:
                raise ValueError(f"{key} must be within the timeline")
            project[key] = float(position / fps)
    return write_project_copy(saved, room, destination, expected_hash=expected_hash,
                              report_hash=report_hash)


MAGIC_PLAN_FIELDS = {
    "add_clip": (("asset_id",), ("start", "track", "source_start", "duration")),
    "split_clip": (("clip_id", "at"), ()),
    "trim_clip": (("clip_id",), ("start", "end")),
    "move_clip": (("clip_id", "start"), ("track",)),
    "set_speed": (("clip_id", "speed"), ()),
    "delete_clips": (("clip_ids",), ("ripple",)),
    "set_transition": (("clip_id",), ("kind", "duration")),
    "add_marker": (("at",), ()),
    "add_title": (("text",), ("start", "duration", "track")),
    "set_sequence": ((), ("width", "height", "fps", "hdr")),
}


def magic_prompt_context(project, playhead, selection):
    assets = {asset["id"].lower(): asset.get("name", "") for asset in project["assets"]}
    tracks = {}
    for kind in ("video", "audio"):
        for index, track in enumerate(project[f"{kind}Tracks"], 1):
            tracks[track["id"].lower()] = (f"{kind[0].upper()}{index}", bool(track.get("locked")))
    ordered = sorted(project["clips"], key=lambda clip: (clip["start"], clip["trackID"]))
    selection = selection.lower() if isinstance(selection, str) else ""

    def distance(clip):
        start = clip["start"]
        return clip["id"].lower() != selection, max(start - playhead, playhead - start - clip["duration"], 0)

    # Keep the selection and the clips nearest the playhead when the model cannot see the whole edit.
    closest = sorted(ordered, key=distance)[:80]
    clip_ids = {}
    rows = []
    for index, clip in enumerate(sorted(closest, key=lambda item: item["start"]), 1):
        alias = f"c{index}"
        clip_ids[alias] = clip["id"]
        track, locked = tracks[clip["trackID"].lower()]
        asset = assets.get((clip.get("assetID") or "").lower(), "")
        rows.append([alias, track, locked, clip["kind"], round(clip["start"], 3),
                     round(clip["start"] + clip["duration"], 3), asset[:100], clip["id"].lower() == selection])
    markers = sorted(project.get("markers") or (), key=lambda marker: abs(marker["time"] - playhead))
    media_ids = {}
    media = []
    for index, asset in enumerate(project["assets"][:60], 1):
        alias = f"m{index}"
        media_ids[alias] = asset["id"]
        media.append([alias, (asset.get("name") or "")[:100], asset["kind"], round(asset.get("duration", 0), 3)])
    context = {
        "playhead": playhead,
        "mediaColumns": ["id", "name", "kind", "duration"],
        "media": media,
        "omittedMedia": len(project["assets"]) - len(media),
        "duration": round(max((clip["start"] + clip["duration"] for clip in ordered), default=0), 3),
        "sequence": {key: project[key] for key in ("width", "height", "fps")},
        "clipColumns": ["id", "track", "locked", "kind", "start", "end", "media", "selected"],
        "clips": rows,
        "omittedClips": len(ordered) - len(rows),
        "tracks": list(tracks.values()),
        "markers": [[round(marker["time"], 3), (marker.get("name") or "")[:100]] for marker in markers[:25]],
    }
    return context, clip_ids, {alias: key for key, (alias, _) in tracks.items()}, media_ids


def magic_response_schema():
    string = {"type": "string"}
    number = {"type": "number"}
    integer = {"type": "integer"}
    boolean = {"type": "boolean"}
    fields = {
        "asset_id": string, "clip_id": string, "clip_ids": {"type": "array", "items": string},
        "track": string, "text": string, "ripple": boolean, "hdr": boolean,
        "width": integer, "height": integer,
        "kind": {"enum": ["none", "dipToBlack", "dissolve", "wipe"]},
    }
    steps = []
    for tool, (required, optional) in MAGIC_PLAN_FIELDS.items():
        properties = {"tool": {"const": tool}}
        properties.update({name: fields.get(name, number) for name in (*required, *optional)})
        steps.append({"type": "object", "properties": properties,
                      "required": ["tool", *required], "additionalProperties": False})
    return {"type": "object", "properties": {"steps": {"type": "array", "items": {"anyOf": steps}, "maxItems": 100},
                                             "message": string},
            "required": ["steps", "message"], "additionalProperties": False}


def magic_model_reply(model, port, context, request):
    instructions = (
        "Turn the request into an Editroom timeline edit plan. Output one JSON object with steps and message. "
        "Use only listed tools and fields. Each step is an object with a tool field and its arguments. "
        "Use the listed clip IDs (c1, c2, …), media IDs (m1, m2, …) and track IDs (V1, A1, …). "
        "Use timeline seconds for time fields, except source_start, which is measured from the start of the file. "
        "Resolve 'here' with playhead and 'selected clip' with the selected column. Never target a locked track. "
        "When the request cannot be done with the tools or the available project context, return an empty steps "
        "array and explain why in message. Do not use file paths or invent clip IDs. "
        "For example: {\"steps\":[{\"tool\":\"add_marker\",\"at\":1.25}],\"message\":\"\"}.\n"
        "Transition kinds are none, dipToBlack, dissolve and wipe. Speed is a multiplier (0.5 is half speed). "
        "Tool arguments below show optional fields in square brackets.\n"
        + "\n".join(f"{name}: {', '.join((*required, *(f'[{field}]' for field in optional)))}"
                    for name, (required, optional) in MAGIC_PLAN_FIELDS.items())
    )
    payload = json.dumps({
        "model": model, "stream": False, "format": magic_response_schema(),
        "options": {"temperature": 0, "num_ctx": 8192},
        "messages": [{"role": "system", "content": instructions},
                     {"role": "user", "content": json.dumps({"request": request, "timeline": context},
                                                           ensure_ascii=False, separators=(",", ":"))}],
    }, ensure_ascii=False).encode("utf-8")
    connection = HTTPConnection("127.0.0.1", port, timeout=180)
    try:
        connection.request("POST", "/api/chat", body=payload, headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        data = response.read((1 << 20) + 1)
        if len(data) > 1 << 20:
            raise ValueError("Ollama returned too much data")
        raw = json.loads(data)
        if not isinstance(raw, dict):
            raise ValueError("Ollama returned an invalid response")
        if response.status != 200:
            detail = str(raw.get("error") or response.reason)[:320]
            raise ValueError(f"Ollama could not use {model!r}: {detail}")
        message = raw.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            raise ValueError("Ollama returned an invalid response")
        return json.loads(message["content"])
    except (OSError, HTTPException) as error:
        raise ValueError(f"Could not reach local Ollama at 127.0.0.1:{port}. Start Ollama and try again.") from error
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("Ollama returned an invalid JSON plan. Try a more specific request.") from error
    finally:
        connection.close()


def generate_magic_plan(room, options_file):
    if options_file.stat().st_size > 32 * 1024:
        raise ValueError("The Magic request file exceeds 32 KiB")
    options = json.loads(options_file.read_text(encoding="utf-8"))
    if not isinstance(options, dict):
        raise ValueError("Invalid Magic request")
    request = options.get("request")
    model = options.get("model")
    if not isinstance(request, str) or not request.strip() or len(request) > 4000:
        raise ValueError("Describe the edit in 1 to 4000 characters")
    if (not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}", model)
            or re.search(r"(?:[:-]cloud)$", model, re.I)):
        raise ValueError("Choose the name of an installed local Ollama model")
    playhead = options.get("playhead", 0)
    port = options.get("port", 11434)
    if type(playhead) not in (int, float) or not math.isfinite(playhead) or playhead < 0:
        raise ValueError("Invalid playhead time")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid local Ollama port")
    context, clip_ids, track_ids, media_ids = magic_prompt_context(read_room(room)["project"], playhead, options.get("selection"))
    result = magic_model_reply(model, port, context, request.strip())
    steps = result.get("steps") if isinstance(result, dict) else None
    if not isinstance(steps, list) or len(steps) > 100 or not all(isinstance(step, dict) for step in steps):
        raise ValueError("Ollama returned an invalid edit plan. Try a more specific request.")
    if not steps:
        message = result.get("message")
        raise ValueError(message[:320] if isinstance(message, str) and message.strip()
                         else "The local model did not find any edits to suggest")
    try:
        for step in steps:
            if "clip_id" in step:
                step["clip_id"] = clip_ids[step["clip_id"]]
            if "clip_ids" in step and isinstance(step["clip_ids"], list):
                step["clip_ids"] = [clip_ids[alias] for alias in step["clip_ids"]]
            if "asset_id" in step:
                step["asset_id"] = media_ids[step["asset_id"]]
            if "track" in step:
                step["track"] = track_ids[step["track"]]
    except (KeyError, TypeError) as error:
        raise ValueError("Ollama referred to a clip, track, or media item outside the available timeline") from error
    plan = {"steps": steps}
    try:
        payload = json.dumps(plan, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (UnicodeError, ValueError) as error:
        raise ValueError("Ollama returned invalid text or numbers in the edit plan") from error
    if len(payload) > 256 * 1024:
        raise ValueError("The suggested edit plan exceeds 256 KiB")
    return plan


def rough_cut_music(room, project, requested, seconds, ffmpeg):
    if requested is not None and not isinstance(requested, str):
        raise ValueError("Choose an audio file for the music")
    if requested == "":
        return None

    sources = [(asset, media_location(asset, room.parent)) for asset in project["assets"] if asset["kind"] == "audio"]
    if requested:
        sources = [(asset, path) for asset, path in sources if asset["id"].lower() == requested.lower()]
        if not sources or sources[0][1] is None:
            raise ValueError("Choose a playable audio file for the music")
    else:
        sources = [(asset, path) for asset, path in sources if path is not None and not asset.get("transcript")]
        sources.sort(key=lambda pair: (float(pair[0]["duration"]) < seconds,
                                       abs(float(pair[0]["duration"]) - seconds)))

    for asset, path in sources:
        duration = float(asset["duration"])
        cache = color_cache_directory().parent / "source-analysis"
        recipe = color_key(path, ["rough-cut-beats", 1, duration])

        def prepare(destination):
            try:
                _, beats = detect_music_beats(path, 0, duration, ffmpeg)
            except ValueError:
                beats = []
            destination.write_text(json.dumps(beats), encoding="utf-8")

        beats = json.loads(with_color_cache_file(cache, recipe + ".json", prepare).read_text(encoding="utf-8"))
        if beats or requested:
            return asset, duration, beats
    return None


def suggest_library_cut(room, options_path, ffmpeg):
    if options_path.stat().st_size > 32 * 1024:
        raise ValueError("The automatic edit options exceed 32 KiB")
    options = json.loads(options_path.read_text(encoding="utf-8-sig"))
    if not isinstance(options, dict) or set(options) - {"seconds", "pace", "music_id", "title"}:
        raise ValueError("Choose the duration, pacing, music, or title for the automatic edit")
    project = read_room(room)["project"]
    fps = Fraction(str(project["fps"])).limit_denominator(1001)
    pace = {"calm": 3.0, "normal": 1.8, "fast": 1.0}
    pacing = options.get("pace", "normal")
    if not isinstance(pacing, str) or pacing not in pace:
        raise ValueError("Choose calm, normal, or fast pacing")
    sources = [asset for asset, _path, _image, _duration in scene_sources(room, project)]
    if not sources:
        raise ValueError("Add a playable video or image to the media library")
    default_length = sum(min(float(asset["duration"]), pace[pacing]) if asset["kind"] == "video" else pace[pacing]
                         for asset in sources)
    seconds = options.get("seconds", min(30, default_length))
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Choose a positive duration for the cut")
    total = frame(seconds, fps)
    if not 1 <= total <= 2_147_483_647:
        raise ValueError("The cut must fit within the timeline and last at least one frame")
    title = options.get("title", "")
    if not isinstance(title, str):
        raise ValueError("Use text for the automatic title")
    title = title.strip()

    locked = locked_tracks(project)
    removed = [clip["id"] for clip in project["clips"] if clip["trackID"].lower() not in locked]
    steps = [dict(tool="delete_clips", clip_ids=removed)] if removed else []
    ffmpeg = find_tool(ffmpeg)
    music = rough_cut_music(room, project, options.get("music_id"), seconds, ffmpeg)
    beat_grid = []
    if music:
        asset, duration, beats = music
        first = next((at for at, bar in beats if bar), beats[0][0]) if beats else 0
        entrance = frame(first, fps)
        available = int(Fraction(str(duration)) * fps + Fraction(1, 1_000_000)) - entrance
        if available > 0:
            steps.append(dict(tool="add_clip", asset_id=asset["id"], start=0, source_start=float(entrance / fps),
                              duration=float(min(total, available) / fps)))
            beat_grid = sorted({frame(at, fps) - entrance for at, _ in beats if frame(at, fps) > entrance})

    minimum = max(1, frame(0.5, fps))
    reserved = len(steps) + bool(title)
    nominal = max(minimum, frame(pace[pacing], fps), math.ceil(total / (100 - reserved)))
    candidates = []
    failures = []
    for asset in sources:
        if asset["kind"] == "image":
            candidates.append((asset, total, [0]))
        else:
            duration = int(Fraction(str(asset["duration"])) * fps + Fraction(1, 1_000_000))
            if duration > 0:
                try:
                    preview = analyze_library_media(room, asset["id"], float(nominal / fps), ffmpeg)
                except (OSError, ValueError) as error:
                    failures.append(str(error))
                    continue
                starts = [frame(moment["start"], fps) for moment in preview["best_moments"]]
                candidates.append((asset, duration, starts or [0]))
    if not candidates:
        raise ValueError(failures[0] if failures else "The source videos are shorter than one timeline frame")
    used = {}
    cursor = 0
    for index in range(100 - reserved):
        if cursor >= total:
            break
        asset, available, starts = candidates[index % len(candidates)]
        count = min(nominal, total - cursor, available)
        if beat_grid and cursor + count < total:
            end = bisect_right(beat_grid, cursor + count)
            if end and beat_grid[end - 1] - cursor >= min(count, max(minimum, count // 2)):
                count = beat_grid[end - 1] - cursor
        ranges = used.setdefault(asset["id"], [])
        adjusted = [min(start, available - count) for start in starts]
        distinct = next((point for point in adjusted if all(point + count <= lower or point >= upper
                                                            for lower, upper in ranges)), None)
        if distinct is None:
            distinct = next((point for point in adjusted if all(point != lower for lower, _ in ranges)), adjusted[0])
        source = distinct
        ranges.append((source, source + count))
        steps.append(dict(tool="add_clip", asset_id=asset["id"], start=float(cursor / fps),
                          source_start=float(source / fps), duration=float(count / fps)))
        cursor += count
    if cursor < total:
        raise ValueError("The requested duration needs more than 100 edit steps with these sources")
    if title:
        steps.append(dict(tool="add_title", text=title, start=0, duration=float(min(total, frame(3, fps)) / fps)))
    return {"steps": steps}


def read_magic_plan(path):
    if path.stat().st_size > 256 * 1024:
        raise ValueError("An edit plan must be no more than 256 KiB")
    plan = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(plan, dict) or set(plan) != {"steps"}:
        raise ValueError("An edit plan must contain a steps list")
    steps = plan["steps"]
    if not isinstance(steps, list) or not 1 <= len(steps) <= 100:
        raise ValueError("An edit plan must contain between 1 and 100 steps")
    return steps


def run_magic_step(perform, project, step):
    if not isinstance(step, dict) or not isinstance(step.get("tool"), str):
        raise ValueError("Specify an editing tool")
    name = step["tool"]
    if name not in MAGIC_PLAN_FIELDS:
        raise ValueError(f"Unsupported editing tool: {name}")
    required, optional = MAGIC_PLAN_FIELDS[name]
    unknown = step.keys() - {"tool", *required, *optional}
    missing = set(required) - step.keys()
    if missing or unknown:
        problem = f"missing {', '.join(sorted(missing))}" if missing else f"unknown {', '.join(sorted(unknown))}"
        raise ValueError(f"{name}: {problem}")

    fps = Fraction(str(project["fps"])).limit_denominator(1001)

    def numeric(key, default=None):
        value = step.get(key, default)
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"{key} must be a finite number")
        return value

    def text(key):
        value = step[key]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must contain text")
        return value

    def position(key, default=None):
        return frame(numeric(key, default), fps)

    clip = text("clip_id") if "clip_id" in step else None
    if name == "add_clip":
        perform(place_media_copy, {key: value for key, value in step.items() if key != "tool"})
    elif name == "split_clip":
        perform(edit_copy, position("at"), clip)
    elif name == "trim_clip":
        perform(trim_group_copy, clip, {key: step[key] for key in ("start", "end") if key in step})
    elif name == "move_clip":
        destination_track = None
        if "track" in step:
            selected = editable_clip(project, clip)
            kind = "audio" if selected["kind"] == "audio" else "video"
            destination_track = media_placement_track(project, kind, text("track").strip())
        perform(move_copy, clip, position("start"), destination_track, overwrite=True)
    elif name == "set_speed":
        perform(speed_copy, clip, numeric("speed"))
    elif name == "delete_clips":
        ids = step["clip_ids"]
        if not isinstance(ids, list) or not ids or not all(isinstance(key, str) and key for key in ids):
            raise ValueError("Select one or more clip IDs to delete")
        ripple = step.get("ripple", False)
        if type(ripple) is not bool:
            raise ValueError("ripple must be true or false")
        perform(delete_clips_copy, ids, ripple=ripple)
    elif name == "set_transition":
        perform(clip_transition_copy, clip, text("kind") if "kind" in step else "dissolve", numeric("duration", 0.5))
    elif name == "add_marker":
        perform(marker_copy, add=position("at"))
    elif name == "add_title":
        perform(title_copy, json.dumps({"string": text("text").strip()}), position=position("start", 0),
                seconds=max(0.2, numeric("duration", 3)), overlay=True,
                requested_track=text("track").strip() if "track" in step else None)
    elif name == "set_sequence":
        if len(step) == 1:
            raise ValueError("Choose the sequence settings to change")
        if "hdr" in step and type(step["hdr"]) is not bool:
            raise ValueError("hdr must be true or false")
        if any(key in step for key in ("width", "height", "fps")):
            width, height = (numeric(key, project[key]) for key in ("width", "height"))
            if type(width) is not int or type(height) is not int:
                raise ValueError("Sequence dimensions must be integers")
            perform(sequence_copy, width, height, str(numeric("fps", project["fps"])))
        if "hdr" in step:
            perform(sequence_color_copy, "hlg" if step["hdr"] else "sdr")
    return name


def magic_plan_copy(room, path, destination=None):
    if destination is not None:
        validate_copy_path(destination)
    steps = read_magic_plan(path)
    current = room
    before = load_timeline(room)
    report = []
    with TemporaryDirectory(prefix="editroom-plan-") as folder:
        revision = 0

        def perform(handler, *values, **options):
            nonlocal current, revision, latest
            revision += 1
            next_copy = Path(folder) / f"step-{revision}.room"
            latest = handler(current, next_copy, *values, **options)
            current = next_copy

        latest = before
        for index, step in enumerate(steps, 1):
            try:
                project = read_room(current)["project"]
                name = run_magic_step(perform, project, step)
                report.append(dict(tool=name, arguments={key: value for key, value in step.items() if key != "tool"},
                                   frames=latest["frames"]))
            except (KeyError, ValueError, TypeError, OverflowError) as error:
                raise ValueError(f"Edit plan step {index}: {error}") from error

        if destination is None:
            return dict(steps=report, beforeFrames=before["frames"], afterFrames=latest["frames"], fps=latest["fps"])
        saved = read_room(current)
        published = write_project_copy(saved, current, destination)
        for key in ("focusFrame", "focusClip"):
            if key in latest:
                published[key] = latest[key]
        if "editResult" in latest:
            clips = {clip["id"]: clip for clip in saved["project"]["clips"]}
            result = dict(latest["editResult"])
            for key in ("left", "right", "clips"):
                if key in result:
                    result[key] = [clips[clip["id"]] for clip in result[key] if clip["id"] in clips]
            published["editResult"] = result
        elif report[-1]["tool"] == "set_sequence":
            project = saved["project"]
            published["editResult"] = {key: project[key] for key in ("width", "height", "fps")}
            published["editResult"]["hdr"] = bool(project.get("hdr"))
        return published


def write_project_copy(saved, room, destination, *, expected_hash=None, report_hash=False):
    rebase_media(saved["project"], room.parent, destination.parent)
    return write_room(saved, destination, expected_hash=expected_hash, report_hash=report_hash)


def write_room(saved, destination, *, expected_hash=None, report_hash=False):
    result = load_timeline(destination, saved)
    data = (json.dumps(saved, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with TemporaryDirectory(prefix="editroom-", dir=destination.parent) as working:
        temporary = Path(working) / "project.room"
        temporary.write_bytes(data)
        if expected_hash is None:
            publish_new_file(temporary, destination)
        else:
            # Check the file immediately before replacing it. Changes made by another editor are
            # left in place so the working edit can be saved under a different name.
            mode = stat.S_IMODE(destination.stat().st_mode)
            temporary.chmod(mode)
            if sha256(destination.read_bytes()).hexdigest() != expected_hash:
                raise ValueError(f"Project changed on disk: {destination}. Use Save As to keep your edits.")
            os.replace(temporary, destination)
    if report_hash:
        result["documentHash"] = sha256(data).hexdigest()
    return result


def new_id():
    return str(uuid4()).upper()


def publish_new_file(temporary, destination):
    # Publish the completed file without replacing an existing one.
    if sys.platform == "win32":
        temporary.rename(destination)
    else:
        destination.hardlink_to(temporary)


def properties(element, **values):
    for name, value in values.items():
        ET.SubElement(element, "property", name=name).text = str(value)


def image_resource(source, directory, identifier):
    if "%" in source or ".all." in Path(source).name or "<svg" in source:
        # pixbuf treats these strings as an image sequence or inline SVG.
        destination = directory / (identifier + Path(source).suffix)
        shutil.copyfile(source, destination)
        return destination.as_posix()
    return source


def motion_amount(move, time):
    def ramp(first, last):
        if last - first <= 1e-6:
            return int(time >= first)
        progress = min(1, max(0, (time - first) / (last - first)))
        return progress * progress * (3 - 2 * progress) if move["smooth"] else progress

    p1, p2, p3, p4 = move["points"]
    if move["mode"] == "out" or (move["mode"] == "inOut" and time >= p3):
        return 1 - ramp(p3, p4)
    return ramp(p1, p2)


def framing_at(clip, time):
    target, x, y = clip["framing"]
    if target > 1.001:
        reach = (target - 1) / 2
        x, y = min(reach, max(-reach, x)), min(reach, max(-reach, y))
    zoom = clip.get("zoom")
    scale, factor = target, 1
    if zoom is not None:
        first = zoom["start"]
        amount = motion_amount(zoom, time)
        scale = first + (target - first) * amount
        factor = (scale - 1) / (target - 1) if first > 1.001 and target > 1.001 else amount

    def offset(axis, end):
        move = clip.get(axis)
        if move is None:
            return end * factor
        return move["start"] + (end - move["start"]) * motion_amount(move, time)

    x, y = offset("xMove", x), offset("yMove", y)
    if scale > 1.001:
        reach = (scale - 1) / 2
        x, y = min(reach, max(-reach, x)), min(reach, max(-reach, y))
    return scale, x, y


def track_geometry(clips, width, height, fps, *, qt=False):
    default = f"0 0 {width} {height} 1" if qt else f"0/0:{width}x{height}:100"
    if not any("framing" in clip or "wipe" in clip or clip.get("shadowOnly") for clip in clips):
        return default

    def origin(position, canvas, extent):
        reach = (1 + extent / canvas) / 2
        position = min(reach, max(-reach, position))
        return round(canvas * (0.5 + position) - extent / 2)

    values = {}
    for clip in clips:
        start, end = clip["start"], clip["end"] - 1
        positions = {start, end}
        offset = clip.get("framingOffset", 0)
        for key in FRAMING_MOTIONS:
            motion = clip.get(key)
            if motion is None:
                continue
            p1, p2, p3, p4 = motion["points"]
            spans = []
            if motion["mode"] != "out":
                spans.append((p1, p2))
            if motion["mode"] != "in":
                spans.append((p3, p4))
            for first, last in spans:
                low = max(start, start - offset + math.floor(min(first * fps, end - start + offset + 1)))
                high = min(end, start - offset + math.ceil(min(last * fps, end - start + offset + 1)))
                if low <= high:
                    positions.update(range(low, high + 1, max(1, math.ceil((high - low) / 512))))
                    positions.add(high)
                    if low > start:
                        positions.add(low - 1)
        wipe = None if qt else clip.get("wipe")
        if wipe:
            first = max(start, start + wipe[0] - clip["source"])
            last = min(end, start + wipe[1] - clip["source"])
            if first <= last:
                positions.update(range(first, last + 1, max(1, math.ceil((last - first) / 512))))
                positions.add(last)
        for position in sorted(positions):
            w, h, left, top = width, height, 0, 0
            if "framing" in clip:
                scale, x, y = framing_at(clip, (position - start + offset) / fps)
                w, h = max(1, round(width * scale)), max(1, round(height * scale))
                left, top = origin(x, width, w), origin(y, height, h)
            opacity = 1
            if wipe:
                source_frame = clip["source"] + position - start
                progress = fade_value((source_frame - wipe[0]) / (wipe[1] - wipe[0]), "smooth")
                if progress < 1:
                    picture_width = max(1, min(w, h * clip.get("wipeAspect", width / height)))
                    picture_left = left + (w - picture_width) / 2
                    opacity = min(1, max(0, (progress * width - picture_left) / picture_width))
            if clip.get("shadowOnly"):
                top += round(clip["dropShadow"][3] * height / 1080)
            values[position] = (f"{left} {top} {w} {h} {opacity:.8g}" if qt
                                else f"{left}/{top}:{w}x{h}:{opacity:.8g}")
    return ";".join(f"{position}={geometry}" for position, geometry in values.items())


def wipe_gradient(destination, width):
    columns = min(width, 4096)
    gradient = b"".join(round((i + 0.5) * 65535 / columns).to_bytes(2, "big") for i in range(columns))
    destination.write_bytes(f"P5\n{columns} 1\n65535\n".encode("ascii") + gradient)


def hdr_wipe_progress(clips):
    progress = {}
    for clip in clips:
        wipe = clip.get("wipe")
        if not wipe:
            continue
        first, last = (clip["start"] + edge - clip["source"] for edge in wipe)
        for position in range(max(clip["start"], first), min(clip["end"], last)):
            progress[position] = fade_value((position - first) / (last - first), "smooth")
    return progress


def hdr_wipe_layer(root, number, length, width, height, rectangle, progress):
    identifier = f"hdrWipe{number}"
    bounds = {"in": "0", "out": str(length - 1)}
    for suffix, color in (("Transparent", "0x00000000"), ("Mask", "0x000000ff")):
        producer = ET.SubElement(root, "producer", id=identifier + suffix, **bounds)
        properties(producer, mlt_service="color", resource=color, length=length, eof="pause")
    layer = ET.SubElement(root, "tractor", id=identifier, **bounds)
    ET.SubElement(layer, "track", producer=identifier + "Transparent")
    ET.SubElement(layer, "track", producer=f"track{number}")
    ET.SubElement(layer, "track", producer=identifier + "Mask")
    blend = ET.SubElement(layer, "transition", **bounds)
    properties(blend, mlt_service="qtblend", a_track=0, b_track=1, rect=rectangle)

    invisible = f"0 0 1 {height} 0"
    geometry = {0: invisible, length - 1: invisible}
    for position, fraction in progress.items():
        edge = round(fraction * width)
        geometry[position] = f"{edge} 0 {max(1, width - edge)} {height} {int(edge < width)}"
        for neighbor in (position - 1, position + 1):
            if 0 <= neighbor < length and neighbor not in progress:
                geometry[neighbor] = invisible
    mask = ET.SubElement(layer, "transition", **bounds)
    rectangles = ";".join(f"{position}={geometry[position]}" for position in sorted(geometry))
    # The destination-out operator removes the unrevealed part of the incoming picture in place.
    properties(mask, mlt_service="qtblend", a_track=0, b_track=2, rect=rectangles, compositing=8, distort=1)
    return identifier


def slice_clip(clip, start, end, timeline_start=0):
    offset = start - clip["start"]
    sliced = dict(clip, start=start - timeline_start, end=end - timeline_start, source=clip["source"] + offset)
    if any(key in clip for key in FRAMING_MOTIONS):
        sliced["framingOffset"] = clip.get("framingOffset", 0) + offset
    return sliced


def playback_lanes(tracks):
    for track in tracks:
        clips = track["clips"]
        if all(first["end"] <= second["start"] for first, second in zip(clips, clips[1:])):
            yield track
            continue
        begins, finishes = {}, {}
        for index, clip in enumerate(clips):
            begins.setdefault(clip["start"], []).append(index)
            finishes.setdefault(clip["end"], []).append(index)
        boundary = sorted(begins.keys() | finishes.keys())
        active, lanes = set(), []
        # Partition only the overlapping spans so chronology is preserved without making a track per cut.
        for start, end in zip(boundary, boundary[1:]):
            active.difference_update(finishes.get(start, ()))
            active.update(begins.get(start, ()))
            for index, clip_index in enumerate(sorted(active)):
                if index == len(lanes):
                    lanes.append([])
                lane, clip = lanes[index], clips[clip_index]
                if lane and lane[-1]["id"] == clip["id"] and lane[-1]["end"] == start:
                    lane[-1]["end"] = end
                else:
                    lane.append(slice_clip(clip, start, end))
        for lane in lanes:
            yield dict(track, clips=lane)


def remap_link(chain, clip, fps, audio):
    values = clip["timeRamp"]
    ramp = SpeedRamp(values["effect"], values["speed"])
    rate = float(fps)
    start, phase, asset_duration = (values[key] for key in ("sourceStart", "phase", "assetDuration"))
    first, last = clip["source"], clip["source"] + clip["end"] - clip["start"]
    duration = values["duration"]
    positions = {first, last}
    for point in ramp.marks:
        nearest = round(ramp.span(start, point) * rate - phase)
        if first < nearest < last:
            positions.add(nearest)
    for lower, upper in zip((ramp.marks[0], ramp.marks[2]), (ramp.marks[1], ramp.marks[3])):
        lo = max(first, math.floor(ramp.span(start, lower) * rate - phase))
        hi = min(last, math.ceil(ramp.span(start, upper) * rate - phase))
        if lo < hi:
            positions.update(range(lo, hi, max(1, math.ceil((hi - lo) / 1000))))
            positions.add(hi)
    complete = sorted(positions)
    source_times = [ramp.source(start, (position + phase) / rate) for position in complete]
    if values["reversed"]:
        source_times = [asset_duration - 1 / rate - position for position in source_times]
    source_times = [min(max(0, position), max(0, asset_duration - 1e-8)) for position in source_times]
    mapping = ";".join(f"{position}={time:.10f}" for position, time in zip(complete, source_times))
    properties(chain, length=duration, eof="pause")
    chain.set("in", "0")
    chain.set("out", str(duration - 1))
    link = ET.SubElement(chain, "link")
    properties(link, mlt_service="timeremap", time_map=mapping, image_mode="nearest")
    if audio:
        compensation = []
        for left, right, source_left, source_right in zip(complete, complete[1:], source_times, source_times[1:]):
            speed = abs(source_right - source_left) * rate / (right - left)
            inverse = 1 / speed if speed > 1e-8 else 1
            compensation.append(f"{left}={inverse:.10f}")
        correction = ET.SubElement(chain, "filter")
        properties(correction, mlt_service="rbpitch", pitchscale=";".join(compensation))


def shadow_lanes(tracks):
    for track in playback_lanes(tracks):
        shadows = [dict(clip, shadowOnly=True) for clip in track["clips"] if "dropShadow" in clip]
        if shadows:
            yield dict(track, clips=shadows)
        yield track


def write_mlt(timeline, destination, *, draw_captions=True, hdr=False, qt_composite=False):
    qt_composite = hdr or qt_composite
    width, height = timeline["width"], timeline["height"]
    fps, length = Fraction(timeline["fps"]), timeline["frames"]
    aspect = Fraction(width, height)
    tracks = list(shadow_lanes(timeline["tracks"]))
    wipe_mask = None
    grades = {}
    adjustments = {}
    root = ET.Element("mlt", producer="timeline")
    ET.SubElement(root, "profile", width=str(width), height=str(height), progressive="1",
                  frame_rate_num=str(fps.numerator), frame_rate_den=str(fps.denominator),
                  sample_aspect_num="1", sample_aspect_den="1", colorspace="2020" if hdr else "709",
                  display_aspect_num=str(aspect.numerator), display_aspect_den=str(aspect.denominator))
    duration = {"in": "0", "out": str(length - 1)}
    background = ET.SubElement(root, "producer", id="black", **duration)
    properties(background, mlt_service="color", resource="black", length=length, eof="pause")
    playlist = ET.SubElement(root, "playlist", id="background")
    ET.SubElement(playlist, "entry", producer="black", **duration)

    for number, track in enumerate(tracks, 1):
        for index, clip in enumerate(track["clips"]):
            identifier = f"source{number}_{index}"
            if "color" in clip:
                chain = ET.SubElement(root, "producer", id=identifier)
                color = clip["color"]
                if hdr:
                    rgba = dict(zip("rgba", (int(color[i:i + 2], 16) / 255 for i in range(2, 10, 2))))
                    color = solid_color(hlg_graphic_color(rgba))
                properties(chain, mlt_service="color", resource=color, length=clip["generatorLength"], eof="pause")
            elif "title" in clip:
                style = hlg_graphic(clip["title"]) if hdr else clip["title"]
                chain = title_producer(root, identifier, style, clip["generatorLength"], width, height)
            elif "frozenFrame" in clip:
                media_id = identifier + "_media"
                media = ET.SubElement(root, "chain", id=media_id)
                properties(media, mlt_service="avformat", resource=clip["path"], audio_index=-1)
                chain = ET.SubElement(root, "playlist", id=identifier)
                sample = str(clip["frozenFrame"])
                ET.SubElement(chain, "entry", producer=media_id, repeat=str(clip["generatorLength"]),
                              **{"in": sample, "out": sample})
            elif "timeRamp" in clip:
                chain = ET.SubElement(root, "chain", id=identifier)
                properties(chain, mlt_service="avformat", resource=clip["path"])
                remap_link(chain, clip, fps, track["kind"] == "audio")
            elif "speed" in clip:
                chain = ET.SubElement(root, "producer", id=identifier)
                speed = format(clip["speed"], ".12g")
                properties(chain, mlt_service="timewarp", resource=f"{speed}:{clip['path']}",
                           warp_speed=speed, warp_resource=clip["path"],
                           warp_pitch=int(track["kind"] == "audio" and abs(clip["speed"]) != 1))
            elif clip.get("still"):
                chain = ET.SubElement(root, "producer", id=identifier)
                resource = image_resource(clip["path"], destination.parent, identifier)
                properties(chain, mlt_service="pixbuf", resource=resource, length=clip["generatorLength"],
                           eof="pause", ttl=clip["generatorLength"])
            else:
                chain = ET.SubElement(root, "chain", id=identifier)
                properties(chain, mlt_service="avformat", resource=clip["path"])
            if "greenScreen" in clip:
                green_screen_filter(chain, *clip["greenScreen"])
            if "mask" in clip:
                mask_filter(chain, width, height, *clip["mask"])
            shadow_only = clip.get("shadowOnly")
            if shadow_only:
                shadow_filters(chain, height, clip["dropShadow"])
            if shadow_only or "greenScreen" in clip or "mask" in clip:
                require_rgba(chain)
            if "grade" in clip and not shadow_only:
                settings = clip["grade"]
                if settings not in grades:
                    grades[settings] = destination.parent / f"grade-{len(grades)}.cube"
                    write_grade_cube(grades[settings], settings)
                effect = ET.SubElement(chain, "filter")
                properties(effect, mlt_service="avfilter.lut3d",
                           **{"av.file": grades[settings].as_posix(), "av.interp": "trilinear"})
            if "colorAdjustment" in clip and not shadow_only:
                settings = clip["colorAdjustment"]
                if settings not in adjustments:
                    table = destination.parent / f"adjust-{len(adjustments)}.cube"
                    write_cube(table, lambda rgb: apply_color_adjustment(rgb, *settings))
                    adjustments[settings] = table
                effect = ET.SubElement(chain, "filter")
                properties(effect, mlt_service="avfilter.lut3d",
                           **{"av.file": adjustments[settings].as_posix(), "av.interp": "trilinear"})
            options = audio_volume_options(clip)
            if options:
                volume = ET.SubElement(chain, "filter")
                properties(volume, mlt_service="avfilter.volume", **options)
            if "videoFades" in clip:
                origin, clip_length, *fades = clip["videoFades"]
                opacity = ET.SubElement(chain, "filter", **{"in": str(origin), "out": str(origin + clip_length - 1)})
                properties(opacity, mlt_service="brightness", level=1,
                           alpha=opacity_keyframes(clip_length, float(fps), *fades))
        playlist = ET.SubElement(root, "playlist", id=f"track{number}")
        position = 0
        for index, clip in enumerate(track["clips"]):
            if clip["start"] > position:
                ET.SubElement(playlist, "blank", length=str(clip["start"] - position))
            identifier = f"source{number}_{index}"
            first = clip["source"]
            last = first + clip["end"] - clip["start"] - 1
            last_available = min(last, clip.get("sourceLimit", last + 1) - 1)
            if first <= last_available:
                ET.SubElement(playlist, "entry", producer=identifier,
                              **{"in": str(first), "out": str(last_available)})
            if last > last_available:
                if track["kind"] == "audio":
                    ET.SubElement(playlist, "blank", length="1")
                else:
                    held = str(last_available)
                    ET.SubElement(playlist, "entry", producer=identifier, **{"in": held, "out": held})
            position = clip["end"]
        if track.get("duckLevels"):
            effect = ET.SubElement(playlist, "filter", **duration)
            properties(effect, mlt_service="volume", level=track["duckLevels"])

    wipe_tracks = {}
    if qt_composite and timeline["composite"]:
        for number, track in enumerate(tracks, 1):
            progress = hdr_wipe_progress(track["clips"])
            if progress:
                rectangle = track_geometry(track["clips"], width, height, float(fps), qt=True)
                wipe_tracks[number] = hdr_wipe_layer(root, number, length, width, height, rectangle, progress)
    tractor = ET.SubElement(root, "tractor", id="timeline", **duration)
    ET.SubElement(tractor, "track", producer="background")
    for number, track in enumerate(tracks, 1):
        hide = "video" if track["kind"] == "audio" else "audio"
        producer = wipe_tracks.get(number, f"track{number}")
        ET.SubElement(tractor, "track", producer=producer, hide=hide)
    for number, track in enumerate(tracks, 1):
        if track["kind"] == "audio":
            transition = ET.SubElement(tractor, "transition", **duration)
            properties(transition, mlt_service="mix", a_track=0, b_track=number, always_active=1, sum=1)
        elif timeline["composite"]:
            transition = ET.SubElement(tractor, "transition", **duration)
            if qt_composite:
                properties(transition, mlt_service="qtblend", a_track=0, b_track=number)
                if number not in wipe_tracks:
                    rectangle = track_geometry(track["clips"], width, height, float(fps), qt=True)
                    properties(transition, rect=rectangle)
                continue
            properties(transition, mlt_service="composite", a_track=0, b_track=number,
                       geometry=track_geometry(track["clips"], width, height, float(fps)), progressive=1, fill=1,
                       halign="centre", valign="middle")
            if any("wipe" in clip for clip in track["clips"]):
                if wipe_mask is None:
                    wipe_mask = destination.parent / "wipe.pgm"
                    wipe_gradient(wipe_mask, width)
                properties(transition, luma=wipe_mask.as_posix(), softness=0)
    if draw_captions and timeline["captionSegments"]:
        subtitle_file = destination.parent / "captions.ass"
        write_captions(subtitle_file, timeline["captionSegments"], width, height, fps)
        caption_filter = ET.SubElement(tractor, "filter", **duration)
        properties(caption_filter, mlt_service="avfilter.ass", position="filter",
                   **{"av.filename": subtitle_file.as_posix()})
    ET.ElementTree(root).write(destination, encoding="utf-8", xml_declaration=True)


def find_tool(name):
    tool = shutil.which(name)
    if not tool:
        raise ValueError(f"Tool not found: {name}. Add it to PATH or specify its executable path.")
    return str(Path(tool).resolve())


def timeline_range(timeline, start, end):
    if not 0 <= start < end <= timeline["frames"]:
        raise ValueError("The export range must contain at least one frame within the timeline")
    tracks = []
    for track in timeline["tracks"]:
        clips = []
        for clip in track["clips"]:
            head, tail = max(clip["start"], start), min(clip["end"], end)
            if head < tail:
                clips.append(slice_clip(clip, head, tail, timeline_start=start))
        if clips:
            tracks.append(dict(track, clips=clips))
    missing = [clip for clip in timeline["offlineClips"] if clip["start"] < end and clip["end"] > start]
    captions = [dict(segment, start=max(segment["start"], start) - start, end=min(segment["end"], end) - start)
                for segment in timeline["captionSegments"] if segment["start"] < end and segment["end"] > start]
    return dict(timeline, frames=end - start, tracks=tracks, offlineClips=missing, captionSegments=captions)


def playback_profile(timeline):
    width, height = timeline["width"], timeline["height"]
    scale = min(1, Fraction(960, width), Fraction(540, height))
    return dict(timeline, width=max(2, 2 * int(width * scale / 2)),
                height=max(2, 2 * int(height * scale / 2)))


def mlt_environment(melt):
    if os.name != "nt":
        return None
    prefix = Path(melt).parent.parent
    directories = {"MLT_REPOSITORY": prefix / "lib" / "mlt",
                   "MLT_DATA": prefix / "share" / "mlt",
                   "MLT_PROFILES_PATH": prefix / "share" / "mlt" / "profiles",
                   "FONTCONFIG_PATH": prefix / "etc" / "fonts"}
    environment = os.environ.copy()
    for key, directory in directories.items():
        if directory.is_dir():
            environment.setdefault(key, str(directory))
    return environment


def can_composite_modern(melt, environment, *, hdr):
    version = subprocess.run([melt, "--version"], env=environment, check=True, capture_output=True,
                             text=True, encoding="utf-8", errors="replace")
    match = re.search(r"\bmelt(?:-\d+)?(?:\.exe)?\s+(\d+)\.(\d+)\.(\d+)", version.stdout + version.stderr, re.IGNORECASE)
    if match is None or tuple(map(int, match.groups())) < (7, 38, 0):
        if hdr:
            raise ValueError("10-bit HDR export requires MLT 7.38 or newer")
        return False
    transitions = subprocess.run([melt, "-query", "transitions"], env=environment, check=True,
                                 capture_output=True, text=True, encoding="utf-8", errors="replace")
    supported = "- qtblend" in transitions.stdout + transitions.stderr
    if hdr and not supported:
        raise ValueError("10-bit HDR export needs the MLT Qt module and its qtblend transition")
    return supported


def require_filters(melt, environment, required):
    filters = subprocess.run([melt, "-query", "filters"], env=environment, check=True,
                             capture_output=True, text=True, encoding="utf-8", errors="replace")
    available = (filters.stdout + filters.stderr).splitlines()
    missing = set(required) - {line.strip().removeprefix("- ") for line in available}
    if missing:
        raise ValueError("Clip effects require MLT filters: " + ", ".join(sorted(missing)))


DUCK_ATTACK = 0.15
DUCK_RELEASE = 0.5


def audio_activity(samples):
    result = []
    rate, channels = 48000, 2
    interval = round(rate * 0.05)
    start = None
    cursor = 0
    while data := samples.read(interval * channels * 2):
        pcm = array("h", data)
        if sys.byteorder == "big":
            pcm.byteswap()
        time = cursor / rate
        if max(abs(value) for value in pcm) > 0.03 * 32768:
            if start is None:
                start = time
        elif start is not None:
            result.append((start, time))
            start = None
        cursor += len(pcm) // channels
    if start is not None:
        result.append((start, cursor / rate))
    merged = []
    for start, end in result:
        if merged and start - merged[-1][1] < 0.35:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def duck_levels(spans, amount, fps, start_frame, length):
    low = 10 ** (amount / 20)
    positions = {0, length - 1}
    starts = [start for start, _ in spans]
    for start, end in spans:
        for first, last in ((start - DUCK_ATTACK, start), (end, end + DUCK_RELEASE)):
            a = max(0, math.floor(first * fps) - start_frame)
            b = min(length - 1, math.ceil(last * fps) - start_frame)
            positions.update(range(a, b + 1))

    def level(index):
        time = (start_frame + index) / fps
        following = bisect_right(starts, time)
        ramp = 1
        for start, end in spans[max(0, following - 1):following + 1]:
            ramp = min(ramp, unit(max((start - time) / DUCK_ATTACK, (time - end) / DUCK_RELEASE)))
        return 20 * math.log10(low + (1 - low) * ramp)

    return ";".join(f"{position}={level(position):.7f}" for position in sorted(positions))


def prepare_ducking(timeline, source, offset, working, melt, environment, ffmpeg, isolation_cache):
    voice_ids = {track.get("duckUnder") for track in timeline["tracks"] if track.get("duckDB", 0) < 0}
    voices = [track for track in source["tracks"] if track["kind"] == "audio" and track["id"] in voice_ids]
    activity = {}
    for number, track in enumerate(voices):
        clips = [dict(clip, gainDB=clip.get("gainDB", 0) - track["gainDB"]) for clip in track["clips"]]
        length = max(clip["end"] for clip in clips)
        analysis = dict(source, frames=length, width=16, height=16, tracks=[dict(track, clips=clips)],
                        composite=False)
        analysis = prepare_isolated_audio(analysis, working, ffmpeg, isolation_cache)
        xml = working / f"duck-{number}.mlt"
        write_mlt(analysis, xml, draw_captions=False)
        command = mlt_audio_command(melt, xml, "s16le")
        with subprocess.Popen(command, cwd=working, env=environment, stdout=subprocess.PIPE) as meter:
            activity[track["id"]] = audio_activity(meter.stdout)
        if meter.returncode:
            raise subprocess.CalledProcessError(meter.returncode, command)

    fps = float(Fraction(timeline["fps"]))
    tracks = []
    for track in timeline["tracks"]:
        spans = activity.get(track.get("duckUnder"))
        if spans and track.get("duckDB", 0) < 0:
            levels = duck_levels(spans, track["duckDB"], fps, offset, timeline["frames"])
            track = dict(track, duckLevels=levels)
        tracks.append(track)
    return dict(timeline, tracks=tracks)


def mlt_audio_command(melt, xml, sample_format):
    return [melt, "-silent", xml.name, "-consumer", "avformat:pipe:1", "real_time=-1",
            "frequency=48000", "channels=2", f"f={sample_format}", "vn=1", f"acodec=pcm_{sample_format}"]


def measure_loudness(source, melt, ffmpeg, export_range=None):
    timeline = timeline_range(source, *export_range) if export_range is not None else source
    if not timeline["frames"]:
        raise ValueError("The timeline is empty")
    missing = sorted({clip["name"] for clip in timeline["offlineClips"] if clip["kind"] == "audio"})
    if missing:
        raise ValueError("Relink offline audio before measuring the mix: " + ", ".join(missing))
    if not any(track["kind"] == "audio" for track in timeline["tracks"]):
        return dict(frames=timeline["frames"], lufs=None, peakDB=None, truePeakDB=None)

    melt, ffmpeg = find_tool(melt), find_tool(ffmpeg)
    environment = mlt_environment(melt)
    offset = export_range[0] if export_range is not None else 0
    tracks = [track for track in timeline["tracks"] if track["kind"] == "audio"]
    timeline = dict(timeline, width=16, height=16, tracks=tracks, composite=False)
    with TemporaryDirectory(prefix="editroom-meter-") as temp:
        working = Path(temp)
        isolation_cache = {}
        timeline = prepare_isolated_audio(timeline, working, ffmpeg, isolation_cache)
        timeline = prepare_ducking(timeline, source, offset, working, melt, environment, ffmpeg, isolation_cache)
        xml = working / "mix.mlt"
        write_mlt(timeline, xml, draw_captions=False)
        if any(track.get("duckLevels") for track in timeline["tracks"]):
            require_filters(melt, environment, ("volume",))
        draft = mlt_audio_command(melt, xml, "f32le")
        pcm = ["-f", "f32le", "-ar", "48000", "-ac", "2", "-i", "pipe:0"]
        with subprocess.Popen(draft, cwd=working, env=environment, stdout=subprocess.PIPE) as mix:
            try:
                report = ebur128_report(ffmpeg, pcm, stdin=mix.stdout)
            finally:
                mix.stdout.close()
        if mix.returncode:
            raise subprocess.CalledProcessError(mix.returncode, draft)
    if timeline["frames"] / float(Fraction(timeline["fps"])) < 0.4:
        report["lufs"] = None
    return dict(frames=timeline["frames"], **report)


def ebur128_report(ffmpeg, source_options, stdin=None, filters=()):
    chain = ",".join((*filters, "ebur128=peak=sample+true:framelog=verbose"))
    command = [ffmpeg, "-hide_banner", "-loglevel", "info", "-nostats", *source_options,
               "-map", "0:a:0", "-af", chain, "-f", "null", "-"]
    report = subprocess.run(command, stdin=stdin, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            env=dict(os.environ, LC_ALL="C"), text=True, encoding="utf-8", errors="replace")
    if report.returncode:
        raise ValueError("FFmpeg could not measure the mix: " + (report.stderr.strip() or str(report.returncode)))
    summary = report.stderr.rpartition("Summary:")[2]

    def reading(label):
        match = re.search(label + r"\s*(-?[\d.]+|-?inf)", summary, re.IGNORECASE)
        if match is None:
            raise ValueError("FFmpeg did not report a complete loudness measurement")
        value = float(match.group(1))
        return value if math.isfinite(value) else None

    integrated = reading(r"Integrated loudness:\s+I:")
    peak = reading(r"Sample peak:\s+Peak:")
    true_peak = reading(r"True peak:\s+Peak:")
    if peak is None or (integrated is not None and integrated <= -70):
        integrated = None
    return dict(lufs=integrated, peakDB=peak, truePeakDB=true_peak)


def finalize_export(ffmpeg, draft, output, target, duration, picture_filters, *, hdr=False,
                    video_codec=None, quality=None, include_audio=True):
    video = output.suffix == ".mp4"
    audio = ["-i", str(draft)]
    filters = []
    if target is not None and duration >= 0.4:
        measured = ebur128_report(ffmpeg, audio)
        if measured["lufs"] is not None:
            gain = min(target - measured["lufs"], 40)
            ceiling = -1.5 if video else -1.1
            limiter = []
            if measured["truePeakDB"] is not None and measured["truePeakDB"] + gain > ceiling:
                limiter = ["aresample=192000",
                           f"alimiter=limit={10 ** ((ceiling - 0.1) / 20):.9f}:attack=5:release=50:level=0:latency=1",
                           "aresample=48000"]
                for _ in range(4):
                    adjusted = ebur128_report(ffmpeg, audio, filters=[f"volume={gain:.8g}dB:precision=double", *limiter])
                    level = adjusted["lufs"]
                    if level is None:
                        break
                    difference = target - level
                    revised = min(gain + difference, 40)
                    if abs(revised - gain) < 0.1:
                        break
                    gain = revised
            filters = [f"volume={gain:.8g}dB:precision=double", *limiter]
    options = []
    if video:
        options = ["-map", "0:v:0", "-movflags", "+faststart"]
        if picture_filters:
            options += ["-vf", ",".join(picture_filters)]
        if hdr or video_codec == "hevc":
            options += ["-c:v", "libx265", "-crf", "27" if quality == "web" else "17", "-preset", "medium",
                        "-pix_fmt", "yuv420p10le" if hdr else "yuv420p", "-tag:v", "hvc1",
                        "-fps_mode", "passthrough", "-x265-params", "pools=2:frame-threads=2:log-level=error"]
        elif picture_filters or video_codec or quality:
            options += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-fps_mode", "passthrough"]
            if quality:
                options += ["-crf", "27" if quality == "web" else "18"]
        else:
            options += ["-c:v", "copy"]
        if hdr:
            options += ["-colorspace", "bt2020nc", "-color_primaries", "bt2020", "-color_trc", "arib-std-b67",
                        "-color_range", "tv"]
        elif picture_filters or video_codec or quality:
            options += ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]

    if include_audio:
        options += ["-map", "0:a:0", "-c:a", "aac" if video else "pcm_s16le"]
        if video and quality:
            options += ["-b:a", "160k" if quality == "web" else "256k"]
        if filters:
            options += ["-af", ",".join(filters)]
    else:
        options += ["-an"]
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-n", *audio, *options, str(output)],
                   cwd=draft.parent, check=True)


def playback_levels(ffmpeg, media):
    rate = 48000
    interval_ms = 40
    sample_count = rate * interval_ms // 1000
    command = [find_tool(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(media),
               "-map", "0:a:0", "-ac", "2", "-ar", str(rate), "-f", "f32le", "pipe:1"]
    pairs = []
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as reading:
        while chunk := reading.stdout.read(sample_count * 8):
            samples = array("f", chunk)
            if sys.byteorder == "big":
                samples.byteswap()
            frame = []
            for channel in (0, 1):
                peak = max(map(abs, samples[channel::2]), default=0)
                decibels = 20 * math.log10(max(peak, 0.001))
                frame.append(round(min(6, decibels) * 10))
            pairs.append(frame)
    if reading.returncode:
        pairs = []
    return dict(intervalMs=interval_ms, peaks=pairs)


VIDEO_SHAPES = {"original": None, "vertical": Fraction(16, 9), "square": Fraction(1),
                "portrait": Fraction(5, 4)}


def even_size(value):
    return max(2, 2 * math.floor(value / 2 + 0.5))


def export_framing(width, height, values):
    shape, size, x, y = values
    if shape not in VIDEO_SHAPES:
        raise ValueError("Choose original, vertical, square or portrait video")
    size, x, y = int(size), float(x), float(y)
    if size < 0 or not (0 <= x <= 1 and 0 <= y <= 1):
        raise ValueError("Video framing needs a nonnegative resolution and a center within the picture")
    ratio = VIDEO_SHAPES[shape]
    if ratio is None:
        output_height = even_size(size or height)
        output_width = even_size(Fraction(output_height * width, height))
    else:
        output_width = even_size(size or min(width, height))
        output_height = even_size(output_width * ratio)
    if (output_width, output_height) == (width, height):
        return None
    crop_width, crop_height = width, height
    if ratio is not None:
        crop_width = min(width, even_size(Fraction(height * output_width, output_height)))
        crop_height = min(height, even_size(Fraction(width * output_height, output_width)))
    # Chroma-aligned offsets in the even 4:2:0 sequence canvas.
    left = min(width - crop_width, max(0, 2 * round((width * x - crop_width / 2) / 2)))
    top = min(height - crop_height, max(0, 2 * round((height * y - crop_height / 2) / 2)))
    return (crop_width, crop_height, left, top), (output_width, output_height)


def render(timeline, output, melt="melt", seek_frame=None, playback_preview=False, export_range=None, *,
           loudness_target=None, ffmpeg="ffmpeg", ffprobe="ffprobe", show_levels=False, framing=None,
           video_codec=None, quality=None, include_audio=True, export_report=False, audio_scrub=False,
           desktop_preview=False):
    if audio_scrub:
        timeline = dict(timeline, tracks=[track for track in timeline["tracks"] if track["kind"] == "audio"],
                        offlineClips=[], composite=False, captionSegments=[])
    source = timeline
    if export_range is not None:
        timeline = timeline_range(timeline, *export_range)
    if timeline["frames"] == 0:
        raise ValueError("The timeline is empty")
    if seek_frame is None and not playback_preview and timeline["offlineClips"]:
        names = sorted({clip["name"] for clip in timeline["offlineClips"]})
        raise ValueError("Relink offline media before export: " + ", ".join(names))
    output = output.resolve()
    if playback_preview and output.suffix.lower() != ".mp4":
        raise ValueError("A playback preview requires an MP4 output")
    if seek_frame is not None:
        if not 0 <= seek_frame < timeline["frames"] or output.suffix.lower() != ".png":
            raise ValueError("--frame requires a frame on the timeline and a .png output")
        encoding = ["f=image2", "vcodec=png", "an=1", "update=1"]
    elif output.suffix.lower() == ".mp4":
        encoding = ["f=mp4", "vcodec=libx264", "pix_fmt=yuv420p", "acodec=aac"]
    elif output.suffix.lower() == ".wav":
        encoding = ["f=wav", "vn=1", "acodec=pcm_s16le"]
    elif audio_scrub and output.suffix.lower() == ".pcm":
        encoding = ["f=s16le", "vn=1", "acodec=pcm_s16le"]
    else:
        raise ValueError("Output must use the .mp4 or .wav extension")
    if playback_preview or desktop_preview:
        timeline = playback_profile(timeline)
    if playback_preview:
        encoding += ["preset=ultrafast", "crf=23", "movflags=+faststart"]
    if output.exists():
        raise ValueError(f"Output already exists: {output}")
    melt = find_tool(melt)
    hdr = timeline["hdr"] and output.suffix.lower() == ".mp4" and not playback_preview
    environment = mlt_environment(melt)
    qt_composite = False
    if hdr or (output.suffix.lower() != ".wav" and timeline["composite"] and any(
            "videoFades" in clip for track in timeline["tracks"] for clip in track["clips"])):
        qt_environment = dict(environment or os.environ, QT_QPA_PLATFORM="offscreen")
        if sys.platform.startswith("linux"):
            qt_environment.setdefault("DISPLAY", "")
        # The legacy YUV composite can shift Rec.709 colors when a new MLT applies opacity.
        qt_composite = can_composite_modern(melt, qt_environment, hdr=hdr)
        if qt_composite:
            environment = qt_environment
    if not audio_scrub and output.suffix.lower() != ".wav":
        timeline = prepare_picture_sources(timeline, ffmpeg, ffprobe, seek_frame, hdr=hdr)
    normalize = (include_audio and loudness_target is not None
                 and any(track["kind"] == "audio" for track in timeline["tracks"]))
    resize = export_framing(timeline["width"], timeline["height"], framing) if framing else None
    reencode = resize or video_codec or quality
    staged = hdr or normalize or reencode
    if staged:
        ffmpeg = find_tool(ffmpeg)
        encoding = [value for value in encoding if not value.startswith(("f=", "acodec="))]
        encoding.extend(("f=matroska", "acodec=pcm_f32le"))
    if hdr:
        encoding = [value for value in encoding if not value.startswith(("vcodec=", "pix_fmt="))]
        encoding.extend(("vcodec=ffv1", "pix_fmt=yuv420p10le", "mlt_image_format=rgba64",
                         "color_trc=arib-std-b67", "color_primaries=bt2020"))
    elif reencode:
        encoding.extend(("preset=ultrafast", "crf=0"))
    if not include_audio and not staged:
        encoding.append("an=1")
    with TemporaryDirectory(prefix="editroom-", dir=output.parent) as working:
        xml = Path(working) / "timeline.mlt"
        result = Path(working) / ("render" + output.suffix.lower())
        draft = Path(working) / "draft.mkv" if staged else result
        draw_captions = output.suffix.lower() != ".wav" and bool(timeline["captionSegments"]) and not (resize or hdr)
        if seek_frame is None:
            isolation_cache = {}
            timeline = prepare_isolated_audio(timeline, Path(working), ffmpeg, isolation_cache)
            if any(track.get("duckUnder") for track in timeline["tracks"]):
                offset = export_range[0] if export_range is not None else 0
                timeline = prepare_ducking(timeline, source, offset, Path(working), melt, environment, ffmpeg,
                                           isolation_cache)
        write_mlt(timeline, xml, draw_captions=draw_captions, hdr=hdr, qt_composite=qt_composite)
        position = [] if seek_frame is None else [f"in={seek_frame}", f"out={seek_frame}"]
        command = [melt, "-silent", xml.name, *position, "-consumer", f"avformat:{draft.name}",
                   "real_time=-1", "frequency=48000", "channels=2", *encoding]
        clips = [clip for track in timeline["tracks"] for clip in track["clips"]]
        needs_alpha = any("greenScreen" in clip or "mask" in clip or "dropShadow" in clip for clip in clips)
        required = ["avfilter.ass"] if draw_captions else []
        if any(track.get("duckLevels") for track in timeline["tracks"]):
            required.append("volume")
        if needs_alpha:
            environment = dict(environment or os.environ, QT_QPA_PLATFORM="offscreen")
            if sys.platform.startswith("linux"):
                # Older MLT validates the presence of DISPLAY even with Qt offscreen.
                environment.setdefault("DISPLAY", "")
            required.extend(("avfilter.geq", "qtblend"))
            if any(clip["dropShadow"][2] for clip in clips if "dropShadow" in clip):
                required.append("avfilter.gblur")
        if required:
            require_filters(melt, environment, required)
        subprocess.run(command, cwd=working, env=environment, check=True)
        if not draft.is_file() or draft.stat().st_size == 0:
            raise ValueError("MLT did not produce an output file")
        if staged:
            picture_filters = []
            rate = Fraction(timeline["fps"])
            output_width, output_height = timeline["width"], timeline["height"]
            if resize:
                (width, height, left, top), (output_width, output_height) = resize
                picture_filters.extend(("setpts=PTS-STARTPTS", f"crop={width}:{height}:{left}:{top}",
                                        f"scale={output_width}:{output_height}:flags=lanczos", "setsar=1"))
            if (hdr or resize) and timeline["captionSegments"]:
                segments = hlg_caption_segments(timeline["captionSegments"]) if hdr else timeline["captionSegments"]
                write_captions(Path(working) / "reframed-captions.ass", segments, output_width, output_height, rate)
                picture_filters.append("ass=reframed-captions.ass")
            target = loudness_target if normalize else None
            finalize_export(ffmpeg, draft, result, target, float(timeline["frames"] / rate), picture_filters, hdr=hdr,
                            video_codec=video_codec, quality=quality, include_audio=include_audio)
        levels = None
        if show_levels and any(track["kind"] == "audio" for track in timeline["tracks"]):
            try:
                levels = playback_levels(ffmpeg, result)
            except (OSError, ValueError):
                # Audio metering is optional when a preview can still be played.
                pass
        if export_report:
            rate = Fraction(timeline["fps"])
            levels = {"file": str(output), "frames": timeline["frames"], "duration": float(timeline["frames"] / rate),
                      "include_audio": include_audio}
            if output.suffix.lower() == ".mp4":
                width, height = resize[1] if resize else (timeline["width"], timeline["height"])
                levels.update(width=width, height=height, codec="hevc" if hdr else (video_codec or "h264"))
            if normalize:
                levels["loudnessTarget"] = loudness_target
                levels.update(ebur128_report(ffmpeg, ["-i", str(result)]))
        publish_new_file(result, output)
        return levels


FCP_EFFECTS = {
    "transition": ("Cross Dissolve", "FxPlug:4731E73A-8DAC-4113-9A30-AE85B1761265"),
    "text": ("Basic Title", ".../Titles.localized/Bumper:Opener.localized/Basic Title.localized/Basic Title.moti"),
    "solid": ("Custom", ".../Generators.localized/Solids.localized/Custom.localized/Custom.motn"),
}


def fcp_time(seconds):
    value = Fraction(seconds).limit_denominator(1_000_000)
    return f"{value}s"


def fcp_text(value):
    return "".join(char for char in value if char in "\t\r\n" or 0x20 <= ord(char) <= 0xD7FF
                   or 0xE000 <= ord(char) <= 0xFFFD or 0x10000 <= ord(char) <= 0x10FFFF)


def fcp_media_uri(asset, directory):
    available = media_location(asset, directory)
    if available is not None:
        return available.as_uri()
    relative = relative_media(asset, directory)
    if relative is not None:
        return relative.resolve().as_uri()
    for path_type in (PureWindowsPath, PurePosixPath):
        original = path_type(asset["path"])
        if original.is_absolute():
            return original.as_uri()
    return (directory / asset["path"]).resolve().as_uri()


def fcp_media_map(node, clip, asset, duration, fps, source_rate):
    rate = playback_rate(clip.get("speed"))
    ramp = clip_ramp(clip, rate)
    backwards = bool(clip.get("reversed"))
    frozen = bool(clip.get("freeze"))
    start = Fraction(str(clip["sourceStart"]))
    if not (frozen or backwards or ramp or rate != 1):
        return
    positions = {Fraction(0), duration}
    if ramp:
        for first, last in zip(ramp.marks[::2], ramp.marks[1::2]):
            lower = max(0, math.floor(ramp.span(float(start), first) * fps))
            upper = min(round(duration * fps), math.ceil(ramp.span(float(start), last) * fps))
            if lower < upper:
                positions.update(Fraction(position, fps) for position in range(lower, upper + 1,
                                                                              max(1, (upper - lower) // 96)))
                positions.add(Fraction(upper, fps))
    mapping = ET.SubElement(node, "timeMap")
    for at in sorted(positions):
        value = start if frozen else clip_source_after(clip, at, rate)
        if backwards and not frozen:
            value = Fraction(str(asset["duration"])) - 1 / source_rate - value
        ET.SubElement(mapping, "timept", time=fcp_time(at), value=fcp_time(max(0, value)), interp="linear")


def fcp_linked_audio(clips):
    videos = [clip for clip in clips if clip["kind"] == "video" and not clip.get("freeze") and clip.get("linkID")]
    audio = {}
    for clip in clips:
        if clip["kind"] == "audio" and clip.get("linkID"):
            audio.setdefault(clip["linkID"].lower(), []).append(clip)
    linked, consumed = {}, set()
    for video in videos:
        for clip in audio.get(video["linkID"].lower(), ()):
            if clip["id"] in consumed or clip["assetID"].lower() != video["assetID"].lower():
                continue
            timing = ("start", "duration", "sourceStart")
            if (any(abs(float(clip[key]) - float(video[key])) > 0.0001 for key in timing)
                    or abs(float(clip.get("speed") or 1) - float(video.get("speed") or 1)) > 0.0001
                    or bool(clip.get("reversed")) != bool(video.get("reversed"))
                    or clip.get("ramp") != video.get("ramp")):
                continue
            linked[video["id"]] = clip
            consumed.add(clip["id"])
            break
    return linked, consumed


def fcpxml_document(project, directory, name):
    fps = Fraction(str(project["fps"])).limit_denominator(1001)
    width, height = project["width"], project["height"]
    if fps <= 0 or width <= 0 or height <= 0:
        raise ValueError("Expected a positive frame rate and frame size")
    root = ET.Element("fcpxml", version="1.10")
    resources = ET.SubElement(root, "resources")
    clip_times = {clip["id"]: clip_frames(clip, fps) for clip in project["clips"]}
    duration = max((max(start + 1, end) for start, end in clip_times.values()), default=1)
    time = lambda frames: fcp_time(Fraction(frames, fps))
    formats = {}

    def fmt_id(w, h, rate, color=None):
        key = (w, h, rate, color)
        if key not in formats:
            formats[key] = f"r{len(resources) + 1}"
            info = dict(id=formats[key], frameDuration=fcp_time(1 / rate), width=str(w), height=str(h))
            if color:
                info["colorSpace"] = color
            ET.SubElement(resources, "format", info)
        return formats[key]

    hdr = bool(project.get("hdr"))
    sequence_format = fmt_id(width, height, fps, "9-18-9 (Rec. 2020 HLG)" if hdr else "1-1-1 (Rec. 709)")
    assets = {}
    used = {(clip.get("assetID") or "").lower() for clip in project["clips"]}
    for asset in project["assets"]:
        identifier = asset["id"].lower()
        if identifier not in used:
            continue
        video = asset["kind"] in ("video", "image")
        source_rate = Fraction(str(asset.get("fps") or fps)).limit_denominator(1001)
        attributes = {"start": "0s"}
        if video:
            w, h = int(asset.get("width", 0)), int(asset.get("height", 0))
            fmt = sequence_format if (w, h, source_rate) == (width, height, fps) else fmt_id(max(2, w), max(2, h), source_rate)
            attributes.update(hasVideo="1", format=fmt)
        if asset["kind"] == "audio" or asset.get("hasAudio"):
            attributes.update(hasAudio="1", audioSources="1", audioChannels=str(asset.get("audioChannels") or 2),
                              audioRate=str(asset.get("audioRate") or 48000))
        play = Fraction(0) if asset["kind"] == "image" else Fraction(max(1, frame(asset["duration"], source_rate)), source_rate)
        identifier_ref = f"r{len(resources) + 1}"
        entry = ET.SubElement(resources, "asset", id=identifier_ref, name=fcp_text(asset["name"]),
                              duration=fcp_time(play), **attributes)
        ET.SubElement(entry, "media-rep", kind="original-media", src=fcp_media_uri(asset, directory))
        assets[identifier] = (identifier_ref, asset, source_rate)

    effect_ids = {}
    used_effects = {clip["kind"] for clip in project["clips"]}
    if any(clip.get("transitionIn") for clip in project["clips"]):
        used_effects.add("transition")
    for kind, (label, uid) in FCP_EFFECTS.items():
        if kind in used_effects:
            effect_ids[kind] = f"r{len(resources) + 1}"
            ET.SubElement(resources, "effect", id=effect_ids[kind], name=label, uid=uid)

    library = ET.SubElement(root, "library", colorProcessing="wide-hdr" if hdr else "standard")
    event = ET.SubElement(library, "event", name=name)
    document = ET.SubElement(event, "project", name=name)
    sequence = ET.SubElement(document, "sequence", format=sequence_format, duration=time(duration),
                             tcStart="0s", tcFormat="NDF", audioLayout="stereo", audioRate="48k")
    spine = ET.SubElement(sequence, "spine")
    video_tracks = {track["id"].lower(): (index, track) for index, track in enumerate(project["videoTracks"])}
    audio_tracks = {track["id"].lower(): (index, track) for index, track in enumerate(project["audioTracks"])}
    solo = any(track.get("solo") for track in project["audioTracks"])
    linked, consumed = fcp_linked_audio(project["clips"])

    def audio_enabled(track):
        return not track.get("muted") and (not solo or track.get("solo"))

    def emit(parent, clip, offset, span, lane=None):
        options = dict(offset=time(offset), duration=time(span), start="0s")
        if lane is not None:
            options["lane"] = str(lane)
        kind = clip["kind"]
        _, track = (audio_tracks if kind == "audio" else video_tracks)[clip["trackID"].lower()]
        enabled = audio_enabled(track) if kind == "audio" else not track.get("hidden")
        if not enabled:
            options["enabled"] = "0"
        anchor = Fraction(0)
        mix = clip if kind == "audio" else linked.get(clip["id"])
        if kind == "text":
            style = clip["text"]
            content = fcp_text(style["string"])
            node = ET.SubElement(parent, "title", ref=effect_ids["text"], name=content, **options)
            style_id = "title-" + str(clip["id"])
            text = ET.SubElement(node, "text")
            ET.SubElement(text, "text-style", ref=style_id).text = content
            definition = ET.SubElement(node, "text-style-def", id=style_id)
            ET.SubElement(definition, "text-style", font=fcp_text(style.get("fontName") or "Helvetica"),
                          fontSize=str(style["size"]), fontColor=" ".join(str(style["color"][c]) for c in "rgba"),
                          bold="1" if style.get("bold") else "0", alignment="center")
        elif kind == "solid":
            node = ET.SubElement(parent, "video", ref=effect_ids["solid"], name="Solid", **options)
            color = " ".join(str(clip["color"][c]) for c in "rgba")
            ET.SubElement(node, "param", name="Color", key="9999/999166631/999166633/5/999166635", value=color)
        else:
            asset_ref, asset, source_rate = assets[clip["assetID"].lower()]
            if kind != "image":
                speed = playback_rate(clip.get("speed"))
                if not (speed != 1 or clip.get("reversed") or clip.get("freeze") or clip_ramp(clip, speed)):
                    anchor = Fraction(frame(clip["sourceStart"], source_rate), source_rate)
                options["start"] = fcp_time(anchor)
                options["srcEnable"] = ("audio" if kind == "audio" else "all" if mix else "video")
                if mix is not None:
                    options["audioRole"] = "dialogue"
            tag = "video" if kind == "image" else "asset-clip"
            node = ET.SubElement(parent, tag, ref=asset_ref, name=fcp_text(asset["name"]), **options)
            if kind != "image":
                fcp_media_map(node, clip, asset, Fraction(span, fps), fps, source_rate)
        transform = clip.get("transform") if kind != "audio" else None
        if transform:
            x, y = float(transform.get("x", 0)), float(transform.get("y", 0))
            scale = float(transform.get("scale", 1))
            ET.SubElement(node, "adjust-transform", position=f"{100 * x * width / height:.8g} {-100 * y:.8g}",
                          scale=f"{scale:.8g} {scale:.8g}")
        if mix:
            _, audio_track = audio_tracks[mix["trackID"].lower()]
            gain = float(mix.get("gainDB", 0)) + float(audio_track.get("gainDB", 0))
            if not audio_enabled(audio_track):
                gain = -96
            if gain:
                ET.SubElement(node, "adjust-volume", amount=f"{gain:.8g}dB")
        return node, anchor

    segments = []
    connected = []
    cursor = 0
    for clip in sorted(project["clips"], key=lambda item: item["start"]):
        start, end = clip_times[clip["id"]]
        end = max(start + 1, end)
        kind = clip["kind"]
        track_id = clip["trackID"].lower()
        if kind == "audio":
            if clip["id"] not in consumed:
                connected.append((start, end, -(audio_tracks[track_id][0] + 1), clip))
        elif video_tracks[track_id][0] != 0:
            connected.append((start, end, video_tracks[track_id][0], clip))
        else:
            if start < cursor:
                raise ValueError("Overlapping clips on the primary storyline")
            if start > cursor:
                segments.append((cursor, start, None))
            segments.append((start, end, clip))
            cursor = end
            duration = max(duration, end)
    if cursor < duration:
        segments.append((cursor, duration, None))
    sequence.set("duration", time(duration))
    anchors = []
    for start, end, clip in segments:
        if clip is None:
            item = ET.SubElement(spine, "gap", name="Gap", offset=time(start), duration=time(end - start), start="0s")
            anchor = Fraction(0)
        else:
            transition = clip.get("transitionIn")
            if transition and anchors and segments[len(anchors) - 1][2] is not None:
                length = max(1, frame(transition["duration"], fps))
                shift = Fraction(length, 2)
                node = ET.SubElement(spine, "transition", name="Cross Dissolve", offset=time(max(0, start - shift)),
                                     duration=time(length))
                ET.SubElement(node, "filter-video", ref=effect_ids["transition"], name="Cross Dissolve")
            item, anchor = emit(spine, clip, start, end - start)
        anchors.append((start, item, anchor))

    starts = [start for start, _, _ in anchors]
    for start, end, lane, clip in sorted(connected, key=lambda item: (item[0], item[2])):
        segment, node, anchor = anchors[bisect_right(starts, start) - 1]
        emit(node, clip, (anchor * fps) + start - segment, end - start, lane)
    for marker in sorted(project.get("markers") or (), key=lambda item: item["time"]):
        at = min(duration - 1, frame(marker["time"], fps))
        start, node, anchor = anchors[bisect_right(starts, at) - 1]
        ET.SubElement(node, "marker", start=fcp_time(anchor + Fraction(at - start, fps)),
                      duration=time(1), value=fcp_text(marker.get("name") or "Marker"))
    return root


def export_fcpxml(room, destination, title=None):
    destination = destination.resolve()
    if destination.suffix.lower() != ".fcpxml":
        raise ValueError("Use the .fcpxml extension for Final Cut Pro XML")
    if destination.exists():
        raise ValueError(f"Output already exists: {destination}")
    saved = read_room(room)
    if saved["version"] != 1:
        raise ValueError(f"Unsupported .room version: {saved['version']}")
    root = fcpxml_document(saved["project"], room.parent, fcp_text(title or room.stem))
    ET.indent(root)
    with TemporaryDirectory(prefix="editroom-fcpxml-", dir=destination.parent) as working:
        temporary = Path(working) / "project.fcpxml"
        temporary.write_bytes(b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n'
                              + ET.tostring(root, encoding="utf-8") + b"\n")
        publish_new_file(temporary, destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("room", type=Path)
    parser.add_argument("--export-fcpxml", type=Path, help="Export the editable timeline to Final Cut Pro XML")
    parser.add_argument("--project-title", help="Project name for --export-fcpxml")
    parser.add_argument("--render", type=Path, help="Export MP4, WAV, or a single PNG with MLT")
    parser.add_argument("--frame", type=int, help="Export this zero-based timeline frame as PNG")
    parser.add_argument("--desktop-preview", action="store_true", help="Use the smaller playback profile for a single PNG frame")
    parser.add_argument("--video-framing", nargs=4, metavar=("SHAPE", "SIZE", "X", "Y"),
                        help="Set MP4 aspect, resolution and crop center; use size 0 for source resolution")
    parser.add_argument("--video-codec", choices=("h264", "hevc"), help="Select the MP4 codec; HDR always uses HEVC")
    parser.add_argument("--export-quality", choices=("high", "web"), help="Select the MP4 encoding quality")
    parser.add_argument("--no-export-audio", action="store_true", help="Omit the audio stream from MP4")
    parser.add_argument("--export-report", action="store_true", help="Return JSON metadata for an MP4 or WAV export")
    parser.add_argument("--loudness-target", type=float, help="Set the export loudness in LUFS, from -40 to -5")
    parser.add_argument("--suggest-library-cut", type=Path, help="Suggest a rough cut from the project library")
    parser.add_argument("--generate-magic-plan", type=Path, help="Suggest edits using an installed local Ollama model")
    parser.add_argument("--preview-magic-plan", type=Path, help="Validate every step of an edit plan without saving")
    parser.add_argument("--look-at-media", metavar="ASSET", help="Sample timed pictures from a library source")
    parser.add_argument("--source-frame-count", type=int, metavar="COUNT", help="Number of source pictures to sample")
    parser.add_argument("--source-times", type=float, nargs="+", metavar="SECONDS", help="Sample these original-file times")
    parser.add_argument("--analyze-media", metavar="ASSET", help="Analyze its best moments or music beats")
    parser.add_argument("--moment-length", type=float, metavar="SECONDS", help="Window length for --analyze-media")
    parser.add_argument("--search-library", metavar="JSON", help="Search library items by picture content or speech")
    parser.add_argument("--find-scene", metavar="QUERY", help="Find pictures and moments by their visual content")
    parser.add_argument("--index-scenes", action="store_true", help="Cache image embeddings without searching")
    parser.add_argument("--scene-index-active", type=Path, metavar="FILE",
                        help="Stop background scene indexing when this file is removed")
    parser.add_argument("--scene-model", type=Path, metavar="FOLDER", help="Path to the local TinyCLIP model")
    parser.add_argument("--get-transcript", metavar="ASSET", help="Read or transcribe its speech in source seconds")
    parser.add_argument("--transcript-words", action="store_true", help="Include each word in --get-transcript")
    parser.add_argument("--find-transcript", metavar="PHRASE", help="Find spoken words in the project's transcripts")
    parser.add_argument("--index-transcripts", action="store_true", help="Cache source transcripts without editing the project")
    parser.add_argument("--transcript-cache", type=Path, metavar="DIRECTORY")
    parser.add_argument("--transcript-cache-model", type=Path, metavar="MODEL")
    parser.add_argument("--transcript-index-active", type=Path, metavar="FILE",
                        help="Stop background recognition when this file is removed")
    parser.add_argument("--waveforms", action="store_true", help="Read source audio peaks for the timeline")
    parser.add_argument("--waveform-clip", action="append", default=[], metavar="CLIP")
    parser.add_argument("--measure-loudness", action="store_true", help="Measure integrated loudness and mix peaks")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="FFmpeg executable used for loudness analysis")
    parser.add_argument("--playback-levels", action="store_true", help="Include the stereo levels of the playback preview")
    parser.add_argument("--playback-preview", action="store_true",
                        help="Render a smaller MP4 for desktop timeline playback")
    parser.add_argument("--audio-scrub-preview", action="store_true",
                        help="Render a 48 kHz stereo PCM mix for timeline scrubbing")
    parser.add_argument("--export-range", nargs=2, type=int, metavar=("START", "END"),
                        help="Render timeline frames from START up to but excluding END")
    edits = parser.add_mutually_exclusive_group()
    edits.add_argument("--new", action="store_true", help="Create a blank project at the given .room path")
    edits.add_argument("--copy-project", type=Path, metavar="FILE", help="Save the project as a new .room file")
    edits.add_argument("--replace-project", type=Path, metavar="FILE", help="Save over an unchanged project")
    parser.add_argument("--workspace-copy", type=Path, metavar="FILE",
                        help="Open into a working copy and report the original file hash")
    parser.add_argument("--expected-hash", help="Original file hash required for --replace-project")
    parser.add_argument("--report-document-hash", action="store_true", help=argparse.SUPPRESS)
    edits.add_argument("--relink-media", nargs=2, metavar=("ASSET", "FILE"),
                       help="Relink an existing media asset to a local file")
    edits.add_argument("--link-media-folder", type=Path, action="append", metavar="DIRECTORY",
                       help="Link a recursive media folder and add its sources to the library")
    edits.add_argument("--refresh-media-folders", action="store_true", help="Refresh linked library folders")
    parser.add_argument("--folder-scan-active", type=Path, metavar="FILE",
                        help="Stop a folder scan if this file is removed")
    edits.add_argument("--download-media", nargs=2, metavar=("DIRECTORY", "JSON"), help="Download audio into the project library")
    edits.add_argument("--import-library-path", type=Path, action="append", metavar="PATH",
                       help="Add a file or a linked folder to the media library without changing the timeline")
    edits.add_argument("--import-media", type=Path, action="append", metavar="FILE",
                       help="Add a media file to the library without placing a timeline clip")
    edits.add_argument("--append-media", type=Path, action="append", metavar="FILE",
                       help="Append media to the timeline; repeat for multiple files")
    edits.add_argument("--split-frame", type=int, help="Split unlocked clips at this timeline frame")
    edits.add_argument("--trim-clip", metavar="JSON", help="Set one or both edges of a linked selection")
    edits.add_argument("--drag-trim", nargs=2, metavar=("EDGE", "FRAMES"),
                       help="Move a linked clip edge by a relative number of frames")
    parser.add_argument("--sticky-edges", action="store_true",
                        help="Carry adjacent clips when trimming or changing speed")
    edits.add_argument("--trim-head", type=int, metavar="FRAME", help="Trim the selected clip start")
    edits.add_argument("--trim-tail", type=int, metavar="FRAME", help="Trim the selected clip end")
    edits.add_argument("--place-source", metavar="SETTINGS_JSON", help="Place a library item or range on the timeline")
    edits.add_argument("--move-to", type=int, metavar="FRAME", help="Move the selected clip's start to this frame")
    edits.add_argument("--insert-title", nargs=3, metavar=("FRAME", "SECONDS", "STYLE_JSON"),
                       help="Insert a title at or after a timeline frame")
    edits.add_argument("--update-title", metavar="STYLE_JSON", help="Update the selected title")
    edits.add_argument("--set-title-style", metavar="JSON", help="Update text and style on the selected title")
    edits.add_argument("--insert-solid", metavar="JSON", help="Place a solid color at an exact timeline time")
    edits.add_argument("--solid-color", metavar="HEX", help="Set a solid clip’s color")
    edits.add_argument("--add-solid", nargs=3, metavar=("FRAME", "SECONDS", "RGBA"),
                       help="Insert a solid color clip at or after a timeline frame")
    edits.add_argument("--transcribe-clip", type=Path, metavar="MODEL", help="Transcribe selected audio with Whisper")
    parser.add_argument("--whisper-cli", metavar="EXECUTABLE", help="Path to the whisper.cpp command")
    parser.add_argument("--transcript-language", metavar="LANGUAGE", help="Whisper language code or auto")
    edits.add_argument("--attach-transcript", type=Path, help="Attach timed transcript JSON to selected audio")
    edits.add_argument("--caption-text", metavar="JSON", help="Correct text for one caption")
    edits.add_argument("--set-captions", metavar="JSON", help="Generate, style, correct or remove captions in one edit")
    edits.add_argument("--caption-style", metavar="JSON", help="Change the caption track style")
    edits.add_argument("--captions-visible", choices=("true", "false"), help="Set caption track visibility")
    edits.add_argument("--speed-ramp", metavar="JSON", help="Set or clear a clip speed ramp in source time")
    edits.add_argument("--set-speed-ramp", metavar="JSON", help="Set ramp speeds and transitions by source time")
    edits.add_argument("--clip-drop-shadow", metavar="JSON", help="Set a visual clip shadow")
    edits.add_argument("--set-effects", metavar="JSON", help="Update picture or voice effects together")
    edits.add_argument("--clip-mask", metavar="JSON", help="Set a rounded or rotated clip mask")
    edits.add_argument("--clip-green-screen", metavar="JSON", help="Set green or blue screen keying on a clip")
    edits.add_argument("--clip-levels", metavar="JSON", help="Set black, white and gamma levels on video or images")
    edits.add_argument("--paste-grade", nargs=2, metavar=("SOURCE", "CLIP"),
                       help="Paste color grade, Hue/Saturation and Levels from another clip")
    edits.add_argument("--clip-hue-saturation", metavar="JSON", help="Set Hue/Saturation on video or images")
    edits.add_argument("--clip-grade", metavar="JSON", help="Set color adjustments on a visual clip")
    edits.add_argument("--set-grades", metavar="JSON", help="Update color settings on the listed source clips")
    edits.add_argument("--clip-transition", nargs=2, metavar=("KIND", "SECONDS"),
                       help="Set a transition into the selected clip (dipToBlack, dissolve, wipe, or none)")
    edits.add_argument("--clip-axis", nargs=2, metavar=("AXIS", "JSON"),
                       help="Animate a visual clip's x or y position, or set null to remove the move")
    edits.add_argument("--clip-zoom", metavar="JSON", help="Set a visual clip's zoom animation, or null to remove it")
    edits.add_argument("--set-transform", metavar="JSON", help="Set framing, zoom, pan or tilt on a visual clip")
    edits.add_argument("--clip-framing", nargs=3, metavar=("SCALE", "X", "Y"),
                       help="Set the selected visual clip's scale and normalized position")
    edits.add_argument("--voice-isolation", nargs=2, metavar=("ON_OR_OFF", "PERCENT"),
                       help="Set voice isolation on the selected audio or linked video")
    parser.add_argument("--voice-separator", help="Path to sherpa-onnx-offline-source-separation")
    parser.add_argument("--voice-model", type=Path, help="UVR .onnx model for local voice separation")
    parser.add_argument("--voice-cache", type=Path, help="Directory to store generated vocal tracks")
    edits.add_argument("--clip-gain", metavar="DB", help="Change the selected audio clip's gain")
    edits.add_argument("--set-audio", metavar="JSON", help="Apply clip gain and fades as one edit")
    edits.add_argument("--audio-fades", nargs=4, metavar=("IN_SECONDS", "IN_CURVE", "OUT_SECONDS", "OUT_CURVE"),
                       help="Set both fades for the selected audio clip")
    edits.add_argument("--video-fades", nargs=4, metavar=("IN_SECONDS", "IN_CURVE", "OUT_SECONDS", "OUT_CURVE"),
                       help="Set both fades for the selected video clip")
    edits.add_argument("--add-track", choices=("video", "audio"), help="Add a blank track")
    edits.add_argument("--remove-track", metavar="TRACK", help="Remove a track and its clips")
    edits.add_argument("--track-duck", nargs=3, metavar=("TRACK", "VOICE", "DB"),
                       help="Duck an audio track under another track, or use none")
    edits.add_argument("--set-track", metavar="JSON", help="Set multiple track properties as one edit")
    edits.add_argument("--track-setting", nargs=3, metavar=("TRACK", "SETTING", "STATE"),
                       help="Set track hidden/muted/solo/locked to on or off, or gainDB to a dB value")
    edits.add_argument("--sequence", nargs=3, metavar=("WIDTH", "HEIGHT", "FPS"),
                       help="Set the sequence dimensions and frame rate")
    edits.add_argument("--sequence-color", choices=("sdr", "hlg"), help="Choose Rec.709 SDR or Rec.2020 HLG")
    edits.add_argument("--apply-magic-plan", type=Path, help="Apply a reviewed edit plan as one revision")
    edits.add_argument("--source-color", choices=SOURCE_COLOR_MODES, help="Set source color handling for the selected video")
    edits.add_argument("--match-sequence", action="store_true",
                       help="Match sequence dimensions and frame rate to the selected video")
    edits.add_argument("--add-beat-markers", action="store_true", help="Mark beats from the selected music clip")
    edits.add_argument("--align-cuts-to-beat", metavar="VIDEO_TRACK", help="Align nearby cuts to the selected music")
    edits.add_argument("--add-marker", type=int, metavar="FRAME", help="Add a marker")
    edits.add_argument("--edit-marker", nargs=2, metavar=("MARKER", "SETTINGS_JSON"),
                       help="Change a marker's frame, name or color")
    edits.add_argument("--remove-marker", metavar="MARKER", help="Remove one marker")
    edits.add_argument("--clear-markers", action="store_true", help="Remove all markers")
    edits.add_argument("--set-marker", metavar="JSON", help="Add or update a named, timed timeline marker")
    edits.add_argument("--delete-markers", metavar="JSON", help="Remove specified markers as one edit")
    edits.add_argument("--paste-clips", nargs=4, metavar=("FRAME", "SOURCE_ROOM", "CLIP", "SAME_OR_OTHER"),
                       help="Paste a clip and its links from the source project snapshot")
    edits.add_argument("--reverse-clip", action="store_true", help="Reverse the selected clip and its unlocked links")
    edits.add_argument("--clip-speed", metavar="RATE", help="Change playback speed while keeping the source span")
    edits.add_argument("--freeze-at", metavar="JSON", help="Freeze a selected video at its midpoint or a supplied time")
    edits.add_argument("--freeze-frame", nargs=2, metavar=("FRAME", "SECONDS"),
                       help="Insert a hold from a selected video at the playhead")
    edits.add_argument("--duplicate", action="store_true", help="Duplicate the selection directly after it")
    edits.add_argument("--duplicate-at", type=float, metavar="SECONDS", help="Duplicate the selection at a timeline time")
    edits.add_argument("--close-all-gaps", action="store_true",
                       help="Close the gaps between clips on the selected clip's track or on all unlocked tracks")
    edits.add_argument("--close-gap", nargs=2, metavar=("TRACK", "FRAME"),
                       help="Slide later clips and unlocked links into a gap on the selected track")
    edits.add_argument("--detach-audio", action="store_true", help="Separate linked audio and video clips")
    edits.add_argument("--delete", action="store_true", help="Delete the selected clip and its linked clips")
    edits.add_argument("--ripple-trim-head", type=int, metavar="FRAME", help="Ripple trim to the playhead from the nearest earlier edit")
    edits.add_argument("--ripple-trim-tail", type=int, metavar="FRAME", help="Ripple trim from the playhead to the nearest later edit")
    edits.add_argument("--ripple-delete", action="store_true", help="Delete and close gaps on affected tracks")
    parser.add_argument("--match-first-video", action="store_true",
                        help="Use the first imported video's dimensions and rate when sequence settings are unlocked")
    parser.add_argument("--save-copy", type=Path, help="Write the edit to a new .room project")
    parser.add_argument("--in-frame", type=int, help="Set the copy's in point, or -1 to clear it")
    parser.add_argument("--out-frame", type=int, help="Set the copy's out point, or -1 to clear it")
    parser.add_argument("--move-track", metavar="TRACK", help="Optional destination track for --move-to")
    parser.add_argument("--selected-clip", help="Edit this clip ID and its linked clips")
    parser.add_argument("--selection-file", type=Path, help="Read clip IDs for an edit from a JSON array")
    parser.add_argument("--ffprobe", default="ffprobe", help="Path to the media probe executable")
    packaged_melt = Path(__file__).with_name("editroom-melt")
    default_melt = str(packaged_melt) if sys.platform == "linux" and packaged_melt.is_file() else "melt"
    parser.add_argument("--melt", default=default_melt, help="Path to the MLT executable")
    args = parser.parse_args()
    if not args.voice_isolation and args.set_effects is None and (args.voice_separator or args.voice_model or args.voice_cache):
        parser.error("Voice separation options require --voice-isolation")
    if args.voice_isolation and args.voice_isolation[0] not in ("on", "off"):
        parser.error("--voice-isolation requires on or off")
    using_transcript_cache = args.transcript_cache is not None
    if using_transcript_cache != (args.transcript_cache_model is not None):
        parser.error("Supply --transcript-cache and --transcript-cache-model together")
    if (args.index_transcripts and not using_transcript_cache
            or using_transcript_cache and not (args.index_transcripts or args.find_transcript is not None
                                               or args.get_transcript is not None or args.search_library is not None
                                               or args.set_captions is not None)):
        parser.error("The transcript cache needs transcript indexing or a media search")
    if args.transcript_index_active is not None and not (args.index_transcripts or args.get_transcript is not None):
        parser.error("--transcript-index-active needs --index-transcripts or --get-transcript")
    if args.transcript_words and args.get_transcript is None:
        parser.error("--transcript-words needs --get-transcript")
    if args.whisper_cli is not None and not (args.transcribe_clip is not None or args.set_captions is not None or args.index_transcripts
                                             or args.get_transcript is not None):
        parser.error("--whisper-cli needs transcription or indexing")
    if args.transcript_language is not None and not (args.transcribe_clip is not None or using_transcript_cache):
        parser.error("--transcript-language needs transcription or a transcript cache")
    if args.transcript_language is not None and not re.fullmatch(r"auto|[a-z]{2,3}", args.transcript_language):
        parser.error("Specify auto or a Whisper language code, such as en or zh")
    if args.project_title is not None and args.export_fcpxml is None:
        parser.error("--project-title requires --export-fcpxml")
    if args.playback_levels and not args.playback_preview:
        parser.error("--playback-levels requires --playback-preview")
    if args.waveform_clip and not args.waveforms:
        parser.error("--waveform-clip requires --waveforms")
    output_format = args.render.suffix.lower() if args.render is not None and args.frame is None and not args.playback_preview else None
    if (args.video_framing or args.video_codec or args.export_quality or args.no_export_audio) and output_format != ".mp4":
        parser.error("Video framing, codec, quality and audio removal require an MP4 export")
    if (args.loudness_target is not None or args.export_report) and output_format not in (".mp4", ".wav"):
        parser.error("The loudness target and export report require an MP4 or WAV export")
    if args.loudness_target is not None and not -40 <= args.loudness_target <= -5:
        parser.error("Choose a loudness target from -40 to -5 LUFS")
    if args.frame is not None and (args.export_range is not None or args.playback_preview):
        parser.error("--frame cannot be combined with a range or playback preview")
    if (args.frame is not None or args.playback_preview) and args.render is None:
        parser.error("Frame and playback preview options require --render")
    if args.desktop_preview and args.frame is None:
        parser.error("--desktop-preview requires --frame")
    if args.audio_scrub_preview and (args.render is None or args.render.suffix.lower() != ".pcm"
                                     or args.frame is not None or args.playback_preview):
        parser.error("Audio scrub previews require a .pcm output with no picture preview")
    if args.export_range is not None and args.render is None and not args.measure_loudness:
        parser.error("--export-range requires --render or --measure-loudness")
    edits = ((args.split_frame, "split"), (args.trim_head, "trim-head"),
             (args.trim_tail, "trim-tail"), (args.move_to, "move"),
             (args.ripple_trim_head, "ripple-head"), (args.ripple_trim_tail, "ripple-tail"))
    frame_number, operation = next(((position, name) for position, name in edits if position is not None),
                                   (None, None))
    deleting = args.delete or args.ripple_delete
    if deleting:
        operation = "delete"
    if args.trim_clip is not None or args.drag_trim:
        operation = "trim-clip"
    if args.detach_audio:
        operation = "detach-audio"
    if args.close_gap:
        operation = "close-gap"
    if args.close_all_gaps:
        operation = "close-all-gaps"
    if args.duplicate or args.duplicate_at is not None:
        operation = "duplicate"
    if args.freeze_frame or args.freeze_at is not None:
        operation = "freeze"
    if args.clip_speed is not None:
        operation = "speed"
    if args.reverse_clip:
        operation = "reverse"
    if args.paste_grade:
        operation = "paste-grade"
    if args.paste_clips:
        operation = "paste"
    if args.sequence:
        operation = "sequence"
    elif args.match_sequence:
        operation = "match-sequence"
    if args.apply_magic_plan is not None:
        operation = "magic-plan"
    if args.source_color is not None:
        operation = "source-color"
    if args.sequence_color is not None:
        operation = "sequence-color"
    if (args.add_marker is not None or args.edit_marker or args.remove_marker or args.clear_markers
            or args.set_marker is not None or args.delete_markers is not None):
        operation = "marker"
    if args.add_beat_markers or args.align_cuts_to_beat is not None:
        operation = "music-beats"
    if (args.append_media or args.import_media or args.link_media_folder or args.refresh_media_folders
            or args.import_library_path or args.download_media):
        operation = "append"
    if args.track_setting or args.set_track is not None or args.track_duck or args.add_track or args.remove_track:
        operation = "track"
    if args.relink_media:
        operation = "relink"
    if args.add_solid or args.insert_solid is not None:
        operation = "add-solid"
    if args.solid_color is not None:
        operation = "solid-color"
    if args.place_source is not None:
        operation = "place-source"
    if args.insert_title:
        operation = "insert-title"
    if args.update_title is not None:
        operation = "update-title"
    if args.set_title_style is not None:
        operation = "set-title-style"
    if args.attach_transcript is not None:
        operation = "attach-transcript"
    if args.transcribe_clip is not None:
        operation = "transcribe-clip"
    if args.caption_text is not None:
        operation = "caption-text"
    if args.set_captions is not None:
        operation = "set-captions"
    if args.caption_style is not None:
        operation = "caption-style"
    if args.captions_visible is not None:
        operation = "captions-visible"
    if args.speed_ramp is not None or args.set_speed_ramp is not None:
        operation = "speed-ramp"
    if args.clip_drop_shadow is not None:
        operation = "clip-drop-shadow"
    if args.set_effects is not None:
        operation = "set-effects"
    if args.clip_mask is not None:
        operation = "clip-mask"
    if args.clip_green_screen is not None:
        operation = "clip-green-screen"
    if args.clip_levels is not None:
        operation = "clip-levels"
    if args.clip_hue_saturation is not None:
        operation = "clip-hue-saturation"
    if args.clip_grade is not None:
        operation = "clip-grade"
    if args.set_grades is not None:
        operation = "set-grades"
    if args.clip_transition:
        operation = "clip-transition"
    if args.clip_axis:
        operation = "clip-axis"
    if args.clip_zoom is not None:
        operation = "clip-zoom"
    if args.clip_framing:
        operation = "clip-framing"
    if args.set_transform is not None:
        operation = "set-transform"
    if args.voice_isolation:
        operation = "voice-isolation"
    if args.clip_gain is not None:
        operation = "clip-gain"
    if args.audio_fades is not None:
        operation = "audio-fades"
    if args.video_fades is not None:
        operation = "video-fades"
    if args.set_audio is not None:
        operation = "set-audio"
    if args.new and (args.render or args.save_copy):
        parser.error("--new creates the given .room path directly")
    saving = args.copy_project is not None or args.replace_project is not None
    if (args.source_frame_count is not None or args.source_times is not None) and args.look_at_media is None:
        parser.error("--source-frame-count and --source-times need --look-at-media")
    if args.moment_length is not None and args.analyze_media is None:
        parser.error("--moment-length needs --analyze-media")
    scene_required = args.find_scene is not None or args.index_scenes
    if (scene_required and args.scene_model is None
            or args.scene_model is not None and not (scene_required or args.search_library is not None)):
        parser.error("Supply --scene-model with --find-scene, --index-scenes, or a picture search")
    if args.scene_index_active is not None and not args.index_scenes:
        parser.error("--scene-index-active needs --index-scenes")
    read_only = sum((args.measure_loudness, args.waveforms, args.find_transcript is not None,
                     args.find_scene is not None, args.search_library is not None, args.preview_magic_plan is not None,
                     args.generate_magic_plan is not None, args.index_transcripts, args.index_scenes,
                     args.analyze_media is not None, args.suggest_library_cut is not None,
                     args.get_transcript is not None, args.look_at_media is not None))
    if args.export_fcpxml is not None and (args.render is not None or saving or args.new or args.workspace_copy
                                         or operation is not None or read_only):
        parser.error("FCPXML export requires a project without rendering, saving or editing")
    if read_only and (args.render is not None or saving or args.new or args.workspace_copy is not None
                      or operation is not None):
        parser.error("Analysis and search require a project without rendering, saving or editing")
    if read_only > 1:
        parser.error("Choose one analysis or search operation")
    if saving and (args.render is not None or args.workspace_copy is not None):
        parser.error("Project saving cannot be combined with rendering or opening a working copy")
    if (args.replace_project is None) != (args.expected_hash is None):
        parser.error("--replace-project and --expected-hash must be supplied together")
    if (args.in_frame is not None or args.out_frame is not None) and not saving:
        parser.error("--in-frame and --out-frame require project saving")
    if args.workspace_copy is not None and (operation is not None or args.render is not None):
        parser.error("--workspace-copy is only available when opening or creating a project")
    if (operation is None) != (args.save_copy is None) or (args.save_copy and args.render):
        parser.error("An edit requires --save-copy and cannot be combined with --render")
    if args.selected_clip is not None and operation in (None, "place-source", "append", "track", "relink", "add-solid", "insert-title", "paste", "marker", "sequence", "sequence-color", "magic-plan", "close-gap", "captions-visible", "caption-style", "caption-text"):
        parser.error("--selected-clip requires a clip edit")
    if args.selection_file is not None:
        if operation == "move":
            if args.selected_clip is None:
                parser.error("Use --selected-clip to specify the move anchor")
        elif args.selected_clip is not None or not (args.drag_trim or operation in
                                                     ("split", "trim-head", "trim-tail", "delete", "paste")):
            parser.error("--selection-file requires a split, trim, delete, move or paste")
    if args.folder_scan_active is not None and not (args.link_media_folder or args.refresh_media_folders):
        parser.error("--folder-scan-active needs a folder import or refresh")
    if args.match_first_video and not args.append_media:
        parser.error("--match-first-video requires --append-media")
    if args.move_track is not None and operation != "move":
        parser.error("--move-track requires --move-to")
    if args.sticky_edges and not (args.drag_trim or args.clip_speed is not None or args.speed_ramp is not None):
        parser.error("--sticky-edges requires --drag-trim, --clip-speed or --speed-ramp")
    if operation in ("trim-head", "trim-tail", "trim-clip", "delete", "move", "clip-gain", "voice-isolation", "audio-fades", "video-fades", "set-audio", "solid-color", "update-title", "set-title-style", "detach-audio", "duplicate", "match-sequence", "source-color", "freeze", "speed", "reverse", "clip-framing", "set-transform", "clip-zoom", "clip-axis", "clip-transition", "clip-grade", "paste-grade", "clip-hue-saturation", "clip-levels", "clip-green-screen", "clip-mask", "clip-drop-shadow", "set-effects", "speed-ramp", "attach-transcript", "transcribe-clip", "music-beats") and args.selected_clip is None and args.selection_file is None:
        parser.error("This edit requires --selected-clip")
    try:
        room = args.room.resolve()
        selection = None
        if args.selection_file is not None:
            selection = json.loads(args.selection_file.read_text(encoding="utf-8"))
            if not isinstance(selection, list) or not selection or not all(isinstance(key, str) and key for key in selection):
                raise ValueError("The selection file must contain a nonempty list of clip IDs")
        if args.export_fcpxml is not None:
            export_fcpxml(room, args.export_fcpxml, args.project_title)
            print(args.export_fcpxml)
            return 0
        if args.suggest_library_cut is not None:
            print(json.dumps(suggest_library_cut(room, args.suggest_library_cut.resolve(), args.ffmpeg)))
            return 0
        if args.generate_magic_plan is not None:
            print(json.dumps(generate_magic_plan(room, args.generate_magic_plan.resolve())))
            return 0
        if args.preview_magic_plan is not None:
            print(json.dumps(magic_plan_copy(room, args.preview_magic_plan.resolve())))
            return 0
        if args.look_at_media is not None:
            count = 6 if args.source_frame_count is None else args.source_frame_count
            print(json.dumps(inspect_library_source(room, args.look_at_media, count, args.source_times, args.ffmpeg)))
            return 0
        if args.analyze_media is not None:
            length = 2 if args.moment_length is None else args.moment_length
            print(json.dumps(analyze_library_media(room, args.analyze_media, length, args.ffmpeg)))
            return 0
        if args.index_scenes:
            print(json.dumps(index_project_scenes(room, args.scene_model.resolve(), args.ffmpeg, args.scene_index_active)))
            return 0
        if args.search_library is not None:
            result = search_library(room, json.loads(args.search_library), args.scene_model, args.ffmpeg,
                                    args.transcript_cache, args.transcript_cache_model, args.transcript_language or "auto")
            print(json.dumps(result))
            return 0
        if args.find_scene is not None:
            print(json.dumps(search_project_scenes(room, args.find_scene, args.scene_model.resolve(), args.ffmpeg)))
            return 0
        if args.index_transcripts:
            print(json.dumps(index_library_transcripts(room, args.transcript_cache, args.transcript_cache_model,
                                                       args.whisper_cli or "whisper-cli",
                                                       args.transcript_language or "auto", args.ffmpeg,
                                                       args.transcript_index_active)))
            return 0
        if args.get_transcript is not None:
            result = source_transcript(room, args.get_transcript, args.transcript_words, args.transcript_cache,
                                       args.transcript_cache_model, args.whisper_cli or "whisper-cli",
                                       args.transcript_language or "auto", args.ffmpeg, args.transcript_index_active)
            print(json.dumps(result))
            return 0
        if args.find_transcript is not None:
            print(json.dumps(search_project_transcripts(room, args.find_transcript, args.transcript_cache,
                                                       args.transcript_cache_model, args.transcript_language or "auto")))
            return 0
        if args.waveforms:
            print(json.dumps(read_waveforms(room, args.waveform_clip, args.ffmpeg)))
            return 0
        if args.new:
            timeline = new_project(room)
            if args.workspace_copy is not None:
                timeline = working_copy(room, args.workspace_copy.resolve())
        elif saving:
            destination = (args.copy_project if args.copy_project is not None else args.replace_project).resolve()
            timeline = save_project_as(room, destination, args.in_frame, args.out_frame,
                                       expected_hash=args.expected_hash,
                                       report_hash=args.report_document_hash or args.replace_project is not None)
        elif args.workspace_copy is not None:
            timeline = working_copy(room, args.workspace_copy.resolve())
        elif args.download_media:
            folder, request = args.download_media
            timeline = download_media_copy(room, args.save_copy.resolve(), Path(folder).resolve(), json.loads(request), args.ffprobe)
        elif args.import_library_path:
            timeline = import_library_paths_copy(room, args.save_copy.resolve(), args.import_library_path, args.ffprobe)
        elif args.link_media_folder or args.refresh_media_folders:
            timeline = linked_folder_import_copy(room, args.save_copy.resolve(), args.link_media_folder or (),
                                                args.ffprobe, args.folder_scan_active)
        elif args.append_media or args.import_media:
            timeline = append_media_copy(room, args.save_copy.resolve(), args.append_media or args.import_media,
                                         args.ffprobe, match_first_video=args.match_first_video,
                                         library_only=args.import_media is not None)
        elif args.insert_title:
            position, seconds, style = args.insert_title
            timeline = title_copy(room, args.save_copy.resolve(), style, position=int(position), seconds=seconds)
        elif operation == "set-title-style":
            timeline = title_style_request_copy(room, args.save_copy.resolve(), args.selected_clip,
                                                json.loads(args.set_title_style))
        elif args.update_title is not None:
            timeline = title_copy(room, args.save_copy.resolve(), args.update_title, selected_clip=args.selected_clip)
        elif operation == "solid-color":
            timeline = recolor_solid_copy(room, args.save_copy.resolve(), args.selected_clip, args.solid_color)
        elif args.insert_solid is not None:
            timeline = insert_solid_copy(room, args.save_copy.resolve(), json.loads(args.insert_solid))
        elif args.add_solid:
            position, seconds, color = args.add_solid
            timeline = add_solid_copy(room, args.save_copy.resolve(), int(position), seconds, color)
        elif args.relink_media:
            asset_id, replacement = args.relink_media
            timeline = relink_media_copy(room, args.save_copy.resolve(), asset_id, Path(replacement), args.ffprobe)
        elif args.add_track or args.remove_track:
            timeline = track_structure_copy(room, args.save_copy.resolve(), kind=args.add_track,
                                            track_to_remove=args.remove_track)
        elif args.track_duck:
            timeline = track_duck_copy(room, args.save_copy.resolve(), *args.track_duck)
        elif args.set_track is not None:
            timeline = track_settings_request(room, args.save_copy.resolve(), json.loads(args.set_track))
        elif args.track_setting:
            track_id, setting, state = args.track_setting
            if setting == "gainDB":
                value = edit_gain(state)
            elif state in ("on", "off"):
                value = state == "on"
            else:
                raise ValueError("Track state must be on or off")
            timeline = track_settings_copy(room, args.save_copy.resolve(), track_id, {setting: value})
        elif operation == "paste-grade":
            source_path, source_clip = args.paste_grade
            timeline = paste_grade_copy(room, args.save_copy.resolve(), Path(source_path).resolve(), source_clip,
                                        args.selected_clip)
        elif operation == "set-grades":
            timeline = set_grades_copy(room, args.save_copy.resolve(), json.loads(args.set_grades))
        elif operation == "clip-grade":
            timeline = clip_grade_copy(room, args.save_copy.resolve(), args.selected_clip, args.clip_grade)
        elif operation == "clip-hue-saturation":
            timeline = clip_effect_copy(room, args.save_copy.resolve(), args.selected_clip,
                                        args.clip_hue_saturation, "hueSaturation", hue_saturation_settings,
                                        ("video", "image"), "Hue/Saturation")
        elif operation == "clip-levels":
            timeline = clip_effect_copy(room, args.save_copy.resolve(), args.selected_clip,
                                        args.clip_levels, "levels", levels_settings, ("video", "image"), "Levels")
        elif operation == "clip-green-screen":
            timeline = clip_effect_copy(room, args.save_copy.resolve(), args.selected_clip,
                                        args.clip_green_screen, "greenScreen", green_screen_settings,
                                        ("video", "image", "solid"), "Green screen")
        elif operation == "clip-mask":
            timeline = clip_effect_copy(room, args.save_copy.resolve(), args.selected_clip,
                                        args.clip_mask, "mask", mask_settings, ("video", "image", "solid"), "Mask")
        elif operation == "set-effects":
            timeline = clip_effects_request_copy(room, args.save_copy.resolve(), args.selected_clip, json.loads(args.set_effects),
                                                 args.voice_model, args.voice_separator or "sherpa-onnx-offline-source-separation",
                                                 args.voice_cache, args.ffmpeg)
        elif operation == "clip-drop-shadow":
            timeline = clip_effect_copy(room, args.save_copy.resolve(), args.selected_clip,
                                        args.clip_drop_shadow, "dropShadow", drop_shadow_settings,
                                        ("video", "image", "solid"), "Drop shadow")
        elif operation == "clip-transition":
            timeline = clip_transition_copy(room, args.save_copy.resolve(), args.selected_clip, *args.clip_transition)
        elif operation == "clip-axis":
            axis, data = args.clip_axis
            if axis not in ("x", "y"):
                raise ValueError("The animation axis must be x or y")
            timeline = clip_motion_copy(room, args.save_copy.resolve(), args.selected_clip, axis + "Move", data)
        elif operation == "clip-zoom":
            timeline = clip_motion_copy(room, args.save_copy.resolve(), args.selected_clip, "zoom", args.clip_zoom)
        elif operation == "set-transform":
            timeline = transform_request_copy(room, args.save_copy.resolve(), args.selected_clip, json.loads(args.set_transform))
        elif args.clip_framing:
            timeline = clip_framing_copy(room, args.save_copy.resolve(), args.selected_clip, args.clip_framing)
        elif operation == "voice-isolation":
            state, amount = args.voice_isolation
            timeline = voice_isolation_copy(room, args.save_copy.resolve(), args.selected_clip, state == "on", amount,
                                            args.voice_model, args.voice_separator or "sherpa-onnx-offline-source-separation",
                                            args.voice_cache, args.ffmpeg)
        elif operation == "clip-gain":
            timeline = clip_gain_copy(room, args.save_copy.resolve(), args.selected_clip, edit_gain(args.clip_gain))
        elif operation == "set-audio":
            timeline = clip_audio_settings_copy(room, args.save_copy.resolve(), args.selected_clip, json.loads(args.set_audio))
        elif operation == "audio-fades":
            timeline = clip_fades_copy(room, args.save_copy.resolve(), args.selected_clip, args.audio_fades)
        elif operation == "video-fades":
            timeline = clip_fades_copy(room, args.save_copy.resolve(), args.selected_clip, args.video_fades,
                                       kind="video")
        elif operation == "place-source":
            timeline = place_media_copy(room, args.save_copy.resolve(), json.loads(args.place_source))
        elif operation == "move":
            timeline = move_copy(room, args.save_copy.resolve(), args.selected_clip, frame_number, args.move_track,
                                 selection=selection)
        elif args.sequence:
            width, height, rate = args.sequence
            timeline = sequence_copy(room, args.save_copy.resolve(), int(width), int(height), rate)
        elif args.match_sequence:
            timeline = sequence_copy(room, args.save_copy.resolve(), selected_clip=args.selected_clip)
        elif operation == "sequence-color":
            timeline = sequence_color_copy(room, args.save_copy.resolve(), args.sequence_color)
        elif operation == "magic-plan":
            timeline = magic_plan_copy(room, args.apply_magic_plan.resolve(), args.save_copy.resolve())
        elif operation == "source-color":
            timeline = source_color_copy(room, args.save_copy.resolve(), args.selected_clip, args.source_color)
        elif args.set_marker is not None or args.delete_markers is not None:
            deleting = args.delete_markers is not None
            request = json.loads(args.delete_markers if deleting else args.set_marker)
            timeline = timeline_marker_request(room, args.save_copy.resolve(), request, delete=deleting)
        elif operation == "marker":
            timeline = marker_copy(room, args.save_copy.resolve(), add=args.add_marker,
                                   edit=args.edit_marker, remove=args.remove_marker)
        elif operation == "music-beats":
            timeline = music_edit_copy(room, args.save_copy.resolve(), args.selected_clip, args.ffmpeg,
                                       args.align_cuts_to_beat)
        elif args.paste_clips:
            position, source, clip, scope = args.paste_clips
            if scope not in ("same", "other"):
                raise ValueError("Clipboard scope must be same or other")
            timeline = paste_copy(room, args.save_copy.resolve(), Path(source).resolve(), clip,
                                  int(position), same_project=scope == "same", selection=selection)
        elif args.reverse_clip:
            timeline = reverse_copy(room, args.save_copy.resolve(), args.selected_clip)
        elif operation == "speed":
            timeline = speed_copy(room, args.save_copy.resolve(), args.selected_clip, args.clip_speed,
                                  sticky=args.sticky_edges)
        elif args.set_speed_ramp is not None:
            request = json.loads(args.set_speed_ramp)
            if not isinstance(request, dict):
                raise ValueError("Give ramp settings as an object")
            timeline = retime_copy(room, args.save_copy.resolve(), args.selected_clip, ramp_request=request)
        elif operation == "speed-ramp":
            timeline = speed_ramp_copy(room, args.save_copy.resolve(), args.selected_clip, args.speed_ramp,
                                       sticky=args.sticky_edges)
        elif operation == "attach-transcript":
            timeline = attach_transcript_copy(room, args.save_copy.resolve(), args.selected_clip,
                                              args.attach_transcript.resolve())
        elif operation == "transcribe-clip":
            def recognize(asset):
                return recognize_transcript(room, asset, args.transcribe_clip.resolve(), args.whisper_cli or "whisper-cli",
                                            args.transcript_language or "auto", args.ffmpeg)

            timeline = caption_transcript_copy(room, args.save_copy.resolve(), args.selected_clip, recognize)
        elif operation == "captions-visible":
            timeline = caption_visibility_copy(room, args.save_copy.resolve(), args.captions_visible == "true")
        elif operation == "caption-style":
            timeline = caption_style_copy(room, args.save_copy.resolve(), args.caption_style)
        elif operation == "set-captions":
            def caption_transcript(asset):
                model = args.transcript_cache_model
                if model is None or not model.is_file():
                    raise ValueError("Configure a local Whisper model or attach a transcript before generating captions")
                data, _ = ensure_indexed_transcript(room, asset, args.transcript_cache, model, transcript_stamp(model),
                                                     args.whisper_cli or "whisper-cli", args.transcript_language or "auto",
                                                     args.ffmpeg, args.transcript_index_active)
                return data

            timeline = caption_request_copy(room, args.save_copy.resolve(), json.loads(args.set_captions), caption_transcript)
        elif operation == "caption-text":
            timeline = edit_caption_copy(room, args.save_copy.resolve(), args.caption_text)
        elif args.freeze_at is not None:
            request = json.loads(args.freeze_at)
            if not isinstance(request, dict):
                raise ValueError("Give freeze settings as an object")
            if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
                   for key, value in request.items() if key in ("at", "seconds")):
                raise ValueError("Choose a nonnegative freeze time and duration")
            timeline = freeze_copy(room, args.save_copy.resolve(), args.selected_clip, None,
                                   request.get("seconds", 2), at=request.get("at"))
        elif args.freeze_frame:
            position, seconds = args.freeze_frame
            timeline = freeze_copy(room, args.save_copy.resolve(), args.selected_clip, int(position), seconds)
        elif operation == "duplicate":
            timeline = duplicate_copy(room, args.save_copy.resolve(), args.selected_clip, args.duplicate_at)
        elif args.close_all_gaps:
            timeline = close_all_gaps_copy(room, args.save_copy.resolve(), args.selected_clip)
        elif args.close_gap:
            track, position = args.close_gap
            timeline = close_gap_copy(room, args.save_copy.resolve(), track, int(position))
        elif args.detach_audio:
            timeline = unlink_copy(room, args.save_copy.resolve(), args.selected_clip)
        elif args.drag_trim:
            edge, offset = args.drag_trim
            timeline = drag_trim_copy(room, args.save_copy.resolve(), args.selected_clip, edge, int(offset),
                                      sticky=args.sticky_edges, selection=selection)
        elif operation == "trim-clip":
            timeline = trim_group_copy(room, args.save_copy.resolve(), args.selected_clip, json.loads(args.trim_clip))
        elif operation in ("ripple-head", "ripple-tail"):
            timeline = ripple_trim_copy(room, args.save_copy.resolve(), frame_number, args.selected_clip,
                                        head=operation == "ripple-head")
        elif deleting:
            if selection is None:
                timeline = delete_copy(room, args.save_copy.resolve(), args.selected_clip, ripple=args.ripple_delete)
            else:
                timeline = delete_clips_copy(room, args.save_copy.resolve(), selection, ripple=args.ripple_delete)
        elif args.save_copy:
            timeline = edit_copy(room, args.save_copy.resolve(), frame_number, args.selected_clip, operation,
                                 selection=selection)
        else:
            timeline = load_timeline(room)
        if args.render:
            levels = render(timeline, args.render, args.melt, args.frame, args.playback_preview, args.export_range,
                            loudness_target=args.loudness_target, ffmpeg=args.ffmpeg, ffprobe=args.ffprobe,
                            show_levels=args.playback_levels, framing=args.video_framing,
                            video_codec=args.video_codec, quality=args.export_quality, include_audio=not args.no_export_audio,
                            export_report=args.export_report, audio_scrub=args.audio_scrub_preview,
                            desktop_preview=args.desktop_preview)
            print(json.dumps(levels or {}, allow_nan=False) if args.playback_levels or args.export_report else args.render)
        elif args.measure_loudness:
            print(json.dumps(measure_loudness(timeline, args.melt, args.ffmpeg, args.export_range), allow_nan=False))
        else:
            print(json.dumps(timeline, indent=2))
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
