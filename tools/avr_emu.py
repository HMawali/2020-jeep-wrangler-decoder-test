#!/usr/bin/env python3
"""
avr_emu.py - a focused AT90CAN128 interpreter to extract the Tazer's EXACT per-feature
CAN frame sequences from firmware (no bench). It runs the firmware's own handler code and
logs every frame handed to the generic TX function (word 0xc522), stubbing the CAN-wait /
delay / display helpers so a handler runs to completion offline.

Flash: word-addressed 16-bit instructions (little-endian). Data space (AT90CAN128):
 0x0000-0x001F registers, 0x0020-0x00FF I/O + ext I/O, 0x0100-0x10FF internal SRAM.
PC is 16-bit (64K words). This implements the ~65 opcodes the firmware uses.
"""
import sys

class AVR:
    def __init__(self, flash):
        self.flash = flash                       # bytes, byte-addressed
        self.fw = len(flash)
        self.mem = bytearray(0x1200)             # data space 0x0000-0x11FF
        self.pc = 0                              # word address
        self.cyc = 0
        self.tx_log = []                         # captured CAN frames
        self.trace = False
        self.halt = False
        self.sp = 0x10FF
        self._set_sp(0x10FF)
        # byte-address (word*2) -> handler(cpu) stub. Return True to force RET.
        self.stubs = {}
        self.io_read = None   # optional hook(cpu, addr)->val|None for I/O polls
        self.stuck = None

    # ---- helpers ----
    def _set_sp(self, v): self.mem[0x5D] = v & 0xFF; self.mem[0x5E] = (v >> 8) & 0xFF
    def _get_sp(self): return self.mem[0x5D] | (self.mem[0x5E] << 8)
    def R(self, i): return self.mem[i]
    def setR(self, i, v): self.mem[i] = v & 0xFF
    def word(self, waddr):
        a = waddr * 2
        return self.flash[a] | (self.flash[a+1] << 8) if a+1 < self.fw else 0
    # SREG bits C0 Z1 N2 V3 S4 H5 T6 I7
    def _sreg(self): return self.mem[0x5F]
    def _setf(self, bit, val):
        if val: self.mem[0x5F] |= (1 << bit)
        else:   self.mem[0x5F] &= ~(1 << bit) & 0xFF
    def _getf(self, bit): return (self.mem[0x5F] >> bit) & 1
    def _zns(self, r):
        self._setf(1, r == 0); self._setf(2, (r >> 7) & 1)
    def _push(self, v):
        sp = self._get_sp(); self.mem[sp] = v & 0xFF; self._set_sp(sp - 1)
    def _pop(self):
        sp = self._get_sp() + 1; self._set_sp(sp); return self.mem[sp]
    def _push_pc(self, pc):      # 2-byte, high first (AVR pushes PC big-endian on stack)
        self._push(pc & 0xFF); self._push((pc >> 8) & 0xFF)
    def _pop_pc(self):
        hi = self._pop(); lo = self._pop(); return (hi << 8) | lo

    def ld_data(self, addr):
        a = addr & 0x1FFF
        if self.io_read is not None and 0x20 <= a <= 0xFF:
            v = self.io_read(self, a)
            if v is not None: return v & 0xFF
        return self.mem[a]
    def st_data(self, addr, v): self.mem[addr & 0x1FFF] = v & 0xFF

    def run(self, max_cyc=5_000_000):
        self.halt = False
        while not self.halt and self.cyc < max_cyc:
            self.step()
        return self.cyc < max_cyc

    # ---- full-runtime: run with a stuck-loop detector + I/O read hook ----
    def run_rt(self, max_cyc=20_000_000, stuck_limit=40000, io_read=None):
        """Run with peripheral support. io_read(cpu, addr)->val|None lets a hook
        satisfy I/O polls. Stops with self.stuck=pc if one PC spins > stuck_limit
        (a peripheral wait we must satisfy). Returns reason."""
        self.halt = False; self.stuck = None
        self.io_read = io_read
        hits = {}
        while not self.halt and self.cyc < max_cyc:
            pc = self.pc
            h = hits.get(pc, 0) + 1; hits[pc] = h
            if h > stuck_limit:
                self.stuck = pc; return 'stuck@%x' % pc
            # clear counters periodically so legit long loops (countdown) don't trip
            if (self.cyc & 0x3FFFF) == 0:
                hits = {}
            self.step()
        return 'halt' if self.halt else 'maxcyc'

    def step(self):
        self.cyc += 1
        # function stub / TX hook by byte address of PC
        baddr = self.pc * 2
        if baddr in self.stubs:
            if self.stubs[baddr](self):
                self.pc = self._pop_pc(); return
        op = self.word(self.pc)
        self.pc = (self.pc + 1) & 0xFFFF
        self._exec(op)

    # ---------------- decode / execute ----------------
    def _exec(self, op):
        f = self
        top = op >> 12
        # LDI 1110 KKKK dddd KKKK
        if top == 0xE:
            d = 16 + ((op >> 4) & 0xF); K = ((op >> 4) & 0xF0) | (op & 0xF)
            f.setR(d, K); return
        # RJMP 1100 k(12)
        if top == 0xC:
            k = op & 0xFFF
            if k & 0x800: k -= 0x1000
            f.pc = (f.pc + k) & 0xFFFF; return
        # RCALL 1101 k(12)
        if top == 0xD:
            k = op & 0xFFF
            if k & 0x800: k -= 0x1000
            f._push_pc(f.pc); f.pc = (f.pc + k) & 0xFFFF; return
        # CPI 0011 / SBCI 0100 / SUBI 0101 / ORI 0110 / ANDI 0111 (Rd 16-31, K8)
        if top in (0x3, 0x4, 0x5, 0x6, 0x7):
            d = 16 + ((op >> 4) & 0xF); K = ((op >> 4) & 0xF0) | (op & 0xF)
            Rd = f.R(d)
            if top == 0x3:   # CPI
                r = (Rd - K) & 0xFF
                f._setf(0, Rd < K); f._zns(r)
                f._setf(5, ((~Rd & K) | (K & r) | (r & ~Rd)) >> 3 & 1)
                V = ((Rd & ~K & ~r) | (~Rd & K & r)) >> 7 & 1; f._setf(3, V); f._setf(4, ((r>>7&1) ^ V))
                return
            if top == 0x4:   # SBCI
                c = f._getf(0); r = (Rd - K - c) & 0xFF
                f._setf(0, Rd < K + c)
                if r != 0: f._setf(1, 0)
                f._setf(2, (r>>7)&1)
                V = ((Rd & ~K & ~r) | (~Rd & K & r)) >> 7 & 1; f._setf(3, V); f._setf(4, ((r>>7&1)^V))
                f.setR(d, r); return
            if top == 0x5:   # SUBI
                r = (Rd - K) & 0xFF; f._setf(0, Rd < K); f._zns(r)
                V = ((Rd & ~K & ~r) | (~Rd & K & r)) >> 7 & 1; f._setf(3, V); f._setf(4, ((r>>7&1)^V))
                f.setR(d, r); return
            if top == 0x6:   # ORI
                r = Rd | K; f._zns(r); f._setf(3, 0); f._setf(4, (r>>7)&1); f.setR(d, r); return
            if top == 0x7:   # ANDI
                r = Rd & K; f._zns(r); f._setf(3, 0); f._setf(4, (r>>7)&1); f.setR(d, r); return
        # IN/OUT 1011 0AAd dddd AAAA  (in: 1011 0AAd; out: 1011 1AAd)
        if top == 0xB:
            A = ((op >> 5) & 0x30) | (op & 0xF); d = (op >> 4) & 0x1F
            if op & 0x0800:  # OUT
                f.st_data(A + 0x20, f.R(d))
            else:            # IN
                f.setR(d, f.ld_data(A + 0x20))
            return
        # LDD/STD via Y/Z with q  : 10q0 qq0d dddd 1qqq (Y) / 0qqq (Z) ; bit9 = st
        if top in (0x8, 0xA):
            q = ((op >> 8) & 0x20) | ((op >> 7) & 0x18) | (op & 7)
            d = (op >> 4) & 0x1F; isY = (op >> 3) & 1; st = (op >> 9) & 1
            base = (f.R(28) | (f.R(29) << 8)) if isY else (f.R(30) | (f.R(31) << 8))
            addr = base + q
            if st: f.st_data(addr, f.R(d))
            else:  f.setR(d, f.ld_data(addr))
            return
        if top == 0x9:
            return self._exec9(op)
        if top == 0xF:
            return self._execF(op)
        if top in (0x0, 0x1, 0x2):
            return self._exec012(op)
        raise NotImplementedError('op %04x @pc~%x' % (op, self.pc))

    def _exec012(self, op):
        f = self; sub = (op >> 10) & 3  # within 00
        d = (op >> 4) & 0x1F; r = ((op >> 5) & 0x10) | (op & 0xF)
        hdr = op >> 8
        if op == 0: return  # NOP
        if hdr == 0x01:  # MOVW
            dd = (op >> 4) & 0xF; rr = op & 0xF
            f.setR(dd*2, f.R(rr*2)); f.setR(dd*2+1, f.R(rr*2+1)); return
        if hdr == 0x02:  # MULS
            res = (f._s8(f.R(16+((op>>4)&0xF))) * f._s8(f.R(16+(op&0xF)))) & 0xFFFF
            f.setR(0, res & 0xFF); f.setR(1, res >> 8); f._setf(0, res>>15&1); f._setf(1, res==0); return
        if hdr == 0x03:  # MULSU / FMUL family (rarely used) - treat as mulsu
            res = (f._s8(f.R(16+(op>>4&7))) * f.R(16+(op&7))) & 0xFFFF
            f.setR(0, res & 0xFF); f.setR(1, res >> 8); return
        Rd = f.R(d); Rr = f.R(r)
        o = op >> 10  # 0..3 maps families below via full header
        fam = op >> 10
        h6 = op >> 10
        code = op & 0xFC00
        if code == 0x0400:  # CPC
            c = f._getf(0); res = (Rd - Rr - c) & 0xFF
            f._setf(0, Rd < Rr + c)
            if res != 0: f._setf(1, 0)
            f._setf(2, res>>7&1)
            V = ((Rd & ~Rr & ~res)|(~Rd & Rr & res))>>7&1; f._setf(3,V); f._setf(4,(res>>7&1)^V); return
        if code == 0x0800:  # SBC
            c = f._getf(0); res = (Rd - Rr - c) & 0xFF
            f._setf(0, Rd < Rr + c)
            if res != 0: f._setf(1, 0)
            f._setf(2, res>>7&1)
            V = ((Rd & ~Rr & ~res)|(~Rd & Rr & res))>>7&1; f._setf(3,V); f._setf(4,(res>>7&1)^V)
            f.setR(d, res); return
        if code == 0x0C00:  # ADD
            res = (Rd + Rr) & 0xFF; f._setf(0, (Rd+Rr)>0xFF); f._zns(res)
            V = ((Rd & Rr & ~res)|(~Rd & ~Rr & res))>>7&1; f._setf(3,V); f._setf(4,(res>>7&1)^V)
            f._setf(5, ((Rd&Rr)|(Rr&~res)|(~res&Rd))>>3&1); f.setR(d, res); return
        if code == 0x1000:  # CPSE
            if Rd == Rr:
                nxt = f.word(f.pc); f.pc = (f.pc + (2 if f._is32(nxt) else 1)) & 0xFFFF
            return
        if code == 0x1400:  # CP
            res = (Rd - Rr) & 0xFF; f._setf(0, Rd < Rr); f._zns(res)
            V = ((Rd & ~Rr & ~res)|(~Rd & Rr & res))>>7&1; f._setf(3,V); f._setf(4,(res>>7&1)^V)
            f._setf(5, ((~Rd&Rr)|(Rr&res)|(res&~Rd))>>3&1); return
        if code == 0x1800:  # SUB
            res = (Rd - Rr) & 0xFF; f._setf(0, Rd < Rr); f._zns(res)
            V = ((Rd & ~Rr & ~res)|(~Rd & Rr & res))>>7&1; f._setf(3,V); f._setf(4,(res>>7&1)^V)
            f.setR(d, res); return
        if code == 0x1C00:  # ADC
            c = f._getf(0); res = (Rd + Rr + c) & 0xFF; f._setf(0, (Rd+Rr+c)>0xFF); f._zns(res)
            V = ((Rd & Rr & ~res)|(~Rd & ~Rr & res))>>7&1; f._setf(3,V); f._setf(4,(res>>7&1)^V)
            f.setR(d, res); return
        if code == 0x2000:  # AND
            res = Rd & Rr; f._zns(res); f._setf(3,0); f._setf(4,(res>>7)&1); f.setR(d, res); return
        if code == 0x2400:  # EOR
            res = Rd ^ Rr; f._zns(res); f._setf(3,0); f._setf(4,(res>>7)&1); f.setR(d, res); return
        if code == 0x2800:  # OR
            res = Rd | Rr; f._zns(res); f._setf(3,0); f._setf(4,(res>>7)&1); f.setR(d, res); return
        if code == 0x2C00:  # MOV
            f.setR(d, Rr); return
        raise NotImplementedError('op012 %04x' % op)

    def _s8(self, v): return v - 256 if v & 0x80 else v

    def _is32(self, op):  # does this opcode take a 2nd word?
        if (op & 0xFE0C) == 0x940C: return True  # JMP
        if (op & 0xFE0E) == 0x940E: return True  # CALL
        if (op & 0xFC0F) == 0x9000: return True  # LDS
        if (op & 0xFC0F) == 0x9200: return True  # STS
        return False

    def _exec9(self, op):
        f = self
        # RET / RETI / ICALL / SLEEP / WDR
        if op == 0x9508 or op == 0x9518:  # RET / RETI
            f.pc = f._pop_pc(); return
        if op == 0x9409:  # IJMP
            f.pc = (f.R(30) | (f.R(31) << 8)); return
        if op == 0x9509:  # ICALL
            f._push_pc(f.pc); f.pc = (f.R(30) | (f.R(31) << 8)); return
        if op == 0x9588 or op == 0x95A8 or op == 0x95E8: return  # SLEEP/WDR/SPM -> nop
        if op == 0x95C8:  # LPM R0, Z
            z = f.R(30) | (f.R(31) << 8); f.setR(0, f.flash[z] if z < f.fw else 0); return
        if op == 0x95D8:  # ELPM R0, Z
            z = f.R(30) | (f.R(31) << 8) | (f.ld_data(0x5B) << 16); f.setR(0, f.flash[z] if z < f.fw else 0); return
        if (op & 0xFF0F) == 0x9408:  # BSET/BCLR (sec/clc/sei/cli...) 1001 0100 Bsss 1000
            b = (op >> 4) & 7; f._setf(b, 0 if (op & 0x80) else 1); return
        # LDS 1001 000d dddd 0000 + k ; STS 1001 001d dddd 0000 + k
        if (op & 0xFC0F) == 0x9000:
            d = (op >> 4) & 0x1F; k = f.word(f.pc); f.pc = (f.pc + 1) & 0xFFFF
            f.setR(d, f.ld_data(k)); return
        if (op & 0xFC0F) == 0x9200:
            d = (op >> 4) & 0x1F; k = f.word(f.pc); f.pc = (f.pc + 1) & 0xFFFF
            f.st_data(k, f.R(d)); return
        # JMP / CALL  (JMP=..110k mask 0xFE0E match 0x940C ; CALL=..111k match 0x940E)
        if (op & 0xFE0E) == 0x940C:  # JMP
            k = f.word(f.pc); f.pc = k; return
        if (op & 0xFE0E) == 0x940E:  # CALL
            k = f.word(f.pc); f.pc = (f.pc + 1) & 0xFFFF; f._push_pc(f.pc); f.pc = k; return
        # ADIW / SBIW 1001 011x KKdd KKKK (d in {24,26,28,30})
        if (op & 0xFF00) == 0x9600 or (op & 0xFF00) == 0x9700:
            dd = 24 + ((op >> 4) & 3) * 2; K = ((op >> 2) & 0x30) | (op & 0xF)
            val = f.R(dd) | (f.R(dd+1) << 8)
            if op & 0x0100:  # SBIW
                r = (val - K) & 0xFFFF; f._setf(0, val < K)
            else:            # ADIW
                r = (val + K) & 0xFFFF; f._setf(0, (val+K) > 0xFFFF)
            f.setR(dd, r & 0xFF); f.setR(dd+1, (r >> 8) & 0xFF)
            f._setf(1, r == 0); f._setf(2, (r >> 15) & 1); return
        # SBI/CBI/SBIS/SBIC 1001 10xx AAAAA bbb
        if (op & 0xFF00) in (0x9800, 0x9900, 0x9A00, 0x9B00):
            A = 0x20 + ((op >> 3) & 0x1F); b = op & 7; kind = (op >> 8) & 3
            if kind == 0:  # CBI
                f.st_data(A, f.ld_data(A) & ~(1 << b) & 0xFF); return
            if kind == 2:  # SBI
                f.st_data(A, f.ld_data(A) | (1 << b)); return
            bitset = (f.ld_data(A) >> b) & 1
            skip = (bitset == 0) if kind == 1 else (bitset == 1)  # SBIC / SBIS
            if skip:
                nxt = f.word(f.pc); f.pc = (f.pc + (2 if f._is32(nxt) else 1)) & 0xFFFF
            return
        # PUSH / POP 1001 00xd dddd 1111/1100
        if (op & 0xFE0F) == 0x920F:  # PUSH
            d = (op >> 4) & 0x1F; f._push(f.R(d)); return
        if (op & 0xFE0F) == 0x900F:  # POP
            d = (op >> 4) & 0x1F; f.setR(d, f._pop()); return
        # LD/ST with X/Y/Z, incl post-inc/pre-dec ; LPM
        if (op & 0xFE00) == 0x9000 or (op & 0xFE00) == 0x9200:
            d = (op >> 4) & 0x1F; sl = op & 0xF; st = (op >> 9) & 1
            def ptr(regL):
                return f.R(regL) | (f.R(regL+1) << 8)
            def setptr(regL, v):
                f.setR(regL, v & 0xFF); f.setR(regL+1, (v >> 8) & 0xFF)
            if sl == 0xC: addr = ptr(26)                      # X
            elif sl == 0xD: addr = ptr(26); setptr(26, addr+1)  # X+
            elif sl == 0xE: addr = ptr(26)-1; setptr(26, addr)  # -X
            elif sl == 0x9: addr = ptr(28); setptr(28, addr+1)  # Y+
            elif sl == 0xA: addr = ptr(28)-1; setptr(28, addr)  # -Y
            elif sl == 0x8: addr = ptr(28)                      # Y (ld/st via 0x8200/0x8000 usually, but accept)
            elif sl == 0x1: addr = ptr(30); setptr(30, addr+1)  # Z+
            elif sl == 0x2: addr = ptr(30)-1; setptr(30, addr)  # -Z
            elif sl == 0x0: addr = ptr(30)                      # Z
            elif sl in (0x4, 0x5):  # LPM Rd, Z / Z+
                z = ptr(30); f.setR(d, f.flash[z] if z < f.fw else 0)
                if sl == 0x5: setptr(30, z+1)
                return
            elif sl in (0x6, 0x7):  # ELPM Rd, Z / Z+  (RAMPZ:Z)
                z = ptr(30) | (f.ld_data(0x5B) << 16); f.setR(d, f.flash[z] if z < f.fw else 0)
                if sl == 0x7: setptr(30, (ptr(30)+1) & 0xFFFF)
                return
            else:
                raise NotImplementedError('ld/st sl=%x op=%04x' % (sl, op))
            if st: f.st_data(addr, f.R(d))
            else:  f.setR(d, f.ld_data(addr))
            return
        # unary group 1001 010d dddd xxxx : COM NEG SWAP INC ASR LSR ROR DEC (sub incl 0xA)
        if (op & 0xFE00) == 0x9400 and (op & 0xF) in (0, 1, 2, 3, 5, 6, 7, 0xA):
            d = (op >> 4) & 0x1F; sub = op & 0xF; Rd = f.R(d)
            if sub == 0x0:   r = (~Rd) & 0xFF; f._setf(0,1); f._zns(r); f._setf(3,0); f._setf(4,(r>>7)&1)
            elif sub == 0x1: r = (-Rd) & 0xFF; f._setf(0, r != 0); f._zns(r)
            elif sub == 0x2: r = ((Rd << 4) | (Rd >> 4)) & 0xFF  # SWAP
            elif sub == 0x3: r = (Rd + 1) & 0xFF; f._zns(r)       # INC
            elif sub == 0x5: r = ((Rd >> 1) | (Rd & 0x80)) & 0xFF; f._setf(0, Rd&1); f._zns(r)  # ASR
            elif sub == 0x6: r = (Rd >> 1) & 0xFF; f._setf(0, Rd&1); f._zns(r)                   # LSR
            elif sub == 0x7: c = f._getf(0); r = ((Rd >> 1) | (c << 7)) & 0xFF; f._setf(0, Rd&1); f._zns(r)  # ROR
            elif sub == 0xA: r = (Rd - 1) & 0xFF; f._zns(r)       # DEC
            else: raise NotImplementedError('unary %04x' % op)
            f.setR(d, r); return
        # MUL 1001 11rd dddd rrrr  (0x9C00) -- actually top nibble 9, header 0x9C
        if (op & 0xFC00) == 0x9C00:
            d = (op >> 4) & 0x1F; r = ((op >> 5) & 0x10) | (op & 0xF)
            res = (f.R(d) * f.R(r)) & 0xFFFF
            f.setR(0, res & 0xFF); f.setR(1, res >> 8); f._setf(0, res>>15&1); f._setf(1, res==0); return
        raise NotImplementedError('op9 %04x @~%x' % (op, self.pc))

    def _execF(self, op):
        f = self
        # BRBS 1111 00kk kkkk ksss ; BRBC 1111 01...
        if (op & 0xF800) == 0xF000 or (op & 0xF800) == 0xF400:
            s = op & 7; k = (op >> 3) & 0x7F
            if k & 0x40: k -= 0x80
            cond = f._getf(s)
            branch = cond if (op & 0x0400) == 0 else (not cond)
            if branch: f.pc = (f.pc + k) & 0xFFFF
            return
        # BLD/BST 1111 10.. ; SBRC/SBRS 1111 11..
        if (op & 0xFC08) == 0xF800:  # BLD (0xF800) / BST (0xFA00)
            d = (op >> 4) & 0x1F; b = op & 7
            if op & 0x0200:  # BST
                f._setf(6, (f.R(d) >> b) & 1)
            else:            # BLD
                t = f._getf(6)
                v = f.R(d) & ~(1 << b) & 0xFF
                if t: v |= (1 << b)
                f.setR(d, v)
            return
        if (op & 0xFC08) == 0xFC00:  # SBRC (0xFC00) / SBRS (0xFE00)
            d = (op >> 4) & 0x1F; b = op & 7; bit = (f.R(d) >> b) & 1
            skip = (bit == 0) if (op & 0x0200) == 0 else (bit == 1)
            if skip:
                nxt = f.word(f.pc); f.pc = (f.pc + (2 if f._is32(nxt) else 1)) & 0xFFFF
            return
        raise NotImplementedError('opF %04x' % op)


# ---- TX capture + generic stubs ----
def tx_capture(cpu):
    # arg = frame struct pointer in R25:R24 ; struct [idLo,idHi,_,DLC,payload...]
    ptr = cpu.R(24) | (cpu.R(25) << 8)
    idlo = cpu.ld_data(ptr); idhi = cpu.ld_data(ptr+1); dlc = cpu.ld_data(ptr+3)
    data = bytes(cpu.ld_data(ptr+4+i) for i in range(min(dlc, 8)))
    cpu.tx_log.append((((idhi << 8) | idlo) & 0x7FF, data))
    return True   # force RET

def stub_ret(cpu):
    return True   # just return immediately
