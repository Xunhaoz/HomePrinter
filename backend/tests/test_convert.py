import io
import struct

import numpy as np
import pymupdf
import pytest
from PIL import Image, ImageCms, JpegImagePlugin

from homeprinter import convert
from homeprinter.convert import (
    RasterLayout,
    UnsupportedFile,
    image_to_jpeg,
    media_size_mm,
    parse_page_ranges,
    write_pdf_as_pwg,
)
from homeprinter.pwg import HEADER_SIZE
from test_pwg import decode

DPI = 50  # A4 = 413x585 px, plenty to check layout


@pytest.fixture(scope="module")
def pdf() -> bytes:
    doc = pymupdf.open()
    for i, (w, h, rotation) in enumerate([(595, 842, 0), (842, 595, 0), (595, 842, 90)]):
        page = doc.new_page(width=w, height=h)
        page.draw_rect(page.rect + (20, 20, -20, -20), color=(0, 0, 0), width=4)
        page.insert_text((50, 90), f"PAGE {i + 1}", fontsize=36)
        page.set_rotation(rotation)
    return doc.tobytes()


def render(pdf: bytes, **layout) -> list[tuple[bytes, np.ndarray]]:
    out = io.BytesIO()
    count = write_pdf_as_pwg(
        pdf, [0, 1, 2], RasterLayout(media="iso_a4_210x297mm", dpi=DPI, color=False, margin_mm=3, **layout), out
    )
    data, pos, pages = out.getvalue(), 4, []
    assert data[:4] == b"RaS2"
    for _ in range(count):
        header = data[pos:pos + HEADER_SIZE]
        width, height = (int.from_bytes(header[o:o + 4], "big") for o in (372, 376))
        end = _page_end(data, pos + HEADER_SIZE, width, height)
        pages.append((header, decode(data[pos + HEADER_SIZE:end], width, height, 1)))
        pos = end
    assert pos == len(data)
    return pages


def _page_end(data: bytes, pos: int, width: int, height: int) -> int:
    y = 0
    while y < height:
        y += data[pos] + 1
        pos += 1
        x = 0
        while x < width:
            control = data[pos]
            n = control + 1 if control < 128 else 257 - control
            pos += 2 if control < 128 else 1 + n
            x += n
    return pos


def test_fit_keeps_every_page_inside_the_margins(pdf):
    margin_px = int(3 / 25.4 * DPI)
    for _, px in render(pdf):
        assert px.shape == (585, 413, 1)
        assert px.min() < 255, "page is blank"
        assert px[:margin_px].min() == 255 and px[-margin_px:].min() == 255
        assert px[:, :margin_px].min() == 255 and px[:, -margin_px:].min() == 255


def test_long_edge_duplex_rotates_backs_and_pads_copies(pdf):
    single = [px for _, px in render(pdf)]
    duplex = render(pdf, sides="two-sided-long-edge", sheet_back="rotated", copies=2)
    order = [0, 1, 2, None] * 2  # odd page count is padded with a blank back per copy
    assert len(duplex) == len(order)
    for i, ((header, px), source) in enumerate(zip(duplex, order)):
        assert header[272:276] == b"\0\0\0\1"  # Duplex
        if source is None:
            assert px.min() == 255
        elif i % 2:
            np.testing.assert_array_equal(px, single[source][::-1, ::-1])
            assert header[456:464] == b"\xff" * 8  # CrossFeed/FeedTransform = -1
        else:
            np.testing.assert_array_equal(px, single[source])


def test_short_edge_duplex_leaves_backs_alone_on_rotated_printers(pdf):
    single = [px for _, px in render(pdf)]
    tumble = render(pdf, sides="two-sided-short-edge", sheet_back="rotated")
    assert tumble[1][0][368:372] == b"\0\0\0\1"  # Tumble
    np.testing.assert_array_equal(tumble[1][1], single[1])


def test_media_size_mm():
    assert media_size_mm("iso_a4_210x297mm") == (210, 297)
    assert media_size_mm("na_index-4x6_4x6in") == pytest.approx((101.6, 152.4))
    with pytest.raises(UnsupportedFile):
        media_size_mm("custom_max_215.9x1200mm")
    with pytest.raises(UnsupportedFile):
        media_size_mm("bogus")


def test_parse_page_ranges():
    assert parse_page_ranges("1-3,5", 5) == [0, 1, 2, 4]
    assert parse_page_ranges(None, 2) == [0, 1]
    with pytest.raises(UnsupportedFile):
        parse_page_ranges("2-9", 3)


def _icc_tag_offsets(profile: bytes) -> dict[bytes, tuple[int, int]]:
    count = struct.unpack_from(">I", profile, 128)[0]
    tags: dict[bytes, tuple[int, int]] = {}
    for i in range(count):
        sig, offset, size = struct.unpack_from(">4sII", profile, 132 + i * 12)
        tags[sig] = (offset, size)
    return tags


def _swap_rb_icc() -> bytes:
    """Self-contained non-sRGB ICC profile (built-in sRGB with R and B primaries swapped)."""
    buf = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    tags = _icc_tag_offsets(bytes(buf))
    r_off, r_sz = tags[b"rXYZ"]
    b_off, b_sz = tags[b"bXYZ"]
    assert r_sz == b_sz == 20
    buf[r_off:r_off + 20], buf[b_off:b_off + 20] = bytes(buf[b_off:b_off + 20]), bytes(buf[r_off:r_off + 20])
    buf[84:100] = b"\x00" * 16
    return bytes(buf)


def _display_p3_icc() -> bytes:
    """Self-contained Display P3 ICC profile (built-in sRGB TRC + D50-adapted P3 XYZ primaries)."""
    buf = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    tags = _icc_tag_offsets(bytes(buf))
    primaries = {
        b"rXYZ": (0.51512, 0.24120, -0.00105),
        b"gXYZ": (0.29198, 0.69225, 0.04189),
        b"bXYZ": (0.15710, 0.06657, 0.78407),
    }
    for sig, xyz in primaries.items():
        off, _ = tags[sig]
        fixed = [round(v * 65536) for v in xyz]
        struct.pack_into(">4s4siii", buf, off, b"XYZ ", b"\x00\x00\x00\x00", *fixed)
    buf[84:100] = b"\x00" * 16
    return bytes(buf)


def _save(img: Image.Image, fmt: str, **kwargs) -> bytes:
    buf = io.BytesIO()
    img.save(buf, fmt, **kwargs)
    return buf.getvalue()


def _open_jpeg(data: bytes) -> Image.Image:
    im = Image.open(io.BytesIO(data))
    im.load()
    assert im.format == "JPEG"
    return im


def test_icc_non_srgb_converted_to_srgb():
    # Channel-swapped ICC: red (220, 40, 20) becomes blue (~20, ~40, ~220).
    swapped_png = _save(Image.new("RGB", (32, 32), (220, 40, 20)), "PNG", icc_profile=_swap_rb_icc())
    out = _open_jpeg(image_to_jpeg(swapped_png))
    r, g, b = out.getpixel((16, 16))
    assert r < 35 and 30 <= g <= 50 and b > 205

    # Display P3 ICC: warm orange (200, 100, 50) widens to sRGB (~215, ~93, ~31).
    p3_jpg = _save(Image.new("RGB", (32, 32), (200, 100, 50)), "JPEG", quality=98, subsampling=0, icc_profile=_display_p3_icc())
    out_p3_bytes = image_to_jpeg(p3_jpg)
    assert out_p3_bytes != p3_jpg  # must not pass through non-sRGB JPEG
    pr, pg, pb = _open_jpeg(out_p3_bytes).getpixel((16, 16))
    assert abs(pr - 215) <= 4 and abs(pg - 93) <= 4 and abs(pb - 31) <= 4

    # Corrupt ICC profile falls back cleanly instead of crashing.
    bad_icc_png = _save(Image.new("RGB", (16, 16), (120, 130, 140)), "PNG", icc_profile=b"not-a-valid-icc")
    br, bg, bb = _open_jpeg(image_to_jpeg(bad_icc_png)).getpixel((8, 8))
    assert abs(br - 120) <= 3 and abs(bg - 130) <= 3 and abs(bb - 140) <= 3


def test_heif_nclx_display_p3_converted_to_srgb():
    heif_bytes = _save(
        Image.new("RGB", (32, 32), (200, 100, 50)),
        "HEIF",
        quality=95,
        nclx_profile={
            "color_primaries": 12,
            "transfer_characteristics": 13,
            "matrix_coefficients": 6,
            "full_range_flag": True,
        },
    )
    r, g, b = _open_jpeg(image_to_jpeg(heif_bytes)).getpixel((16, 16))
    assert abs(r - 215) <= 5 and abs(g - 93) <= 5 and abs(b - 31) <= 5


def test_jpeg_subsampling_444_dpi_and_baseline():
    png_bytes = _save(Image.new("RGB", (32, 32), (180, 60, 40)), "PNG", dpi=(300, 300))
    out = _open_jpeg(image_to_jpeg(png_bytes))
    assert JpegImagePlugin.get_sampling(out) == 0  # 4:4:4
    assert not out.info.get("progressive")
    assert out.info.get("dpi") == (300, 300)


def test_jpeg_passthrough_and_exif_transpose():
    # Untagged baseline sRGB JPEG passes through untouched.
    baseline = _save(Image.new("RGB", (32, 24), (80, 140, 200)), "JPEG", quality=90)
    assert image_to_jpeg(baseline) == baseline

    # Standard sRGB-ICC baseline JPEG also passes through untouched.
    srgb_icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    srgb_tagged = _save(Image.new("RGB", (32, 24), (80, 140, 200)), "JPEG", quality=90, icc_profile=srgb_icc)
    assert image_to_jpeg(srgb_tagged) == srgb_tagged

    # Progressive JPEG is NOT passed through; it is re-encoded as baseline 4:4:4.
    progressive = _save(Image.new("RGB", (32, 24), (80, 140, 200)), "JPEG", quality=90, progressive=True, dpi=(600, 600))
    out_prog_bytes = image_to_jpeg(progressive)
    assert out_prog_bytes != progressive
    out_prog = _open_jpeg(out_prog_bytes)
    assert not out_prog.info.get("progressive")
    assert JpegImagePlugin.get_sampling(out_prog) == 0
    assert out_prog.info.get("dpi") == (600, 600)

    # EXIF Orientation=6 (rotate 90 CW) transposes (32, 16) -> (16, 32).
    rot_img = Image.new("RGB", (32, 16), (40, 160, 80))
    exif = rot_img.getexif()
    exif[0x0112] = 6
    rotated = _save(rot_img, "JPEG", quality=90, exif=exif.tobytes())
    out_rot_bytes = image_to_jpeg(rotated)
    assert out_rot_bytes != rotated
    out_rot = _open_jpeg(out_rot_bytes)
    assert out_rot.size == (16, 32)
    assert out_rot.getexif().get(0x0112) in (None, 1)


def test_16bit_grayscale_not_clamped_to_white():
    # Four 32x32 vertical bands: 0, 16384 (~64), 32768 (~128), 65535 (~255).
    band_values = [0, 16384, 32768, 65535]
    arr = np.concatenate([np.full((32, 32), v, dtype=np.uint16) for v in band_values], axis=1)
    png16 = _save(Image.fromarray(arr), "PNG")
    out = _open_jpeg(image_to_jpeg(png16))
    for i, expected in enumerate([0, 64, 128, 255]):
        r, g, b = out.getpixel((i * 32 + 16, 16))
        assert abs(r - expected) <= 4 and abs(g - expected) <= 4 and abs(b - expected) <= 4


def test_transparency_modes_composited_on_white():
    # RGBA with non-sRGB ICC: transparent half -> white, opaque half -> ICC-converted color.
    rgba = Image.new("RGBA", (64, 32), (0, 0, 0, 0))
    rgba.paste((220, 40, 20, 255), (32, 0, 64, 32))
    out_rgba = _open_jpeg(image_to_jpeg(_save(rgba, "PNG", icc_profile=_swap_rb_icc())))
    assert min(out_rgba.getpixel((16, 16))) >= 250
    r, g, b = out_rgba.getpixel((48, 16))
    assert r < 35 and b > 205

    # PA (palette + alpha)
    pa = Image.new("RGBA", (64, 32), (0, 0, 0, 0))
    pa.paste((30, 180, 60, 255), (32, 0, 64, 32))
    pa = pa.convert("PA")
    out_pa = _open_jpeg(image_to_jpeg(_save(pa, "TIFF")))
    assert min(out_pa.getpixel((16, 16))) >= 250
    pr, pg, pb = out_pa.getpixel((48, 16))
    assert pg > 165 and pr < 45 and pb < 75

    # RGB PNG with tRNS chunk
    rgb_trns = Image.new("RGB", (64, 32), (10, 20, 30))
    rgb_trns.paste((200, 40, 40), (32, 0, 64, 32))
    out_trns = _open_jpeg(image_to_jpeg(_save(rgb_trns, "PNG", transparency=(10, 20, 30))))
    assert min(out_trns.getpixel((16, 16))) >= 250
    tr, tg, tb = out_trns.getpixel((48, 16))
    assert tr > 185 and tg < 55 and tb < 55


def test_cmyk_and_low_quality_and_oversized_downscale(monkeypatch):
    # CMYK converts cleanly to RGB JPEG without error.
    cmyk_tiff = _save(Image.new("CMYK", (32, 32), (0, 255, 255, 0)), "TIFF")
    cr, cg, cb = _open_jpeg(image_to_jpeg(cmyk_tiff)).getpixel((16, 16))
    assert cr > 230 and cg < 20 and cb < 20

    # quality <= 40 must not fail on an empty range.
    small_png = _save(Image.new("RGB", (32, 32), (100, 120, 140)), "PNG")
    assert _open_jpeg(image_to_jpeg(small_png, quality=40)).size == (32, 32)
    assert _open_jpeg(image_to_jpeg(small_png, quality=30)).size == (32, 32)

    # Oversized output downscales to OVERSIZED_JPEG_PIXELS via LANCZOS before stepping quality down.
    rng = np.random.default_rng(42)
    noisy = _save(Image.fromarray(rng.integers(0, 256, (256, 256, 3), dtype=np.uint8)), "PNG")
    monkeypatch.setattr(convert, "OVERSIZED_JPEG_PIXELS", 64)
    monkeypatch.setattr(convert, "MAX_JPEG_BYTES", 20_000)
    out_small = _open_jpeg(image_to_jpeg(noisy, quality=95))
    assert max(out_small.size) <= 64


def test_decompression_bomb_and_invalid_image(monkeypatch):
    png = _save(Image.new("RGB", (20, 20), (10, 20, 30)), "PNG")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10)
    with pytest.raises(UnsupportedFile, match="image is too large to process"):
        image_to_jpeg(png)

    with pytest.raises(UnsupportedFile, match="not a readable image or PDF"):
        image_to_jpeg(b"not an image")
