"""Rank catalogue articles for an employee to confirm at receiving."""
import base64
import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from openai import APIError
from PIL import Image, ImageOps, ImageStat, ImageChops

from recovery.intake_ui import normalize_article
from recovery.llm import _client, _jpeg_data_url, api_key, model_name, photo_model_available

NO_MATCH = "No reliable photo match. Try a clear label photo, enter the article number, or search below."


def _thumbnail(raw):
    with Image.open(BytesIO(raw)) as image:
        return ImageOps.pad(ImageOps.exif_transpose(image).convert("RGB"), (32, 32), color="white")


def photo_candidates(raw, catalog):
    with Image.open(BytesIO(raw)) as image:
        detail = ImageOps.contain(ImageOps.exif_transpose(image).convert("L"), (128, 128))
    if ImageStat.Stat(detail).stddev[0] < 5:
        return [], "This photo has too little detail. Retake it or enter the article number."
    query = _thumbnail(raw)
    references = []
    for product in catalog.products:
        path = catalog.root / (product.get("image") or "")
        if path.is_file():
            thumb = _thumbnail(path.read_bytes())
            distance = sum(ImageStat.Stat(ImageChops.difference(query, thumb)).mean)
            references.append((distance, product["article_id"]))
    # Offline comparison recognises near-duplicates only. A nearest neighbour always
    # exists even for an unrelated object, especially against catalogue white backgrounds.
    close = [article for distance, article in sorted(references) if distance <= 6]
    fallback = (close, "Reference photo match · verify the article variant") if close else ([], NO_MATCH)
    if not photo_model_available():
        return fallback

    roster = [(p["article_id"], p["name"], p.get("variant", "")) for p in catalog.products]
    prompt = (
        "Identify the main piece of furniture using visible shape, configuration and distinctive features. "
        "Colour alone is insufficient. If several products are visible and the target is unclear, abstain. "
        "Return JSON with view (whole_item, article_label, detail_only, ambiguous or unrelated), "
        "printed_article (only an actually legible article number, else null), and articles "
        "(at most three plausible catalogue IDs, strongest first). For detail_only, ambiguous or unrelated "
        "return no articles. Do not infer dimensions or hidden features. Catalogue: " + json.dumps(roster)
    )
    try:
        if api_key():
            answer = _client().responses.create(model=model_name(), input=[{"role": "user", "content": [
                {"type": "input_text", "text": prompt}, {"type": "input_image", "image_url": _jpeg_data_url(raw)}
            ]}]).output_text
        else:
            from recovery.codex import infer
            with TemporaryDirectory() as folder:
                image = Path(folder) / "furniture.jpg"
                image.write_bytes(base64.b64decode(_jpeg_data_url(raw).split(",", 1)[1]))
                answer, _ = infer(prompt, image, folder)
        result = json.loads(answer.strip().removeprefix("```json").removesuffix("```").strip())
        if not isinstance(result, dict):
            raise ValueError("Invalid match result")
        if result.get("view") == "article_label":
            printed = normalize_article(str(result.get("printed_article") or ""))
            if printed in catalog.products_by_id:
                return [printed], "Article read from photo · compare the number with the label"
            return [], NO_MATCH
        if result.get("view") != "whole_item":
            return [], NO_MATCH
        ids = result["articles"]
        if not isinstance(ids, list) or any(not isinstance(i, str) or i not in catalog.products_by_id for i in ids):
            raise ValueError("Invalid article suggestions")
        if not ids:
            return [], NO_MATCH
        return list(dict.fromkeys(ids))[:3], "AI suggestions · check the size and variant"
    except (RuntimeError, APIError, OSError, ValueError, TypeError, KeyError):
        return fallback
