#!/usr/bin/env python3
"""Full-runtime driver: run the Tazer firmware from reset, satisfying peripheral polls
via an I/O table, until it reaches the main loop; then inject a feature and capture frames."""
import importlib.util, subprocess, re
spec = importlib.util.spec_from_file_location('avr_emu', 'avr_emu.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
FLASH = open('../decrypted/ZES-128.bin', 'rb').read()
LISTING = open('avr_out/listing.asm').read().splitlines()
LMAP = {}
for ln in LISTING:
    mm = re.match(r'^code:([0-9a-f]+): (.*)', ln)
    if mm: LMAP[int(mm.group(1), 16)] = mm.group(2)

# I/O read table: addr -> value (satisfies peripheral status polls). Grown iteratively.
IO = {
    0x3F: lambda c: c.mem[0x3F] & ~0x03,     # EECR: EEPROM op complete (EEPE/EERE clear)
    0xC0: lambda c: 0x60,                    # UCSR0A: UDRE+TXC set (TX ready), RXC clear
    0x4D: lambda c: 0x80,                    # SPSR: SPIF set (SPI transfer complete)
}

def io_read(cpu, a):
    f = IO.get(a)
    return f(cpu) if f else None

def ctx(w, n=6):
    return '  ' + '\n  '.join('%x: %s' % (a, LMAP.get(a, '?')) for a in range(w-n, w+2) if a in LMAP)

def new():
    cpu = m.AVR(FLASH)
    cpu.stubs[0xc522] = m.tx_capture
    cpu.io_read = io_read
    return cpu

if __name__ == '__main__':
    cpu = new(); cpu.pc = 0
    r = cpu.run_rt(max_cyc=6_000_000, stuck_limit=30000, io_read=io_read)
    print('reset run -> %s  cyc=%d' % (r, cpu.cyc))
    if cpu.stuck is not None:
        w = cpu.stuck
        print('STUCK @0x%x:\n%s' % (w, ctx(w)))
    else:
        print('reached end/mainloop; frames so far=%d' % len(cpu.tx_log))
