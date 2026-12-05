#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收图水印：给看板收到的图片右上角打红色「收到时间」。

所有看板收图入口共用（``Dashboard.put_images`` / 媒体上传接口），不按项目
各写一套。只处理静态 PNG / JPEG：其它格式、动图、坏图原样返回，不影响收图。

幂等
----
水印时间写进图片注释（PNG 的 ``DashboardWatermark`` 文本块 / JPEG 的 COM），
带 ``MARK`` 前缀。已经打过水印的图再次经过上传、转发、中心转存时直接跳过，
多层收图不会叠字，也不会因为每分钟重复收集把字节改来改去。

时间口径：第一次收图落库的当下。同一张源图重复上传时由收图方按源字节 sha
判重，不会重新计时。
"""
from __future__ import annotations

import io
import os
import sys
from datetime import datetime

#: 注释里标记「这张图已经打过水印」；前缀后面的内容就是水印里的时间。
MARK = "dashboard-watermark:"

#: 中文字体优先；都没有就退回英文，保证任何机器都能打。
_FONTS = (
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", True),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", True),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", True),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", False),
)
_warned_no_pillow = False


def _warn(msg: str) -> None:
    global _warned_no_pillow
    if not _warned_no_pillow:
        _warned_no_pillow = True
        print("async_dashboard.watermark: " + msg, file=sys.stderr)


def _font(size: int):
    """返回 (字体, 是否支持中文)。"""
    from PIL import ImageFont
    for path, cjk in _FONTS:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size), cjk
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size), False
    except TypeError:                                          # Pillow < 10
        return ImageFont.load_default(), False


def _stamp(stamp: str = "") -> str:
    if stamp:
        return str(stamp)
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _existing_stamp(im) -> str:
    """图片注释里已有的水印时间；没有就返回空串（含 PNG / JPEG 两种存法）。"""
    info = getattr(im, "info", {}) or {}
    for key in ("DashboardWatermark", "Comment", "comment"):
        value = info.get(key)
        if isinstance(value, bytes):
            value = value.decode("utf-8", "ignore")
        value = str(value or "")
        if value.startswith(MARK):
            return value[len(MARK):]
    return ""


def watermark_bytes(data: bytes, stamp: str = "") -> bytes:
    """给一张图打上红色收图时间，返回新字节；打不了就原样返回。

    ``data`` 不是静态 PNG/JPEG、缺 Pillow、打开失败时不抛异常——看板收图
    不能因为水印失败而失败。调用方按源字节 sha 判重后，同一内容只会打一次。
    """
    if not data:
        return data
    try:
        from PIL import Image, ImageDraw, PngImagePlugin
    except ImportError:
        _warn("未安装 Pillow，收图水印跳过（pip install pillow 后恢复）")
        return data
    try:
        im = Image.open(io.BytesIO(data))
        fmt = str(im.format or "").upper()
        if fmt not in ("PNG", "JPEG") or getattr(im, "is_animated", False):
            return data
        # 图标、分隔线这类小图放不下可读的水印，保持原样。
        if im.width < 32 or im.height < 24:
            return data
        if _existing_stamp(im):
            return data
        # 先留住原图注释/文本块，打完水印再写回去。
        old_comment = im.info.get("comment")
        png_text = dict(getattr(im, "text", {}) or {})
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA")
        size = max(15, min(44, im.width // 40))
        font, cjk = _font(size)
        when = _stamp(stamp)
        text = "收到 %s" % when if cjk else "RECEIVED %s" % when
        stroke = max(1, size // 10)
        draw = ImageDraw.Draw(im)
        box = draw.textbbox((0, 0), text, font=font, stroke_width=stroke)
        tw, th = box[2] - box[0], box[3] - box[1]
        margin = max(6, size // 2)
        x = max(0, im.width - tw - margin)
        y = max(0, margin - box[1])
        draw.text((x, y), text, font=font, fill=(220, 20, 20),
                  stroke_width=stroke, stroke_fill=(255, 255, 255))
        out = io.BytesIO()
        if fmt == "JPEG":
            if isinstance(old_comment, bytes):
                old_comment = old_comment.decode("utf-8", "ignore")
            comment = MARK + when
            if old_comment:
                comment += "\n" + str(old_comment)
            im.convert("RGB").save(out, "JPEG", quality=92,
                                   comment=comment.encode("utf-8"))
        else:
            meta = PngImagePlugin.PngInfo()
            for key, value in png_text.items():
                try:
                    meta.add_text(str(key), str(value))
                except (TypeError, ValueError):
                    continue
            meta.add_text("DashboardWatermark", MARK + when)
            im.save(out, "PNG", pnginfo=meta)
        return out.getvalue()
    except Exception:                                          # noqa: BLE001
        return data
