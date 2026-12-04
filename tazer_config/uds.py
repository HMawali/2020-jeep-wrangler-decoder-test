#!/usr/bin/env python3
"""
uds.py - ISO-TP (ISO 15765-2) + UDS (ISO 14229) client over the slcan link.

Implements single-frame + multi-frame request/response with flow control.
Read helpers (0x22 read, 0x19 DTC, session, tester-present) plus the write/
actuation primitives (0x2E write_did, 0x2F io_control) are exposed here. The
write/actuation primitives are DANGEROUS and are hard-gated by their callers
(dry-run default, read-first, revert) — see HANDOFF.md. ISO-TP flow control
honours the flow-status nibble: ClearToSend streams, Wait extends the wait,
Overflow aborts.
"""
import time
from canlink import CanFrame

NRC = {0x10:'generalReject',0x11:'serviceNotSupported',0x12:'subFunctionNotSupported',
       0x13:'incorrectMessageLength',0x22:'conditionsNotCorrect',0x31:'requestOutOfRange',
       0x33:'securityAccessDenied',0x35:'invalidKey',0x78:'responsePending',
       0x7E:'subFnNotSupportedInSession',0x7F:'serviceNotSupportedInSession'}

def nrc_name(n): return NRC.get(n, '0x%02X' % n)

# ---- DTC decoding (ISO 14229 ReadDTCInformation 0x19) ----
def decode_dtc(b0, b1):
    """2 high DTC bytes -> SAE J2012 string, e.g. 0x90,0xAA -> 'B10AA'
    (letter in top 2 bits: 0=P,1=C,2=B,3=U)."""
    return '%s%d%X%X%X' % ('PCBU'[(b0 >> 6) & 3], (b0 >> 4) & 3, b0 & 0xF,
                           (b1 >> 4) & 0xF, b1 & 0xF)

def encode_dtc(code):
    """SAE J2012 string (letter + 4 hex, e.g. 'B10AA') -> 2 high DTC bytes.
    Inverse of decode_dtc: encode_dtc('B10AA') == (0x90, 0xAA)."""
    letter = 'PCBU'.index(code[0])
    d = [int(c, 16) for c in code[1:5]]
    return ((letter << 6) | ((d[0] & 3) << 4) | (d[1] & 0xF)), (((d[2] & 0xF) << 4) | (d[3] & 0xF))

def parse_dtc_response(data, record_len=4):
    """Parse a 0x59 0x02 (reportDTCByStatusMask) positive response payload.
    Standard record = 3-byte DTC + 1 status byte. Returns list of dicts; best-effort
    (record length can vary by module — use has_check_config_failed for the B10AA test)."""
    out = []
    if not data or len(data) < 3 or data[0] != 0x59:
        return out
    body = data[3:]  # skip 59 <subfn> <statusAvailabilityMask>
    for i in range(0, len(body) - (record_len - 1), record_len):
        b0, b1, ft = body[i], body[i + 1], body[i + 2]
        st = body[i + 3] if record_len >= 4 else None
        out.append({'dtc': decode_dtc(b0, b1), 'failure': '%02X' % ft,
                    'status': ('%02X' % st) if st is not None else None})
    return out

# FCA proxi "Check Configuration Failed - Incorrect component installed": DTC B10AA
# (high DTC bytes 0x90 0xAA). Set when the BCM's config is inconsistent / not aligned.
# Ref: 2026 cross-check of FCA NHTSA TSB MC-11017878 (see repo RESEARCH_CROSSCHECK.md).
def has_check_config_failed(data):
    """True if DTC B10AA (bytes 90 AA) appears in a 0x59 ReadDTC response.
    Framing-independent byte-pair scan, so it works whatever the record length."""
    if not data or len(data) < 3 or data[0] != 0x59:
        return False
    body = data[3:]
    return any(body[i] == 0x90 and body[i + 1] == 0xAA for i in range(len(body) - 1))

class Response:
    def __init__(self, from_id, data):
        self.from_id = from_id; self.data = bytes(data)
    @property
    def is_negative(self): return len(self.data) >= 3 and self.data[0] == 0x7F
    @property
    def nrc(self): return self.data[2] if self.is_negative else None
    @property
    def service(self): return self.data[0] if self.data else None
    @property
    def hex(self): return self.data.hex().upper()

class UdsClient:
    def __init__(self, link, pad=0x00, p2=1.0, stmin=0x00, p2_star=5.0):
        self.link = link; self.pad = pad; self.p2 = p2; self.stmin = stmin
        # P2* (enhanced timeout): how long to keep waiting after each
        # negative-response 0x78 (responsePending) before giving up. The server
        # (e.g. BCM on a 2E config write) answers 7F <sid> 78 while it works,
        # then sends the real positive/negative. Firmware does the same loop.
        self.p2_star = p2_star

    def request(self, payload, tx_id, rx_id=None, ignore=frozenset()):
        self.link.drain()
        self._send(payload, tx_id)
        return self._receive(tx_id, rx_id, ignore)

    # ---- ISO-TP send ----
    def _send(self, payload, tx_id):
        payload = bytes(payload)
        if len(payload) <= 7:
            d = bytes([len(payload)]) + payload
            d += bytes(self.pad for _ in range(8 - len(d)))
            self.link.transmit(CanFrame(tx_id, d))
        else:
            n = len(payload)
            ff = bytes([0x10 | ((n >> 8) & 0x0F), n & 0xFF]) + payload[:6]
            self.link.transmit(CanFrame(tx_id, ff))
            bs, st = self._wait_fc(tx_id)
            if bs is None:          # flow-control OVERFLOW/abort -> stop sending
                return
            idx, sn, sent = 6, 1, 0
            while idx < n:
                take = min(7, n - idx)
                cf = bytes([0x20 | (sn & 0x0F)]) + payload[idx:idx+take]
                cf += bytes(self.pad for _ in range(8 - len(cf)))
                self.link.transmit(CanFrame(tx_id, cf))
                idx += take; sn = (sn + 1) & 0x0F; sent += 1
                self._st_delay(st)
                if bs and sent == bs:
                    sent = 0
                    bs2, st2 = self._wait_fc(tx_id)
                    if bs2 is None: return          # OVERFLOW mid-stream -> stop
                    bs, st = bs2, st2

    def _wait_fc(self, tx_id):
        """Wait for an ISO-TP FlowControl frame. Returns (blockSize, STmin) on
        ClearToSend (FS=0), loops while Wait (FS=1), and returns (None, None) on
        Overflow (FS=2) to signal abort. (0,0) if no FC arrives -> stream all."""
        end = time.time() + self.p2
        while time.time() < end:
            for f in self.link.collect(0.02):
                if f.id == tx_id or not f.data: continue
                if (f.data[0] & 0xF0) == 0x30:
                    fs = f.data[0] & 0x0F
                    if fs == 0x01:                  # WAIT -> keep waiting
                        end = time.time() + self.p2; continue
                    if fs == 0x02:                  # OVERFLOW/abort
                        return (None, None)
                    return (f.data[1] if len(f.data) > 1 else 0,   # CTS (fs==0)
                            f.data[2] if len(f.data) > 2 else 0)
        return (0, 0)   # no FC -> stream all

    # ---- ISO-TP receive ----
    def _receive(self, tx_id, rx_id, ignore):
        end = time.time() + self.p2
        assembling = False; expected = 0; buf = b''; src = None
        while time.time() < end:
            for f in self.link.collect(0.02):
                if f.id == tx_id or f.id in ignore: continue
                if rx_id is not None and f.id != rx_id: continue
                if not f.data: continue
                kind = f.data[0] & 0xF0
                if kind == 0x00:                                  # single frame
                    n = f.data[0] & 0x0F
                    if len(f.data) >= 1 + n:
                        resp = Response(f.id, f.data[1:1+n])
                        # responsePending (7F <sid> 78): server still working ->
                        # keep waiting for the real answer (P2*), don't return it.
                        if resp.is_negative and resp.nrc == 0x78:
                            end = time.time() + self.p2_star
                            continue
                        return resp
                elif kind == 0x10:                                # first frame
                    expected = ((f.data[0] & 0x0F) << 8) | f.data[1]
                    buf = f.data[2:]; src = f.id; assembling = True
                    fc = bytes([0x30, 0x00, self.stmin]) + bytes(self.pad for _ in range(5))
                    self.link.transmit(CanFrame(tx_id, fc))
                elif kind == 0x20:                                # consecutive frame
                    if assembling and f.id == src:
                        buf += f.data[1:]
                        if len(buf) >= expected:
                            return Response(src, buf[:expected])
                # 0x30 (FC) ignored here
        return None   # timeout

    def _st_delay(self, st):
        if st == 0: return
        if st <= 0x7F: time.sleep(st / 1000.0)
        elif 0xF1 <= st <= 0xF9: time.sleep((st - 0xF0) / 10000.0)

    # ---- read-only UDS helpers ----
    def diagnostic_session(self, subfn, tx_id, rx_id=None):
        return self.request([0x10, subfn], tx_id, rx_id)
    def tester_present(self, tx_id, suppress=True):
        try: self.request([0x3E, 0x80 if suppress else 0x00], tx_id)
        except Exception: pass

    def sleep_keepalive(self, seconds, tx_id, interval=2.0):
        """Sleep `seconds`, pulsing TesterPresent (0x3E 80) every `interval` so the BCM's
        S3 session timeout cannot expire during a long write/hold. JScan does the same via
        its background _enableTesterPresent looper (TesterPresentDelay); lightshow.py does it
        in its loop. Without this, a multi-second write on a busy bus silently drops the
        extended session and the 0x2E/0x2F is rejected or ignored. See JSCAN_COMPARISON.md."""
        import time as _t
        end = _t.monotonic() + max(0.0, seconds)
        self.tester_present(tx_id)
        while True:
            remaining = end - _t.monotonic()
            if remaining <= 0:
                break
            _t.sleep(min(interval, remaining))
            self.tester_present(tx_id)
    def read_did(self, did, tx_id, rx_id=None, ignore=frozenset()):
        return self.request([0x22, (did >> 8) & 0xFF, did & 0xFF], tx_id, rx_id, ignore)
    def write_did(self, did, data, tx_id, rx_id=None, ignore=frozenset()):
        """0x2E WriteDataByIdentifier. data = the FULL block bytes to store.
        Positive response is 0x6E <didhi> <didlo>. DANGEROUS — caller must gate this."""
        payload = bytes([0x2E, (did >> 8) & 0xFF, did & 0xFF]) + bytes(data)
        return self.request(payload, tx_id, rx_id, ignore)

    def io_control(self, did, control_option, state=b'', tx_id=None, rx_id=None, ignore=frozenset()):
        """0x2F InputOutputControlByIdentifier (forced output / actuation).
        control_option: 0x00 returnControlToECU (release), 0x01 resetToDefault,
        0x02 freezeCurrentState, 0x03 shortTermAdjustment (+state bytes).
        This is how the Tazer flashes lamps: 2F D1xx 03 <state> to BCM 0x620, release 2F D1xx 00.
        Positive response is 0x6F <didhi> <didlo> ... . DANGEROUS — caller must gate this."""
        payload = bytes([0x2F, (did >> 8) & 0xFF, did & 0xFF, control_option & 0xFF]) + bytes(state)
        return self.request(payload, tx_id, rx_id, ignore)
