"""Tests for IPP wire serialization, capability/status parsing, error handling, and job defaults."""

import asyncio
import io
import struct
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from pyipp.const import DEFAULT_CHARSET, DEFAULT_CHARSET_LANGUAGE
from pyipp.enums import IppOperation, IppPrintQuality, IppTag
from pyipp.parser import parse as parse_ipp

from homeprinter import convert
from homeprinter.app import print_form
from homeprinter.config import Settings
from homeprinter.jobs import build_job
from homeprinter.printer import (
    PrinterClient,
    PrinterError,
    PrintOptions,
    _check_response,
    _encode_ipp_request,
)


def run(coro):
    return asyncio.run(coro)


def _sample_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), (200, 100, 50)).save(buf, "PNG")
    return buf.getvalue()


def _sample_pdf_bytes() -> bytes:
    import pymupdf

    with pymupdf.open() as doc:
        doc.new_page(width=200, height=200)
        return doc.tobytes()


def _op_attrs(fmt: str = "image/jpeg") -> dict[str, object]:
    return {
        "attributes-charset": DEFAULT_CHARSET,
        "attributes-natural-language": DEFAULT_CHARSET_LANGUAGE,
        "printer-uri": "ipps://192.168.0.126:631/ipp/print",
        "requesting-user-name": "homeprinter",
        "job-name": "photo.jpg",
        "ipp-attribute-fidelity": True,
        "document-format": fmt,
    }


def test_media_col_wire_serialization_parses_cleanly_and_omits_bare_media():
    opts = PrintOptions(
        copies=2,
        media="na_index-4x6_4x6in",
        media_type="photographic-glossy",
        media_source="rear",
        color_mode="color",
        quality="high",
        scaling="fill",
    )
    raw = _encode_ipp_request(IppOperation.PRINT_JOB, _op_attrs(), opts.job_attributes(), request_id=4242)
    parsed = parse_ipp(raw)

    assert parsed["version"] == (2, 0)
    assert parsed["request-id"] == 4242
    assert parsed["operation-attributes"]["document-format"] == "image/jpeg"
    assert parsed["operation-attributes"]["ipp-attribute-fidelity"] is True

    job_attrs = parsed["jobs"][0]
    assert "media" not in job_attrs
    assert job_attrs["media-col"] == {
        "media-size": {"x-dimension": 10160, "y-dimension": 15240},
        "media-type": "photographic-glossy",
        "media-source": "rear",
    }
    assert job_attrs["copies"] == 2
    assert job_attrs["print-color-mode"] == "color"
    assert job_attrs["print-quality"] == IppPrintQuality.HIGH
    assert job_attrs["print-scaling"] == "fill"


def test_media_col_without_media_size_and_a4_dimensions():
    a4_opts = PrintOptions(media="iso_a4_210x297mm", media_type="photographic-matte")
    parsed_a4 = parse_ipp(_encode_ipp_request(IppOperation.VALIDATE_JOB, _op_attrs(), a4_opts.job_attributes(), 101))
    assert parsed_a4["jobs"][0]["media-col"] == {
        "media-size": {"x-dimension": 21000, "y-dimension": 29700},
        "media-type": "photographic-matte",
    }
    assert "media" not in parsed_a4["jobs"][0]

    type_only = PrintOptions(media=None, media_type="photographic-glossy")
    parsed_only = parse_ipp(_encode_ipp_request(IppOperation.VALIDATE_JOB, _op_attrs(), type_only.job_attributes(), 102))
    assert parsed_only["jobs"][0]["media-col"] == {"media-type": "photographic-glossy"}
    assert "media" not in parsed_only["jobs"][0]


def test_media_source_auto_does_not_trigger_media_col_or_emit_auto():
    bare = PrintOptions(media="iso_a4_210x297mm", media_source="auto")
    assert not bare.uses_media_col()
    parsed_bare = parse_ipp(_encode_ipp_request(IppOperation.PRINT_JOB, _op_attrs(), bare.job_attributes(), 201))
    assert parsed_bare["jobs"][0]["media"] == "iso_a4_210x297mm"
    assert "media-col" not in parsed_bare["jobs"][0]

    with_type = PrintOptions(media="iso_a4_210x297mm", media_type="stationery", media_source="auto")
    assert with_type.uses_media_col()
    parsed_type = parse_ipp(_encode_ipp_request(IppOperation.PRINT_JOB, _op_attrs(), with_type.job_attributes(), 202))
    assert "media" not in parsed_type["jobs"][0]
    assert parsed_type["jobs"][0]["media-col"] == {
        "media-size": {"x-dimension": 21000, "y-dimension": 29700},
        "media-type": "stationery",
    }


def _build_error_response(status_code: int, unsupported: list[tuple[IppTag, str, bytes]]) -> bytes:
    buf = bytearray(struct.pack(">bbhi", 2, 0, status_code, 999))
    buf.append(IppTag.OPERATION.value)
    for tag, name, val in (
        (IppTag.CHARSET, "attributes-charset", b"utf-8"),
        (IppTag.LANGUAGE, "attributes-natural-language", b"en"),
    ):
        nb = name.encode()
        buf += struct.pack(">bH", tag.value, len(nb)) + nb + struct.pack(">H", len(val)) + val
    if unsupported:
        buf.append(IppTag.UNSUPPORTED_GROUP.value)
        for tag, name, val in unsupported:
            nb = name.encode()
            buf += struct.pack(">bH", tag.value, len(nb)) + nb + struct.pack(">H", len(val)) + val
    buf.append(IppTag.END.value)
    return bytes(buf)


@pytest.mark.parametrize(
    ("status_code", "attrs", "expected_substrings"),
    [
        (
            0x040B,
            [(IppTag.KEYWORD, "print-content-optimize", b"photo")],
            ["printer does not support", "print-content-optimize=photo"],
        ),
        (
            0x040E,
            [
                (IppTag.KEYWORD, "sides", b"two-sided-long-edge"),
                (IppTag.ENUM, "print-quality", struct.pack(">i", 5)),
            ],
            ["printer does not support", "sides=two-sided-long-edge", "print-quality=5"],
        ),
        (
            0x040E,
            [(IppTag.UNSUPPORTED_VALUE, "media-col", b"")],
            ["printer does not support", "media-col"],
        ),
    ],
)
def test_check_response_surfaces_unsupported_attributes_before_status_error(
    status_code: int,
    attrs: list[tuple[IppTag, str, bytes]],
    expected_substrings: list[str],
):
    parsed = parse_ipp(_build_error_response(status_code, attrs))
    with pytest.raises(PrinterError) as exc_info:
        _check_response(parsed)
    msg = str(exc_info.value)
    for sub in expected_substrings:
        assert sub in msg
    assert exc_info.value.status_code == status_code
    assert exc_info.value.retryable is False


def test_print_form_normalizes_media_type_and_source():
    defaults = print_form()
    assert defaults["media_type"] is None
    assert defaults["media_source"] is None
    assert defaults["quality"] is None
    assert defaults["color_mode"] is None

    populated = print_form(media_type=" photographic-glossy ", media_source=" rear ")
    assert populated["media_type"] == "photographic-glossy"
    assert populated["media_source"] == "rear"

    blank = print_form(media_type="   ", media_source="")
    assert blank["media_type"] is None
    assert blank["media_source"] is None


def test_build_job_photo_defaults_and_explicit_overrides():
    png = _sample_png_bytes()

    default_job = run(build_job(png, "photo.png", {}, jpeg_quality=95))
    assert default_job.kind == "image"
    assert default_job.options.quality == "high"
    assert default_job.options.color_mode == "color"
    assert default_job.options.media_type is None
    assert default_job.options.media_source is None

    explicit_job = run(
        build_job(
            png,
            "photo.png",
            {
                "media": "na_index-4x6_4x6in",
                "media_type": "photographic-glossy",
                "media_source": "rear",
                "quality": "normal",
                "color_mode": "monochrome",
                "scaling": "fill",
            },
            jpeg_quality=95,
        )
    )
    assert explicit_job.options.quality == "normal"
    assert explicit_job.options.color_mode == "monochrome"
    assert explicit_job.options.media_type == "photographic-glossy"
    assert explicit_job.options.media_source == "rear"
    d = explicit_job.to_dict()
    assert d["media"] == "na_index-4x6_4x6in"
    assert d["media_type"] == "photographic-glossy"
    assert d["media_source"] == "rear"
    assert d["quality"] == "normal"
    assert d["color_mode"] == "monochrome"

    auto_color_job = run(build_job(png, "photo.png", {"color_mode": "auto"}, jpeg_quality=95))
    assert auto_color_job.options.color_mode == "auto"

    with pytest.raises(convert.UnsupportedFile, match="unknown paper size"):
        run(build_job(png, "photo.png", {"media": "bogus_size", "media_type": "photographic-glossy"}, jpeg_quality=95))

    pdf_job = run(build_job(_sample_pdf_bytes(), "doc.pdf", {}, jpeg_quality=95))
    assert pdf_job.kind == "pdf"
    assert pdf_job.options.quality is None
    assert pdf_job.options.color_mode is None


def test_capabilities_and_status_handle_scalar_and_list_ipp_responses():
    client = PrinterClient(Settings())

    # Scalar responses (e.g. single media, single quality, single tray/marker, single media-col-ready dict)
    client._execute = AsyncMock(return_value={
        "printers": [{
            "printer-make-and-model": "EPSON L6490 Series",
            "printer-state": 3,
            "printer-state-reasons": "none",
            "printer-state-message": "",
            "media-ready": "iso_a4_210x297mm",
            "media-col-ready": {"media-type": "stationery", "media-source": "main"},
            "marker-names": "Black ink",
            "marker-levels": 44,
            "marker-colors": "#000000",
        }],
    })
    st_scalar = run(client.status())
    assert st_scalar["media_ready"] == "iso_a4_210x297mm"
    assert st_scalar["media_type_ready"] == "stationery"
    assert st_scalar["media_source_ready"] == "main"
    assert st_scalar["state_reasons"] == ["none"]
    assert st_scalar["ink"] == [{"name": "Black ink", "level": 44, "color": "#000000"}]

    # List media-col-ready response
    client._execute = AsyncMock(return_value={
        "printers": [{
            "printer-make-and-model": "EPSON L6490 Series",
            "printer-state": 3,
            "media-col-ready": [
                {"media-type": "photographic-glossy", "media-source": "rear"},
                {"media-type": "stationery", "media-source": "main"},
            ],
        }],
    })
    st_list = run(client.status())
    assert st_list["media_type_ready"] == "photographic-glossy"
    assert st_list["media_source_ready"] == "rear"

    # Scalar capabilities response
    client._execute = AsyncMock(return_value={
        "printers": [{
            "media-supported": "iso_a4_210x297mm",
            "media-default": "iso_a4_210x297mm",
            "media-type-supported": "stationery",
            "media-source-supported": "main",
            "print-color-mode-supported": "color",
            "print-quality-supported": 5,
            "print-scaling-supported": "fit",
            "sides-supported": "one-sided",
        }],
    })
    caps_scalar = run(client.capabilities())
    assert caps_scalar == {
        "media": ["iso_a4_210x297mm"],
        "media_default": "iso_a4_210x297mm",
        "media_types": ["stationery"],
        "media_sources": ["main"],
        "color_modes": ["color"],
        "qualities": ["high"],
        "scaling": ["fit"],
        "sides_pdf": ["one-sided"],
    }

    # List capabilities response
    client._execute = AsyncMock(return_value={
        "printers": [{
            "media-supported": ["iso_a4_210x297mm", "na_index-4x6_4x6in"],
            "media-default": "iso_a4_210x297mm",
            "media-type-supported": ["stationery", "photographic-glossy"],
            "media-source-supported": ["auto", "main", "rear"],
            "print-color-mode-supported": ["auto", "color", "monochrome"],
            "print-quality-supported": [4, 5],
            "print-scaling-supported": ["fit", "fill"],
            "sides-supported": ["one-sided", "two-sided-long-edge"],
        }],
    })
    caps_list = run(client.capabilities())
    assert caps_list["media_types"] == ["stationery", "photographic-glossy"]
    assert caps_list["media_sources"] == ["auto", "main", "rear"]
    assert caps_list["qualities"] == ["normal", "high"]
