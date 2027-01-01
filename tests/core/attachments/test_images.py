"""Real raster conversion, target switching, and bounded-cache regressions."""

import base64
import io
import random
import struct
import sys
import zlib
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image, ImageCms, ImageDraw, PngImagePlugin

import core.attachments.images as image_module
from core.attachments import (
    AttachmentStore,
    _inline_images,
    canonical_extension_for_media_type,
    sniff_media_type,
)
from core.attachments.images import (
    ImageConversionError,
    ImageConverter,
    ImageResolution,
    ImageTarget,
)


def raster(format: str, mode: str = "RGB", **options) -> bytes:
    image = Image.new(mode, (12, 8), (21, 105, 230, 70) if mode == "RGBA" else (21, 105, 230))
    stream = io.BytesIO()
    if format == "HEIF":
        from pillow_heif import from_pillow

        from_pillow(image).save(stream, **options)
    else:
        image.save(stream, format=format, **options)
    return stream.getvalue()


@pytest.mark.parametrize("field", ["max_output_bytes", "max_dimension"])
@pytest.mark.parametrize("limit", [0, -1])
def test_image_target_rejects_nonpositive_limits(field, limit):
    with pytest.raises(ValueError):
        ImageTarget(frozenset({"image/png"}), **{field: limit})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "format,media_type",
    [("BMP", "image/bmp"), ("TIFF", "image/tiff"), ("AVIF", "image/avif"), ("HEIF", "image/heic")],
)
async def test_additional_formats_store_original_and_convert_to_png(
    tmp_path, format, media_type, monkeypatch
):
    data = raster(format)
    if format == "AVIF":
        monkeypatch.setattr(
            image_module, "_register_heif", lambda: pytest.fail("unexpected HEIF import")
        )
    store = AttachmentStore(tmp_path)
    record = store.store("misleading.txt", data)
    assert record.media_type == media_type
    assert sniff_media_type(data, "wrong.jpg") == media_type
    prepared = await ImageConverter().convert(
        data, media_type, ImageTarget(frozenset({"image/png"}))
    )
    result, actual_type = prepared.data, prepared.media_type
    assert actual_type == "image/png"
    with Image.open(io.BytesIO(result)) as converted, Image.open(io.BytesIO(data)) as original:
        assert converted.size == original.size
        assert converted.convert("RGB").tobytes() == original.convert("RGB").tobytes()
    assert Path(store.get(record.id).file_path).read_bytes() == data


@pytest.mark.asyncio
@pytest.mark.parametrize("format", ["PNG", "JPEG", "WEBP"])
async def test_native_image_bytes_are_validated_without_reencoding(format):
    data = raster(format)
    media_type = f"image/{format.lower()}"
    with patch.object(Image.Image, "save", side_effect=AssertionError("unexpected encode")):
        types = frozenset({media_type})
        for target in (ImageTarget(types), ImageTarget.for_chat(types)):
            prepared = await ImageConverter().convert(data, media_type, target)
            assert prepared.data is data
            assert prepared.media_type == media_type
            assert prepared.note is None


@pytest.mark.parametrize("webp", [True, False])
def test_chat_limits_only_oversize_photos_and_keeps_conversions_separate(webp):
    types = frozenset({"image/jpeg", "image/png"} | ({"image/webp"} if webp else set()))
    converter = ImageConverter()
    target = ImageTarget.for_chat(types, max_output_bytes=20 * 1024 * 1024)
    limit = 2 * 1024 * 1024
    # Padding isolates the exact file byte boundary from the image resolution.
    data = raster("JPEG").ljust(limit, b"\0")
    assert converter.prepare(data, "image/jpeg", target).data is data
    oversized = converter.prepare(data + b"\0", "image/jpeg", target)
    assert len(oversized.data) < limit
    assert oversized.size == oversized.original_size
    # A flat JPEG can still be a graphic. Preserve its decoded pixels.
    assert not oversized.lossy
    with Image.open(io.BytesIO(oversized.data)) as actual, Image.open(io.BytesIO(data)) as original:
        assert actual.tobytes() == original.tobytes()

    stream = io.BytesIO()
    Image.frombytes("RGB", (48, 3072), random.Random(24).randbytes(48 * 3072 * 3)).save(
        stream, "JPEG"
    )
    data = stream.getvalue()
    standard = ImageTarget(types, max_output_bytes=limit, max_dimension=2048)
    assert converter.prepare(data, "image/jpeg", standard).media_type == "image/png"
    result = converter.prepare(data, "image/jpeg", target)
    assert result is converter.prepare(data, "image/jpeg", target)
    assert result.size == (32, 2048)
    assert result.lossy and result.note
    assert result.media_type == ("image/webp" if webp else "image/jpeg")
    assert sniff_media_type(result.data, "") == result.media_type
    if webp:
        with patch("PIL.features.check_module", return_value=False):
            fallback = ImageConverter().prepare(data, "image/jpeg", target)
        assert fallback.media_type == "image/jpeg" and fallback.size == result.size


def test_chat_uses_the_largest_fitting_grid_and_separates_resolutions():
    types = frozenset({"image/png"})
    converter = ImageConverter()
    stream = io.BytesIO()
    Image.new("RGB", (125, 125), "blue").save(stream, "PNG")
    data = stream.getvalue()
    # 125x125 is below 63 * 16^2 pixels but touches 64 patches.
    for patches, expected in ((64, 125), (63, 112), (36, 96), (63, 112)):
        target = ImageTarget.for_chat(types, resolution=ImageResolution(128, 16, patches))
        prepared = converter.prepare(data, "image/png", target)
        assert prepared.size == (expected, expected)
        assert (prepared.note is None) == (expected == 125)
        with Image.open(io.BytesIO(prepared.data)) as decoded:
            assert decoded.size == prepared.size

    # Even a single row can exceed a particular encoder's maximum edge.
    stream = io.BytesIO()
    Image.new("RGB", (18_000, 1), "blue").save(stream, "PNG")
    target = ImageTarget.for_chat(
        frozenset({"image/webp"}), resolution=ImageResolution(65_535, 32, 30_000)
    )
    prepared = converter.prepare(stream.getvalue(), "image/png", target)
    assert prepared.size == (16_383, 1)


def test_chat_preserves_graphics_until_the_byte_limit_requires_compression():
    types = frozenset({"image/jpeg", "image/png", "image/webp"})
    source = Image.frombytes("RGB", (3072, 48), random.Random(42).randbytes(3072 * 48 * 3))
    source.putalpha(125)
    stream = io.BytesIO()
    source.save(stream, "PNG")
    data = stream.getvalue()
    converter = ImageConverter()
    result = converter.prepare(data, "image/png", ImageTarget.for_chat(types))
    assert result.size == (2048, 32)
    assert result.media_type == "image/png" and not result.lossy
    with Image.open(io.BytesIO(result.data)) as decoded:
        assert decoded.tobytes() == source.resize(result.size, Image.Resampling.LANCZOS).tobytes()

    # Lower the destination ceiling until the second quality step is necessary.
    with io.BytesIO() as reduced:
        source.resize(result.size, Image.Resampling.LANCZOS).save(
            reduced, "WEBP", quality=75, exact=True
        )
        limit = len(reduced.getvalue())
    bounded = ImageTarget.for_chat(types, max_output_bytes=limit)
    compact = converter.prepare(data, "image/png", bounded)
    assert compact.size == result.size
    assert compact.media_type == "image/webp" and compact.lossy
    assert len(compact.data) <= limit
    with Image.open(io.BytesIO(compact.data)) as decoded:
        assert decoded.getchannel("A").getextrema() == (125, 125)
    tiny = ImageTarget.for_chat(types, max_output_bytes=limit // 3)
    shrunk = converter.prepare(data, "image/png", tiny)
    assert shrunk.size[0] < compact.size[0] and len(shrunk.data) <= limit // 3


def test_high_entropy_image_fits_a_jpeg_only_fallback_at_full_resolution():
    # Optimized 4:4:4 JPEG can overflow Pillow's one-byte-per-pixel buffer.
    source = Image.frombytes("RGB", (256, 192), random.Random(2).randbytes(256 * 192 * 3))
    stream = io.BytesIO()
    source.save(stream, "PNG")
    limit = 256 * 192 * 2
    target = ImageTarget.for_chat(frozenset({"image/png", "image/jpeg"}), max_output_bytes=limit)
    result = ImageConverter().prepare(stream.getvalue(), "image/png", target)
    assert result.media_type == "image/jpeg" and len(result.data) <= limit
    with Image.open(io.BytesIO(result.data)) as decoded:
        decoded.load()
        assert decoded.size == source.size


def test_pixel_exact_screenshot_never_resizes_or_uses_lossy_compression():
    # Force both policies through the conversion cache for the same source.
    types = frozenset({"image/jpeg", "image/webp"})
    source = Image.new("RGB", (2050, 32), "blue")
    ImageDraw.Draw(source).line((10, 0, 90, 31), fill="yellow")
    stream = io.BytesIO()
    source.save(stream, "PNG")
    data = stream.getvalue()
    converter = ImageConverter()
    capture = converter.prepare(data, "image/png", ImageTarget.for_screenshot(types))
    assert capture.size == (1568, 24) and not capture.lossy

    # A Tool image already has a published coordinate space, even if larger.
    exact = ImageTarget.for_chat(
        types, preserve_pixels=True, resolution=ImageResolution(1568, 28, 1568)
    )
    assert exact.max_dimension is None and exact.max_output_bytes is None
    prepared = converter.prepare(data, "image/png", exact)
    assert prepared.size == source.size and not prepared.lossy
    with Image.open(io.BytesIO(prepared.data)) as decoded:
        assert decoded.tobytes() == source.tobytes()
    with pytest.raises(ImageConversionError) as failure:
        converter.prepare(
            data,
            "image/png",
            ImageTarget.for_chat(types, max_output_bytes=40, preserve_pixels=True),
        )
    assert failure.value.reason == "output_too_large"


def png_chunks(data):
    offset = 8
    while offset + 12 <= len(data):
        end = offset + struct.unpack_from(">I", data, offset)[0] + 12
        yield data[offset + 4 : offset + 8], data[offset:end]
        offset = end


def _png_chunk(kind, raw):
    body = kind + raw
    return struct.pack(">I", len(raw)) + body + struct.pack(">I", zlib.crc32(body))


@pytest.mark.parametrize("mode", ["RGBA", "RGB", "P"])
def test_lossless_wire_webp_preserves_pixels_transparency_and_profile(mode):
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    image = Image.new(mode, (96, 48), (22, 44, 66, 0) if mode == "RGBA" else 0)
    if mode == "RGB":
        image.info["transparency"] = (0, 0, 0)
    elif mode == "P":
        image.putpalette([22, 44, 66, 133, 201, 111] + [0] * 762)
        image.info["transparency"] = bytes([0, 225])
    image.paste(1 if mode == "P" else "white", (10, 10, 83, 37))
    stream = io.BytesIO()
    image.save(stream, format="PNG", compress_level=0, icc_profile=profile)
    png = stream.getvalue()
    encoded = base64.b64encode(png).decode("ascii")
    converter = ImageConverter()

    compact = converter.compact_png_for_webp(encoded)

    assert compact is not None
    data = base64.b64decode(compact)
    assert len(data) <= len(png) * 9 // 10
    assert converter.compact_png_for_webp(encoded) is compact
    with Image.open(io.BytesIO(data)) as actual, Image.open(stream) as original:
        assert actual.format == "WEBP"
        assert actual.info["icc_profile"] == profile
        assert actual.size == original.size
        assert actual.convert("RGBA").tobytes() == original.convert("RGBA").tobytes()


def test_read_prefers_a_small_lossless_wire_copy_and_reuses_it():
    stream = io.BytesIO()
    Image.new("RGB", (640, 560), "navy").save(stream, "PNG", compress_level=0)
    assert stream.tell() > 1024**2
    encoded = base64.b64encode(stream.getvalue()).decode("ascii")
    digest = image_module.image_payload_digest("image/png", encoded)
    exact = image_module.PixelExactImageData(encoded)
    assert image_module.ReadImageData.tag(exact, digest) is exact
    tagged = image_module.ReadImageData.tag(encoded, digest)
    assert isinstance(tagged, image_module.ReadImageData)
    converter = ImageConverter()
    lossless = converter.compact_png_for_webp(encoded)
    compact = converter.compact_read_image(tagged)
    assert compact and compact.data == lossless and not compact.lossy and compact.note is None
    with patch.object(base64, "b64decode", side_effect=AssertionError("unexpected decode")):
        assert converter.compact_read_image(tagged) is compact


@pytest.mark.parametrize(
    "feature", ["rgb16", "gray16", "gamma", "non-square", "exif", "signature", "animation"]
)
def test_wire_webp_leaves_pngs_with_extra_precision_or_metadata_in_their_native_format(
    feature, monkeypatch
):
    stream = io.BytesIO()
    image = Image.new("I;16" if feature == "gray16" else "RGB", (96, 48))
    options = {}
    if feature == "rgb16":
        # Pillow reports this 16-bit RGB PNG as ordinary RGB after opening.
        header = _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 96, 48, 16, 2, 0, 0, 0))
        samples = b"\x00" + struct.pack(">HHH", 123, 12345, 65432) * 96
        stream.write(b"\x89PNG\r\n\x1a\n" + header)
        stream.write(_png_chunk(b"IDAT", zlib.compress(samples * 48, level=0)))
        stream.write(_png_chunk(b"IEND", b""))
    else:
        if feature == "gamma":
            metadata = PngImagePlugin.PngInfo()
            metadata.add(b"gAMA", struct.pack(">I", 45455))
            options["pnginfo"] = metadata
        elif feature == "non-square":
            options["dpi"] = (96, 72)
        elif feature == "exif":
            exif = Image.Exif()
            exif[274] = 6
            options["exif"] = exif
        elif feature == "animation":
            options.update(save_all=True, append_images=[Image.new("RGB", image.size, "blue")])
        image.save(stream, format="PNG", compress_level=0, **options)
    png = stream.getvalue()
    if feature == "signature":
        png = png[:33] + _png_chunk(b"dSIG", b"preserve signature bytes") + png[33:]
    assert len(png) > 4096

    encoded = base64.b64encode(png).decode("ascii")
    converter = ImageConverter()
    assert converter.compact_png_for_webp(encoded) is None
    if feature in {"rgb16", "gray16"}:
        exact = ImageTarget.for_chat(frozenset({"image/webp"}), preserve_pixels=True)
        with pytest.raises(ImageConversionError) as failure:
            converter.prepare(png, "image/png", exact)
        assert failure.value.reason == "unsupported_target"
    monkeypatch.setattr(image_module, "_READ_WEBP_THRESHOLD", 4096)
    tagged = image_module.ReadImageData.tag(
        encoded, image_module.image_payload_digest("image/png", encoded)
    )
    assert isinstance(tagged, image_module.ReadImageData)
    assert converter.compact_read_image(tagged) is None
    with patch.object(base64, "b64decode", side_effect=AssertionError("unexpected decode")):
        assert converter.compact_png_for_webp(encoded) is None


@pytest.mark.parametrize("dimension", [8, 16], ids=["resize", "unchanged"])
def test_inline_image_fitting_reuses_its_result_or_fit_decision(dimension):
    encoded = base64.b64encode(raster("PNG")).decode("ascii")
    target = ImageTarget(frozenset({"image/png"}), max_dimension=dimension)
    converter = ImageConverter()
    fitting = converter.prepare_inline(encoded, "image/png", target, only_oversized=True)
    assert (fitting is None) == (dimension == 16)
    if fitting is not None:
        assert fitting.resized and fitting.note is not None
    with patch.object(base64, "b64decode", side_effect=AssertionError("unexpected decode")):
        assert (
            converter.prepare_inline(encoded, "image/png", target, only_oversized=True) is fitting
        )


def test_inline_png_repacking_caches_trivial_savings_as_a_miss():
    source = random.Random(152)
    rows = b"".join(b"\0" + source.randbytes(96 * 3) for _ in range(48))
    compressed = zlib.compress(rows, level=9)
    # Combining the two IDAT chunks would save only the second chunk's framing.
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 96, 48, 8, 2, 0, 0, 0))
        + _png_chunk(b"IDAT", compressed[:1000])
        + _png_chunk(b"IDAT", compressed[1000:])
        + _png_chunk(b"IEND", b"")
    )
    encoded = base64.b64encode(png).decode("ascii")
    converter = ImageConverter()

    assert converter.repack_inline_png(encoded) is None
    with patch.object(base64, "b64decode", side_effect=AssertionError("unexpected decode")):
        assert converter.repack_inline_png(encoded) is None


@pytest.mark.parametrize(
    ("convert", "budget"),
    [
        (ImageConverter.repack_inline_png, (image_module, "_CACHE_BYTES")),
        (ImageConverter.compact_png_for_webp, (_inline_images, "_INLINE_CACHE_BYTES")),
    ],
    ids=["png", "webp"],
)
def test_inline_cache_counts_only_results_against_its_byte_budget(monkeypatch, convert, budget):
    def png(color: str) -> str:
        with io.BytesIO() as data:
            Image.new("RGB", (96, 48), color).save(data, "PNG", compress_level=0)
            return base64.b64encode(data.getvalue()).decode("ascii")

    red, green = png("red"), png("green")
    sizing = ImageConverter()
    first, second = convert(sizing, red), convert(sizing, green)
    assert first is not None and second is not None
    # One result fits, but neither both of them nor a single input would.
    limit = len(first) + len(second) - 1
    assert limit < len(red)
    monkeypatch.setattr(*budget, limit)
    converter = ImageConverter()

    assert convert(converter, red) == first
    with patch.object(base64, "b64encode", side_effect=AssertionError("unexpected encode")):
        assert convert(converter, red) == first
    assert convert(converter, green) == second
    with patch.object(base64, "b64encode", wraps=base64.b64encode) as encode:
        assert convert(converter, red) == first
    encode.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["1", "L", "P", "RGB", "RGBA", "I;16"])
async def test_png_compression_preserves_small_text_pixels_and_all_metadata(mode):
    size = (640, 512) if mode == "RGBA" else (320, 80)
    source = Image.new(mode, size, (23, 45, 67, 0) if mode == "RGBA" else 0)
    if mode == "P":
        source.putpalette(bytes(range(256)) * 3)
        source.info["transparency"] = bytes(range(256))
    ImageDraw.Draw(source).text(
        (1, 1),
        "Small text: 0O Il1 0123456789",
        fill="white" if mode == "RGBA" else 255,
        font_size=9,
    )
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Comment", "Keep the text and colour information")
    metadata.add(b"gAMA", struct.pack(">I", 45455))
    metadata.add(b"tEXt", b"After\x00Keep this too", after_idat=True)
    exif = Image.Exif()
    exif[274] = 6
    stream = io.BytesIO()
    source.save(
        stream,
        format="PNG",
        compress_level=0,
        pnginfo=metadata,
        exif=exif,
        icc_profile=ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes(),
    )
    original = stream.getvalue()
    converter = ImageConverter()
    with patch.object(Image.Image, "save", side_effect=AssertionError("pixels re-encoded")):
        result = await converter.convert(
            original, "image/png", ImageTarget(frozenset({"image/png"}))
        )
        bounded = await converter.convert(
            original,
            "image/png",
            ImageTarget(frozenset({"image/png"}), max_output_bytes=len(result.data)),
        )
    assert len(result.data) < len(original)
    assert bounded is result
    assert result.size == result.original_size == source.size
    assert not result.lossy and result.note is None
    repeated = await converter.convert(
        result.data, "image/png", ImageTarget(frozenset({"image/png"}))
    )
    assert repeated.data == result.data
    before, after = list(png_chunks(original)), list(png_chunks(result.data))
    assert [chunk for kind, chunk in before if kind != b"IDAT"] == [
        chunk for kind, chunk in after if kind != b"IDAT"
    ]
    assert zlib.decompress(b"".join(chunk[8:-4] for kind, chunk in before if kind == b"IDAT")) == (
        zlib.decompress(b"".join(chunk[8:-4] for kind, chunk in after if kind == b"IDAT"))
    )
    with Image.open(io.BytesIO(original)) as old, Image.open(io.BytesIO(result.data)) as new:
        assert (new.mode, new.size, new.tobytes()) == (old.mode, old.size, old.tobytes())


@pytest.mark.asyncio
async def test_png_repacking_leaves_excess_compressed_data_untouched():
    original = raster("PNG")
    altered = bytearray(original[:8])
    for kind, chunk in png_chunks(original):
        if kind == b"IDAT":
            pixels = zlib.decompress(chunk[8:-4])
            # Some decoders accept data beyond the declared image. Repacking
            # must stay bounded by the pixel budget even for such an input.
            encoded = b"IDAT" + zlib.compress(pixels + bytes(2 * 1024 * 1024))
            chunk = (
                struct.pack(">I", len(encoded) - 4)
                + encoded
                + struct.pack(">I", zlib.crc32(encoded))
            )
        altered.extend(chunk)
    data = bytes(altered)
    result = await ImageConverter().convert(
        data, "image/png", ImageTarget(frozenset({"image/png"}))
    )
    assert result.data is data


@pytest.mark.asyncio
async def test_target_switch_and_alpha_preservation():
    data = raster("TIFF", "RGBA")
    converter = ImageConverter()
    for target in ("image/png", "image/webp", "image/jpeg"):
        prepared = await converter.convert(data, "image/tiff", ImageTarget(frozenset({target})))
        result, actual_type = prepared.data, prepared.media_type
        assert actual_type == sniff_media_type(result, "ignored") == target
        with Image.open(io.BytesIO(result)) as converted:
            assert converted.size == (12, 8)
            if target != "image/jpeg":
                assert converted.convert("RGBA").getpixel((0, 0)) == (21, 105, 230, 70)
            else:
                assert converted.mode == "RGB"
                assert all(channel > 150 for channel in converted.getpixel((0, 0)))


def _two_tone_png(mode, keyed):
    if mode in {"L;2", "L;4"}:
        # Two packed samples: transparent gray (1) and opaque white (3 or 15).
        depth, row = (2, b"\x70") if mode == "L;2" else (4, b"\x1f")
        return (
            b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 1, depth, 0, 0, 0, 0))
            + _png_chunk(b"tRNS", b"\x00\x01")
            + _png_chunk(b"IDAT", zlib.compress(b"\x00" + row))
            + _png_chunk(b"IEND", b"")
        )
    image = Image.new(mode, (8, 8))
    if mode == "P":
        image.putpalette([0, 0, 0, 255, 255, 255])
    white = (255, 255, 255) if mode == "RGB" else 1 if mode == "P" else 255
    black = (0, 0, 0) if mode == "RGB" else 0
    image.putdata([white if (x + y) % 2 else black for y in range(8) for x in range(8)])
    source = io.BytesIO()
    image.save(source, format="PNG", **({"transparency": black} if keyed else {}))
    return source.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "keyed"),
    [
        ("1", False),
        ("P", False),
        ("1", True),
        ("L;2", True),
        ("L;4", True),
        ("L", True),
        ("P", True),
        ("RGB", True),
    ],
)
async def test_resize_filters_palette_and_one_bit_colors_and_preserves_keyed_alpha(mode, keyed):
    result = await ImageConverter().convert(
        _two_tone_png(mode, keyed),
        "image/png",
        ImageTarget(frozenset({"image/png"}), max_dimension=1),
    )

    with Image.open(io.BytesIO(result.data)) as converted:
        assert converted.size == (1, 1)
        expected = (255, 255, 255, 128) if keyed else (128, 128, 128, 255)
        assert converted.convert("RGBA").getpixel((0, 0)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["I;16", "I;16B"], ids=["little-endian", "big-endian"])
async def test_high_bit_depth_grayscale_preserves_tones_during_conversion(mode):
    samples = [0, 10000, 32768, 50000, 65535]
    image = Image.new(mode, (len(samples), 1))
    image.putdata(samples)
    stream = io.BytesIO()
    image.save(stream, format="TIFF")
    data = stream.getvalue()
    converter = ImageConverter()

    png = await converter.convert(data, "image/tiff", ImageTarget(frozenset({"image/png"})))
    webp = await converter.convert(data, "image/tiff", ImageTarget(frozenset({"image/webp"})))

    with pytest.raises(ImageConversionError, match="destination"):
        await converter.convert(
            data,
            "image/tiff",
            ImageTarget.for_chat(frozenset({"image/webp"}), preserve_pixels=True),
        )
    assert png.lossy is False and webp.lossy is True
    with Image.open(io.BytesIO(png.data)) as saved_png:
        assert list(saved_png.get_flattened_data()) == samples
    with Image.open(io.BytesIO(webp.data)) as saved_webp:
        assert list(saved_webp.convert("L").get_flattened_data()) == [0, 39, 128, 195, 255]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output_type", "max_dimension", "expected"),
    [
        ("image/webp", None, [(39, 39, 39, 0), (39, 39, 39, 255)]),
        ("image/webp", 1, [(39, 39, 39, 128)]),
        ("image/png", 1, [(39, 39, 39, 128)]),
    ],
)
async def test_converts_high_bit_depth_transparency_before_quantizing(
    output_type, max_dimension, expected
):
    image = Image.new("I;16", (2, 1))
    image.putdata([10000, 10002])
    stream = io.BytesIO()
    image.save(stream, format="PNG", transparency=10000)

    result = await ImageConverter().convert(
        stream.getvalue(),
        "image/png",
        ImageTarget(frozenset({output_type}), max_dimension=max_dimension),
    )

    assert result.lossy and "reduced to 8 bits" in (result.note or "")
    with Image.open(io.BytesIO(result.data)) as output:
        assert list(output.convert("RGBA").get_flattened_data()) == expected


@pytest.mark.asyncio
async def test_orientation_is_applied_without_resampling():
    exif = Image.Exif()
    exif[274] = 6
    data = raster("JPEG", exif=exif)
    prepared = await ImageConverter().convert(
        data, "image/jpeg", ImageTarget(frozenset({"image/png"}))
    )
    result = prepared.data
    with Image.open(io.BytesIO(result)) as converted:
        assert converted.size == (8, 12)
        assert converted.getexif().get(274, 1) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("format", ["BMP", "PNG"])
async def test_repeated_conversion_uses_cache_and_source_changes_invalidate_it(monkeypatch, format):
    converter = ImageConverter()
    data = raster(format, compress_level=0)
    media_type = f"image/{format.lower()}"
    first = await converter.convert(data, media_type, ImageTarget(frozenset({"image/png"})))
    with (
        patch.object(Image, "open", side_effect=AssertionError("cached image decoded")),
        patch.object(
            image_module, "recompress_png", side_effect=AssertionError("compressed again")
        ),
    ):
        again = await converter.convert(data, media_type, ImageTarget(frozenset({"image/png"})))
    assert again is first
    monkeypatch.setattr(image_module, "_CACHE_BYTES", len(first.data))
    altered = raster("TIFF")
    await converter.convert(altered, "image/tiff", ImageTarget(frozenset({"image/png"})))
    assert len(converter._cache) == 1
    assert converter._cache_bytes <= len(first.data)


@pytest.mark.asyncio
async def test_conversion_failures_are_structured_and_do_not_discard_frames(monkeypatch):
    converter = ImageConverter()
    with pytest.raises(ImageConversionError) as unsupported:
        await converter.convert(raster("BMP"), "image/bmp", ImageTarget(frozenset()))
    assert unsupported.value.reason == "unsupported_target"
    with pytest.raises(ImageConversionError) as corrupt:
        await converter.convert(b"broken", "image/bmp", ImageTarget(frozenset({"image/png"})))
    assert corrupt.value.reason == "invalid_image"
    data = raster("TIFF", save_all=True, append_images=[Image.new("RGB", (12, 8), "red")])
    with pytest.raises(ImageConversionError) as multiple:
        await converter.convert(data, "image/tiff", ImageTarget(frozenset({"image/png"})))
    assert multiple.value.reason == "multiple_frames"
    monkeypatch.setattr(image_module, "_PIXEL_LIMIT", 10)
    with pytest.raises(ImageConversionError) as oversized:
        await converter.convert(raster("BMP"), "image/bmp", ImageTarget(frozenset({"image/png"})))
    assert oversized.value.reason == "image_too_large"
    monkeypatch.setitem(sys.modules, "PIL", None)
    with pytest.raises(ImageConversionError) as unavailable:
        await converter.convert(data, "image/tiff", ImageTarget(frozenset({"image/png"})))
    assert unavailable.value.reason == "decoder_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "format,media_type", [("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp")]
)
async def test_corrupt_native_images_fail_before_delivery(format, media_type):
    data = raster(format)
    with pytest.raises(ImageConversionError) as failure:
        await ImageConverter().convert(
            data[: len(data) // 2], media_type, ImageTarget(frozenset({media_type}))
        )
    assert failure.value.reason == "invalid_image"


@pytest.mark.asyncio
async def test_native_validation_cache_retains_no_image_bytes(monkeypatch):
    converter = ImageConverter()
    data = raster("PNG")
    await converter.convert(data, "image/png", ImageTarget(frozenset({"image/png"})))
    with (
        patch.object(Image, "open", side_effect=AssertionError("repeated decoding")),
        patch.object(
            image_module, "recompress_png", side_effect=AssertionError("compressed again")
        ),
    ):
        again = await converter.convert(data, "image/png", ImageTarget(frozenset({"image/png"})))
    assert again.data is data
    assert not converter._cache
    monkeypatch.setattr(image_module, "_PIXEL_LIMIT", 10)
    with pytest.raises(ImageConversionError) as failure:
        await converter.convert(data, "image/png", ImageTarget(frozenset({"image/png"})))
    assert failure.value.reason == "image_too_large"
    assert failure.value.pixels == 96
    assert failure.value.max_pixels == 10


@pytest.mark.asyncio
async def test_known_limit_tries_lossless_alternative_before_jpeg_or_resizing():
    converter = ImageConverter()
    data = raster("BMP")
    png = await converter.convert(data, "image/bmp", ImageTarget(frozenset({"image/png"})))
    webp = await converter.convert(data, "image/bmp", ImageTarget(frozenset({"image/webp"})))
    assert len(webp.data) < len(png.data)
    result = await converter.convert(
        data,
        "image/bmp",
        ImageTarget(
            frozenset({"image/png", "image/webp", "image/jpeg"}), max_output_bytes=len(webp.data)
        ),
    )
    assert result.media_type == "image/webp"
    assert not result.lossy
    assert result.size == result.original_size == (12, 8)
    with Image.open(io.BytesIO(result.data)) as actual:
        assert actual.convert("RGB").getpixel((0, 0)) == (21, 105, 230)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "format,limits",
    [
        ("PNG", {"max_output_bytes": 512}),
        ("PNG", {"max_dimension": 32}),
        ("PNG", {"max_output_bytes": 512, "max_dimension": 32}),
        ("JPEG", {"max_dimension": 32}),
        ("WEBP", {"max_dimension": 32}),
    ],
)
async def test_native_oversize_image_fits_limit_and_reports_resampling(format, limits):
    source = Image.frombytes("RGB", (128, 64), random.Random(3).randbytes(128 * 64 * 3))
    stream = io.BytesIO()
    source.save(stream, format=format)
    media_type = f"image/{format.lower()}"
    types = frozenset({media_type})
    target = ImageTarget(types, **limits)
    converter = ImageConverter()
    original = stream.getvalue()
    unbounded = await converter.convert(original, media_type, ImageTarget(types))
    bounded = await converter.convert(original, media_type, target)
    assert bounded is await converter.convert(original, media_type, target)
    # Preparing during the initial decode and from cached validation metadata
    # must yield identical encoded bytes and conversion flags.
    assert bounded == await ImageConverter().convert(original, media_type, target)
    assert unbounded.data is original
    if "max_output_bytes" in limits:
        assert len(bounded.data) <= limits["max_output_bytes"]
    if "max_dimension" in limits:
        assert max(bounded.size) <= limits["max_dimension"]
    assert bounded.reencoded and bounded.size != bounded.original_size
    assert bounded.original_size == (128, 64)
    with Image.open(io.BytesIO(bounded.data)) as actual:
        actual.load()
        assert actual.size == bounded.size
        assert abs(actual.width - actual.height * 2) <= 1
    again = await converter.convert(original, media_type, ImageTarget(types))
    assert again.data is original


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "format,media_type,last_size,dimension_limit",
    [
        ("GIF", "image/gif", (12, 8), 11),
        ("TIFF", "image/tiff", (48, 8), 16),
        ("TIFF", "image/tiff", (8, 12), 11),
        ("PNG", "image/png", (12, 8), 11),
    ],
)
async def test_native_multiframe_is_preserved_but_never_flattened_to_fit(
    format, media_type, last_size, dimension_limit
):
    stream = io.BytesIO()
    Image.new("RGB", (12, 8), "red").save(
        stream,
        format=format,
        save_all=True,
        append_images=[Image.new("RGB", last_size, "blue")],
    )
    original = stream.getvalue()
    converter = ImageConverter()
    result = await converter.convert(original, media_type, ImageTarget(frozenset({media_type})))
    assert result.data is original
    if last_size == (8, 12):
        target = ImageTarget.for_chat(
            frozenset({media_type, "image/png"}), resolution=ImageResolution(12, 4, 6)
        )
        assert converter.prepare(original, media_type, target).data is original
    with pytest.raises(ImageConversionError) as failure:
        await converter.convert(
            original,
            media_type,
            ImageTarget(frozenset({media_type, "image/png"}), max_output_bytes=len(original) - 1),
        )
    assert failure.value.reason == "multiple_frames"
    with pytest.raises(ImageConversionError) as failure:
        await converter.convert(
            original,
            media_type,
            ImageTarget(frozenset({media_type, "image/png"}), max_dimension=dimension_limit),
        )
    assert failure.value.reason == "multiple_frames"


@pytest.mark.asyncio
async def test_impossible_byte_limit_remains_an_explicit_failure():
    with pytest.raises(ImageConversionError) as failure:
        await ImageConverter().convert(
            raster("PNG"), "image/png", ImageTarget(frozenset({"image/png"}), max_output_bytes=1)
        )
    assert failure.value.reason == "output_too_large"
    assert failure.value.max_bytes == 1


def test_encoder_dimension_limit_applies_without_a_byte_ceiling():
    stream = io.BytesIO()
    Image.new("RGB", (16384, 1), "blue").save(stream, "PNG")
    original = stream.getvalue()
    converter = ImageConverter()
    formats = frozenset({"image/webp"})

    prepared = converter.prepare(original, "image/png", ImageTarget(formats))
    assert prepared.size == (16383, 1)
    with Image.open(io.BytesIO(prepared.data)) as decoded:
        assert decoded.format == "WEBP" and decoded.size == prepared.size

    exact = ImageTarget.for_chat(formats, preserve_pixels=True)
    with pytest.raises(ImageConversionError) as failure:
        converter.prepare(original, "image/png", exact)
    assert failure.value.reason == "unsupported_target"


@pytest.mark.parametrize(
    "major,compatible,media_type",
    [
        (b"heic", b"mif1", "image/heic"),
        (b"mif1", b"heix", "image/heic"),
        (b"mif1", b"msf1", "image/heif"),
        (b"mif1", b"avif", "image/avif"),
        (b"isom", b"mp42", "video/mp4"),
    ],
)
def test_bmff_image_brands_precede_video_fallback(major, compatible, media_type):
    data = (20).to_bytes(4, "big") + b"ftyp" + major + bytes(4) + compatible
    assert sniff_media_type(data, "wrong.mp4") == media_type
    if media_type in {"image/heic", "image/heif"}:
        assert (
            canonical_extension_for_media_type(media_type)
            == f".{media_type.removeprefix('image/')}"
        )


@pytest.mark.asyncio
async def test_native_multiframe_pixel_budget_counts_every_frame(monkeypatch):
    data = raster("GIF", save_all=True, append_images=[Image.new("RGB", (12, 8), "red")])
    monkeypatch.setattr(image_module, "_PIXEL_LIMIT", 150)
    with pytest.raises(ImageConversionError) as failure:
        await ImageConverter().convert(data, "image/gif", ImageTarget(frozenset({"image/gif"})))
    assert failure.value.reason == "image_too_large"
    assert failure.value.pixels == 192


@pytest.mark.asyncio
async def test_full_resolution_jpeg_is_reported_before_resizing():
    # Gradients compress well as JPEG but poorly enough as PNG at this ceiling.
    source = Image.frombytes(
        "RGB", (128, 64), bytes((x * 7 + y * 3) % 256 for y in range(64) for x in range(128 * 3))
    )
    stream = io.BytesIO()
    source.save(stream, format="BMP")
    converter = ImageConverter()
    jpeg = await converter.convert(
        stream.getvalue(), "image/bmp", ImageTarget(frozenset({"image/jpeg"}))
    )
    prepared = await converter.convert(
        stream.getvalue(),
        "image/bmp",
        ImageTarget(frozenset({"image/jpeg"}), max_output_bytes=len(jpeg.data)),
    )
    assert prepared.size == prepared.original_size == (128, 64)
    assert prepared.lossy
    assert "fine details may be reduced" in prepared.note
