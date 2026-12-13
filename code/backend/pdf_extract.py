"""Bounded PDF extraction. Native text and scans are independent evidence."""

import hashlib
from io import BytesIO
import math
import threading
import time

import pypdfium2 as pdf
from fastapi import HTTPException


# PDFium may not be called concurrently, even for different documents.
_LOCK = threading.Lock()
MAX_PAGES = 200
MAX_OCR_REGIONS = 60
MAX_SECONDS = 105


def _regions(page, has_text):
    width, height = page.get_size()
    if not math.isfinite(width + height) or min(width, height) <= 0:
        raise ValueError("无效页面尺寸")
    whole = (0, 0, width, height)
    if not has_text:
        return [whole]
    # On a mixed page read the visible image area, not the embedded original
    # (which could include hidden or cropped-out details).
    regions = []
    for image in page.get_objects(filter=[pdf.raw.FPDF_PAGEOBJ_IMAGE]):
        if page.get_rotation() or image.level or len(regions) >= 12:
            return [whole]
        left, bottom, right, top = image.get_bounds()
        left, bottom = max(0, left), max(0, bottom)
        right, top = min(width, right), min(height, top)
        if right <= left or top <= bottom:
            continue
        # Skip decorative icons and rules, but keep wide scanned text strips.
        if (right-left) * (top-bottom) < width * height * 0.004:
            continue
        region = (left, bottom, right, top)
        if region not in regions:
            regions.append(region)
    return sorted(regions, key=lambda box: (-box[3], box[0]))


def _render(page, region):
    width, height = page.get_size()
    left, bottom, right, top = region
    scale = min(4.0, 2200 / max(right-left, top-bottom), 4800 / max(width, height))
    crop = (left, bottom, width-right, height-top)
    bitmap = page.render(scale=scale, crop=crop)
    try:
        image = bitmap.to_pil().convert('RGB')
        if all(low >= 248 for low, high in image.getextrema()):
            return None
        stream = BytesIO()
        image.save(stream, format='PNG')
        return stream.getvalue()
    finally:
        bitmap.close()


def _visible_text(page):
    layer = page.get_textpage()
    try:
        text = layer.get_text_bounded().replace('\x00', '')
        return '\n'.join(s.strip() for s in text.splitlines() if s.strip())
    finally:
        layer.close()


def read_pdf(content, ocr, max_chars):
    """Return visible text in reading order plus any coverage warning."""
    try:
        with _LOCK:
            return _read(content, ocr, max_chars)
    except pdf.PdfiumError as error:
        if 'password' in str(error).lower():
            return '', 'PDF 已加密，请解密后重新上传或手动补录。'
        raise HTTPException(422, '无法读取 PDF，请检查原件或重新导出') from error


def _read(content, ocr, max_chars):
    deadline = time.monotonic() + MAX_SECONDS
    output, missing, warnings, seen = [], [], [], {}
    length = 0
    with pdf.PdfDocument(content) as doc:
        total = len(doc)
        for n in range(min(total, MAX_PAGES)):
            if time.monotonic() >= deadline or length >= max_chars:
                warnings.append(f'共 {total} 页，已处理前 {n} 页，余下内容请拆分上传。')
                break
            page = None
            parts = []
            try:
                page = doc[n]
                native = _visible_text(page)
                if native:
                    parts.append(native)
                for region in _regions(page, bool(native)):
                    if time.monotonic() >= deadline or len(seen) >= MAX_OCR_REGIONS:
                        missing.append(n+1)
                        break
                    picture = _render(page, region)
                    if not picture:
                        continue
                    digest = hashlib.sha256(picture).digest()
                    if digest not in seen:
                        seen[digest] = ocr(picture, '.png').strip()
                    text = seen[digest]
                    if not text:
                        missing.append(n+1)
                        continue
                    # Do not repeat an already searchable scan's text layer.
                    original = ''.join(native.split())
                    parts.extend(line for line in text.splitlines()
                                 if line.strip() and ''.join(line.split()) not in original)
            except (pdf.PdfiumError, OSError, ValueError, OverflowError):
                missing.append(n+1)
            finally:
                if page is not None:
                    page.close()
            if parts:
                block = '\n'.join(parts)
                if total > 1:
                    block = f'【第 {n+1} 页】\n' + block
                output.append(block)
                length += len(block) + 1
        else:
            if total > MAX_PAGES:
                warnings.append(f'共 {total} 页，只处理了前 {MAX_PAGES} 页，请拆分剩余页面上传。')
    if missing:
        pages = sorted(set(missing))
        ids = '、'.join(map(str, pages[:12])) + (' 等' if len(pages) > 12 else '')
        warnings.append(f'第 {ids} 页有内容未能识别，请对照原件补录或拆分上传。')
    return '\n'.join(output), ''.join(warnings)
