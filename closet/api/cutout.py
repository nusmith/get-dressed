"""Cut the background out of a clothing photo, leaving the item on plain white."""

import io
import threading

from PIL import Image, ImageOps

# A general-purpose model (~170 MB, downloaded to ~/.u2net on first use) that copes with
# clothes laid flat, hung up or on a hanger.
MODEL_NAME = "isnet-general-use"
# Bigger photos are scaled down first: the model works at ~1024 px, so extra pixels only cost time.
MAX_SIDE = 2048
# White space left around the item, as a share of its longer side.
MARGIN = 0.08
# Pixels this opaque or more count as part of the item when finding its bounds.
ALPHA_THRESHOLD = 32

_session = None
_session_lock = threading.Lock()


def _get_session():
    global _session
    with _session_lock:
        if _session is None:
            from rembg import new_session  # imported here so the API starts without loading onnxruntime

            _session = new_session(MODEL_NAME)
        return _session


def warm_up() -> None:
    """Load (and on first run, download) the model so the first upload isn't slow."""
    try:
        _get_session()
    except Exception as exc:
        print(f"[cutout] model warm-up failed: {exc}")


def cut_out_on_white(image_bytes: bytes) -> bytes | None:
    """JPEG of the item cropped and centered on white, or None when no item could be found
    (in which case the original photo should be kept).
    """
    from rembg import remove

    image = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert("RGB")
    image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)

    cut = remove(image, session=_get_session())  # RGBA, background made transparent
    alpha = cut.getchannel("A")
    bounds = alpha.point(lambda a: 255 if a >= ALPHA_THRESHOLD else 0).getbbox()
    if bounds is None:
        return None

    item = cut.crop(bounds)
    pad = round(max(item.size) * MARGIN)
    canvas = Image.new("RGB", (item.width + 2 * pad, item.height + 2 * pad), "white")
    canvas.paste(item, (pad, pad), mask=item.getchannel("A"))

    out = io.BytesIO()
    canvas.save(out, format="JPEG", quality=90)
    return out.getvalue()
