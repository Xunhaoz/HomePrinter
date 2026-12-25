"""Thin async wrapper around pyipp for the one printer this service drives."""

import asyncio
import random
import socket
import struct
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, BinaryIO

import aiohttp
from pyipp import IPP
from pyipp.const import DEFAULT_CHARSET, DEFAULT_CHARSET_LANGUAGE, DEFAULT_PROTO_VERSION
from pyipp.enums import IppJobState, IppOperation, IppTag
from pyipp.exceptions import IPPConnectionError, IPPError, IPPParseError, IPPResponseError
from pyipp.parser import parse as parse_response

from .config import Settings
from .convert import media_size_mm
from .net import resolve_ipv4

QUALITY = {"draft": 3, "normal": 4, "high": 5}
TERMINAL_STATES = {IppJobState.CANCELED, IppJobState.ABORTED, IppJobState.COMPLETED}
STATUS_BUSY = 0x0507
STATUS_NOT_ACCEPTING = 0x0506
STATUS_MESSAGES = {
    0x040A: "document format not supported",
    0x040B: "printer does not support one of the requested options",
    0x040E: "printer does not support this combination of options",
    STATUS_NOT_ACCEPTING: "printer is not accepting jobs",
    STATUS_BUSY: "printer is busy",
}
UPLOAD_CHUNK = 1024 * 1024

_OP_ATTR_TAGS: dict[str, IppTag] = {
    "attributes-charset": IppTag.CHARSET,
    "attributes-natural-language": IppTag.LANGUAGE,
    "printer-uri": IppTag.URI,
    "requesting-user-name": IppTag.NAME,
    "job-name": IppTag.NAME,
    "ipp-attribute-fidelity": IppTag.BOOLEAN,
    "document-format": IppTag.MIME_TYPE,
}
_JOB_ATTR_TAGS: dict[str, IppTag] = {
    "copies": IppTag.INTEGER,
    "media": IppTag.KEYWORD,
    "media-col": IppTag.BEGIN_COLLECTION,
    "media-size": IppTag.BEGIN_COLLECTION,
    "x-dimension": IppTag.INTEGER,
    "y-dimension": IppTag.INTEGER,
    "media-type": IppTag.KEYWORD,
    "media-source": IppTag.KEYWORD,
    "print-color-mode": IppTag.KEYWORD,
    "print-quality": IppTag.ENUM,
    "print-scaling": IppTag.KEYWORD,
    "sides": IppTag.KEYWORD,
}


class PrinterError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code

    @property
    def retryable(self) -> bool:
        return self.status_code in (STATUS_BUSY, STATUS_NOT_ACCEPTING, None)


@dataclass
class PrintOptions:
    copies: int = 1
    media: str | None = None
    media_type: str | None = None
    media_source: str | None = None
    color_mode: str | None = None
    quality: str | None = None
    scaling: str | None = None
    sides: str | None = None

    def uses_media_col(self) -> bool:
        return bool(self.media_type or (self.media_source and self.media_source != "auto"))

    def job_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {"copies": self.copies}
        if self.uses_media_col():
            media_col: dict[str, Any] = {}
            if self.media:
                w_mm, h_mm = media_size_mm(self.media)
                media_col["media-size"] = {
                    "x-dimension": round(w_mm * 100),
                    "y-dimension": round(h_mm * 100),
                }
            if self.media_type:
                media_col["media-type"] = self.media_type
            if self.media_source and self.media_source != "auto":
                media_col["media-source"] = self.media_source
            attrs["media-col"] = media_col
        elif self.media:
            attrs["media"] = self.media
        if self.color_mode:
            attrs["print-color-mode"] = self.color_mode
        if self.quality:
            attrs["print-quality"] = QUALITY[self.quality]
        if self.scaling:
            attrs["print-scaling"] = self.scaling
        if self.sides:
            attrs["sides"] = self.sides
        return attrs


@dataclass
class RasterCapabilities:
    media_default: str
    resolutions: list[int]
    color: bool
    sheet_back: str
    margin_mm: float


@dataclass
class JobProgress:
    state: IppJobState
    reasons: list[str]
    impressions: int


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _pack_ipp_attr(tag: IppTag, name: str, value: bytes) -> bytes:
    name_bytes = name.encode("utf-8")
    return struct.pack(">bH", tag.value, len(name_bytes)) + name_bytes + struct.pack(">H", len(value)) + value


def _encode_ipp_value(tag: IppTag, name: str, value: Any) -> bytes:
    if tag == IppTag.BEGIN_COLLECTION:
        out = _pack_ipp_attr(IppTag.BEGIN_COLLECTION, name, b"")
        for member_name, member_val in value.items():
            out += _pack_ipp_attr(IppTag.MEMBER_NAME, "", member_name.encode("utf-8"))
            out += _encode_ipp_value(_JOB_ATTR_TAGS[member_name], "", member_val)
        return out + _pack_ipp_attr(IppTag.END_COLLECTION, "", b"")
    if tag in (IppTag.INTEGER, IppTag.ENUM):
        raw = struct.pack(">i", value)
    elif tag == IppTag.BOOLEAN:
        raw = struct.pack(">?", value)
    else:
        raw = str(value).encode("utf-8")
    return _pack_ipp_attr(tag, name, raw)


def _encode_ipp_request(
    operation: IppOperation,
    operation_attrs: dict[str, Any],
    job_attrs: dict[str, Any],
    request_id: int | None = None,
) -> bytes:
    """Encode a Print-Job / Validate-Job IPP header, including media-col collections."""
    req_id = request_id if request_id is not None else random.randint(10000, 99999)
    out = bytearray(struct.pack(">bbhi", *DEFAULT_PROTO_VERSION, operation.value, req_id))
    out.append(IppTag.OPERATION.value)
    for name, val in operation_attrs.items():
        out += _encode_ipp_value(_OP_ATTR_TAGS[name], name, val)
    if job_attrs:
        out.append(IppTag.JOB.value)
        for name, val in job_attrs.items():
            out += _encode_ipp_value(_JOB_ATTR_TAGS[name], name, val)
    out.append(IppTag.END.value)
    return bytes(out)


def _format_unsupported(unsupported: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for group in unsupported:
        for key, val in group.items():
            formatted = val.value if hasattr(val, "value") else val
            parts.append(f"{key}={formatted}" if formatted not in ("", None) else key)
    return ", ".join(parts)


def _check_response(response: dict[str, Any]) -> dict[str, Any]:
    status = response["status-code"]
    if unsupported := response.get("unsupported-attributes"):
        detail = _format_unsupported(unsupported)
        if detail:
            raise PrinterError(f"printer does not support: {detail}", status)
    if status >= 0x0200:
        raise PrinterError(STATUS_MESSAGES.get(status, f"printer returned IPP status {status:#06x}"), status)
    return response


class PrinterClient:
    def __init__(self, settings: Settings):
        self.settings = settings

    async def _resolve_host(self) -> str:
        try:
            return await resolve_ipv4(self.settings.printer_host, self.settings.printer_port)
        except socket.gaierror as exc:
            raise PrinterError(f"cannot resolve printer host {self.settings.printer_host!r}") from exc

    async def _execute(self, operation: IppOperation, message: dict[str, Any], timeout: int = 15) -> dict[str, Any]:
        host = await self._resolve_host()
        # The printer answers plain IPP with "426 Upgrade Required"; its
        # certificate is self-signed, so TLS is used without verification.
        async with IPP(
            host=host,
            port=self.settings.printer_port,
            base_path=self.settings.printer_path,
            tls=True,
            verify_ssl=False,
            request_timeout=timeout,
        ) as ipp:
            message.setdefault("operation-attributes-tag", {}).setdefault("requesting-user-name", "homeprinter")
            try:
                return await ipp.execute(operation, message)
            except IPPError as exc:
                status = exc.args[1]["status-code"] if len(exc.args) > 1 else None
                text = STATUS_MESSAGES.get(status, f"printer returned IPP status {status:#06x}")
                raise PrinterError(text, status) from exc
            except (IPPConnectionError, IPPResponseError, IPPParseError) as exc:
                raise PrinterError(f"cannot talk to printer: {exc}") from exc

    async def status(self) -> dict[str, Any]:
        response = await self._execute(IppOperation.GET_PRINTER_ATTRIBUTES, {
            "operation-attributes-tag": {"requested-attributes": [
                "printer-make-and-model", "printer-state", "printer-state-reasons",
                "printer-state-message", "marker-names", "marker-levels", "marker-colors",
                "media-ready", "media-col-ready",
            ]},
        })
        attrs = response["printers"][0]
        media_col_ready = attrs.get("media-col-ready")
        if isinstance(media_col_ready, list):
            media_col_ready = media_col_ready[0] if media_col_ready else None
        if not isinstance(media_col_ready, dict):
            media_col_ready = None
        return {
            "model": attrs.get("printer-make-and-model"),
            "state": {3: "idle", 4: "processing", 5: "stopped"}.get(attrs.get("printer-state"), "unknown"),
            "state_reasons": _as_list(attrs.get("printer-state-reasons")),
            "message": attrs.get("printer-state-message") or None,
            "media_ready": attrs.get("media-ready"),
            "media_type_ready": media_col_ready.get("media-type") if media_col_ready else None,
            "media_source_ready": media_col_ready.get("media-source") if media_col_ready else None,
            "ink": [
                {"name": name, "level": level, "color": color}
                for name, level, color in zip(
                    _as_list(attrs.get("marker-names")),
                    _as_list(attrs.get("marker-levels")),
                    _as_list(attrs.get("marker-colors")),
                )
            ],
        }

    async def capabilities(self) -> dict[str, Any]:
        response = await self._execute(IppOperation.GET_PRINTER_ATTRIBUTES, {
            "operation-attributes-tag": {
                # Supported sides/copies depend on the format; PDFs are sent as PWG raster.
                "document-format": "image/pwg-raster",
                "requested-attributes": [
                    "media-supported", "media-default", "media-type-supported", "media-source-supported",
                    "print-color-mode-supported", "print-quality-supported", "print-scaling-supported",
                    "sides-supported",
                ],
            },
        })
        attrs = response["printers"][0]
        quality_names = {v: k for k, v in QUALITY.items()}
        return {
            "media": _as_list(attrs.get("media-supported")),
            "media_default": attrs.get("media-default"),
            "media_types": _as_list(attrs.get("media-type-supported")),
            "media_sources": _as_list(attrs.get("media-source-supported")),
            "color_modes": _as_list(attrs.get("print-color-mode-supported")),
            "qualities": [
                quality_names[int(q)]
                for q in _as_list(attrs.get("print-quality-supported"))
                if int(q) in quality_names
            ],
            "scaling": _as_list(attrs.get("print-scaling-supported")),
            "sides_pdf": _as_list(attrs.get("sides-supported")),
        }

    async def raster_capabilities(self) -> RasterCapabilities:
        response = await self._execute(IppOperation.GET_PRINTER_ATTRIBUTES, {
            "operation-attributes-tag": {
                "document-format": "image/pwg-raster",
                "requested-attributes": [
                    "document-format-supported", "media-default",
                    "pwg-raster-document-resolution-supported", "pwg-raster-document-type-supported",
                    "pwg-raster-document-sheet-back", "media-left-margin-supported",
                    "media-right-margin-supported", "media-top-margin-supported", "media-bottom-margin-supported",
                ],
            },
        })
        attrs = response["printers"][0]
        if "image/pwg-raster" not in _as_list(attrs.get("document-format-supported", [])):
            raise PrinterError("printer does not accept PWG raster, so PDFs can't be printed")
        margins = [
            min(_as_list(attrs.get(f"media-{side}-margin-supported", 0)))
            for side in ("left", "right", "top", "bottom")
        ]
        return RasterCapabilities(
            media_default=attrs.get("media-default", "iso_a4_210x297mm"),
            resolutions=sorted({r[0] for r in _as_list(attrs.get("pwg-raster-document-resolution-supported", []))}),
            color="srgb_8" in _as_list(attrs.get("pwg-raster-document-type-supported", [])),
            sheet_back=attrs.get("pwg-raster-document-sheet-back", "normal"),
            margin_mm=max(margins) / 100,
        )

    async def submit(
        self,
        document: bytes | BinaryIO,
        document_format: str,
        job_name: str,
        options: PrintOptions,
        validate: bool = False,
        timeout: int = 300,
    ) -> int | None:
        """Send a Print-Job (or Validate-Job). Returns the printer's job id.

        File objects are streamed from their start, so large PWG documents
        never have to be held in memory.
        """
        host = await self._resolve_host()
        port, path = self.settings.printer_port, self.settings.printer_path
        operation = IppOperation.VALIDATE_JOB if validate else IppOperation.PRINT_JOB
        operation_attrs = {  # charset, language and uri must come first
            "attributes-charset": DEFAULT_CHARSET,
            "attributes-natural-language": DEFAULT_CHARSET_LANGUAGE,
            "printer-uri": f"ipps://{host}:{port}{path}",
            "requesting-user-name": "homeprinter",
            "job-name": job_name[:255],
            # Reject unsupported options instead of silently printing with defaults.
            "ipp-attribute-fidelity": True,
            "document-format": document_format,
        }
        request_head = _encode_ipp_request(operation, operation_attrs, options.job_attributes())

        async def body() -> AsyncIterator[bytes]:
            yield request_head
            if validate:
                return
            if isinstance(document, bytes):
                yield document
                return
            document.seek(0)
            while chunk := await asyncio.to_thread(document.read, UPLOAD_CHUNK):
                yield chunk

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                async with session.post(
                    f"https://{host}:{port}{path}",
                    data=body(),
                    headers={"Content-Type": "application/ipp"},
                    ssl=False,
                ) as resp:
                    if resp.status != 200:
                        raise PrinterError(f"printer answered HTTP {resp.status}")
                    raw = await resp.read()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise PrinterError(f"cannot talk to printer: {exc!r}") from exc

        try:
            response = parse_response(raw)
        except Exception as exc:
            raise PrinterError("unreadable response from printer") from exc
        _check_response(response)
        if validate:
            return None
        return response["jobs"][0]["job-id"]

    async def job_progress(self, job_id: int) -> JobProgress:
        response = await self._execute(IppOperation.GET_JOB_ATTRIBUTES, {
            "operation-attributes-tag": {
                "job-id": job_id,
                "requested-attributes": ["job-state", "job-state-reasons", "job-impressions-completed"],
            },
        })
        attrs = response["jobs"][0]
        return JobProgress(
            state=IppJobState(attrs["job-state"]),
            reasons=_as_list(attrs.get("job-state-reasons", [])),
            impressions=attrs.get("job-impressions-completed", 0) or 0,
        )

    async def cancel(self, job_id: int) -> None:
        await self._execute(IppOperation.CANCEL_JOB, {"operation-attributes-tag": {"job-id": job_id}})
