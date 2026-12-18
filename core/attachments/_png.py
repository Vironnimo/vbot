"""Repack validated static PNGs without decoding or changing their image data."""

import struct
import zlib

_BLOCK_BYTES = 1024 * 1024
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_WEBP_COMPATIBLE_CHUNKS = frozenset({b"IHDR", b"PLTE", b"tRNS", b"iCCP", b"IDAT", b"IEND"})
_IMAGE_DATA_CHUNKS = frozenset({b"IHDR", b"IDAT", b"IEND"})


def can_encode_webp(data: bytes, *, lossy_read: bool = False) -> bool:
    """A lossy read copy can also omit ordinary screenshot display metadata."""
    if len(data) < 33 or not data.startswith(_PNG_SIGNATURE) or data[12:16] != b"IHDR":
        return False
    width, height, depth, color_type = struct.unpack_from(">IIBB", data, 16)
    if depth > 8 or max(width, height) >= 16384:
        return False
    # A grayscale ICC profile cannot describe WebP's RGB pixels.
    chunks = _WEBP_COMPATIBLE_CHUNKS
    if color_type not in {2, 3, 6}:
        chunks = chunks - {b"iCCP"}
    return _has_only_chunks(data, chunks, lossy_read=lossy_read)


def can_encode_exact_palette(data: bytes) -> bool:
    """Only change color type for 8-bit RGB(A) with no ancillary chunks."""
    return data[24:26] in (b"\x08\x02", b"\x08\x06") and _has_only_chunks(data, _IMAGE_DATA_CHUNKS)


def _has_only_chunks(data: bytes, chunks: frozenset[bytes], *, lossy_read: bool = False) -> bool:
    offset = 8
    srgb = requires_srgb = False
    while offset + 12 <= len(data):
        length = int(struct.unpack_from(">I", data, offset)[0])
        kind = data[offset + 4 : offset + 8]
        chunk_end = offset + length + 12
        if chunk_end > len(data):
            return False
        if kind not in chunks:
            if not lossy_read:
                return False
            if kind == b"pHYs" and length == 9:
                x, y, unit = struct.unpack_from(">IIB", data, offset + 8)
                # Some screen captures report 0 by 1 for unspecified density.
                if unit > 1 or (x and y and x != y):
                    return False
            elif kind == b"sRGB" and length == 1 and data[offset + 8] <= 3:
                srgb = True
            elif kind in {b"gAMA", b"cHRM"}:
                # Only the explicit sRGB declaration can supersede these hints.
                requires_srgb = True
            else:
                return False
        if kind == b"IEND":
            return chunk_end == len(data) and (srgb or not requires_srgb)
        offset = chunk_end
    return False


def recompress_png(
    data: bytes, *, max_decoded_bytes: int, level: int = 6, max_output_bytes: int | None = None
) -> bytes:
    """Keep every filtered scanline and non-IDAT byte; return only smaller files.

    Animation and signed PNGs stay untouched. Streaming and an independent raw
    byte budget also bound work on excess compressed data a decoder may ignore.
    The caller has already validated the image and its pixel budget.
    """
    if not data.startswith(_PNG_SIGNATURE):
        return data
    start = end = 0
    offset = 8
    while offset + 12 <= len(data):
        length = struct.unpack_from(">I", data, offset)[0]
        kind = data[offset + 4 : offset + 8]
        chunk_end = offset + length + 12
        if chunk_end > len(data) or kind in {b"acTL", b"dSIG"}:
            return data
        if kind == b"IDAT":
            if end and offset != end:
                return data
            start = start or offset
            end = chunk_end
        offset = chunk_end
        if kind == b"IEND":
            break
    if not end:
        return data

    max_encoded_bytes = end - start - 12
    if max_output_bytes is not None:
        # Account for the new IDAT framing and the original non-IDAT data.
        unchanged_bytes = len(data) - (end - start) + 12
        max_encoded_bytes = min(max_encoded_bytes, max_output_bytes - unchanged_bytes + 1)
        if max_encoded_bytes <= 0:
            return data
    inflater = zlib.decompressobj()
    compressor = zlib.compressobj(level=level)
    encoded = bytearray()
    raw = bytearray()
    decoded_bytes = 0
    try:
        view = memoryview(data)
        chunk_start = start
        while chunk_start < end:
            chunk_end = chunk_start + struct.unpack_from(">I", data, chunk_start)[0] + 12
            for position in range(chunk_start + 8, chunk_end - 4, _BLOCK_BYTES):
                pending = view[position : min(position + _BLOCK_BYTES, chunk_end - 4)]
                while True:
                    capacity = _BLOCK_BYTES - len(raw)
                    block = inflater.decompress(pending, capacity)
                    decoded_bytes += len(block)
                    if decoded_bytes > max_decoded_bytes or inflater.unused_data:
                        return data
                    raw.extend(block)
                    # Fixed input blocks make the encoding independent of the
                    # source IDAT boundaries and stable on repeated preparation.
                    if len(raw) == _BLOCK_BYTES:
                        encoded.extend(compressor.compress(raw))
                        raw.clear()
                        if len(encoded) >= max_encoded_bytes:
                            return data
                    pending = memoryview(inflater.unconsumed_tail)
                    if not pending and len(block) < capacity:
                        break
            chunk_start = chunk_end
        if not inflater.eof:
            return data
        encoded.extend(compressor.compress(raw))
        encoded.extend(compressor.flush())
    except zlib.error:
        return data
    if len(encoded) >= max_encoded_bytes:
        return data
    checksum = zlib.crc32(encoded, zlib.crc32(b"IDAT"))
    return (
        data[:start]
        + struct.pack(">I", len(encoded))
        + b"IDAT"
        + encoded
        + struct.pack(">I", checksum)
        + data[end:]
    )
