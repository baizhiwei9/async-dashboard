#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收图水印测试：右上角红字、幂等、非图片透传、同一源图不重复处理。

没有 Pillow 时水印整体跳过（框架核心零依赖），这里整文件 skip，不影响收图。
"""
import io
import struct

import pytest

from async_dashboard.storage import MemoryBackend
from async_dashboard.watermark import MARK, watermark_bytes

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402


def _png(w=320, h=120, color=(255, 255, 255)):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


def _jpeg(w=320, h=120, color=(255, 255, 255)):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "JPEG", quality=95)
    return buf.getvalue()


def _has_red_top_right(data):
    im = Image.open(io.BytesIO(data)).convert("RGB")
    w, h = im.size
    for x in range(w // 2, w):
        for y in range(0, max(1, h // 3)):
            r, g, b = im.getpixel((x, y))
            if r > 160 and g < 110 and b < 110:
                return True
    return False


def test_png_stamped_red_and_marked():
    src = _png()
    out = watermark_bytes(src, stamp="2026-12-05 12:00:00")
    assert out != src
    assert _has_red_top_right(out)
    im = Image.open(io.BytesIO(out))
    assert im.info.get("DashboardWatermark") == MARK + "2026-12-05 12:00:00"


def test_jpeg_stamped_red_and_marked():
    src = _jpeg()
    out = watermark_bytes(src, stamp="2026-12-05 12:00:00")
    assert _has_red_top_right(out)
    im = Image.open(io.BytesIO(out))
    assert im.info.get("comment", b"").decode("utf-8").startswith(
        MARK + "2026-12-05 12:00:00")


def test_idempotent_second_pass_returns_bytes():
    once = watermark_bytes(_png(), stamp="2026-12-05 12:00:00")
    again = watermark_bytes(once, stamp="2026-12-06 09:00:00")
    assert again == once


@pytest.mark.parametrize("data", [b"", b"not an image", b"<svg/>",
                                  b"\x89PNG\r\n\x1a\nbroken"])
def test_non_image_passthrough(data):
    assert watermark_bytes(data) == data


def test_small_icon_untouched():
    src = _png(16, 16)
    assert watermark_bytes(src) == src


def test_put_images_stamps_and_dedups_same_source(tmp_path):
    from async_dashboard import AsyncDashboard

    d = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                       bundle_root=str(tmp_path))
    src = _png()
    first = d.put_images("charts", [("a.png", src)])
    doc1 = first["images"][0]
    from async_dashboard.bundles import _find_image
    with open(_find_image(str(tmp_path / "charts"), "a.png"), "rb") as f:
        body1 = f.read()
    assert doc1["source_sha256"]
    assert doc1["sha256"] != doc1["source_sha256"]
    assert _has_red_top_right(body1)

    # 同一源字节再来一次：不改文件、不重新计时、sha 不变
    again = d.put_images("charts", [("a.png", src)])
    doc2 = again["images"][0]
    with open(_find_image(str(tmp_path / "charts"), "a.png"), "rb") as f:
        body2 = f.read()
    assert body2 == body1
    assert doc2["sha256"] == doc1["sha256"]
    assert doc2["updated_at"] == doc1["updated_at"]

    # 源图变了：重新写、重新打水印
    changed = _png(color=(200, 220, 255))
    third = d.put_images("charts", [("a.png", changed)])
    assert third["images"][0]["source_sha256"] != doc1["source_sha256"]


def test_png_dimensions_unchanged_after_stamp():
    src = _png(320, 120)
    out = watermark_bytes(src)
    assert struct.unpack(">II", out[16:24]) == (320, 120)
