# -*- coding: utf-8 -*-
"""Zero-dependency native Windows GDI+ screenshot compression (PNG -> JPEG)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import sys
import threading
import uuid

_lock = threading.Lock()
_initialized = False
_init_failed = False

_gdiplus = None
_shlwapi = None
_gdip_token = None
_CLSID_JPEG = None
_GUID_QUALITY = None
_EncoderParameters = None
_STATSTG = None
_vt_seek_t = None
_vt_read_t = None
_vt_stat_t = None
_vt_release_t = None


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_uint8 * 8),
    ]


class _GdiplusStartupInput(ctypes.Structure):
    _fields_ = [
        ("GdiplusVersion", ctypes.c_uint32),
        ("DebugEventCallback", ctypes.c_void_p),
        ("SuppressBackgroundCodecs", wt.BOOL),
        ("SuppressExternalCodecs", wt.BOOL),
    ]


class _EncoderParameter(ctypes.Structure):
    _fields_ = [
        ("Guid", _GUID),
        ("NumberOfValues", ctypes.c_ulong),
        ("Type", ctypes.c_ulong),
        ("Value", ctypes.c_void_p),
    ]


class _EncoderParameters(ctypes.Structure):
    _fields_ = [
        ("Count", ctypes.c_uint),
        ("Parameter", _EncoderParameter * 1),
    ]


class _STATSTG(ctypes.Structure):
    _fields_ = [
        ("pwcsName", ctypes.c_wchar_p),
        ("type", ctypes.c_uint32),
        ("cbSize", ctypes.c_uint64),
        ("mtime", ctypes.c_uint64),
        ("ctime", ctypes.c_uint64),
        ("atime", ctypes.c_uint64),
        ("grfMode", ctypes.c_uint32),
        ("grfLocksSupported", ctypes.c_uint32),
        ("clsid", _GUID),
        ("grfStateBits", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32),
    ]


def _ensure_gdiplus() -> bool:
    global _initialized, _init_failed, _gdiplus, _shlwapi, _gdip_token
    global _CLSID_JPEG, _GUID_QUALITY, _vt_seek_t, _vt_read_t, _vt_stat_t, _vt_release_t
    if _initialized:
        return True
    if _init_failed or sys.platform != "win32":
        return False
    with _lock:
        if _initialized:
            return True
        if _init_failed:
            return False
        try:
            gdip = ctypes.windll.gdiplus
            shlw = ctypes.windll.shlwapi

            shlw.SHCreateMemStream.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            shlw.SHCreateMemStream.restype = ctypes.c_void_p

            gdip.GdiplusStartup.argtypes = [
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(_GdiplusStartupInput),
                ctypes.c_void_p,
            ]
            gdip.GdiplusStartup.restype = ctypes.c_int

            gdip.GdipCreateBitmapFromStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            gdip.GdipCreateBitmapFromStream.restype = ctypes.c_int

            gdip.GdipSaveImageToStream.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.POINTER(_GUID),
                ctypes.POINTER(_EncoderParameters),
            ]
            gdip.GdipSaveImageToStream.restype = ctypes.c_int

            gdip.GdipDisposeImage.argtypes = [ctypes.c_void_p]
            gdip.GdipDisposeImage.restype = ctypes.c_int

            tok = ctypes.c_void_p()
            si = _GdiplusStartupInput(1, None, False, False)
            st = gdip.GdiplusStartup(ctypes.byref(tok), ctypes.byref(si), None)
            if st != 0:
                _init_failed = True
                return False

            _CLSID_JPEG = _GUID.from_buffer_copy(uuid.UUID("557cf401-1a04-11d3-9a73-0000f81ef32e").bytes_le)
            _GUID_QUALITY = _GUID.from_buffer_copy(uuid.UUID("1d5be4b5-fa4a-452d-9cdd-5db35105e7eb").bytes_le)

            _vt_release_t = ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)
            _vt_read_t = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)
            )
            _vt_seek_t = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.c_int64, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint64)
            )
            _vt_stat_t = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_STATSTG), ctypes.c_uint32
            )

            _gdiplus = gdip
            _shlwapi = shlw
            _gdip_token = tok
            _initialized = True
            return True
        except Exception:
            _init_failed = True
            return False


def _stream_release(p: int | ctypes.c_void_p) -> None:
    try:
        vt = ctypes.cast(ctypes.cast(p, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        _vt_release_t(vt[2])(p)
    except Exception:
        pass


def _stream_to_bytes(p: int | ctypes.c_void_p) -> bytes:
    vt = ctypes.cast(ctypes.cast(p, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
    stat = _STATSTG()
    if _vt_stat_t(vt[12])(p, ctypes.byref(stat), 1) != 0:
        return b""
    size = int(stat.cbSize or 0)
    if size <= 0 or size > 32 * 1024 * 1024:
        return b""
    new_pos = ctypes.c_uint64()
    _vt_seek_t(vt[5])(p, 0, 0, ctypes.byref(new_pos))
    buf = ctypes.create_string_buffer(size)
    read_n = ctypes.c_uint32()
    hr = _vt_read_t(vt[3])(p, buf, size, ctypes.byref(read_n))
    if hr < 0:
        return b""
    return buf.raw[: int(read_n.value)]


def png_to_jpeg(png_bytes: bytes, quality: int = 76) -> bytes | None:
    """Convert PNG bytes to JPEG bytes in memory via Windows GDI+. Returns None on failure."""
    if not png_bytes or not _ensure_gdiplus():
        return None
    q_clamped = max(35, min(95, int(quality)))
    in_stm = None
    out_stm = None
    bmp = ctypes.c_void_p()
    try:
        src_buf = ctypes.create_string_buffer(png_bytes, len(png_bytes))
        in_stm = _shlwapi.SHCreateMemStream(src_buf, len(png_bytes))
        if not in_stm:
            return None
        if _gdiplus.GdipCreateBitmapFromStream(in_stm, ctypes.byref(bmp)) != 0 or not bmp.value:
            return None
        out_stm = _shlwapi.SHCreateMemStream(None, 0)
        if not out_stm:
            return None
        q_val = ctypes.c_ulong(q_clamped)
        ep = _EncoderParameters()
        ep.Count = 1
        ep.Parameter[0].Guid = _GUID_QUALITY
        ep.Parameter[0].NumberOfValues = 1
        ep.Parameter[0].Type = 4  # EncoderParameterValueTypeLong
        ep.Parameter[0].Value = ctypes.cast(ctypes.byref(q_val), ctypes.c_void_p)
        if _gdiplus.GdipSaveImageToStream(bmp, out_stm, ctypes.byref(_CLSID_JPEG), ctypes.byref(ep)) != 0:
            return None
        out_bytes = _stream_to_bytes(out_stm)
        if out_bytes and out_bytes.startswith(b"\xff\xd8\xff"):
            return out_bytes
        return None
    except Exception:
        return None
    finally:
        if bmp.value:
            try:
                _gdiplus.GdipDisposeImage(bmp)
            except Exception:
                pass
        if out_stm:
            _stream_release(out_stm)
        if in_stm:
            _stream_release(in_stm)


def optimize_screenshot_bytes(
    raw_bytes: bytes,
    *,
    mime_type: str = "image/png",
    action: str = "",
    force_png: bool = False,
) -> tuple[bytes, str]:
    """Adaptively compress large PNG screenshots to compact JPEG bytes while preserving small/zoom PNGs."""
    if not raw_bytes:
        return raw_bytes, mime_type
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return raw_bytes, "image/jpeg"
    if force_png or not raw_bytes.startswith(b"\x89PNG"):
        return raw_bytes, mime_type
    n = len(raw_bytes)
    if action == "zoom":
        if n <= 260_000:
            return raw_bytes, "image/png"
        quality = 84
    else:
        if n <= 55_000:
            return raw_bytes, "image/png"
        quality = 74 if n > 280_000 else 78
    jpg = png_to_jpeg(raw_bytes, quality=quality)
    if jpg and len(jpg) < int(n * 0.88):
        return jpg, "image/jpeg"
    return raw_bytes, "image/png"
