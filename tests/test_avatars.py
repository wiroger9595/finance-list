"""頭像圖片的處理與驗證。

釘的是「使用者上傳的任意位元組不會原樣流出去」：一律重新編碼成 PNG，
所以 EXIF、附在圖片後面的 payload、偽裝成圖片的東西都留不下來。
"""

from __future__ import annotations

import io

import pytest
from PIL import Image

from app import avatars


def make_image(size=(400, 400), fmt="PNG", mode="RGB", color="red") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, fmt)
    return buf.getvalue()


def opened(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


def test_the_result_is_always_a_square_png():
    with opened(avatars.process(make_image())) as img:
        assert img.size == (avatars.SIZE, avatars.SIZE)
        assert img.format == "PNG"


def test_a_wide_image_is_cropped_not_squashed():
    """裁而不是壓扁 —— 壓扁的人臉看起來就是壞掉的。"""
    with opened(avatars.process(make_image((800, 200)))) as img:
        assert img.size == (avatars.SIZE, avatars.SIZE)


def test_the_crop_takes_the_middle():
    """中間是紅的、兩側是藍的，裁出來應該全紅。"""
    wide = Image.new("RGB", (900, 300), "blue")
    wide.paste(Image.new("RGB", (300, 300), "red"), (300, 0))
    buf = io.BytesIO()
    wide.save(buf, "PNG")

    with opened(avatars.process(buf.getvalue())) as img:
        assert img.getpixel((avatars.SIZE // 2, avatars.SIZE // 2)) == (255, 0, 0)
        assert img.getpixel((2, 2)) == (255, 0, 0)


def test_a_jpeg_comes_back_as_png():
    """一律重新編碼：原樣存等於把使用者的位元組放進我們的網域再送給別人。"""
    with opened(avatars.process(make_image(fmt="JPEG"))) as img:
        assert img.format == "PNG"


def test_transparency_is_flattened():
    """PNG 的透明背景在深色模式下會變成一塊黑，而我們控制不了對方的瀏覽器。"""
    with opened(avatars.process(make_image(mode="RGBA", color=(0, 255, 0, 40)))) as img:
        assert img.mode == "RGB"


def test_trailing_bytes_do_not_survive():
    """圖片後面接一段 payload 是老招了 —— 重新編碼之後它不在輸出裡。"""
    payload = b"<script>alert(1)</script>"
    out = avatars.process(make_image() + payload)
    assert payload not in out


def test_an_empty_upload_says_so():
    with pytest.raises(avatars.BadAvatar, match="沒有選擇檔案"):
        avatars.process(b"")


def test_something_that_is_not_an_image_is_refused():
    with pytest.raises(avatars.BadAvatar, match="不是圖片"):
        avatars.process(b"just some text, definitely not a png")


def test_a_truncated_image_is_refused_with_a_readable_message():
    """壞掉的檔案要給得出人看得懂的話，不是 OSError。"""
    broken = make_image()[: len(make_image()) // 3]
    with pytest.raises(avatars.BadAvatar):
        avatars.process(broken)


def test_a_file_over_the_limit_is_refused_before_decoding():
    """擋在解碼之前：Pillow 要先把整張圖展開才知道多大，那是在 Render 上炸掉。"""
    with pytest.raises(avatars.BadAvatar, match="太大"):
        avatars.process(b"x" * (avatars.MAX_UPLOAD_BYTES + 1))


def test_a_decompression_bomb_is_refused():
    """極小的檔案宣稱自己有幾億個像素 —— 檔案大小擋不住它。"""
    huge = io.BytesIO()
    # 全白的大圖壓得非常小，正是壓縮炸彈的形狀
    Image.new("L", (12_000, 12_000), 255).save(huge, "PNG")
    assert len(huge.getvalue()) < avatars.MAX_UPLOAD_BYTES   # 檔案大小擋不下來

    with pytest.raises(avatars.BadAvatar, match="尺寸太大"):
        avatars.process(huge.getvalue())


def test_the_output_is_small_enough_to_live_in_the_database():
    """一張約 50 KB —— 存 Turso 不是負擔，這是選擇存 DB 的前提。"""
    detailed = Image.effect_noise((1200, 1200), 90).convert("RGB")
    buf = io.BytesIO()
    detailed.save(buf, "PNG")
    assert len(avatars.process(buf.getvalue())) < 200 * 1024
