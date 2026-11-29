"""Redraw a clothing photo as just the item on plain white, with OpenAI's image edit endpoint.

Runs in the background after an item is saved, since an edit can take up to a minute. The item keeps
its original photo until the cutout is ready; then image_path points at the cutout and the original
stays in storage, recorded as metadata.original_image_path.
"""

import base64
import io
from pathlib import PurePosixPath

import httpx
from PIL import Image, ImageOps

from api.closet_store import update_metadata
from api.config import CUTOUT_MODEL, OPENAI_API_KEY
from api.supabase_client import db

OPENAI_EDITS_URL = "https://api.openai.com/v1/images/edits"
# Bump when the prompt or settings change. Recorded with each cutout, so a backfill can find items
# that have none yet, or an older one.
CUTOUT_VERSION = 1
# Photos are scaled down to this before sending; the output is at most ~1.5k px anyway.
MAX_SIDE = 1536
PROMPT = (
    "Turn this into a clean product photo of the clothing item: the item alone, centered, on a pure "
    "white (#FFFFFF) background with soft, even lighting. Keep the item exactly as it is, with the same "
    "shape, color, fabric, pattern, print, logos, text and details; don't add, remove or restyle anything. "
    "Remove everything else, such as people, hands, hangers, furniture, floors and other items. If someone "
    "is wearing it, show just the garment, as if on an invisible mannequin."
)


def _jpeg_for_upload(image_bytes: bytes) -> bytes:
    image = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert("RGB")
    image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=90)
    return out.getvalue()


def make_cutout(image_bytes: bytes) -> bytes:
    """JPEG of the item alone on white. Raises when the photo can't be read or OpenAI fails."""
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY is not configured")
    resp = httpx.post(
        OPENAI_EDITS_URL,
        headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
        files={"image[]": ("item.jpg", _jpeg_for_upload(image_bytes), "image/jpeg")},
        data={
            "model": CUTOUT_MODEL,
            "prompt": PROMPT,
            "size": "auto",
            "quality": "medium",
            "background": "opaque",
            "output_format": "jpeg",
            "output_compression": "90",
        },
        timeout=180.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"OpenAI image edit error {resp.status_code}: {resp.text[:500]}")
    data = resp.json().get("data") or []
    if not data or not data[0].get("b64_json"):
        raise RuntimeError("OpenAI image edit returned no image")
    return base64.b64decode(data[0]["b64_json"])


def cut_out_item(user_id: str, item_id: str, image_path: str, image_bytes: bytes) -> None:
    """Make the item's cutout and point the item at it. Never raises: this runs after the response is
    sent, and on failure the item simply keeps its original photo.
    """
    try:
        cutout = make_cutout(image_bytes)
        cutout_path = str(PurePosixPath(image_path).with_name(f"{PurePosixPath(image_path).stem}-cutout.jpg"))
        db().storage.from_("images").upload(
            path=cutout_path, file=cutout, file_options={"content-type": "image/jpeg"}
        )
        db().table("closet").update({"image_path": cutout_path}).eq("id", item_id).eq("user_id", user_id).execute()
        update_metadata(
            user_id,
            item_id,
            lambda existing: existing | {"original_image_path": image_path, "cutout_version": CUTOUT_VERSION},
        )
    except Exception as exc:
        print(f"[cutout] cutting out {item_id} failed: {exc}")
