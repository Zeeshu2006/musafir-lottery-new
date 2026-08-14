import io
import os
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

DEFAULT_TICKET_BLUEPRINT = "Taj Lottery Ticket.png"

OUTPUT_FORMAT = "JPEG"
OUTPUT_FILENAME = "ticket.jpg"
JPEG_QUALITY = 88
AVATAR_CACHE_MAX_ITEMS = 2048
MAX_TEXT_FONT_SIZE = 256

# Calibrated for the bundled 1536 x 1024 Taj ticket template.
PROFILE_BOX_RATIO = (1233 / 1536, 126 / 1024, 210 / 1536, 214 / 1024)
# The name sits below the avatar and above the ticket-number label.
USERNAME_BOX_RATIO = (1200 / 1536, 400 / 1024, 280 / 1536, 45 / 1024)
TICKET_NO_BOX_RATIO = (1205 / 1536, 554 / 1024, 270 / 1536, 66 / 1024)
CLAIMED_ON_TEXT_BOX_RATIO = (1205 / 1536, 697 / 1024, 270 / 1536, 77 / 1024)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
Image.MAX_IMAGE_PIXELS = 20_000_000
AVATAR_LAYER_CACHE = {}


def _resolve_blueprint_path(blueprint_path: str):
    if not blueprint_path:
        blueprint_path = DEFAULT_TICKET_BLUEPRINT

    if os.path.isabs(blueprint_path):
        return blueprint_path

    return os.path.join(SCRIPT_DIR, blueprint_path)


@lru_cache(maxsize=16)
def _load_blueprint_cached(real_path: str, modified_time: float):
    with Image.open(real_path) as source:
        img = source.convert("RGB")
    img.load()
    return img


def _get_blueprint_copy(blueprint_path: str):
    real_path = _resolve_blueprint_path(blueprint_path)

    if not os.path.exists(real_path):
        raise FileNotFoundError(
            f"Ticket blueprint not found: {real_path}. "
            f"Put the image in the bot folder and update DEFAULT_TICKET_BLUEPRINT in ticket_maker.py"
        )

    modified_time = os.path.getmtime(real_path)
    return _load_blueprint_cached(real_path, modified_time).copy()


@lru_cache(maxsize=256)
def _font_cached(size: int, bold: bool):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
        "/Library/Fonts/Arial Bold.ttf" if bold else "/Library/Fonts/Arial.ttf",
    ]

    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=size)

    return ImageFont.load_default()


@lru_cache(maxsize=128)
def _avatar_mask(width: int, height: int):
    """Create an elliptical mask that exactly matches the configured PFP box."""
    mask = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse((0, 0, width - 1, height - 1), fill=255)
    return mask


def _ratio_box_to_pixels(box_ratio, width, height):
    x, y, w, h = box_ratio

    return (
        int(round(x * width)),
        int(round(y * height)),
        int(round(w * width)),
        int(round(h * height)),
    )


def _apply_custom_box(default_box, custom_box):
    if not custom_box:
        return default_box

    try:
        custom_x, custom_y, custom_w, custom_h = custom_box
    except Exception:
        return default_box

    x, y, w, h = default_box

    if custom_x is not None:
        x = int(custom_x)

    if custom_y is not None:
        y = int(custom_y)

    if custom_w is not None:
        w = int(custom_w)

    if custom_h is not None:
        h = int(custom_h)

    if w <= 0:
        w = default_box[2]

    if h <= 0:
        h = default_box[3]

    return x, y, w, h


def _get_layout_box(layout, part_name, ratio_box, width, height):
    default_box = _ratio_box_to_pixels(ratio_box, width, height)

    if not isinstance(layout, dict):
        return default_box

    return _apply_custom_box(default_box, layout.get(part_name))


def _fit_font(text, box_w, box_h, bold=True, max_size=100, min_size=12):
    text = str(text)

    for size in range(max_size, min_size - 1, -2):
        font = _font_cached(size, bold)
        bbox = font.getbbox(text)

        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]

        if text_w <= box_w and text_h <= box_h:
            return font

    return _font_cached(min_size, bold)


def _max_font_size_for_box(box, minimum=12):
    """Let a custom field height control its text size without excess work."""
    _, _, _, box_h = box
    return max(minimum, min(MAX_TEXT_FONT_SIZE, int(box_h) - 8))


def _draw_centered_text(
    draw,
    box,
    text,
    fill,
    bold=True,
    max_size=72,
    min_size=12,
    shadow=True,
):
    x, y, w, h = box

    text = str(text)

    font = _fit_font(
        text,
        max(10, w - 12),
        max(10, h - 8),
        bold=bold,
        max_size=max_size,
        min_size=min_size,
    )

    bbox = font.getbbox(text)

    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]

    tx = (w - text_w) // 2
    ty = (h - text_h) // 2 - bbox[1]

    if shadow:
        draw.text((x + tx + 2, y + ty + 2), text, font=font, fill=(0, 0, 0))

    draw.text((x + tx, y + ty), text, font=font, fill=fill[:3])


def _get_avatar_layer(avatar_bytes: bytes, avatar_width: int, avatar_height: int):
    cache_key = (hash(avatar_bytes), len(avatar_bytes), avatar_width, avatar_height)
    cached = AVATAR_LAYER_CACHE.get(cache_key)

    if cached is not None:
        return cached

    if len(AVATAR_LAYER_CACHE) >= AVATAR_CACHE_MAX_ITEMS:
        AVATAR_LAYER_CACHE.clear()

    with Image.open(io.BytesIO(avatar_bytes)) as source:
        avatar = source.convert("RGB")

    avatar = avatar.resize((avatar_width, avatar_height), Image.Resampling.BILINEAR)
    mask = _avatar_mask(avatar_width, avatar_height)
    AVATAR_LAYER_CACHE[cache_key] = (avatar, mask)
    return avatar, mask


def _paste_avatar(base: Image.Image, avatar_bytes: bytes, profile_box):
    x, y, w, h = profile_box

    # Use the whole configured box.  The old renderer used min(w, h), which
    # silently discarded one dimension whenever custom width and height
    # differed, making size commands appear not to work.
    avatar, mask = _get_avatar_layer(avatar_bytes, w, h)
    base.paste(avatar, (x, y), mask)


def generate_ticket(
    avatar_bytes: bytes,
    username: str,
    ticket_no: int,
    claim_time_text: str,
    blueprint_path: str = None,
    layout: dict = None,
):
    img = _get_blueprint_copy(blueprint_path)

    width, height = img.size

    profile_box = _get_layout_box(
        layout,
        "pfp",
        PROFILE_BOX_RATIO,
        width,
        height,
    )

    username_box = _get_layout_box(
        layout,
        "uname",
        USERNAME_BOX_RATIO,
        width,
        height,
    )

    ticket_no_box = _get_layout_box(
        layout,
        "tnum",
        TICKET_NO_BOX_RATIO,
        width,
        height,
    )

    claimed_on_box = _get_layout_box(
        layout,
        "dtime",
        CLAIMED_ON_TEXT_BOX_RATIO,
        width,
        height,
    )

    draw = ImageDraw.Draw(img)

    _paste_avatar(img, avatar_bytes, profile_box)

    _draw_centered_text(
        draw,
        username_box,
        username[:30],
        (101, 67, 33, 255),
        True,
        _max_font_size_for_box(username_box, 24),
        14,
        False,
    )

    _draw_centered_text(
        draw,
        ticket_no_box,
        f"#{ticket_no:05d}",
        (101, 67, 33, 255),
        True,
        _max_font_size_for_box(ticket_no_box, 24),
        16,
        True,
    )

    _draw_centered_text(
        draw,
        claimed_on_box,
        claim_time_text,
        (101, 67, 33, 255),
        True,
        _max_font_size_for_box(claimed_on_box, 18),
        12,
        True,
    )

    output = io.BytesIO()

    if OUTPUT_FORMAT.upper() == "JPEG":
        img.save(
            output,
            format="JPEG",
            quality=JPEG_QUALITY,
            optimize=False,
            progressive=False,
            subsampling=0,
        )

    else:
        img.convert("RGB").save(
            output,
            format="PNG",
            optimize=False,
            compress_level=1,
        )

    output.seek(0)
    return output
