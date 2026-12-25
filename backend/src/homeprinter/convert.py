"""Turn uploaded files into documents the printer accepts.

Photos become a single JPEG. PDFs become one multi-page PWG raster stream,
laid out on the target paper, which is what makes duplex possible.
"""

import io
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import BinaryIO

import numpy as np
import pymupdf
from PIL import Image, ImageCms, ImageOps
from pillow_heif import register_heif_opener

from . import pwg

register_heif_opener()

# Printer limits (jpeg-x/y-dimension-supported, jpeg-k-octets-supported).
MAX_JPEG_PIXELS = 15000
MAX_JPEG_BYTES = 16384 * 1024
OVERSIZED_JPEG_PIXELS = 7200
MM_PER_INCH = 25.4
_EXIF_ORIENTATION = 0x0112
_DISPLAY_P3_PRIMARIES = 12
_SRGB_PROFILE = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
_ICC_FLAGS = ImageCms.Flags.BLACKPOINTCOMPENSATION
_ICC_PROBE_PIXELS = [
    (200, 100, 50),
    (50, 200, 100),
    (100, 50, 200),
    (128, 128, 128),
    (240, 20, 20),
    (20, 240, 20),
]
_ICC_PROBE = Image.new("RGB", (len(_ICC_PROBE_PIXELS), 1))
_ICC_PROBE.putdata(_ICC_PROBE_PIXELS)
_ICC_PROBE_ARR = np.asarray(_ICC_PROBE, dtype=np.int16)

# Linear Display P3 -> Linear sRGB (D65, IEC 61966-2-1 / CSS Color 4).
_P3_TO_SRGB_MATRIX = np.array(
    [
        [1.2249401, -0.2249402, 0.0],
        [-0.0420569, 1.0420571, 0.0],
        [-0.0196376, -0.0786361, 1.0982736],
    ],
    dtype=np.float32,
)


def _make_srgb_to_linear_lut() -> np.ndarray:
    x = np.arange(256, dtype=np.float32) / 255.0
    return np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4).astype(np.float32)


_SRGB_TO_LINEAR_LUT = _make_srgb_to_linear_lut()


class UnsupportedFile(ValueError):
    pass


def is_pdf(data: bytes) -> bool:
    return data[:5] == b"%PDF-"


def _exif_orientation(img: Image.Image) -> int | None:
    try:
        return img.getexif().get(_EXIF_ORIENTATION)
    except Exception:
        return None


def _is_srgb_profile(profile: ImageCms.ImageCmsProfile) -> bool:
    try:
        if profile.profile.xcolor_space.strip() != "RGB":
            return False
        transformed = ImageCms.profileToProfile(
            _ICC_PROBE,
            profile,
            _SRGB_PROFILE,
            renderingIntent=ImageCms.Intent.PERCEPTUAL,
            flags=_ICC_FLAGS,
        )
    except (ImageCms.PyCMSError, OSError):
        return False
    return int(np.abs(np.asarray(transformed, dtype=np.int16) - _ICC_PROBE_ARR).max()) <= 1


def _can_passthrough_jpeg(img: Image.Image, data: bytes, icc: bytes | None) -> bool:
    if (
        img.format != "JPEG"
        or img.info.get("progressive")
        or img.mode != "RGB"
        or _exif_orientation(img) not in (None, 1)
        or max(img.size) > MAX_JPEG_PIXELS
        or len(data) > MAX_JPEG_BYTES
    ):
        return False
    if icc is None:
        return True
    try:
        return _is_srgb_profile(ImageCms.ImageCmsProfile(io.BytesIO(icc)))
    except (ImageCms.PyCMSError, OSError):
        return False


def _normalize_high_bit_gray(img: Image.Image) -> Image.Image:
    if img.mode.startswith("I;16"):
        arr = np.asarray(img)
        return Image.fromarray((arr >> 8).astype(np.uint8), mode="L")
    if img.mode == "I":
        arr = np.asarray(img)
        if not arr.size:
            return Image.new("L", img.size)
        lo, hi = int(arr.min()), int(arr.max())
        if lo >= 0 and hi <= 255:
            scaled = arr.astype(np.uint8)
        elif lo >= 0 and hi <= 65535:
            scaled = (arr >> 8).astype(np.uint8)
        elif hi > 0:
            scaled = np.rint(np.clip(arr.astype(np.float32), 0.0, None) * (255.0 / hi)).astype(np.uint8)
        else:
            scaled = np.zeros(arr.shape, dtype=np.uint8)
        return Image.fromarray(scaled, mode="L")
    return img


def _p3_to_srgb(img: Image.Image) -> Image.Image:
    arr = np.asarray(img, dtype=np.uint8)
    out = np.empty_like(arr)
    # Process in stripes so 48 MP photos don't allocate huge float32 temporaries.
    for y in range(0, arr.shape[0], 512):
        lin = _SRGB_TO_LINEAR_LUT[arr[y:y + 512]]
        srgb_lin = np.clip(lin @ _P3_TO_SRGB_MATRIX.T, 0.0, 1.0)
        srgb = np.where(
            srgb_lin <= 0.0031308,
            srgb_lin * 12.92,
            1.055 * np.power(srgb_lin, 1.0 / 2.4) - 0.055,
        )
        out[y:y + 512] = np.rint(srgb * 255.0).astype(np.uint8)
    return Image.fromarray(out, mode="RGB")


def _to_srgb(img: Image.Image, icc: bytes | None, nclx: object) -> Image.Image:
    if icc:
        try:
            src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            cs = src.profile.xcolor_space.strip()
            if (cs, img.mode) in {("RGB", "RGB"), ("CMYK", "CMYK"), ("GRAY", "L")}:
                if cs == "RGB" and _is_srgb_profile(src):
                    return img
                return ImageCms.profileToProfile(
                    img,
                    src,
                    _SRGB_PROFILE,
                    outputMode="RGB",
                    renderingIntent=ImageCms.Intent.PERCEPTUAL,
                    flags=_ICC_FLAGS,
                )
        except (ImageCms.PyCMSError, OSError):
            pass
        return img if img.mode == "RGB" else img.convert("RGB")

    if isinstance(nclx, dict) and nclx.get("color_primaries") == _DISPLAY_P3_PRIMARIES:
        rgb = img if img.mode == "RGB" else img.convert("RGB")
        return _p3_to_srgb(rgb)

    return img if img.mode == "RGB" else img.convert("RGB")


def _valid_dpi(dpi: object) -> tuple[int, int] | None:
    if not isinstance(dpi, tuple) or len(dpi) != 2:
        return None
    try:
        x, y = float(dpi[0]), float(dpi[1])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    rx, ry = round(x), round(y)
    return (rx, ry) if 1 <= rx <= 65535 and 1 <= ry <= 65535 else None


def _encode_jpeg(img: Image.Image, quality: int, dpi: object = None) -> bytes:
    if max(img.size) > MAX_JPEG_PIXELS:
        img.thumbnail((MAX_JPEG_PIXELS, MAX_JPEG_PIXELS), Image.Resampling.LANCZOS)
    if img.mode != "RGB":
        img = img.convert("RGB")
    save_kwargs: dict[str, object] = {"subsampling": 0}
    if valid_dpi := _valid_dpi(dpi):
        save_kwargs["dpi"] = valid_dpi

    def encode(im: Image.Image, q: int) -> bytes:
        buf = io.BytesIO()
        try:
            im.save(buf, "JPEG", quality=q, optimize=True, **save_kwargs)
        except OSError:
            # Pillow's optimize=True guesses bufsize = 2*W*H, which 4:4:4 Q95 can exceed on high-noise images.
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=q, optimize=False, **save_kwargs)
        return buf.getvalue()

    q0 = max(1, min(100, quality))
    out = encode(img, q0)
    if len(out) <= MAX_JPEG_BYTES:
        return out

    # Downscale oversized photos before degrading JPEG quality.
    if max(img.size) > OVERSIZED_JPEG_PIXELS:
        img.thumbnail((OVERSIZED_JPEG_PIXELS, OVERSIZED_JPEG_PIXELS), Image.Resampling.LANCZOS)
        out = encode(img, q0)
        if len(out) <= MAX_JPEG_BYTES:
            return out

    # Step quality down until the printer's size limit is met.
    for q in range(q0 - 10, 39, -10):
        out = encode(img, q)
        if len(out) <= MAX_JPEG_BYTES:
            return out
    raise UnsupportedFile("image is too large to fit the printer's JPEG size limit")


def image_to_jpeg(data: bytes, quality: int = 95) -> bytes:
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Image.DecompressionBombError as exc:
        raise UnsupportedFile("image is too large to process") from exc
    except Exception as exc:
        raise UnsupportedFile("not a readable image or PDF") from exc

    icc = img.info.get("icc_profile")
    nclx = img.info.get("nclx_profile")
    dpi = img.info.get("dpi")

    if _can_passthrough_jpeg(img, data, icc):
        return data

    # Phones store rotation in EXIF; the printer would ignore it.
    img = ImageOps.exif_transpose(img)
    img = _normalize_high_bit_gray(img)
    if img.mode in ("RGBA", "LA", "PA", "RGBa", "P") or img.has_transparency_data:
        rgba = img.convert("RGBA")
        rgb = _to_srgb(rgba.convert("RGB"), icc, nclx)
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgb, mask=rgba.getchannel("A"))
        img = background
    else:
        img = _to_srgb(img, icc, nclx)
    return _encode_jpeg(img, quality, dpi=dpi)


def pdf_page_count(data: bytes) -> int:
    try:
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            if doc.needs_pass:
                raise UnsupportedFile("password-protected PDFs are not supported")
            return doc.page_count
    except UnsupportedFile:
        raise
    except Exception as exc:
        raise UnsupportedFile("not a readable PDF") from exc


def parse_page_ranges(spec: str | None, page_count: int) -> list[int]:
    """'1-3,5' -> [0, 1, 2, 4]. Empty means every page."""
    if not spec or not spec.strip():
        return list(range(page_count))
    pages: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        try:
            if "-" in part:
                start, end = (int(x) for x in part.split("-", 1))
            else:
                start = end = int(part)
        except ValueError as exc:
            raise UnsupportedFile(f"bad page range: {part!r}") from exc
        if not 1 <= start <= end <= page_count:
            raise UnsupportedFile(f"page range {part!r} is outside 1-{page_count}")
        pages.extend(range(start - 1, end))
    return pages


_MEDIA_SIZE = re.compile(r"_(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)(mm|in)$")


def media_size_mm(media: str) -> tuple[float, float]:
    """Size from a self-describing PWG media name, e.g. iso_a4_210x297mm."""
    match = _MEDIA_SIZE.search(media)
    if not match or media.startswith("custom_"):
        raise UnsupportedFile(f"unknown paper size {media!r}")
    scale = MM_PER_INCH if match[3] == "in" else 1.0
    return float(match[1]) * scale, float(match[2]) * scale


@dataclass
class RasterLayout:
    media: str
    dpi: int
    color: bool
    margin_mm: float  # unprintable border; "fit" keeps content inside it
    scaling: str = "fit"  # fit, fill or none (auto/auto-fit behave like fit)
    sides: str = "one-sided"
    sheet_back: str = "normal"  # pwg-raster-document-sheet-back
    copies: int = 1
    print_quality: int = 0


def _back_side_transform(sheet_back: str, tumble: bool) -> tuple[int, int]:
    """(cross-feed, feed) flips the printer expects on back sides, per PWG 5102.4."""
    if sheet_back == "flipped":
        return (-1, 1) if tumble else (1, -1)
    if sheet_back == "rotated":
        return (1, 1) if tumble else (-1, -1)
    if sheet_back == "manual-tumble":
        return (-1, -1) if tumble else (1, 1)
    return 1, 1


def _target_rect(page: pymupdf.Page, sheet: pymupdf.Rect, layout: RasterLayout, rotate: bool) -> pymupdf.Rect:
    """Where the source page goes on the sheet, in points."""
    width, height = page.rect.width, page.rect.height
    if rotate:
        width, height = height, width
    if layout.scaling == "none":
        scale = 1.0
    elif layout.scaling == "fill":
        scale = max(sheet.width / width, sheet.height / height)
    else:
        margin = layout.margin_mm / MM_PER_INCH * 72
        scale = min((sheet.width - 2 * margin) / width, (sheet.height - 2 * margin) / height)
    w, h = width * scale, height * scale
    x, y = (sheet.width - w) / 2, (sheet.height - h) / 2
    return pymupdf.Rect(x, y, x + w, y + h)


def write_pdf_as_pwg(
    data: bytes,
    pages: list[int],
    layout: RasterLayout,
    out: BinaryIO,
    on_page: Callable[[int], None] = lambda _: None,
) -> int:
    """Render the selected 0-based pages to a PWG raster stream. Returns the page count written.

    on_page(i) is called before each page; raising from it aborts the render.
    """
    width_mm, height_mm = media_size_mm(layout.media)
    width_pt, height_pt = width_mm / MM_PER_INCH * 72, height_mm / MM_PER_INCH * 72
    width_px = round(width_mm / MM_PER_INCH * layout.dpi)
    height_px = round(height_mm / MM_PER_INCH * layout.dpi)
    channels = 3 if layout.color else 1
    colorspace = pymupdf.csRGB if layout.color else pymupdf.csGRAY
    duplex = layout.sides != "one-sided"
    tumble = layout.sides == "two-sided-short-edge"
    back_transform = _back_side_transform(layout.sheet_back, tumble)

    # With duplex, pad odd-length copies with a blank page so each copy starts on a new sheet.
    one_copy: list[int | None] = list(pages)
    if duplex and len(one_copy) % 2:
        one_copy.append(None)
    sequence = one_copy * layout.copies

    with pymupdf.open(stream=data, filetype="pdf") as src, pymupdf.open() as sheet_doc:
        src.bake()  # form fields and annotations into page content, or show_pdf_page drops them
        for index in set(pages):
            # show_pdf_page lays out the unrotated page; bake /Rotate in so page.rect matches what's shown.
            if src[index].rotation:
                src[index].remove_rotation()
        out.write(pwg.SYNC_WORD)

        for i, page_index in enumerate(sequence):
            on_page(i)
            pixels = np.full((height_px, width_px, channels), 255, np.uint8)
            if page_index is not None:
                page = src[page_index]
                sheet = sheet_doc.new_page(width=width_pt, height=height_pt)
                # Turn landscape pages onto portrait paper (and vice versa).
                rotate = (page.rect.width > page.rect.height) != (width_pt > height_pt)
                sheet.show_pdf_page(_target_rect(page, sheet.rect, layout, rotate), src, page_index,
                                    rotate=90 if rotate else 0)
                pix = sheet.get_pixmap(
                    matrix=pymupdf.Matrix(width_px / width_pt, height_px / height_pt),
                    colorspace=colorspace, alpha=False,
                )
                sheet_doc.delete_page(0)
                rendered = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, channels)
                h, w = min(height_px, pix.height), min(width_px, pix.width)
                pixels[:h, :w] = rendered[:h, :w]

            cross_feed, feed = back_transform if duplex and i % 2 else (1, 1)
            if cross_feed == -1:
                pixels = pixels[:, ::-1]
            if feed == -1:
                pixels = pixels[::-1]

            header = pwg.PageHeader(
                width=width_px, height=height_px, dpi=layout.dpi, channels=channels,
                page_size_points=(round(width_pt), round(height_pt)), page_size_name=layout.media,
                total_pages=len(sequence), duplex=duplex, tumble=tumble,
                cross_feed_transform=cross_feed, feed_transform=feed, print_quality=layout.print_quality,
            )
            for chunk in pwg.encode_page(header, pixels):
                out.write(chunk)

    return len(sequence)
