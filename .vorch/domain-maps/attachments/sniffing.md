# Attachment Sniffing

MIME sniffing in `core/attachments/` (`AttachmentStore.store`, the public `sniff_media_type`): the signatures it recognizes, their false-positive guards and the canonical storage extensions. The domain-wide rule (bounded magic bytes only, the one OLE exception) stays in `attachments.md` -> Contracts.

## Signatures and conventions

- BMP sniffing additionally requires zero reserved fields, a recognized DIB header size, and a pixel offset after that header and within the supplied bytes; ordinary UTF-8 text starting with `BM` stays text (`test_attachments.py`).
- ASCII magic words also require their binary header fields, so text such as `ID3 tags` or `OggS notes` stays text for uploads and `read`: GIF needs a `GIF87a`/`GIF89a` header followed, after the optional global colour table, by an extension/image/trailer marker (`0x21`/`0x2C`/`0x3B`; at most 782 leading bytes, so 64 KiB probes and whole uploads agree), ID3 a version byte 2-4 and syncsafe size bytes, Ogg version 0 with valid page flags, FLAC a 34-byte STREAMINFO block header. Known simplification: text whose bytes happen to satisfy these header fields (e.g. `GIF89a` plus a marker character at the block offset) still classifies as that media type.
- Recognized raster originals are JPEG, PNG, GIF, WebP, BMP, TIFF, AVIF, and HEIC/HEIF. ISO-BMFF checks the declared `ftyp` box size and reads brands after the standard or extended header. AVIF takes precedence over HEIC/HEIF and the video fallback.
- PDF needs a version digit after `%PDF-`. Valid UTF-8 RIFF text without NUL bytes stays text even with a matching form type.
- Tagless MP3 uses the four-byte Layer III header for MPEG-1, MPEG-2 or MPEG-2.5, with or without CRC protection. Its bitrate, sample rate and emphasis must use non-reserved values. An ID3 tag requires the complete ten-byte header with valid flags for its version.
- Signatures identify images, PDF, OOXML, Ogg/MP3/WAVE/FLAC/M4A and MP4/QuickTime/WebM/AVI. Remaining valid UTF-8 without NUL bytes becomes `text/plain`. Other input, including ordinary and empty ZIP archives, stays binary. Ogg always classifies as audio and EBML as WebM.
- UTF-8 classification validates all bytes in bounded chunks and carries partial characters across chunk boundaries. It retains the upload bytes without building a full text copy.
- Blobs always carry their type's canonical storage extension. Upload display names drop trailing dots and spaces before checking for a suffix. Legacy Office format detection uses the same trimmed suffix.

## OOXML

- OOXML sniffing admits only stored/DEFLATE `[Content_Types].xml` entries (the OPC ZIP methods) and rejects declared sizes over 1 MiB before opening the entry. The read remains capped independently of the declared size; other ZIP methods can allocate unbounded output internally even for a bounded `ZipExtFile.read(n)`. A streaming XML parser rejects DOCTYPE declarations and recognizes exact main-document content types on `Override` entries whose ZIP part exists; embedded Office package types on `Default` entries never determine the container's type. Malformed or ambiguous manifests, undecodable ZIP entry names, overflow, encrypted entries, unsupported compression and malformed compressed data stay unrecognized instead of escaping as unexpected exceptions. The upload limit bounds compressed bytes only (`test_attachments.py`).
