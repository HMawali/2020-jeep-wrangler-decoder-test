#!/usr/bin/env python3
"""
fw_emulate.py - run the Tazer firmware in the AVR emulator from inside the tazer tool,
to extract EXACTLY what the firmware transmits (no bench, no vehicle poking).

Two modes:
  handler  - run one firmware handler with a given RAM state and dump the CAN frames it
             builds. VALIDATED: reproduces the confirmed actuations byte-for-byte
             (Sway 2F F1A8->0x74A, Splash 31 02 3046->0x747, Winch 31 05->0x7E0).
  replay   - boot the firmware and replay a PASSIVE CAN capture (a read-only sniff of the
             truck) so the firmware sees real vehicle state, then capture the actuation
             frames it emits. The live functions are GATED on vehicle CAN state (speed,
             gear, brake, steering-wheel buttons) by firmware design, so a real capture is
             required to elicit them. The CAN-controller RX model here is PARTIAL (see
             AVR_EMU_README): it needs the AT90CAN RX MOb model finished + validated
             against a real capture. handler mode is the fully-working path today.

The firmware image (decrypted ZES-128.bin) is NOT in the repo (proprietary, gitignored).
Pass its path with --fw or set TAZER_FW.
"""
import os, sys, importlib.util

HERE = os.path.dirname(os.path.abspath(__file__))
EMU = os.path.join(HERE, '..', 'tools', 'avr_emu.py')


def _load_emu():
    spec = importlib.util.spec_from_file_location('avr_emu', EMU)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


def find_firmware(path=None):
    cands = [path, os.environ.get('TAZER_FW'),
             os.path.join(HERE, '..', '..', 'decrypted', 'ZES-128.bin'),
             os.path.join(HERE, '..', 'decrypted', 'ZES-128.bin')]
    for c in cands:
        if c and os.path.exists(c):
            return c
    return None


# ---- peripheral I/O hook so the firmware's main loop can run offline ----
def _io_read(cpu, a):
    if a == 0x3F: return cpu.mem[0x3F] & ~0x03   # EECR: EEPROM op complete
    if a == 0xC0: return 0x60                     # UCSR0A: UART TX ready
    if a == 0x4D: return 0x80                     # SPSR: SPI transfer complete
    return None


HELPER_STUBS = [0xdc1c, 0xdc04, 0xdc20, 0xb416, 0x6cb4, 0x6274, 0x8678, 0xdbe6, 0xea14,
                0xb3de, 0xcc82, 0xb4ac, 0xcc9a, 0x7b78]


def new_cpu(fw_bytes, m):
    cpu = m.AVR(fw_bytes)
    for b in HELPER_STUBS:
        cpu.stubs[b] = m.stub_ret
    def cap(c):
        p = c.R(24) | (c.R(25) << 8)
        idlo = c.ld_data(p); idhi = c.ld_data(p + 1); dlc = c.ld_data(p + 3)
        c.tx_log.append((((idhi << 8) | idlo) & 0x7FF,
                         bytes(c.ld_data(p + 4 + i) for i in range(min(dlc, 8)))))
        return True
    cpu.stubs[0xc522] = cap
    cpu.stubs[0x1fffe] = lambda c: (setattr(c, 'halt', True) or True)
    cpu.io_read = _io_read
    return cpu


def run_handler(fw_path, pc, ram=None, regs=None, extra_stubs=(), max_cyc=400000):
    """Run one firmware handler; return captured CAN frames [(id, data), ...]."""
    m = _load_emu()
    cpu = new_cpu(open(fw_path, 'rb').read(), m)
    for b in extra_stubs:
        cpu.stubs[b] = m.stub_ret
    cpu._set_sp(0x10FF); cpu._push_pc(0xFFFF)
    for a, v in (ram or {}).items(): cpu.st_data(a, v)
    for r, v in (regs or {}).items(): cpu.setR(r, v)
    cpu.pc = pc
    cpu.run(max_cyc=max_cyc)
    return cpu.tx_log


# known-good handler table (word entries), validated against confirmed actuations
HANDLERS = {
    'sway':     (0x3dfd, {24: 0x03}, {0x0124: 1}),
    'splash':   (0x4259, {24: 0x64}, {0x0124: 1}),
    'winch':    (0x43da, {24: 0x05, 15: 0x05, 16: 0x00}, {0x0124: 1, 0x011a: 0xe4, 0x011b: 0x07}),
}


def read_canlog(path):
    """Parse a passive CAN capture. Supports slcan 't<id><dlc><data>' and candump
    '(ts) iface ID#DATA' lines. Returns [(id, bytes), ...]."""
    out = []
    for ln in open(path, 'r', errors='ignore'):
        ln = ln.strip()
        if not ln: continue
        try:
            if '#' in ln:                       # candump:  can0  125#00AB0D
                idp, dp = ln.split('#', 1)
                cid = int(idp.split()[-1], 16)
                out.append((cid, bytes.fromhex(dp.split()[0])))
            elif ln[0] in 'tT':                 # slcan
                if ln[0] == 't':
                    cid = int(ln[1:4], 16); dl = int(ln[4], 16); hx = ln[5:5 + dl * 2]
                else:
                    cid = int(ln[1:9], 16); dl = int(ln[9], 16); hx = ln[10:10 + dl * 2]
                out.append((cid, bytes.fromhex(hx)))
        except (ValueError, IndexError):
            continue
    return out


if __name__ == '__main__':
    fw = find_firmware()
    if not fw:
        sys.exit('firmware not found; pass path or set TAZER_FW (decrypted ZES-128.bin)')
    print('# firmware:', fw)
    for name, (pc, regs, ram) in HANDLERS.items():
        frames = run_handler(fw, pc, ram=ram, regs=regs,
                             extra_stubs=(0x797a, 0x88ec, 0x7594, 0x7524, 0x8558, 0x780a, 0x6d30, 0x82ae))
        fr = ' ; '.join('0x%03X %s' % (c, d.hex(' ').upper()) for c, d in frames) or '(none)'
        print('%-8s -> %s' % (name, fr))
