# Firmware version-diff method + feature timeline (Tazer JL)

Z Automotive publishes every TazerJL firmware version openly:
- List API: `https://zpu.zautomotive.com/firmware/updates.php?device=tazerjl` (JSON; each entry has a `location`)
- Files: `https://update.zautomotive.tech/zpu/tazerjl-<ver>.zfw` (32 versions, 11.1.1 … 11.4.7)

## Decrypt pipeline (reproducible)
1. `.zfw` is a ZIP → `unzip` → `manifest.xml` + encrypted `ZES-{32,64,128,128v3}.hex`
   (signatures: 81951e=CAN32, 81961e=CAN64, 81971e=CAN128, 81981e=CAN128v3).
2. Each `ZES-*.hex` is an AES-256-CBC ciphertext blob (NOT text). Decrypt with the ZPU key/IV
   (held locally only, never committed) → plaintext **Intel HEX** → parse records → `.bin`.
   `openssl enc -d -aes-256-cbc -K <key> -iv <iv> -nopad` reproduces the known-good 11.4.7 image
   byte-for-byte (verified).
3. AT90CAN128 variant (`ZES-128`) is the one our analysis targets. Builds 11.2.9…11.4.7 all have it;
   earlier (11.1.x/11.2.0-8) ship only the smaller CAN64 chip.

## Why version-diff cracks the multiplexed feature→routine map (firmware-only, no bench)
The firmware grows as features are added (56 KB @11.2.9 → 64 KB @11.4.7). A feature's code/table
entries appear in exactly the version that introduces it, so diffing that version against the prior
one isolates the feature's handler + command + routine — no guessing.

## Feature-introduction timeline (from string presence, AT90CAN128 builds)
| feature | first appears | diff pair that isolates it |
|---|---|---|
| TurnAssist | **11.3.4** | 11.3.3 → 11.3.4 |
| Kill3Honk  | **11.3.6** | 11.3.5 → 11.3.6 |
| LineLock, RockCrawl, TC Kill, BrakeHold, WinchMode, DarkMode, TurnCAM, LOCKER | ≤ 11.2.9 (earliest 128 build) | need CAN64 builds to find introduction; cross-validate across 11.2.9…11.4.7 |

These two clean transitions pin TurnAssist and Kill3Honk deterministically from firmware.

## RESULT: completeness proof (2026-12-03)
Disassembled + diffed the AT90CAN128 builds. The chassis actuation vocabulary is **fixed across all
versions**: selector set `{0xa0,0xa2,0xa4,0xa6,0xa7,0xa8,0xaa,0xad}` and RoutineControl routines
`{0x3020,0x3050,0x3051}` on `0x7E4` are byte-identical from 11.3.3 → 11.4.7. Adding TurnAssist
(11.3.4) and Kill3Honk (11.3.6) added **no** new CAN frame/routine/selector.
=> The extracted vocabulary is COMPLETE; there are no hidden per-feature protocols. Each live function
is a selection/sequence over the fixed vocabulary, wired by a menu table — not a unique CAN frame.
