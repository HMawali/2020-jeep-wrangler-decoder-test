# avr_emu.py — AT90CAN128 interpreter to extract Tazer per-feature CAN sequences (firmware-only)

Runs the Tazer firmware's own handler code offline and logs every frame handed to the generic
TX function (word 0xc522), so each feature's EXACT CAN sequence can be read from firmware with no
bench. Validated: running the config-read builder (code:4063) emits `03 22 <did>` to 0x620, and
driving the periodic dispatcher (code:6e1b) with a start value in 0x06db runs the countdown and
captures the frames it emits.

## Use
    from tools.avr_emu import AVR, tx_capture, stub_ret
    cpu = AVR(open('decrypted/ZES-128.bin','rb').read())
    for b in (0xdc1c,0xdc04,0xdc20,0xb416): cpu.stubs[b]=stub_ret   # stub delays/display
    cpu.stubs[0xc522]=tx_capture                                    # capture every CAN frame
    cpu.stubs[0x1fffe]=lambda c:(setattr(c,'halt',True) or True)    # RET sentinel
    cpu._set_sp(0x10FF); cpu._push_pc(0xFFFF)
    # set preconditions + entry, then: cpu.run(); read cpu.tx_log

## Status / caveat
Emulator is validated (correct opcodes, TX capture). The remaining work is FAITHFUL per-feature
entry-state setup: to trust a feature's captured sequence, the emulator must start from that
feature's real activation path with the real precondition flags set, otherwise it may follow a
different branch. This is the bounded, firmware-only path to pin every feature's exact frames
(replaces bench capture). Opcodes implemented: the ~65 the firmware uses (verified against the
listing). PC 16-bit; data space 0x0000-0x10FF; RAMPZ-based ELPM supported.

## Integrated into the tool
`python -I tazer_config/tazerctl.py emulate [sway|splash|winch|all] [--fw ZES-128.bin] [--canlog cap.log]`
- Offline: runs the firmware in the emulator and prints exactly what it transmits. No CAN hardware.
- Validated handlers reproduce the confirmed actuations byte-for-byte.
- `--canlog` replays a passive capture so gated live functions can fire; the AT90CAN RX model is
  partial (needs finishing + a real capture to validate), so handler mode is the working path today.
- Firmware is proprietary/not in the repo: pass `--fw` or set `TAZER_FW`.
Module: `tazer_config/fw_emulate.py` (run_handler, read_canlog, HANDLERS table).

## AT90CAN RX controller model (CanController) — built, with honest limits
`avr_emu.py` now includes `CanController`: a register-level AT90CAN128 RX model —
CANPAGE/CANSTMOB/CANCDMOB, CANIDT1-4, CANIDM1-4, CANMSG (auto-increment), CANSIT, standard
11-bit ID packing, MOb acceptance-filter matching, and a `rx_queue` + `pump()` that delivers
queued frames into free matching RX MObs. Install with `can=CanController(cpu); can.chain(io_hook); cpu.can=can`.

**State (honest):** the model is structurally complete and the firmware BOOTS to its main loop with
it installed. But replaying a capture to elicit the gated LIVE functions is NOT yet live, because:
1. The firmware's CAN-RX polling + periodic scheduler run on TIMER events, and this emulator does not
   advance timers or fire interrupts (the one active vector is INT4, a HW line) — so the main loop
   never reaches the CAN-RX poll (CANPAGE is never written in a pure boot). Full live replay needs
   timer + interrupt emulation so the scheduler ticks.
2. The MOb acceptance-filter config must be captured as the firmware sets it up (needs the RX path to
   run, i.e. #1), and then VALIDATED against a real passive capture from the truck (to confirm an
   injected frame decodes to the correct vehicle-state RAM).
In short: this is a complete AVR CPU + a structural CAN-RX model; turning it into a frame-eliciting
replay requires a timer/interrupt layer AND one real capture to calibrate/validate. Handler mode
(dumping any firmware handler's exact frames) is fully working today and is the validated path.
