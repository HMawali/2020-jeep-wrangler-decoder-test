# Deep-research cross-check (2026-12-02) — external sources vs our tool

A multi-source, fact-checked web research pass (105 agents) on tools/firmware with similar
functionality + the FCA JL UDS protocol, cross-checked against our **firmware trace** (ZES-128.bin)
and our **on-vehicle** measurements. Web/community sources are UNVERIFIED by default; where they
conflict with our own firmware or truck data, OUR data wins. Nothing here fabricates a mapping.

## What the research CONFIRMED about our tool (independent of us)
- **BCM addressing**: ISO-TP 11-bit normal, **req 0x620 / resp 0x504**, open **extended session
  `10 03`** (NOT programming `10 02`) before diagnostics. Matches our firmware trace and our truck
  discover exactly. Source: community repo `github.com/rstellhorn/jeep-jl-powernet-scripts`
  (binds `isotp.Address(Normal_11bits, rxid=0x504, txid=0x620)`, sends `[0x10,0x03]`).
- **0x2F actuation form**: `2F <did> 03 <state>` to force (shortTermAdjustment=0x03), release via
  returnControlToECU. ISO-14229 control params: 0=returnControlToECU, 1=resetToDefault,
  2=freezeCurrentState, 3=shortTermAdjustment. Source: `udsoncan` library (primary) +
  the community repo's `honk.py` (`2F D0AD 03 01` on / `...00` off).
  - **Our release form is the MORE correct one.** The community scripts release with
    `2F <did> 03 00` (shortTermAdjustment, value 0). Our firmware-derived release is
    `2F <did> 00` (returnControlToECU, no trailing value) — the canonical UDS form. Keep ours.

## The PERSISTENCE question — reconciled
Firmware trace (definitive, what the Tazer SENDS): `10 03` + `22` read + RMW + **bare `2E`**; on
positive `6E` it stops. **No 0x31/0x11/0x10-02 to the BCM.** (See FINDINGS.md 2026-11-25.)

Research (FCA proxi in general): a FULL proxi/BCM-replacement change is persisted by a guided
**"Proxi Alignment"** routine, and the module must stay AWAKE or the write fails. Sources: 2025 FCA
NHTSA TSB **MC-11017878** ("You may need to run the hazard flashers to keep the BCM awake. If the
BCM goes to sleep during this process the PROXI will not write"); MES/fiatforum; I-CAR; Snap-on;
Abrites. **CAVEAT (from the research itself):** that evidence is for full PROXI-STRING transfers
(dealer / BCM replacement), NOT a single config-item DID write. No source showed a single-item
write needs an alignment routine.

**Reconciliation:** two different operations.
- *Single-item change* (DRL, fogs, lockers) = bare `2E`, which is what the Tazer and our tool do.
  For genuine stored-input fields this persists.
- *Full PROXI string* (dealer/replacement) = the guided alignment + keep-awake. Neither the Tazer
  nor our tool does this, and our features don't need it.

So the DRLLoc "didn't persist" symptom is NOT a missing commit frame. Most likely, in order:
1. **responsePending (0x78) was not awaited — BUG, now FIXED** (see below). If the BCM answered
   `7F 2E 78` (still working) our old client returned that immediately and never saw the final
   `6E`, so the write could be abandoned mid-commit. The truck log literally showed writes
   "returned POSITIVE / responsePending(0x78)".
2. **DRLLoc is a DERIVED field** (reads back, then the BCM recomputes it; `0x07` = invalid/recompute
   sentinel) — a bad test case. Re-test a stored-input bit, e.g. **LED Fogs `0x0131` b4 `0x20`**.
3. **Keep the module awake** through the transaction (don't let the session drop; TSB's hazard-
   flasher trick). Sub-second read+write is usually fine, but keep TesterPresent alive.
- NOTE: the research explicitly **refuted** "a key cycle is required to latch the config." So the
  earlier HANDOFF emphasis on a *sleep cycle to commit* is downgraded — keep-awake + completing the
  0x78 handshake matters more. A clean NVM flush on shutdown may still help but is not the fix.

## New diagnostic signal we can use
**DTC `B10AA-4A` = "Check Configuration Failed — Incorrect component installed"** is set by FCA BCMs
when the proxi config is inconsistent / not aligned. Source: 2025 FCA NHTSA TSB + ecutesting/
actronics (generic FCA proxi consistency fault). **After a config write, read `0x19` and check for
B10AA** — if present, the BCM rejected our config as inconsistent (points to a derived/dependent
field or a missing alignment). `tazerctl dtc` / the UI Diagnostics tab already read 0x19.

## Security Gateway (context; we already bypass it)
MY2018+ SGW firewalls WRITE/bi-directional functions (clear DTCs, actuations, calibrations,
programming) and leaves reads open. Access = credentialed **AutoAuth** online unlock (~$50/yr,
internet, per-session) OR a physical **12+8 SGW bypass cable**. We use the physical bypass. Sources:
NHTSA TSB MC-10221422 ("View Only" access level), Bosch SGW announcement, Stellantis AutoAuth,
youcanic, obdii365. (Blog-heavy but OEM-adjacent corroboration on every load-bearing point.)

## Research got THESE wrong (web lacked our data) — do NOT act on them
The adversarial verifier voted down several claims purely for lack of web sources; our own
measurements already settle them:
- "Body modules don't answer at the OBD port / BCM is unreachable" (voted 0-3) — SUPERSEDED: with
  the SGW bypass in, **BCM 0x620 answers on s6** (truck, 2026-11-21, resp 0x504). Our corrected
  finding, not the old assumption.
- "CAN-IHS 125k pins 3/11, CAN-C 500k pins 6/14, classic 11-bit no CAN-FD" (voted 0-3) — this is
  CORRECT and is OUR on-vehicle measurement. Web consensus failed here; trust our data.
- The research's #1 open question ("which bus does 0x620/0x504 answer on?") is **already answered by
  us**: s6 500k CAN-C. The community web data is split/mislabeled; ignore it.

## Source-quality honesty
Protocol + addressing + 0x2F rest on strong primary material (udsoncan source, active RE repo).
Persistence + DTC rest on a primary 2025 FCA NHTSA TSB + OEM-adjacent (Snap-on/Abrites/I-CAR/MES).
SGW is blog-anchored but OEM-corroborated. "Similar tools" capability/cost for AlfaOBD/JScan/wiTECH2
did NOT survive as discrete verified claims — treat any such comparison as unconfirmed.
