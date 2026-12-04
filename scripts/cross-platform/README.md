# Editroom cross-platform media prototype

The backend reads a version 1 `.room` project and renders its timeline with MLT. It exports SDR H.264 or HDR HLG HEVC in MP4, 48 kHz stereo PCM WAV, and PNG frames. HLG export requires a compatible MLT and FFmpeg build.

Media resolves relative to the project first, then by its original absolute path. Copy the project and media with their relative layout intact. The prototype ignores macOS bookmarks and cached transcodes. Missing source files stay in the library and on the timeline as offline clips. Previews omit their picture and sound. An export that includes offline clips on enabled tracks reports the missing media. Double-click an offline item in the Media panel or choose **Relink media** from its context menu. Relinking preserves the asset identity and all clip edits, and requires a replacement that covers the existing clips.

## Run the smoke test

Run the commands from the repository root. Use a new output directory on each run. The test generates its own project and source media, then verifies all 90 frames of a three-second export, seeks directly to four cut boundaries, and checks the codec, audio duration, and the two tones in both output formats.

### Ubuntu x64

```sh
sudo apt install python3 ffmpeg melt
python3 -B scripts/cross-platform/smoke_test.py build/cross-platform-smoke
```

On Ubuntu 24.04, build the HDR media runtime for 10-bit HLG export with the system FFmpeg. The desktop accepts this runtime through `--melt`.

```sh
sudo apt install cmake g++ pkg-config curl patch ffmpeg qt6-base-dev qt6-svg-dev \
  libavcodec-dev libavdevice-dev libavfilter-dev libavformat-dev libavutil-dev \
  libswresample-dev libswscale-dev libxml2-dev libgdk-pixbuf-2.0-dev libpango1.0-dev \
  libfontconfig1-dev libexif-dev libsamplerate0-dev librubberband-dev libfftw3-dev libebur128-dev
scripts/cross-platform/build_ubuntu_hdr_mlt.sh build/ubuntu-hdr-mlt
python3 -B scripts/cross-platform/smoke_test.py build/ubuntu-hdr-smoke --melt build/ubuntu-hdr-mlt/bin/melt
```

### Ubuntu package with HDR export

Build the MLT runtime on Ubuntu 24.04 with the dependencies from the HDR workflow, then pass its install directory when configuring the Qt 6 desktop. The resulting package selects the bundled runtime automatically when opening or exporting a project.

```sh
scripts/cross-platform/build_ubuntu_hdr_mlt.sh build/ubuntu-hdr-mlt
cmake -S scripts/cross-platform/desktop -B build/ubuntu-hdr-desktop -DCMAKE_BUILD_TYPE=Release \
  -DEDITROOM_UBUNTU_MLT_DIR="$PWD/build/ubuntu-hdr-mlt"
cmake --build build/ubuntu-hdr-desktop --parallel
cpack --config build/ubuntu-hdr-desktop/CPackConfig.cmake -B build/packages-hdr
sudo apt install ./build/packages-hdr/editroom-desktop_0.1.0_amd64.deb
```

### Windows x64

Open the [MSYS2 UCRT64 shell](https://www.msys2.org/) and run:

```sh
pacman -S --needed mingw-w64-ucrt-x86_64-python mingw-w64-ucrt-x86_64-mlt mingw-w64-ucrt-x86_64-ffmpeg mingw-w64-ucrt-x86_64-gdk-pixbuf2 mingw-w64-ucrt-x86_64-pango mingw-w64-ucrt-x86_64-rubberband mingw-w64-ucrt-x86_64-qt6-5compat mingw-w64-ucrt-x86_64-qt6-svg
python -B scripts/cross-platform/smoke_test.py build/cross-platform-smoke
```

The [MSYS2 MLT package](https://packages.msys2.org/packages/mingw-w64-ucrt-x86_64-mlt) provides `melt.exe`. The smoke test also accepts explicit executable paths through `--melt`, `--ffmpeg`, and `--ffprobe`. The MLT installation needs its `avformat` and `pixbuf` modules with Pango support, Rubber Band for pitch correction, and access to the `libx264` encoder for the MP4 test. The installed dependencies are for development testing. Review the enabled Qt, MLT and FFmpeg components before bundling a release.

## Try a project

Create an empty 1920×1080, 30 fps project with two video tracks and two audio tracks:

```sh
python3 -B scripts/cross-platform/room_probe.py build/new.room --new
```

Use `python` in place of `python3` in the Windows UCRT64 shell. The examples use the generated project, and the same commands accept an existing `.room` project in the supported subset.

```sh
python3 -B scripts/cross-platform/room_probe.py build/cross-platform-smoke/basic.room
python3 -B scripts/cross-platform/room_probe.py build/cross-platform-smoke/basic.room --render build/preview.mp4
python3 -B scripts/cross-platform/room_probe.py build/cross-platform-smoke/basic.room --render build/mix.wav
python3 -B scripts/cross-platform/room_probe.py build/cross-platform-smoke/basic.room --frame 30 --render build/frame-30.png
```

`--prepare-only` on the smoke test generates the project and checks the timeline and media paths with FFmpeg only. A direct frame seek checks cut boundaries independently of sequential export. Interactive scrubbing latency and Mac round-trip compatibility still need separate tests.

For MP4 or WAV, add `--export-range START END` to export a frame interval. It starts at the zero-based START frame and excludes END.

Use `--video-codec hevc` for HEVC, `--export-quality web` for a smaller MP4, or `--no-export-audio` for video without sound. `--loudness-target` accepts a target from −40 to −5 LUFS. `--export-report` returns the output dimensions or duration and any measured loudness as JSON.

## Save the current project under a new name

Use **File → Save As** to save the current edit and its marked range to a new `.room` file. Relative media paths are recalculated when the destination is in another folder. The desktop switches to the new file and keeps the current undo and redo history.

```sh
python3 -B scripts/cross-platform/room_probe.py build/edit.room --copy-project build/checkpoint.room --in-frame 36 --out-frame 66
```

Frame values are optional and zero-based. Use `-1` to clear a saved point in the copy.

## Append audio or video in a project copy

Use FFprobe to import local SDR video or audio. Each file is appended at the end of the timeline. A video with sound creates linked video and audio clips. The project retains its frame size and frame rate, and repeat imports reuse the asset.

```sh
python3 -B scripts/cross-platform/room_probe.py build/new.room --append-media clip.mp4 --append-media music.wav --save-copy build/imported.room
```

## Split, trim or delete in a project copy

The split uses a zero-based timeline frame. Add `--selected-clip UUID` to limit it to one clip and its linked clips. It retains the original project and re-links the copy to the same media, including when you save it in a different directory.

```sh
python3 -B scripts/cross-platform/room_probe.py build/cross-platform-smoke/basic.room --split-frame 45 --save-copy build/edit.room
```

Use `--trim-head FRAME` or `--trim-tail FRAME` instead of `--split-frame`, together with `--selected-clip UUID`, to shorten a clip and its linked clips at the playhead. Other clips keep their original positions. Use `--delete --selected-clip UUID --save-copy FILE.room` to remove the selected clip and its unlocked linked clips. Deletion keeps gaps in place and retains the source assets. Use `--ripple-delete` with the same arguments to shift following clips on each affected track by the duration removed from that track.

## Move a clip to a new position

Use **Edit → Move clip to playhead** after selecting a clip and placing the playhead. You can also **Shift-drag** a clip to preview the new time and track before dropping it. Drop on an unlocked track of the same type. Linked partners move by the same amount in time and keep their own tracks. The move requires room on all affected tracks and is canceled if a linked clip is locked or would move before the timeline start.

```sh
python3 -B scripts/cross-platform/room_probe.py build/edit.room --selected-clip UUID --move-to 60 --save-copy build/moved.room
```

## Build the desktop prototype

Click **New** or press **Ctrl+N** to create an empty project. Use **Import** in the Media panel to append audio, video or still images. Supported still formats are PNG, JPEG, BMP and TIFF. Still clips start at five seconds and preserve their aspect ratio and transparency. Click or drag the timeline to preview a frame, use Left and Right to step one frame, or double-click a listed asset to jump to its first visible use.

Use **+** and **−** below the timeline or **Ctrl** with the mouse wheel to zoom around the playhead. Swipe horizontally, use **Shift** with the wheel, or drag the horizontal scrollbar to move through the timeline. When the timeline is zoomed in, dragging near either edge scrolls to reveal more of the sequence. Click **Fit** or press **Shift+Z** to show the whole sequence.

Move the pointer over the timeline to preview a frame while the playhead stays in place. Press **K** to toggle skimming. **View → Play from skimmer** controls whether playback starts at the pointer or the playhead.

Enable **View → Audio scrubbing** or press **Shift+S** to hear short bursts of the timeline mix while skimming or dragging the playhead. Editroom prepares the sound near the playhead in the background. A jump to an uncached part of a long timeline can take a moment while Editroom mixes that region.

Drag a box from empty space between clips to select several clips and their unlocked links. Hold **Shift** while drawing another box to extend the selection, or **Shift-click** a clip to add or remove its group. Press **Ctrl+A** with the timeline focused to select all unlocked clips. **Split**, **Trim**, **Cut**, **Copy**, **Paste**, **Delete** and **Ripple delete** apply to the entire selection.

Drag a selected clip in a multi-clip selection to move the group together. Moving across tracks preserves spacing between selected tracks of the same type, while linked clips on the other track type move in time on their existing tracks. Drop in a free region of unlocked tracks.

Use **Edit → Insert solid color** to add a color clip at the earliest free position, starting at the playhead. The color picker supports transparency. **Edit → Insert title** and **Edit selected title** let you set multiline text, font, size, color, weight, position, outline and soft shadow. The shadow has separate color, opacity, blur and distance controls. Installed fonts are used on the rendering platform.

Select a clip and use the ruler to move the playhead without clearing the selection. **Split** cuts the selected clip and its links, or all unlocked clips at the playhead when nothing is selected. **Trim** shortens the selected clip without shifting later clips. **Q** and **W** ripple trim from the nearest earlier or later edit to the playhead. If a selected clip crosses the playhead, the operation is scoped to its track and linked tracks. With no such selection, it closes the interval across all unlocked tracks. **Copy** and **Paste** keep the selected clip and its unlocked links together, including when you open another project in the same app session. Paste starts at the playhead, reuses existing media when possible and overwrites the covered portions of clips on the destination tracks. **Cut** copies the same selection, then removes it while preserving the gaps. **Edit → Duplicate clip** copies the selected clip and its unlocked links directly after the selection. The copies share a new link and overwrite any portions on their destination tracks. **Edit → Detach audio** separates linked audio and video without changing their positions. **Edit → Insert freeze frame** holds the selected video frame for two seconds at the playhead. Later clips on the affected and linked tracks shift to make room, leaving a gap in the linked audio. **Edit → Set clip speed** changes the playback rate while keeping the source span and retiming unlocked linked clips. When a slower clip reaches the next clip on its track, it pushes that clip forward. **Edit → Reverse clip** plays the same source span backward, including the unlocked linked audio. Use **Play clip forward** to restore its direction. **Delete** removes the selected clip and its unlocked links. **Shift+Delete** performs a ripple delete. Use **Edit → Undo** and **Redo** to revisit earlier edits, including the playhead position and marked range. Opening a project starts a new history.

Use **Edit → Set speed ramp** to set the starting and ending speeds and the four source-time points that ease into and out of the clip’s middle speed. **Set clip speed** sets that middle speed. Changing or removing a ramp keeps the source span and retimes unlocked linked clips. Splitting and trimming retain the curve on the footage that remains. Audio uses Rubber Band to compensate for pitch changes. Compensation is approximate during rapid speed changes.

Drag either edge of a clip to trim it directly on the timeline. The same edge moves by the same number of frames on selected clips and their unlocked links. The drag stops at the nearest clip or the source media boundary, and one undo restores the previous edges.

Enable **Edit → Sticky edges** or press **R** to move touching clips along with the trimmed edge. Trimming an attached start keeps the clip in place and changes which source frames it contains. Fixed speed and speed ramps also carry touching clips and their linked partners. If a locked or stationary clip prevents a speed change, the edit reports what blocked it.

**Edit → Snapping** (**S**) aligns moves, trims, marker drags and timeline scrubbing to nearby clip edges, markers or range points. The playhead is also a snap target when dragging edits. Hold **Ctrl** to temporarily reverse the snapping setting while you drag.

Select an audio clip or a video with linked audio and use **Captions → Transcribe selected clip** to generate timed captions on this computer. Install the [whisper.cpp command-line tool](https://github.com/ggml-org/whisper.cpp/tree/v1.8.2) and select its executable and a [GGML Whisper model](https://huggingface.co/ggerganov/whisper.cpp/tree/main) the first time. Choose `auto` to detect the spoken language, or enter a code such as `en` or `zh`. Choose a multilingual model for languages besides English. Editroom transcribes the original audio file, so words retain their source timestamps through later cuts. The project keeps the transcript when it is reopened or moved.

Use **Media → Import files to library** to bring in source media while keeping the timeline and sequence settings. To import and append to the timeline in one step, use the **Import** button. **Media → Link media folder** brings media from a directory and its subfolders into the library. Editroom also scans linked folders in the background when a project opens or you switch back to the app. Use **Refresh linked folders** to scan them immediately. Refresh picks up additions and removes missing items that are unused. Missing sources still used in the timeline remain in the project so you can relink them.

Select an item in **Media** and choose **Media → Place source range** to use it again without reimporting it. Set the timeline start, source in point, duration and destination track. Placement replaces only the covered range on the destination track. A video carries linked sound onto a free audio track, or creates one if needed. Undo removes the whole placement.

Use **Captions → Background transcription** to index the project’s audio and video sources using the same Whisper command, model and language. Editroom starts indexing when idle after a project opens or media is added or relinked. The transcripts stay in the local cache for search. To add visible captions to a sequence, use **Transcribe selected clip**.

Use **Captions → Find in transcripts** or **Ctrl+F** to look up spoken words across the project. Results show surrounding words and source time. Play an occurrence from its source or jump to it when it is used on the timeline. Search ignores case and accents, and accepts a partial final word.

Use **Media → Find by picture content** to search imported videos and photos with a short description, such as “a dog”. Choose a local Python with `numpy`, `onnxruntime` and `tokenizers`. Set the model folder to a local copy of [TinyCLIP](https://huggingface.co/onnx-community/TinyCLIP-ViT-8M-16-Text-3M-YFCC15M-ONNX/tree/main) containing `tokenizer.json` and `onnx/model_quantized.onnx`. Install the three packages with `python -m pip install numpy onnxruntime tokenizers` in that interpreter. On Windows, select the Python executable from that environment in the search dialog. The first search samples video frames and creates a local index. Choose a result to preview the original or jump to its position on the timeline. **Media → Background scene indexing** can prepare the same index when Editroom is idle, using the same Python command and model folder.

To import captions from another tool, select an audio clip or a video with linked audio and choose **Captions → Import timed transcript**. The JSON file contains a `words` array with `start`, `end` and `text` for each word, measured in source seconds. You can include a `language` field. Editroom saves the transcript with the media entry, groups words into short captions, and highlights the current word. Captions follow audio edits and appear in frame previews and MP4 exports. **Captions → Show captions** controls visibility. Rendering captions requires MLT’s `avfilter.ass` filter.

Use **Captions → Caption style** to set text size and vertical position, choose the text, highlight and outline colors, or turn off highlighting and outlines. One style applies to the complete caption track.

Move the playhead over a caption and use **Captions → Edit caption at playhead** to correct the text. The changes apply to other captioned uses of the same source words. An empty edit removes that caption. Undo restores it.

Open an audio track’s menu and choose **Audio ducking** to lower it under another audio track. Select the track carrying the voice and set the gain while that track has sound. A short pause keeps the background lowered, and a longer pause lets it recover. Muted and excluded solo tracks do not trigger ducking.

Audio clips show source waveforms on the timeline once their media has been read. The waveforms follow trims, constant speed changes, speed ramps and reverse playback. Muted tracks retain their waveforms.

The meter beside **Play** shows the left and right peak levels from the preview audio, including track gain, mute, solo and ducking. It clears when playback pauses.

Use **Export → Measure mix loudness** or **Measure marked range loudness** to inspect the current audio mix. The report shows integrated LUFS, sample peak in dBFS and true peak in dBTP. An interval shorter than 400 ms can show peaks even when integrated loudness is unavailable.

Choose **Export → Loudness target** before exporting MP4 or WAV. The presets are **As mixed**, **−14 LUFS** for web and YouTube, **−16 LUFS** for podcasts, and **−23 LUFS** for broadcast. The selected target applies to both full and marked-range exports. A look-ahead limiter protects true peaks when the requested gain would push them above the ceiling.

Choose **Export → Final Cut Pro XML** to transfer the editable sequence, source media links, tracks, markers, generators, static framing, gain and retiming. The file references the original files on disk. A recipient using a different directory layout may need to relink them. The export follows the Mac editor’s interchange behavior for transitions by mapping them to the receiving editor’s Cross Dissolve. Keep the .room project for Editroom-specific effects and captions.

Choose **Export → MP4 framing** to output the sequence shape or crop to **Vertical 9:16**, **Square 1:1**, or **Portrait 4:5**. Select the output resolution and drag in the preview or enter the crop center. The resolution refers to height for the sequence shape and the short side for the presets. The framing applies to full and marked MP4 exports, with captions placed in the new output frame.

**Edit → Set clip framing** scales and positions a selected video, image, or solid. The X and Y fields show pixel offsets from the center of the sequence frame. **Edit → Animate clip zoom** moves between a starting scale and the clip's framing. Choose an inward move, an outward move, or both, then set the times relative to the clip start. **Animate horizontal position** and **Animate vertical position** move independently between a starting offset and the position from **Set clip framing**. They can play alongside a zoom.

**Edit → Set incoming transition → Dip to black** fades across the cut into a clip that touches the previous clip on the same video track. Linked audio on the same audio track fades to silence at the cut when its edges line up. **Dissolve** blends the two clips using footage just before the incoming clip or just after the outgoing clip. When both sides lack enough footage, Editroom can shorten the incoming clip and its linked audio to create room. **Wipe** uses the same media handles and moves the edge of the incoming picture across the sequence from left to right.

SDR sequences automatically convert tagged HLG and PQ sources to Rec.709 before preview and export. Use **Edit → Source color profile** to interpret an untagged source as Apple Log, Apple Log 2, HLG, PQ or SDR. The interpretation applies to that source throughout the project, and Export to FCPXML still references the original files. The first preview of an HDR or Log source prepares a color-converted local cache for reuse.

**Edit → Color grade** adjusts exposure, contrast, saturation, temperature and tint on the selected visual clip. Shadows, midtones and highlights have separate color and level controls. Choose a built-in Look and set its intensity to blend it with the original colors before correction. Use **Load LUT…** to select a 3D `.cube` file. Keep the file with the project when moving it between computers. If the LUT is unavailable, Editroom still applies the clip’s other color corrections. Turning the grade off keeps its settings for later.

Use **Edit → Copy grade** and **Edit → Paste grade** to transfer Color grade, Hue/Saturation and Levels between video or image clips, including across projects. Pasting replaces those three effects to match the source. It retains a custom LUT reference when the destination is in another folder.

Use **Edit → Hue/Saturation** on a video or still image. Master adjusts every color. Reds, yellows, greens, cyans, blues and magentas target their part of the color wheel. The effect runs after Color grade. Disable the effect to keep its settings while previewing or exporting the original hue, saturation and lightness.

Use **Edit → Levels** to set the black and white input points and the midtone gamma of a video or still image. Gamma above 1 lifts midtones and gamma below 1 darkens them. Levels run after Hue/Saturation.

Use **Edit → Green screen** to remove a green or blue background from a video, still image or solid. Threshold controls how strongly a color must match the screen. Feather softens the edge. The effect also reduces color spill and keeps the clip’s existing transparency. Screen keying needs an MLT build with the avformat and Qt modules.

Use **Edit → Mask** to keep the inside or outside of a rectangle on a video, still image or solid. Center, width and height are percentages of the sequence frame. The mask supports rotation, rounded corners and feathering. It moves and scales along with the clip framing.

Use **Edit → Drop shadow** to set a clip’s shadow color, opacity, blur and distance. A shadow follows the visible shape, including green screen and mask cutouts. Set **Shadow** in the Mask dialog to give that mask its own soft shadow.

Use **Sequence → Sequence color space** to switch between SDR Rec.709 and HDR HLG Rec.2020. HDR MP4 exports use 10-bit HEVC with HLG delivery tags. Still-frame and playback previews use Rec.709. The export needs MLT 7.38 or newer with its Qt module and FFmpeg with the `libx265` encoder. Use `--melt` to select a newer installation when the system package is older.

Use **Sequence → Sequence settings** to set the output dimensions and frame rate. Choose a frame-size preset or enter an even width and height. Changing the frame rate keeps clip and marker times. The playhead and in/out points move to the nearest frames at the new rate. **Sequence → Match selected video** sets both the frame size and the closest standard frame rate from the selected clip’s source. When the first imported video differs from an unlocked sequence, the import offers to match it or keep the current settings. Explicit sequence settings take priority.

Press **M** to add a time marker at the playhead or edit one on that frame. Click a marker flag to jump to it, drag it to change its time, or double-click it to set its name and color. The **Markers** menu lists the project's markers and can clear them all. Marker edits support undo and are stored in the project.

Select a music clip on an audio track, then use **Markers → Add music beat markers** to show detected beats and bar starts. **Sequence → Align cuts to music beats** rolls nearby cuts on the chosen video track up to 160 ms to a detected beat. The music stays in place. Locked links, transitions, gaps and insufficient source handles limit which cuts can move. Both commands support undo.

Right-click an empty part of a track and choose **Close gap** to pull the following clips and their unlocked links left. The move stops at the timeline start or an earlier clip on a linked track. **Edit → Close all gaps** closes spaces between clips on the selected clip’s track, or across unlocked tracks when nothing is selected.

Use the **Tracks** menu to add video or audio tracks. Click a track label to remove a track or to hide or show a video track, or to mute or solo an audio track. **Lock track** prevents clip edits while keeping the track in playback and export. Disabled tracks remain visible in the timeline. These settings affect preview and export. Use **Track gain** on an audio track to adjust its level in dB. Select an audio clip and choose **Edit → Set audio clip gain** to adjust that clip independently. Track and clip gain are added in dB. **Edit → Set audio fades** adjusts the selected audio clip’s fade durations and curves. **Edit → Set video fades** changes the opacity of a video clip so lower tracks show through. Fade shapes are retained in a marked-range export.

Select an audio clip or a video with linked audio, then choose **Edit → Voice isolation**. **Remove background** controls how much of the original background remains. The first use needs the local [sherpa-onnx source separation command](https://github.com/k2-fsa/sherpa-onnx/releases/tag/v1.12.34) and a [UVR ONNX model](https://k2-fsa.github.io/sherpa/onnx/source-separation/models.html#uvr). Editroom keeps the isolated voice in its local data directory so that changing the amount does not rerun the model. Reopen **Voice isolation** to prepare the source again on another computer or after replacing the original media.

Use **Magic → Describe an edit** to write a request and generate a plan using a local model installed in [Ollama](https://docs.ollama.com/). Start Ollama on its default local port, enter the model name and choose **Generate plan**. Try a request such as “Add a marker at the playhead and a title that says ‘Opening’ at 1 second.” Editroom passes the playhead, selected clip and a summary of the timeline to the local model. Review the resulting steps before applying them.

Use **Magic → Build a cut from the library** to choose a duration, pacing, music, and an optional title. Editroom ranks picture ranges by detail and exposure and aligns cuts to the beat when it finds a steady rhythm. The plan replaces the editable clips and preserves locked tracks. Review the plan before applying it as one undoable edit. MCP clients can call `auto_edit` with `preview: true` to get the steps and project revision, or apply the cut directly.

Use **Magic → Open edit plan** to review and apply a JSON plan against the current project. The plan is checked on a temporary copy before the confirmation dialog enables **Apply plan**. Confirming applies all steps as one undoable edit. For example, this plan adds a marker and title. Times are in timeline seconds.

```json
{"steps":[{"tool":"add_marker","at":0.5},{"tool":"add_title","text":"Opening","start":1,"duration":2}]}
```

Plans can use `add_clip`, `split_clip`, `trim_clip`, `move_clip`, `set_speed`, `delete_clips`, `set_transition`, `add_marker`, `add_title` and `set_sequence`. Run `room_probe.py PROJECT --preview-magic-plan PLAN` to check a plan from the command line.

Use **Magic → Enable local MCP** to let a local MCP client inspect and edit the open project. Use **Copy MCP endpoint path** in the same menu to get its connection file. Set up a local stdio server in your client with this configuration, substituting the actual script and endpoint paths.

```json
{"command":"python3","args":["-B","/absolute/path/to/editroom_mcp.py","--endpoint","/absolute/path/to/endpoint.json"]}
```

For a source build, the bridge script is next to the executable. A DEB installation puts it in `/usr/libexec/editroom/`. For the Windows ZIP, use the full path to `bin\python.exe` as the command and `bin\editroom_mcp.py` as the script.

The client can read the open project and media, analyze picture quality or music beats for a library item, place a library source range, preview an edit plan, apply a plan to the current revision, undo or redo, and control playback. Use `get_frame` to view the composed timeline at the playhead or at a time in seconds. It returns a PNG with a long edge of at most 640 pixels. Use `look_at_media` to view a library photo or a video contact sheet labeled with the actual source times. Use `import_media` with absolute file or directory paths to add sources to the library. Folders are scanned recursively and stay linked. Use `download_media` to import one direct HTTPS audio file. Editroom keeps it in **Downloaded Music** beside the project with a source record for the URL and supplied licence. Use `note_media` to save or replace a note about a source. The note is kept on this computer, appears in `list_media` and `look_at_media`, and applies across projects that use the same version of the file. Use `get_transcript` to read timed sentences and pauses, with optional word times. Editroom uses imported speech data or the configured local Whisper model. Use `search_media` with `shows` to search pictures and source names, or `said` to search available transcripts. Give both to find sources that satisfy both queries. Enable picture search in the Media menu to include visual matches. Use `split_clip` to split linked clips with one call and get the resulting clip IDs. Use `move_clip` to move linked clips to a new time. The selected clip can switch to a named track such as V2 or A1. The move trims any clips it overlaps on the destination tracks. Use `trim_clip` to adjust one or both edges of linked clips in one edit. Use `set_transition` to set or remove the transition from the touching clip on the same track. Use `set_sequence` to change sequence dimensions, frame rate or HDR mode and read the resulting settings. Plan edits can be undone as a single edit. Use **File → Save** or `save_project` to write them to the open project file. The MCP save tool accepts an optional revision to guard against changes since inspection. Use `list_looks` to see the built-in color presets. Use `set_grade` to update a preset, a local `.cube` LUT or individual color settings on several video or photo clips in one edit. Use `reverse_clip` to toggle the direction of a clip and its linked sound, or `detach_audio` to edit the picture and sound independently. Use `duplicate_clip` to copy a clip and its linked items to a timeline time, or `freeze_frame` to insert a hold at a video frame. Use `set_audio` to update a clip’s gain and fades in one edit. Use `add_solid` to place a solid at a timeline time, optionally on a specified video track. Use `set_solid_color` to recolor that clip. Use `set_transform` to set scale, framing, zoom, pan and tilt in one operation. Use `add_title` to place a title at the requested time, above the primary video track by default or on a specified video track. Use `set_title_style` to update title text, font, position, outline or shadow. Use `set_effects` to update or remove picture effects and voice isolation. It reuses the desktop’s configured local separator when it needs to prepare a new voice stem. Use `set_captions` to caption selected sound, set its style, correct text at timeline times or remove captions. It uses attached or cached transcripts and can invoke the configured local Whisper model. Use `set_speed_ramp` to ease between different speeds using source times and keep linked clips in the edit. Use `set_speed` for a fixed playback rate or to change the middle rate of an existing ramp. Use `add_track` to add an audio or video track. Use `set_track` to lock tracks, hide picture tracks, or set mute, solo and gain on audio tracks. Use `set_marker` to add, name, move or recolor a timeline marker, or `delete_markers` to remove markers by ID or clear them all. Use `export` to queue an MP4 or WAV, with optional crop, size, codec, quality, loudness and in/out range. Use `export_status` to follow the job, or `wait: true` to wait up to four minutes for its result. Exports use a new filename in the last desktop export folder or beside the project. Disable **Enable local MCP** to disconnect the client. The connection listens on loopback and is off at startup.

Use **File → Save** or **Ctrl+S** to write the edits and in/out points to the current project, or **File → Save As** to write them to a new file. An asterisk by the project filename indicates unsaved changes. If another program changes the original file while Editroom is open, use Save As to keep the working edits under a new name.

Use **File → Keyboard shortcuts** to reassign or clear timeline and project commands. Editroom flags conflicts before saving. **Restore Defaults** restores the original keys. Changes apply to all projects on this computer.

Press **Space** or click **Play** for continuous audio/video playback. The first play after opening or editing a project renders a temporary H.264 preview up to 960×540. Play and pause reuse the current preview cache. Turn on **Range → Loop playback** to repeat the marked interval, or the whole timeline when no range is marked. The loop setting is remembered. Timeline clicks and frame stepping pause playback and display the exact selected frame. Set in and out points with **I** and **O**, or use the MCP tool `set_in_out`. To refine a marked point, drag its handle on the ruler. Then choose the marked range in the Export menu for MP4 or WAV. Exports use the project settings and include unsaved edits.

CMake prefers Qt 6 and can also build with Qt 5. Both require Qt Multimedia and an H.264/AAC playback backend. On Ubuntu with Qt 5, install `qtmultimedia5-dev libqt5multimedia5-plugins gstreamer1.0-libav`. The build copies `room_probe.py` and `editroom_mcp.py` next to the executable. Keep these files together. At runtime, the desktop app uses Python and MLT from `PATH`, or accepts explicit paths with `--python` and `--melt`. Media import also needs FFprobe, which you can override with `--ffprobe`.

Use `delete_clips` to remove several clips and their linked items in one edit. Set `ripple` to close the resulting gaps on the affected tracks. The result reports the deleted clip IDs.

The [cross-platform workflow](../../.github/workflows/cross-platform.yml) runs the media suite and checks that the packaged application opens a project and displays its first preview frame on Ubuntu and on a native Windows runner. To check a package locally, run its executable with `--check-preview` and the path to a nonempty `.room` project. The app closes with a nonzero exit code if opening or rendering fails.

### Ubuntu x64

Install the media dependencies above and the desktop build dependencies.

```sh
sudo apt install build-essential cmake qt6-base-dev qt6-multimedia-dev
cmake -S scripts/cross-platform/desktop -B build/cross-platform-desktop -DCMAKE_BUILD_TYPE=Release
cmake --build build/cross-platform-desktop --parallel
build/cross-platform-desktop/bin/editroom-desktop build/cross-platform-smoke/basic.room
```

### Install the Ubuntu 24.04 package

The HDR job in the [cross-platform workflow](../../.github/workflows/cross-platform.yml) publishes the x64 DEB after installing it and checking its 10-bit HLG export. Download the `Editroom-Ubuntu-24.04-x64` artifact from a successful run, extract it, and install the enclosed DEB with `apt install ./editroom-desktop_0.1.0_amd64.deb` as an administrator.

After a Qt 6 build, create the DEB from the repository root.

```sh
cpack --config build/cross-platform-desktop/CPackConfig.cmake -B build/packages
sudo apt install ./build/packages/editroom-desktop_0.1.0_amd64.deb
```

The package uses Ubuntu’s Qt, Python, MLT and FFmpeg packages. Launch **Editroom** from the applications menu, or open a project from its file manager. For another Linux distribution, build from source and use `cmake --install build/cross-platform-desktop --prefix "$HOME/.local"` with the runtime dependencies available on your system.

### Windows x64

Keep using the MSYS2 UCRT64 shell with the media dependencies above installed.

```sh
pacman -S --needed mingw-w64-ucrt-x86_64-{gcc,binutils,cmake,ninja,qt6-base,qt6-multimedia,qt6-multimedia-ffmpeg}
cmake -S scripts/cross-platform/desktop -B build/cross-platform-desktop -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build build/cross-platform-desktop --parallel
build/cross-platform-desktop/bin/editroom-desktop.exe build/cross-platform-smoke/basic.room
```

Build a portable ZIP in UCRT64 after building the desktop executable.

```sh
python -B scripts/cross-platform/package_windows.py --prefix "$(cygpath -w /ucrt64)" \
  --desktop build/cross-platform-desktop/bin/editroom-desktop.exe \
  --output build/packages/Editroom-Windows-x64.zip
```

The packager starts Qt and runs the media regression with the bundled Python, MLT and FFmpeg before writing the ZIP. Extract it and open `bin/Editroom.exe`. Keep the extracted directories together.

To also build a setup executable, install `mingw-w64-ucrt-x86_64-nsis` in UCRT64 and add `--installer build/packages/Editroom-Windows-x64-Setup.exe` to the packaging command. Setup installs Editroom for the current user and adds a Start menu shortcut. On a clean Windows runner, add `--check-install` to verify installation, reinstalling, playback startup and uninstalling.

For a Windows test build, add `--preview` and write `Editroom-Windows-x64-preview.zip`. This checks project editing, still-frame preview and SDR export before packaging. HDR export is covered by the full media regression.
