from dataclasses import dataclass
import math
import struct
import zlib

import numpy as np

PACKET_SIZE = 332
CSI_BYTES = 128
ACTIVE_BINS = np.r_[1:29, 36:64]


@dataclass(frozen=True)
class CsiPacket:
    rx_sequence: int
    timestamp_us: int
    queue_drops: int
    uart_errors: int
    wifi_sequence: int
    rssi: int
    noise_floor: int
    channel: int
    secondary_channel: int
    signal_mode: int
    mcs: int
    bandwidth: int
    short_gi: int
    rx_state: int
    stbc: int
    source: bytes
    destination: bytes
    payload_length: int
    first_word_invalid: bool
    tx_valid: bool
    tx_sequence: int | None
    tx_tick: int | None
    agc: int
    fft: int
    baseline_agc: int
    baseline_fft: int
    gain_factor: float
    gain_valid: bool
    baseline_ready: bool
    baseline_count: int
    raw: np.ndarray
    corrected: np.ndarray
    corrected_int8: np.ndarray


def _complex_csi(data):
    iq = np.frombuffer(data, dtype=np.int8).reshape(64, 2)
    # CSI byte order: imaginary, real.
    return iq[:, 1].astype(np.float32) + 1j * iq[:, 0].astype(np.float32)


def decode_packet(data: bytes) -> CsiPacket:
    if len(data) != PACKET_SIZE:
        raise ValueError("expected 332 bytes")
    if data[:4] != b"PCSI" or data[4] != 4 or struct.unpack_from("<H", data, 6)[0] != PACKET_SIZE:
        raise ValueError("invalid packet header")
    if zlib.crc32(data[:328]) != struct.unpack_from("<I", data, 328)[0]:
        raise ValueError("CRC32 mismatch")
    if struct.unpack_from("<H", data, 26)[0] != CSI_BYTES:
        raise ValueError("invalid CSI length")
    flags = data[5]
    rx_seq, timestamp, drops, uart_errors, wifi_seq = struct.unpack_from("<IIIIH", data, 8)
    phy = struct.unpack_from("<bb8B", data, 28)
    agc, fft, baseline_agc, baseline_fft, factor, valid, ready, count = struct.unpack_from(
        "<BbBbfBBH", data, 180
    )
    tx_seq, tx_tick = struct.unpack_from("<II", data, 320)
    raw = _complex_csi(data[52:180])[ACTIVE_BINS]
    gain_valid = bool(valid) and math.isfinite(factor) and 0 < factor < 100
    # Apply gain in float to avoid int8 rounding and clipping.
    corrected = raw * np.float32(factor if gain_valid else 1.0)
    corrected_int8 = _complex_csi(data[192:320])[ACTIVE_BINS]
    return CsiPacket(
        rx_seq,
        timestamp,
        drops,
        uart_errors,
        wifi_seq,
        *phy,
        bytes(data[38:44]),
        bytes(data[44:50]),
        struct.unpack_from("<H", data, 50)[0],
        bool(flags & 1),
        bool(flags & 2),
        tx_seq if flags & 2 else None,
        tx_tick if flags & 2 else None,
        agc,
        fft,
        baseline_agc,
        baseline_fft,
        factor,
        gain_valid,
        bool(ready),
        count,
        raw,
        corrected,
        corrected_int8,
    )


def decode_batch(data: bytes) -> list[CsiPacket]:
    if not data or len(data) % PACKET_SIZE:
        raise ValueError("expected a nonempty batch of complete packets")
    packets = []
    for offset in range(0, len(data), PACKET_SIZE):
        try:
            packets.append(decode_packet(data[offset : offset + PACKET_SIZE]))
        except ValueError as exc:
            raise ValueError(f"packet {offset // PACKET_SIZE}: {exc}") from exc
    return packets


def counter_steps(values):
    # Handle 32-bit counter wraparound.
    return [(b - a) & 0xFFFFFFFF for a, b in zip(values, values[1:])]
