---
paths:
  - "misrc_tools/misrc_gui/streaming/**"
  - "misrc_tools/misrc_gui/input/gui_preview_*"
  - "misrc_tools/misrc_gui/output/gui_video_record.*"
  - "misrc_tools/misrc_gui/output/gui_cc_record.*"
  - "misrc_tools/misrc_gui/output/gui_stream_sync.*"
  - "misrc_tools/misrc_gui/ui/gui_usbref_settings.*"
  - "misrc_tools/misrc_gui/visualization/gui_preview_panel.*"
  - "misrc_tools/test/gui_cc_record_*"
  - "scripts/fetch-mediamtx.sh"
  - "docs/superpowers/**"
---

# USB reference video, streaming and child processes

The reference-video ffmpeg and its audio, the dongle's device nodes, child processes and
mediamtx.

Moved word for word from `.claude/CLAUDE.md` on 2026-12-31. That file's "Rules by area"
section is the index of these rules.

- USB reference audio (2026-11-17, `docs/superpowers/specs/2026-11-17-usbref-audio-design.md`):
  the reference-video ffmpeg opens the dongle's ALSA card itself as
  `dsnoop:CARD=<id>,DEV=0,FORMAT=S16_LE,RATE=48000` (shared with the RTSP stream; never
  ALSA in the GUI process). Both tracks are timed by ARRIVAL: frames by their V4L2 kernel
  stamps (em28xx stamps the frame's END) onto a fixed-rate timeline with repeat/skip, audio
  by ffmpeg's ALSA stamps with `-copyts -itsoffset` + `aresample=async`. ffmpeg's scheduler
  pauses an input >= 100 ms ahead of the slowest stream and a sound card cannot pause: H.264
  with audio needs `-tune zerolatency` (guarded, "USB reference audio contract"). With both
  jacks wired to the camcorder, the StarTech's composite input carried no picture (mean luma
  18 vs 118 on S-Video, 2026-11-17): select the jack that has one before measuring anything.
  The encode is settings, set in the dialog's Recording codec window (`usbref_codec`,
  `usbref_h264_chroma`/`usbref_ffv1_chroma`, `usbref_h264_crf`/`_preset`/`_keyint`,
  `usbref_interlace`; `gui_video_encode_opts_from_settings`). Defaults: H.264 4:2:0 High,
  CRF 18 veryfast, keyframe 25, FFV1 4:2:2; a 4:2:0 conversion halves chroma per field
  (`scale=interl=1`) on an SD or interlaced source. An interlaced recording is also coded and
  marked as such, 4:2:2 and FFV1 included: `-flags:v +ildct+ilme` for libx264 and `setfield`
  for the frames, top field first (em28xx starts every frame on the top field; five of five
  tapes). Until 2026-12-30 every reference video was marked progressive. Keep H.264 at 4:2:0
  by default: as High 4:2:2 it played as audio over an empty window in VLC (VDPAU, no GPU
  decodes H.264 4:2:2, no software fallback) while ffprobe and ffmpeg decoded it fine. Check
  playback in a hardware-decoding player, not only ffprobe (guard "USB reference encode
  options").

- Dongle nodes (2026-12-30): em28xx suspends the WHOLE dongle when the last file on ONE of its
  nodes closes, even while the other node streams (mainline too). A captions check that opened
  and closed `/dev/vbi0` therefore stopped the picture, and a capture recorded an empty
  reference video. Whoever streams holds all of the dongle's nodes through
  `input/gui_dongle_hold.c`: opened before the stream, closed after it (the preview in
  `gui_preview_connect`/`preview_release_device`, captions in `gui_record_gdh.c`; guards "dongle
  hold wiring" and "dongle hold runtime"). Another program that opens and closes a node is
  harmless while a hold is up; with none, one `cat`/`v4l2-ctl` on the idle node stops the
  stream. An empty or short (> 5 s) reference video is an ERROR line in the capture log.

- Child processes: one thread reaps each child, and `kill`/`waitpid` take a local copy of the pid,
  never the shared field, because 0 means the whole process group. GNOME launches every app in
  gnome-shell's group, so a `kill(0, SIGTERM)` from the caption stop ended the desktop session
  and cut the FLAC files short (2026-12-29; guard "closed-caption stop reaps on one thread").

- mediamtx ports are canonical+100 (RTSP 8654, path `misrc-preview`). They were chosen to stay
  clear of capture-node's instances; capture-node is retired and the ports stay, so nothing
  that bookmarked them moves.
