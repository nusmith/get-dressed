import base64
import threading
from pathlib import PurePosixPath
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from api.auth import get_user_id_from_request
from api.closet_store import closet_item_payload, fetch_closet_rows, save_closet_item, update_metadata, user_brands
from api.config import ALLOWED_ORIGINS
from api.cutout import cut_out_on_white, warm_up
from api.email_import import router as email_router
from api.taxonomy import DETAIL_KEYS, ItemDetails, clean_item_details, taxonomy_payload
from api.item_style import describe_item, describe_missing, suggest_details
from api.style_analysis import analyze_closet
from api.outfits import SuggestOutfitRequest, suggest_outfit

app = FastAPI(title="Closet API")

# About 20 MB of base64, for a photo up to the 15 MB the model is sent.
MAX_IMAGE_DATA_LENGTH = 21_000_000

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

app.include_router(email_router)


@app.on_event("startup")
def load_cutout_model() -> None:
    # In the background, so the API is up straight away even while the model first downloads.
    threading.Thread(target=warm_up, daemon=True).start()


class UploadPayload(BaseModel):
    filename: str
    name: str
    content_type: str
    image_data: str
    user_id: str | None = None
    details: ItemDetails | None = None


class SuggestDetailsPayload(BaseModel):
    image_data: str = Field(max_length=MAX_IMAGE_DATA_LENGTH)
    name: str = Field(default="", max_length=200)


def decode_image_data(image_data: str) -> bytes:
    """Bytes from base64 image data, with or without a data: URL prefix."""
    if "," in image_data:
        image_data = image_data.split(",", 1)[1]
    try:
        return base64.b64decode(image_data)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="image_data is not valid base64") from exc


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "closet-api"}


@app.get("/closet/taxonomy")
def get_closet_taxonomy() -> dict[str, Any]:
    return taxonomy_payload()


@app.get("/closet/brands")
def get_user_closet_brands(request: Request) -> dict[str, list[str]]:
    """Brands already used in the caller's closet, for the brand dropdown. Private to each user."""
    user_id = get_user_id_from_request(request)
    return {"brands": user_brands(user_id)}


@app.get("/closet")
def get_user_closet(request: Request, background_tasks: BackgroundTasks) -> dict[str, Any]:
    user_id = get_user_id_from_request(request)
    rows = fetch_closet_rows(user_id)
    # Describe any photos that have no description yet (a run that failed after saving).
    background_tasks.add_task(describe_missing, user_id, rows)
    return {"items": [closet_item_payload(row) for row in rows]}


class UpdateDetailsPayload(BaseModel):
    details: ItemDetails


@app.patch("/closet/{item_id}")
def update_closet_item_details(request: Request, item_id: str, payload: UpdateDetailsPayload) -> dict[str, Any]:
    """Replace an item's brand/category/subcategory/size. Name, photo and source are not editable here."""
    user_id = get_user_id_from_request(request)
    details = clean_item_details(payload.details.model_dump(), known_brands=user_brands(user_id))

    def replace_details(existing: dict[str, Any]) -> dict[str, Any]:
        # Keep everything that isn't a detail (source, Gmail import info); cleared details are removed.
        # Saving the details confirms them, so none count as auto-filled any more.
        return {k: v for k, v in existing.items() if k not in DETAIL_KEYS and k != "auto_filled"} | details

    if update_metadata(user_id, item_id, replace_details) is None:
        raise HTTPException(status_code=404, detail="Closet item not found")
    return {"id": item_id, **{k: details.get(k) for k in DETAIL_KEYS}}


@app.get("/closet/analysis")
def get_closet_analysis(request: Request, background_tasks: BackgroundTasks) -> dict[str, Any]:
    """Colors, dressiness, seasons, categories, brands and gaps across the caller's closet."""
    user_id = get_user_id_from_request(request)
    rows = fetch_closet_rows(user_id)
    # The analysis is built from photo descriptions, so describe any that are missing for next time.
    background_tasks.add_task(describe_missing, user_id, rows)
    return analyze_closet(rows)


@app.post("/closet/suggest_details")
def suggest_closet_item_details(request: Request, payload: SuggestDetailsPayload) -> dict[str, Any]:
    """Brand, category, subcategory and size guessed from a photo, to pre-fill the upload form."""
    user_id = get_user_id_from_request(request)
    image_bytes = decode_image_data(payload.image_data)
    try:
        details = suggest_details(user_id, image_bytes, payload.name)
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Couldn't read details from the photo") from exc
    return {k: details.get(k) for k in DETAIL_KEYS}


@app.post("/upload")
def upload_image(request: Request, payload: UploadPayload, background_tasks: BackgroundTasks) -> dict[str, Any]:
    # resolve the authenticated Supabase user id from the provided Bearer token
    user_id = get_user_id_from_request(request)
    details = (
        clean_item_details(payload.details.model_dump(), known_brands=user_brands(user_id))
        if payload.details
        else {}
    )

    image_bytes = decode_image_data(payload.image_data)
    image_path, content_type = payload.filename, payload.content_type

    # Keep just the item, on white. If that fails or finds nothing, the photo is saved as it was.
    try:
        cutout = cut_out_on_white(image_bytes)
    except Exception as exc:
        print(f"[cutout] background removal failed for {image_path}: {exc}")
        cutout = None
    if cutout is not None:
        image_bytes, content_type = cutout, "image/jpeg"
        image_path = str(PurePosixPath(image_path).with_suffix(".jpg"))

    saved = save_closet_item(
        user_id=user_id,
        name=payload.name,
        image_path=image_path,
        image_bytes=image_bytes,
        content_type=content_type,
        source="manual",
        metadata=details,
    )
    # Runs after the response is sent, so describing the photo doesn't slow the upload down.
    background_tasks.add_task(
        describe_item, user_id, saved["closet"]["id"], payload.name, image_path, image_bytes
    )

    return {
        "status": "ok",
        "path": image_path,
        "name": payload.name,
        "closet": saved["closet"],
        "storage_response": saved["storage_response"],
    }


@app.post("/outfits/suggest")
def suggest_user_outfit(
    request: Request, payload: SuggestOutfitRequest, background_tasks: BackgroundTasks
) -> dict[str, Any]:
    """One outfit from the caller's closet. Also used to shuffle it or swap out a single piece."""
    user_id = get_user_id_from_request(request)
    rows = fetch_closet_rows(user_id)
    # Undescribed items are picked by name alone; describe them for next time.
    background_tasks.add_task(describe_missing, user_id, rows)
    return suggest_outfit(rows, payload)
