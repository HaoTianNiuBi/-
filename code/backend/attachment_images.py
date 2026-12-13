"""Check uploaded image contents and repair common OCR spacing artifacts."""

from io import BytesIO
import re
import struct
import unicodedata
import zlib

from fastapi import HTTPException
from PIL import Image


_FORMATS = {'.png': 'PNG', '.jpg': 'JPEG', '.jpeg': 'JPEG', '.webp': 'WEBP'}
_END_MARKERS = {'PNG': b'\x00\x00\x00\x00IEND\xaeB\x60\x82', 'JPEG': b'\xff\xd9'}


def validate_image(content: bytes, extension: str) -> None:
    """Require a decodable image before an empty OCR result can mean ‘needs text’."""
    expected = _FORMATS.get(extension.lower())
    if not expected:
        raise HTTPException(422, '不支持的图片格式')
    try:
        with Image.open(BytesIO(content), formats=[expected]) as image:
            if max(image.size) > 15_000 or image.width * image.height > 32_000_000:
                raise HTTPException(422, '图片单边不得超过 15,000 像素，总像素不得超过 3,200 万')
            # A decoder may recover all pixels even if the final marker was cut.
            if expected in _END_MARKERS and _END_MARKERS[expected] not in content:
                raise ValueError('Incomplete image')
            image.verify()
        # verify() does not decode the pixels and requires reopening the image.
        with Image.open(BytesIO(content), formats=[expected]) as image:
            image.load()
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError,
            EOFError, OverflowError, struct.error, zlib.error) as error:
        raise HTTPException(422, '图片损坏或与扩展名不符，请重新导出后上传') from error


# Never join lines or indiscriminately collapse spaces between unrelated numbers.
_SPACE = r'[ \u00a0\u2009\u202f\u3000]'
_GAP = _SPACE + '*'
_HAN = r'[\u3400-\u9fff]'
_HAN_GAP = re.compile(rf'(?<={_HAN}){_SPACE}+(?={_HAN})')
_NUMBER = rf'\d(?:{_GAP}\d)?'
# Scan dates and clocks in a single pass. Otherwise the last digit of
# "2027-4-2 1:00" could be joined to the hour by a second substitution.
_DATE_TIME = re.compile(
    rf'(?<!\d)[2２]{_GAP}[0０]{_GAP}\d{_GAP}\d{_GAP}'
    rf'(?:年{_GAP}{_NUMBER}{_GAP}月{_GAP}{_NUMBER}{_GAP}[日号]'
    rf'|(?P<sep>[-/.]){_GAP}{_NUMBER}{_GAP}(?P=sep){_GAP}'
    rf'\d(?:\d|{_SPACE}+\d(?!{_GAP}\d{_GAP}[:：时点]))?(?!\d|{_GAP}[:：时点]))|'
    rf'(?<!\d)(?P<hour>{_NUMBER}){_GAP}(?:[:：]{_GAP}(?P<minute>\d{_GAP}\d)(?!\d)'
    rf'|[时点]{_GAP}(?P<cn_minute>{_NUMBER}){_GAP}分)'
)
_CLOCK_CONTEXT = re.compile(
    rf'(?:\d{_GAP}[日号]|[./-]{_GAP}\d{_GAP}\d?|早上|上午|中午|下午|晚上|时间|开始|截止|截至|结束|报名|提交|[~～至—-])'
    rf'{_GAP}[到为至:：]?{_GAP}$'
)


def _compact(value: str) -> str:
    return unicodedata.normalize('NFKC', ''.join(value.split()))


def _repair_date_time(match: re.Match) -> str:
    if match['hour'] is None:
        return _compact(match.group())
    # A spaced colon can also appear in a ratio, score or identifier.
    if match['minute']:
        prefix = match.string[max(0, match.start() - 24):match.start()].split('\n')[-1]
        if prefix.strip() and not _CLOCK_CONTEXT.search(prefix):
            return match.group()
    hour = int(_compact(match['hour']))
    minute = int(_compact(match['minute'] or match['cn_minute']))
    if hour > 24 or minute > 59 or (hour == 24 and minute):
        return match.group()
    return _compact(match.group())


def normalize_ocr(text: str) -> str:
    text = _HAN_GAP.sub('', text)
    return _DATE_TIME.sub(_repair_date_time, text)
