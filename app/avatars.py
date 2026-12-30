"""頭像圖片的處理與驗證。

純函式：輸入 bytes，輸出 bytes。不碰 DB、不碰 FastAPI，與 app/crm.py、
app/money.py 同一個定位。

一律重新編碼成 PNG，不是「驗證通過就原樣存起來」—— 原樣存等於把使用者
上傳的任意位元組放進我們的網域再送給別人的瀏覽器。Pillow 解碼再編碼的
過程中，EXIF、附加在圖片後面的 payload、偽裝成 PNG 的 SVG 全都留不下來。
"""

from __future__ import annotations

import io

from PIL import Image, UnidentifiedImageError

# 邊長。256 在一般螢幕上放大兩倍仍清楚，縮成 PNG 約 50 KB
SIZE = 256

# 進來的檔案上限。擋在解碼之前 —— Pillow 要先把整張圖展開成點陣才知道多大，
# 一張 50 MB 的 PNG 解壓後是好幾 GB，那是在 Render 的 512 MB 上炸掉
MAX_UPLOAD_BYTES = 8 * 1024 * 1024

# 解碼後的像素上限。「壓縮炸彈」是極小的檔案宣稱自己有幾億個像素，
# 檔案大小擋不住它
MAX_PIXELS = 50_000_000

CONTENT_TYPE = "image/png"


class BadAvatar(Exception):
    """這張圖不能用。訊息直接顯示給操作者。"""


def process(data: bytes) -> bytes:
    """驗證、裁成正方形、縮到 SIZE，輸出 PNG。

    裁而不是加白邊：頭像是圓形顯示的，加邊之後圓圈裡會多出兩條空白。
    裁的是中心，因為人臉通常在中心 —— 這是猜測，但比固定裁左上角好。
    """
    if not data:
        raise BadAvatar("沒有選擇檔案。")
    if len(data) > MAX_UPLOAD_BYTES:
        mb = MAX_UPLOAD_BYTES // (1024 * 1024)
        raise BadAvatar(f"圖片太大了（上限 {mb} MB），請先縮小再上傳。")

    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            if width * height > MAX_PIXELS:
                raise BadAvatar("圖片的尺寸太大，請先縮小再上傳。")
            # load() 才是真正解碼的那一步。Image.open 只讀表頭，壞掉的檔案
            # 要到這裡才會炸 —— 不先 load 的話錯誤會延後到 resize，訊息就
            # 變成看不懂的 OSError
            image.load()
            # 動圖只取第一格；RGBA 轉 RGB 是因為 PNG 的透明背景在深色模式下
            # 會變成一塊黑，而我們控制不了對方的瀏覽器怎麼畫
            square = _crop_square(image.convert("RGB"))
            resized = square.resize((SIZE, SIZE), Image.LANCZOS)
            out = io.BytesIO()
            resized.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except BadAvatar:
        raise
    except UnidentifiedImageError as exc:
        raise BadAvatar("這個檔案不是圖片，或是格式不支援。") from exc
    except (OSError, ValueError) as exc:
        # 截斷的檔案、宣稱是 PNG 其實不是的檔案都落在這裡
        raise BadAvatar("圖片讀不起來，可能是檔案損壞。") from exc


def _crop_square(image: Image.Image) -> Image.Image:
    width, height = image.size
    if width == height:
        return image
    side = min(width, height)
    left = (width - side) // 2
    top = (height - side) // 2
    return image.crop((left, top, left + side, top + side))
