# Design: the 8mm family (Video8 and Hi8, NTSC / PAL) in the RF Preview and Hi-Fi panels

Status: draft for Reece, then a feature proposal to harrypm (HARD RULE 0 sign-off
before any code). Base: harrypm/MISRC-GUI `main` at 57e38ab, plus PR #36 (VHS
level acquisition), which this design builds on.

## 1. Goal and scope

Decode an 8mm tape's RF, as a capture card sees it, into:

- **video**: a live RF Preview picture with colour, for NTSC and PAL Video8 and
  Hi8;
- **audio**: the AFM (FM audio) track, live in the Hi-Fi panel, from the same RF.

In scope: NTSC Video8 (real tape measured), NTSC Hi8 (real tape measured), PAL
Video8 and PAL Hi8 (synthetic tests only). Out of scope for now: 8mm PCM audio,
LP-specific de-emphasis (vhs-decode itself has only a TODO for it).

## 2. What the real signal looks like

An 8mm camcorder, SP tape, RF tapped from the playback head amp into a CX card
(cxadc, 40 MSPS, 8-bit, clockgen). 20 s captured with `head -c` straight from
`/dev/cxadc0`, with the camcorder's L+R line output recorded at the same time
on the clockgen's audio input (`raw_cxadc0_video8.u8`, `clockgen_ref_audio.wav`
beside this file).

| Quantity | Measured | Video8 NTSC nominal |
|---|---|---|
| Sync tip | 4.123 MHz | 4.2 MHz |
| Blanking (0 IRE) | 4.551 MHz | 4.543 MHz |
| Tip to blanking | 427 kHz | 343 kHz (40 IRE x 8571 Hz) |
| 99th pct (scene is dark) | 5.12 MHz | 5.4 MHz peak white |
| Line rate | 15730.9 Hz | 15734.3 Hz (camcorder 0.02 % slow) |
| Colour burst | ~740 kHz (coarse) | 743.44 kHz (47.25 fH) |
| AFM | 1.504 MHz only | 1.5 MHz L/mono, 1.7 MHz R (absent: mono) |
| ATF pilots | 102.5 / 119.0 / 148.9 / 165.4 kHz | the four 8mm tracking tones |
| 8-bit range | 4..240, no clipping | |

Every level sits inside the cold-start window the RF Preview already tolerates
(about +/-0.14 MHz), so this tape does not need PR #36's acquisition; other
tapes may.

Reference decodes of the same RF:

- `vhs-decode --tf VIDEO8 --system NTSC`: 120 fields, 0 dropouts, clean picture.
- `hifi-decode --8mm --ntsc`: AFM audio; band-limited (100 Hz-8 kHz) correlation
  with the camcorder's own line output **0.986** on both channels (lag 452 ms =
  the recording start offset).

### Hi8 (NTSC, SP, same camcorder and rig)

20 s in `/mnt/x9_pro/MISRC_GUI_testing/Hi8/` (`raw_cxadc0_hi8.u8`,
`clockgen_ref_audio.wav`), recorded 2026-12-14 1:14 AM CST.

| Quantity | Measured | Hi8 NTSC nominal |
|---|---|---|
| Sync tip | 5.691 MHz | 5.7 MHz |
| Blanking (0 IRE) | 6.236 MHz | 6.271 MHz |
| Tip to blanking | 545 kHz | 571 kHz (40 IRE x 14286 Hz) |
| 99th pct (bright scene) | 7.702 MHz | 7.7 MHz peak white |
| Line rate | 15735.6 Hz | 15734.3 Hz |
| Colour burst | 744.9 kHz | 743.44 kHz |
| AFM | 1.495 + 1.700 MHz (stereo) | 1.5 / 1.7 MHz |
| ATF pilot (strongest) | 165.4 kHz | the four tracking tones |
| RF energy above 8 MHz | below -50 dB, -60 dB by 9.5 MHz | sidebands to ~10.3 MHz |
| 8-bit range | 9..235, no clipping | |

The RF above 8 MHz is already 30 dB below the carrier band on this rig, so
ED Beta's 9.5 MHz wideband passband loses little that the capture carries.

Reference decodes: `vhs-decode --tf HI8 --system NTSC` gives a clean picture
(120 fields, 29 dropout lines flagged). `hifi-decode --8mm --ntsc` decodes
stereo AFM; band-limited correlation with the camcorder's line output is
**0.982 (L) and 0.972 (R)**, cross-channel 0.62-0.67, so the channels are not
swapped and the R carrier is right (lag 457 ms = recording start offset).

## 3. Reference parameters (vhs-decode `format_defs/video8.py`, hifi-decode)

- FM: sync 4.2 MHz, white 5.4 MHz for both systems. `hz_ire = 1.2e6 / (100 -
  vsync_ire)`: NTSC 8571.4 Hz/IRE, 0 IRE = 4.5429 MHz; PAL 8400 Hz/IRE, 0 IRE =
  4.56 MHz.
- Colour-under: NTSC 743.444 kHz, PAL 732.422 kHz. Rotation per track:
  **NTSC 0 / 180 degrees** (vhs-decode `[0, 2]`, Beta's scheme with the track
  order swapped), **PAL 0 / -90 degrees** (`[0, -1]`, the same as VHS PAL).
- Luma RF: 1.9 MHz high-pass, 7.15 MHz low-pass, Y low-pass 3.5 MHz. Chroma
  band 180 kHz-1.15 MHz with a 1.5 MHz notch.
- De-emphasis: linear tau 1.30 us with a shelf (mid 273.76 kHz, gain 11.58 dB,
  q 0.461), plus a nonlinear stage whose values vhs-decode marks "probably not
  correct".
- AFM: L 1.5 MHz +/-100 kHz, R 1.7 MHz +/-50 kHz; mono or L+R / L-R; 2:1
  expander (gain 6, attack 3 ms, hold 15 ms, release 40 ms); de-emphasis
  75 / 27 us (NR 75 / 19 us). Cites IEC 60843-1.

Hi8 (`video8.py` HI8 rows): sync 5.7 MHz, white 7.7 MHz, `hz_ire = 2e6 / (100 -
vsync_ire)` (NTSC 14285.7 Hz/IRE, 0 IRE 6.271 MHz); the same colour-under and
rotation as Video8; luma high-pass 1.85 MHz, low-pass 10.31 MHz (SP), Y low-pass
5 MHz; linear de-emphasis tau 0.47 us "from spec", shelf mid 760 kHz, q 0.5,
nonlinear high-pass 260 kHz; the AFM notch is always on for Hi8. AFM audio is
the same as Video8 (same carriers and expander in hifi-decode).

MISRC's Test Gen already models NTSC Video8 with exactly these FM,
colour-under and rotation values (`gui_testgen.c:1322`), so synthetic RF exists.
Its PAL Video8 row (`:1314`) differs slightly: sync 4.224 MHz (vhs-decode
4.20), colour-under 732.42 kHz and rotation 0/-90 agree. Settle which is right
before using it as the PAL reference.

## 4. Video design

**Profiles.** Add `GUI_RF_PROFILE_NTSC_VIDEO8`, `GUI_RF_PROFILE_PAL_VIDEO8`,
`GUI_RF_PROFILE_NTSC_HI8` and `GUI_RF_PROFILE_PAL_HI8`.
Two constraints collide today: `rf_profiles[]` is indexed by profile id and
statically asserted to end before the audio-only VHS Hi-Fi ids (13, 14), while
`gui_rf_routes_test.c` pins every existing id ("append without renumbering").
Proposal: append the new ids after 14 (15-18), make `rf_profiles[]` a
designated-initializer table sized `GUI_RF_PROFILE_COUNT` with the audio-only
slots empty, and replace the static assert with a check that every picture
profile has a row. No existing id moves.

**Profile rows** (as `rf_profile_t`): geometry, line and burst timing from the
existing NTSC / PAL rows; `blank_hz` 4542857, `sync_hz` 4200000, `hz_ire`
8571.43; `carrier_hz` 743444 / 732422; `fm_center` ~4.8 MHz; `rf_low` 1.9 MHz,
`rf_high` 7.15 MHz; linear de-emphasis plus shelf from section 3; nonlinear
de-emphasis omitted (as the S-VHS preview omits its sub-de-emphasis).

**Chroma rotation.** `beta_rotation` today means two things: the 0/180 track
step (one line, `gui_rf_preview.c:1692`) and Beta-specific level / display /
chroma-filter choices (lines 1889, 2408, 2421, 2575, 2773, 2945, 3093). Split
it: a new `rotation` field (VHS NTSC +/-90, PAL VHS 0/-90, 0/180) that only the
track-step line reads, and keep `beta_rotation` for the Beta-only choices.
NTSC Video8 = 0/180 with no Beta behaviour; PAL Video8 = the PAL VHS rule.
The existing cadence-inferred track detection and flywheel then work as is.

**Band plan.** The luma path must reject the AFM carrier (1.5 / 1.7 MHz, about
-30 dB here) and the ATF pilots (100-165 kHz); the chroma path must reject the
pilots below and AFM above. A 1.9 MHz luma high-pass covers both for luma; the
chroma band-pass needs a 1.5 MHz notch (vhs-decode does the same).

**Levels and display.** The VHS display rule (0 IRE = measured back porch,
nominal Hz/IRE), and PR #36's cold-start acquisition (VHS family, not Beta).

**Input rate.** Video8: white plus sidebands stays under 7.2 MHz, inside the
ordinary 20 MSPS input path. Hi8: white is 7.7 MHz with sidebands to about
10.3 MHz, so it joins the wideband class (`rf_wideband_profile`) and reuses ED
Beta's front end: 20 MSPS video input through the dedicated soxr converter
(9.5 MHz passband, 10 MHz stopband; ED Beta's white is 9.3 MHz), then the
existing 5 MSPS picture rings. Like ED Beta and S-VHS, Hi8 then needs a source
of at least 20 MSPS; the CX card at 40 MSPS qualifies. `gui_rf_profile_video_rate_hz`
returns the ED rate for Hi8 as well, and the ED-only filter branches
(`gui_rf_preview.c:2554-2578`) become a "wideband 20 MSPS front end" test.
Whether 10 MHz is enough for Hi8's upper sidebands is checked against the real
tape (picture sharpness vs vhs-decode); it is the same compromise ED Beta
documents.

## 5. Audio design (AFM)

**Decoder.** Extend `gui_vhs_hifi.c`, whose 5 MSPS I/Q FM structure already
fits: an 8mm profile with carriers 1.5 / 1.7 MHz, the deviation limits, the
8mm expander and the 75 / 27 us de-emphasis in place of VHS's values. Mono when
the R carrier is absent (this tape): L feeds both outputs. Sum / difference
stereo when both are present (hifi-decode's default "ms" mode).

**Routing.** AFM shares the video RF, as Beta Hi-Fi does: when a Video panel's
profile is Video8, the RF Preview worker runs the AFM decoder on the same RF
(`gui_rf_profile_has_audio`, `rf_audio_start`). The Hi-Fi panel gets a format
`8mm` (NTSC and PAL share the carriers), setting `hifi34_format` = 4.

**Auto.** The carrier probe scores 0.9-2.2 MHz with +/-45 kHz windows. A
1.5 MHz carrier is 200 kHz from VHS NTSC's 1.3 MHz, but VHS's +/-150 kHz
deviation reaches 1.45 MHz, so Auto must not pick 8mm from carrier position
alone. Proposal: 8mm is never auto-selected from audio; Auto picks it when a
Video panel on that channel is set to 8mm.

## 6. UI and automation (needs harrypm's sign-off)

- Video panel Format: VHS / Betamax / LaserDisc / **8mm**; Preset: **Video8** /
  **Hi8**. System NTSC / PAL as for VHS.
- Hi-Fi panel Decoder cycle gains **8mm**.
- Flags in the same change (`gui_automation_flags_rules.md`):
  `--video decoder=rf,format=8mm,system=ntsc|pal`, `--hifi fmt=8mm`; unknown
  values keep failing fast; `[AUTO]` lines; the rule file's inventory updated.
- `--video format=8mm` plus a preset value (`video8` | `hi8`, the way the VHS
  and Beta presets are reached today; to check against the current flag form).
- File-name hint: `video8` / `8mm` / `hi8` in a playback file name selects 8mm
  (and Hi8), as `svhs` / `superbeta` do.

## 7. Verification plan

Synthetic (meson tests, physical RF from the Test Gen modulator):

- NTSC and PAL Video8 and Hi8 colour bars lock H/V/colour and pass
  `check_bars` (Hi8 through the 20 MSPS wideband front end, from 20 and 40 MSPS
  sources; below 20 MSPS it refuses with a clear message).
- Track rotation: both track orders, mid-stream head swap.
- AFM / ATF rejection: luma and chroma unchanged with the 1.5 MHz carrier and
  the four pilots added.
- Cold start with a carrier offset (PR #36's contract, Video8 profile).
- Existing profiles: `gui_rf_preview_test` output byte-identical.
- AFM: a tone through the modulator, expander and de-emphasis, level and
  frequency response within tolerance; mono detection.

Real tape:

- RF Preview live and in playback: lock, picture compared with vhs-decode's TBC
  of the same RF and the USB dongle's S-Video reference.
- AFM vs the camcorder's line output: correlation >= 0.95 (hifi-decode: 0.986),
  level and delay reported.
- CPU within the RF Preview budget at 40 MSPS.

## 8. Delivery

1. Reece reviews this design.
2. Feature issue on harrypm/MISRC-GUI: measurements, the UI proposal (section
   6) and the profile-id question, asking for sign-off.
3. After sign-off: PR A, Video8 video (profiles, rotation split, filters,
   tests, docs); PR B, Hi8 video (wideband front end); PR C, AFM audio. Or A and
   B together if harrypm prefers one family PR. Each with the same kind of evidence as PR #36.

## 9. Open questions

- harrypm: menu naming ("8mm" vs "Video8"), the profile-id change, auto-select
  rule, one PR or two for the video side.
- Hi8 tape: consent to share frames or samples publicly not yet given (the
  Video8 OK covered that tape only).
- Settled (Reece, 2026-12-14): the tape is Reece's own; frames, screenshots
  and RF samples of it may be shared publicly.
