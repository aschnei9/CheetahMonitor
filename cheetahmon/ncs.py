"""Minimal Neuralynx .ncs reader (stdlib only).

Format (verified against Cheetah 6.4.2 / DigitalLynxSX on this machine):
  16384-byte ASCII header, then fixed 1044-byte records:
    uint64 timestamp_us | uint32 channel | uint32 sample_freq
    uint32 valid_samples | int16 samples[512]
Timestamps are microseconds since the Unix epoch expressed in LOCAL wall
time (confirmed: raw-as-UTC == local clock), so never apply a tz offset.
"""
import os
import struct
from array import array

HEADER_BYTES = 16384
RECORD_BYTES = 1044
SAMPLES_PER_RECORD = 512
SAMPLE_OFFSET = 20          # bytes into a record where int16 samples begin
_REC_HEADER = struct.Struct("<QIII")


def read_header(path):
    """Parse the ASCII header into a dict of -Key -> value."""
    with open(path, "rb") as fh:
        raw = fh.read(HEADER_BYTES)
    text = raw.split(b"\x00", 1)[0].decode("latin-1", "replace")
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("-"):
            continue
        key, _, val = line[1:].partition(" ")
        out[key] = val.strip().strip('"')
    return out


def record_count(size_bytes):
    if size_bytes <= HEADER_BYTES:
        return 0
    return (size_bytes - HEADER_BYTES) // RECORD_BYTES


def is_closed_cleanly(path):
    """Cheetah stamps -TimeClosed on a clean stop; an open or crashed file
    carries the 'was not closed properly' sentinel instead."""
    tc = read_header(path).get("TimeClosed", "")
    return bool(tc) and "not closed" not in tc.lower()


def adbitvolts(header):
    try:
        return float(header.get("ADBitVolts", "0") or 0)
    except ValueError:
        return 0.0


def sample_rate(header):
    try:
        return float(header.get("SamplingFrequency", "32000") or 32000)
    except ValueError:
        return 32000.0


def read_window(path, start_record, n_records):
    """Read n_records starting at start_record.

    Returns (timestamps_us, samples_int16). Python's open() on Windows uses
    _SH_DENYNO, so this never blocks Cheetah from writing the same file.
    """
    want = n_records * RECORD_BYTES
    with open(path, "rb") as fh:
        fh.seek(HEADER_BYTES + start_record * RECORD_BYTES)
        buf = fh.read(want)

    n_full = len(buf) // RECORD_BYTES
    timestamps = []
    samples = array("h")
    for r in range(n_full):
        off = r * RECORD_BYTES
        ts, _ch, _fs, valid = _REC_HEADER.unpack_from(buf, off)
        timestamps.append(ts)
        blk = array("h")
        blk.frombytes(buf[off + SAMPLE_OFFSET:off + SAMPLE_OFFSET + SAMPLES_PER_RECORD * 2])
        if struct.pack("=h", 1) != struct.pack("<h", 1):   # big-endian host
            blk.byteswap()
        if valid < SAMPLES_PER_RECORD:
            blk = blk[:valid]
        samples.extend(blk)
    return timestamps, samples


def read_tail(path, n_records):
    """Read the most recent n_records, skipping the final record which may be
    mid-write. Returns (timestamps, samples) or (None, None) if too short."""
    total = record_count(os.path.getsize(path))
    usable = total - 1
    if usable < n_records or n_records <= 0:
        return None, None
    return read_window(path, usable - n_records, n_records)
