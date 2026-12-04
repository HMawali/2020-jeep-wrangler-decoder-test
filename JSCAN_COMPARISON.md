# JScan ↔ Tazer-firmware / our-tool protocol comparison

**Method:** decompiled the shipped JScan Android app (`OBD-JScan`, package `net.clever.obd4u`,
.NET MAUI / .NET 10). Managed assemblies were extracted from `libassembly-store.so`
(XALZ/LZ4 blocks) and analysed with REA (`inspect_managed_artifact` /
`inspect_managed_members`) plus the app's own embedded JSON adaptation resources. Everything
below is from JScan's **own declarative data** and its **decompiled type/method metadata** —
not inference. Where a fact could not be fully resolved from static metadata (async state
machines), it is marked **UNRESOLVED** rather than guessed.

Key assembly: `obd4u.cleversoftware.net.Common.dll`
(sha256 `1afe59825e3e21296e4e40d2a7a31190cd9a69ebe9aafc11a65160ba069dabd6`,
.NETCoreApp v10.0, 2490 types, 9779 methods).

---

## 1. Transport & addressing — IDENTICAL to our firmware

From JScan's embedded adaptation JSON (4757 adaptation objects), every Jeep JL body
setting carries:

```json
{ "RequestID": "620", "ResponseID": "504", "ComunicationProtocolType": "UDS",
  "Command": "22 01XX", "Type": "bit_change", "Position": "N", "BitMask": "........" }
```

- **BCM = request `0x620`, response `0x504`** — exactly our firmware/tool value.
- **UDS over ISO-TP on CAN.**
- Config **reads** = `22 01XX` (ReadDataByIdentifier), i.e. the same DID space we read
  (`0x0122–0x0149` etc.).
- Config **writes** = service **`0x2E`** (WriteDataByIdentifier), applied as **read-modify-write
  on a single byte + bitmask** (`Type` = `bit_change` / `bit_mask_hex_change` /
  `single_hex_change`). This is the same RMW model our tool uses. Observed literal write
  commands in the DB include `2E3FFF`, `2EA054`, `2E0140`, `2EF183`.

Request/response header pairs seen across the whole DB: `620/504` (BCM, 1261 adaptations),
`18DA40F1/18DAF140` (29-bit PCM), `7E0/7E8`, `7E1/7E9`, `740/78D`, `747/…`, etc. The
`620/504` 11-bit pair for BCM matches us exactly.

## 2. SecurityAccess (0x27) — JScan HAS it, but NOT for BCM body config

Two separate facts, both from decompiled code (not the JSON alone):

**(a) JScan does have a full SecurityAccess implementation.** `SendModuleUnlockS1/S3/S5/S61/
S63/S65` are SecurityAccess levels. Decompiling `<SendModuleUnlockS3>d__55.MoveNext`
(VehicleCommunicationService) gives the exact, confirmed sequence:

```
27 03                      → requestSeed (level 3)          [ldstr "27 03 {0}" + SendCommandAsync]
  (read seed from response; "already unlocked 00 00" short-circuits)
IGarageServerProxy.CalculateKey(seed)   → key computed ONLINE by JScan's server
27 04 <key>                → sendKey (level 4)              [StringBuilder + SendCommandAsync]
  (expect positive 67; literal "04 67 03 00 00" is the compare template)
```

The literals `"Key received from server {0}"` / `"Calculate unlock code failed"` confirm the
**seed→key algorithm is on JScan's server, not in the app** — so this unlock path is not
replicable offline even with the app in hand. Session entry is a *different* method
(`SendDiagnosticSessionRequest` → `ProtocolBaseServices` keyword → `SendCommandAsync`,
logging "Enter Extended Diagnostic Session"), i.e. `10 03` with no key.

**(b) But `0x27` is NOT used for BCM `0x620` body config.** Across **4703** command
definitions spanning every module and vehicle, only ~1 Command carries a `27` prefix; the
`0x620` BCM adaptations (bit_change / `2E` RMW) carry **no** security/unlock field. The
SecurityAccess+server-key path is reserved for protected operations (VIN write, key
programming, certain safety/SGW routines) — none of which the Tazer does either.
**Conclusion unchanged and now firmly grounded:** BCM body config = extended session
(+ SGW bypass on our side), **no `0x27`**. This matches our firmware finding and the
`CLAUDE.md` rule.

## 3. Execution wrapper — where JScan is more robust than our tool

JScan's `VehicleCommunicationService` (36 methods) and the protocol layer expose an explicit
session / keep-alive / flow-control / retry stack that our tool only partially matches:

| Capability | JScan (decompiled) | Our tool (today) |
|---|---|---|
| Extended diagnostic session `10 03` | `SendDiagnosticSessionRequest`, `EnterExtendedDiagnosticSession{Request,Response,SilentRequest}` | ✅ yes (`uds.diagnostic_session(0x03)`) |
| **Periodic TesterPresent `3E` keep-alive** | ✅ `_enableTesterPresent` + `TesterPresentDelay` + `SendTesterPresentMessage` (background looper) | ⚠️ **one-shot only** — sent once after session, **not** during the write/hold window |
| ISO-TP flow control | `SetFlowControlMessageTo`, `isCanFlowControlMessageDisabled`, `FlowControlSetting` | ✅ yes (`uds.py` honours FS nibble CTS/WAIT/OVERFLOW) |
| Write retries / delays | `GetMaxWriteRetriesForOldWriter`, `GetInitialWriteDelayForOldWriter`, `WriteDataHardAsync` | ✅ added this session (`_retry`, read-back-confirmed) |
| Module wake-up | `TryToWakeUpModuleAsync` | ❌ none |
| Negative-response tolerance | per-op `SkipNegativeResponseCheck` | partial |
| Adapter protocol pin | `SendInitSpecialOBDSettingsCommandSetUSER1ProtocolToCAN11BIT125K` | n/a (we drive the CAN adapter directly) |

### Session keep-alive — one confirmed gap (CLI only)

JScan keeps the session alive globally (background `_enableTesterPresent` +
`TesterPresentDelay`). Our tool was inconsistent:

- **UI path** (`ui/server.py`, the path used for the live tests) — **already correct**:
  `ensure_session()` re-sends `10 03` + `3E 80` before *every* read and write frame
  ([server.py:198](tazer_config/ui/server.py#L198)), and `_write_block_retry` confirms by
  read-back. The session cannot time out here.
- **`lightshow.py`** — **already correct**: pulses `tester_present` inside its loop
  ([lightshow.py:251](tazer_config/lightshow.py#L251)). This is the feature the owner reports
  as working.
- **CLI `cmd_write` / `cmd_iocontrol`** — **was a one-shot gap**: opened the session, sent a
  single `3E`, then ran the retry loop / multi-second hold with no keep-alive. On a busy bus
  that window can exceed the BCM S3 timeout → the `0x2E`/`0x2F` is then rejected or ignored.
  **Fixed** (section 4).

So keep-alive explains a CLI-path failure but **not** the UI failures the owner saw — the UI
already keeps the session alive. For the UI, the protocol is confirmed to match JScan, so the
remaining suspects are elsewhere (section 5).

## 4. Fix applied (CLI keep-alive only)

`uds.py` gained `sleep_keepalive()` (pulses `3E 80` on an interval shorter than S3), and
`tazerctl.py` now: (a) holds the IOControl actuation with `sleep_keepalive` instead of a bare
`time.sleep`, and (b) passes a TesterPresent `keepalive` into `_retry` for the `0x2E` write and
its read-back. Mirrors JScan's `TesterPresentDelay` looper and our working light-show loop.
Hard gating (dry-run default, read-first, revert, `--yes` to transmit, no `0x27`, no `0x14`) is
unchanged. The UI path was already correct and is untouched.

## 5. Still-open suspects for the UI write failures (NOT yet proven — do not guess)

Protocol and addressing match JScan exactly, and the UI keeps the session alive, yet the
owner's `0x2E` settings "don't hold." Candidates, in order, to test when the owner is ready:

1. **Engine-running / power-mode requirement.** The BCM session for forced lamps needs the
   engine running ("engine-off drops the BCM session", [lightshow.py:6](tazer_config/lightshow.py#L6)).
   Some `0x2E` config writes may likewise require RUN+engine; the light show working only with
   "force arm" is consistent with a power/precondition gate, not a protocol gate.
2. **Per-setting DID/byte/mask correctness.** Reads decode correctly, but a write targets one
   byte+mask; if a given setting's write byte/mask differs from its read mapping, the read-back
   never equals `new` and the UI honestly reports FAILED. Verify each failing setting's write
   mapping against a JScan `Position`/`BitMask` for the same `TranslationId`.
3. **`SendModuleUnlockS3` — RESOLVED (was a wrong guess, now corrected).** Decompiling its
   `MoveNext` shows it is **SecurityAccess `27 03` → server-computed key → `27 04 <key>`**
   (section 2a), *not* `10 03`. This is the protected-operation unlock path and is **not**
   invoked for BCM body config, so it does not change our no-`0x27` approach for Tazer-
   equivalent settings. Note for the record: if any specific JL setting the owner wants were
   gated behind a module unlock, it would require JScan's online server to compute the key and
   therefore could not be reproduced offline — so confirm a failing setting is a plain BCM
   `0x620` config DID (no unlock), which all the Tazer-equivalent ones are.
4. **Derived/virtual fields** that the BCM recomputes and never stores verbatim (the UI already
   reports these as FAILED rather than silently claiming success).

## 5. What JScan has that we intentionally do NOT copy

JScan ships a large curated multi-vehicle adaptation/DID database and dozens of module
service routines (key programming, ABS bleed, air-suspension calibration, etc.). We do **not**
lift that database — our DID↔setting map stays derived from the Tazer firmware + our own
live reads, per the no-fabrication rule. This comparison used JScan only to verify the
**protocol and execution logic**, which is now confirmed to match ours at the wire level.
