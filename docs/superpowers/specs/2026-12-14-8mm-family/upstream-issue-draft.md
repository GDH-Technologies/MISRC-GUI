**Title:** [Feature] 8mm (Video8 and Hi8) RF Preview video and AFM audio: proposal, asking for UI sign-off

## Summary

I'd like to add the 8mm family, Video8 and Hi8 in NTSC and PAL, to the RF Preview (decoded picture) and the Hi-Fi panel (AFM audio, which rides on the same RF). Before writing any code I'm asking for your sign-off on the UI part (CONTRIBUTING HARD RULE 0) and your view on a profile-table question. The design and measurements are below, and real NTSC Video8 and Hi8 RF samples are attached.

8mm PCM audio and LP-specific de-emphasis are out of scope for this change.

## What the signal looks like

An 8mm camcorder playing SP tapes, RF tapped from its playback head amp into a CX2388x card (cxadc, 40 MSPS, 8-bit, clockgen), read with `head -c /dev/cxadc0`. The camcorder's own L+R line output was recorded at the same time on the clockgen's audio input.

| Quantity | Video8 measured | Video8 nominal | Hi8 measured | Hi8 nominal |
|---|---|---|---|---|
| Sync tip | 4.197 MHz | 4.2 MHz | 5.691 MHz | 5.7 MHz |
| Blanking (0 IRE) | 4.562 MHz | 4.543 MHz | 6.236 MHz | 6.271 MHz |
| Peak (99th pct) | 5.99 MHz | 5.4 MHz white | 7.70 MHz | 7.7 MHz white |
| Line rate | 15735.6 Hz | 15734.3 Hz | 15735.6 Hz | 15734.3 Hz |
| Colour burst | coarse, 750-770 kHz | 743.44 kHz | 746 kHz | 743.44 kHz |
| AFM | 1.502 MHz only (mono) | 1.5 / 1.7 MHz | 1.495 + 1.700 MHz (stereo) | 1.5 / 1.7 MHz |
| ATF pilots | 102.5 / 119.0 / 148.9 / 165.4 kHz | four tracking tones | 165.4 kHz strongest | four tracking tones |

The Video8 peak above 5.4 MHz is the bright scene's overshoot. On the Hi8 tape the RF above 8 MHz is already more than 30 dB below the carrier band on this rig.

Reference decodes of the same RF:

- `vhs-decode --tf VIDEO8 --system NTSC` and `--tf HI8 --system NTSC`: clean pictures (Video8 120 fields, no dropouts; Hi8 120 fields, 29 dropout lines).
- `hifi-decode --8mm --ntsc` against the camcorder's line output (100 Hz to 8 kHz): Video8 mono **0.990**; Hi8 L **0.982**, R **0.972**, with only 0.62-0.67 across channels, so L and R are not swapped.

`<vhsdecode_video8_field.png>`

`<vhsdecode_hi8_field.png>`

## Proposed design

**Video8.** Two new RF profiles, NTSC and PAL, with vhs-decode's `format_defs/video8.py` values. For NTSC these match your Test Gen's Video8 row exactly (`gui_testgen.c`); its PAL row has a 4.224 MHz sync tip where vhs-decode has 4.20 MHz, which I'd check before relying on it:
- FM: sync 4.2 MHz, white 5.4 MHz (8571 Hz/IRE NTSC, 8400 Hz/IRE PAL).
- Colour-under: 743.44 kHz NTSC, 732.42 kHz PAL.
- Luma band: 1.9 to 7.15 MHz, which keeps the 1.5 MHz AFM carrier and the ATF pilots out of the picture.
- Chroma: a 1.5 MHz notch on the chroma path.
- De-emphasis: linear plus shelf. The nonlinear stage is omitted, as the S-VHS preview omits its own.
- Levels: the VHS display rule, plus the cold-start level acquisition from #36.

**Hi8.** Two more profiles from vhs-decode's Hi8 rows: sync 5.7 MHz, white 7.7 MHz (14286 Hz/IRE NTSC), the same colour-under and rotation as Video8, its own de-emphasis, and the AFM notch always on. With sidebands reaching about 10 MHz, Hi8 needs more than the ordinary input path, so it would join ED Beta and S-VHS in the wideband class and reuse ED Beta's 20 MSPS front end (soxr converter, 9.5 MHz passband). Like ED Beta, it would then need a source of at least 20 MSPS and refuse below that with a clear message. Whether 9.5 MHz keeps enough of Hi8's upper sidebands would be checked against the real tape, the same compromise ED Beta documents.

**Chroma rotation.** NTSC 8mm steps 0 / 180 degrees per track, the same as Beta. PAL 8mm steps 0 / -90 degrees, the same as PAL VHS. Today `beta_rotation` drives the track step and also several Beta-only level, display and filter choices. I'd split out a `rotation` field that only the track-step line reads, so 8mm reuses the existing track detection and flywheel without picking up the Beta-only behaviour.

**AFM audio.** An 8mm mode in `gui_vhs_hifi.c`, using hifi-decode's 8mm parameters (IEC 60843-1), the same for Video8 and Hi8:
- Carriers: 1.5 MHz ±100 kHz and 1.7 MHz ±50 kHz.
- Noise reduction: 2:1 expander, attack 3 ms, release 40 ms.
- De-emphasis: 75 / 27 µs.
- Channels: mono feeds both outputs when R is absent; sum/difference stereo when both carriers are present.

It would run in the RF Preview worker on the video RF, the way Beta Hi-Fi does.

## Questions for you

1. **UI (needs your sign-off).**
   - Video panel: Format gains **8mm**, with Presets **Video8** and **Hi8**. System is NTSC / PAL, as for VHS.
   - Hi-Fi panel: the Decoder cycle gains **8mm**.
   - Flags in the same change: `--video decoder=rf,format=8mm,system=ntsc|pal` plus a preset value (`video8` | `hi8`, following how the VHS and Beta presets are reached today), and `--hifi fmt=8mm`.
   - File names containing `video8` / `8mm` / `hi8` select it, as `svhs` does today.

   Would you prefer "Video8" over "8mm" as the Format name, or presets under VHS instead?
2. **Profile ids.** `rf_profiles[]` is indexed by id and asserted to end before the audio-only VHS Hi-Fi ids (13, 14). `gui_rf_routes_test.c` forbids renumbering. I'd append the four 8mm ids at 15 to 18, and make the table a designated-initializer array sized `GUI_RF_PROFILE_COUNT` with the audio-only slots empty. No existing id would move. Is that acceptable, or do you prefer another layout?
3. **Hi-Fi Auto.** A 1.5 MHz AFM carrier overlaps VHS NTSC's left channel at full deviation (1.3 MHz ± 150 kHz). I'd have Auto never pick 8mm from carrier position alone, only when a Video panel on that channel is set to 8mm. Does that match how you want Auto to behave?
4. **PR split.** I'd send Video8 video, then Hi8 video (the wideband front end), then AFM audio. Would you rather have the two video PRs as one?

## Plan

After your OK I'd send the PRs in that order. Each would include synthetic contracts on the Test Gen modulator and real-tape evidence (live lock, comparison with vhs-decode's TBC and the dongle's S-Video reference, AFM against the camcorder's line out), as in #36.

## Samples

- `<ntsc_video8_sp_sample.zip>`: 20.0 MB. 0.75 s of Video8 RF as FLAC (40 MSPS, 8-bit), the camcorder's line output over the same 0.75 s, `SHA256SUMS` and a README.
- `<ntsc_hi8_sp_sample.zip>`: 18.4 MB. The same for the Hi8 tape (stereo AFM).

The full 20 s captures are available on request.

---

*Investigated and written up by radodge together with Claude (Anthropic), using Claude Code.*
