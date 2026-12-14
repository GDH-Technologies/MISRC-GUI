# 8mm family (Video8 + Hi8): working notes, 2026-12-14

Upstream-bound feature for harrypm/MISRC-GUI, held until harrypm signs off on
the UI (HARD RULE 0). Nothing is posted yet: Reece holds the issue.

- Design: `../2026-12-14-8mm-family-design.md`
- Upstream issue draft: `upstream-issue-draft.md` (not posted)
- Reference frames (vhs-decode of the captures): `vhsdecode_video8_field.png`,
  `vhsdecode_hi8_field.png`. Reece approved both, and both sample bundles, for
  the public issue.

## Captures (kept on wm, not in git)

All in `/mnt/x9_pro/MISRC_GUI_testing/`, recorded 2026-12-14 on wm, CX card 0
(cxadc, 40 MSPS, 8-bit, clockgen) from an 8mm camcorder's head amp, with the
camcorder's L+R line output on the clockgen audio input (`clockgen_ref_audio.wav`,
S24_3LE, 3 ch, 48 kHz; channels 0-1 are L/R).

| Capture | Path | Notes |
|---|---|---|
| Video8, dark scene (20 s) | `Video8/raw_cxadc0_video8.u8` | first capture; superseded for the issue |
| Video8, bright scene (20 s) | `Video8/bright/raw_cxadc0_video8.u8` | source of the issue sample (from 15.0 s) |
| Hi8 (20 s) | `Hi8/raw_cxadc0_hi8.u8` | stereo AFM; sample from 0.498 s |

Sample bundles for the issue (approved by Reece):

| Bundle | Size | sha256 |
|---|---|---|
| `Video8/issue-evidence/ntsc_video8_sp_sample.zip` | 19960665 B | `0fc213e967c6f0598bf679c98bc4135f3ac85271fdc892c1fc1e65d1dfd05284` |
| `Hi8/issue-evidence/ntsc_hi8_sp_sample.zip` | 18405068 B | `4a8e1d90bb5d79f449f48d361275d080a334081be4b8677c799b76aa97678548` |

The superseded dark Video8 bundle is in `Video8/issue-evidence/superseded-dark/`.

## Findings

- Video8 (bright): sync tip 4.197 MHz, blanking 4.562 MHz, line 15735.6 Hz, AFM
  1.502 MHz mono. hifi-decode `--8mm --ntsc` vs line out: 0.990.
- Video8 (dark): sync tip 4.123 MHz, blanking 4.551 MHz, AFM 1.504 MHz mono; 0.986.
- Hi8: sync tip 5.691 MHz, blanking 6.236 MHz, peak 7.70 MHz, burst 746 kHz, line
  15735.6 Hz, AFM 1.495 + 1.700 MHz stereo; L 0.982, R 0.972, cross 0.62-0.67.
  RF above 8 MHz is more than 30 dB below the carrier band.
- ATF pilots on both: 102.5 / 119.0 / 148.9 / 165.4 kHz.
- Video8 colour burst not pinned down (coarse estimates 740-770 kHz, wide spread);
  Hi8's measured cleanly. Measure it with the decoder once built.
- vhs-decode `--tf VIDEO8` / `--tf HI8` decode both cleanly (installed
  vhs-decode 0.4.0+gdh.0.0.289).

## Next

1. Reece reviews the issue draft, then it is posted on harrypm/MISRC-GUI with the
   two frames and two zips attached.
2. After harrypm's sign-off: PRs from `upstream/main` (Video8 video, Hi8 video,
   AFM audio), each through `/upstream-pr`. This folder is fork-only and never
   rides an upstream PR.
