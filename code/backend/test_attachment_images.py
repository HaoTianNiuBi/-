from datetime import date
from io import BytesIO
import struct
import zlib

import pytest
from fastapi import HTTPException
from PIL import Image

from attachment_images import normalize_ocr, validate_image


def _picture(fmt, size=(60, 45)):
    stream = BytesIO()
    with Image.new('RGB', size, 'white') as image:
        image.save(stream, fmt)
    return stream.getvalue()


@pytest.mark.parametrize('fmt,extension', [
    ('PNG', '.png'), ('JPEG', '.jpg'), ('JPEG', '.JPEG'), ('WEBP', '.webp'),
])
def test_accepts_decodable_images_including_blank_pages(fmt, extension):
    validate_image(_picture(fmt), extension)


@pytest.mark.parametrize('fmt,extension', [('PNG', '.png'), ('JPEG', '.jpg'), ('WEBP', '.webp')])
def test_rejects_truncated_images_even_with_correct_header(fmt, extension):
    data = _picture(fmt)
    for broken in (data[:24], data[:len(data) // 2], data[:-1]):
        with pytest.raises(HTTPException) as exc:
            validate_image(broken, extension)
        assert exc.value.status_code == 422


def test_rejects_mislabelled_image_and_corrupt_png_pixel_data():
    data = _picture('PNG')
    damaged = bytearray(data)
    damaged[data.index(b'IDAT') + 6] ^= 0x01
    for content, extension in [(data, '.jpg'), (bytes(damaged), '.png')]:
        with pytest.raises(HTTPException) as exc:
            validate_image(content, extension)
        assert exc.value.status_code == 422


@pytest.mark.parametrize('width,height', [(15_001, 1), (1, 15_001), (8000, 4001)])
def test_rejects_excessive_dimensions_before_pixel_decode(width, height):
    # Replace only the PNG header, avoiding a large allocation in this test.
    data = bytearray(_picture('PNG'))
    data[16:24] = struct.pack('>II', width, height)
    data[29:33] = struct.pack('>I', zlib.crc32(data[12:29]))
    with pytest.raises(HTTPException) as exc:
        validate_image(bytes(data), '.png')
    assert exc.value.status_code == 422
    assert '像素' in exc.value.detail


@pytest.mark.parametrize('ocr,expected', [
    ('星 河 杯 编 程 竞 赛\n校 级 一 等 奖', '星河杯编程竞赛\n校级一等奖'),
    ('报 名 截 止 ： 2 0 2 7 年 4 月 2 2 日 1 6 ： 0 0', '报名截止 ： 2027年4月22日 16:00'),
    ('２ ０ ２ ７ 年 １ 月 ４ 日 １ ２ 时 ３ ０ 分', '2027年1月4日 12时30分'),
    ('2 0 2 7 - 0 4 - 2 2 1 6 ： 0 0', '2027-04-22 16:00'),
    ('2027-4-2 1:00', '2027-4-2 1:00'),
    ('2027/4/2 1 6 : 0 0', '2027/4/2 16:00'),
    ('2027.11.22 1 8:59', '2027.11.22 18:59'),
    ('截止到 1 7 : 0 5', '截止到 17:05'),
    ('比 例 尺 1: 1 0 0 0\n编 号 1 2 ： 3 4', '比例尺 1: 1 0 0 0\n编号 1 2 ： 3 4'),
    ('校 级\t一 等 奖', '校级\t一等奖'),
    ('编号 1 2 3 4，成绩 87 92，电话 123 4567 8901', '编号 1 2 3 4，成绩 87 92，电话 123 4567 8901'),
    ('A 1 2\n3 4 B\t5 6\n2 5 : 6 5', 'A 1 2\n3 4 B\t5 6\n2 5 : 6 5'),
])
def test_normalizes_ocr_without_merging_columns_or_newlines(ocr, expected):
    assert normalize_ocr(ocr) == expected
    assert normalize_ocr(expected) == expected


def test_ocr_notice_both_stages_without_model():
    from knowledge import deadline_answer

    quote = normalize_ocr(
        '石 竹 杯 数 学 竞 赛\n'
        '报 名 截 止 ： 2 0 2 7 年 4 月 2 2 日 1 6 ： 0 0 。\n'
        '作 品 提 交 截 止 ： 2 0 2 7 年 4 月 2 5 日 1 9 ： 0 0 。')
    source = {'kind': 'notice', 'title': '石竹杯数学竞赛', 'filename': '石竹杯数学竞赛.png', 'quote': quote}
    answer = deadline_answer('石竹杯数学竞赛还有几天截止？', [source], date(2026, 12, 12))
    assert '2027年04月22日 16:00' in answer['text']
    assert '2027年04月25日 19:00' in answer['text']
    assert answer['knowledgeSources'] == [source]
