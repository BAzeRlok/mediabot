from io import BytesIO
from textwrap import shorten

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .discovery import clean_overview


def overview(media, width=180):
    text = clean_overview(media.get("overview") or "")
    return shorten(" ".join(text.split()), width=width, placeholder="…")


def with_overview(text, media):
    if not (synopsis := overview(media, width=200)):
        return text
    title, _, details = text.partition("\n")
    return "\n".join(filter(None, (title, synopsis, details)))


def poster_grid(posters):
    tiles = []
    for number, content in posters:
        try:
            with Image.open(BytesIO(content)) as source:
                if source.width * source.height > 16_000_000:
                    continue
                image = ImageOps.contain(source.convert("RGB"), (255, 360))
        except (OSError, ValueError, Image.DecompressionBombError):
            continue
        tiles.append((number, image))
    if not tiles:
        return None
    width, height = 265, 400
    columns = min(2, len(tiles))
    grid = Image.new("RGB", (columns * width, ((len(tiles) + columns - 1) // columns) * height), "#16202a")
    draw = ImageDraw.Draw(grid)
    font = ImageFont.load_default(size=24)
    for index, (number, tile) in enumerate(tiles):
        x, y = index % columns * width, index // columns * height
        grid.paste(tile, (x + (width - tile.width) // 2, y + (365 - tile.height) // 2))
        draw.text((x + width // 2, y + 381), str(number), font=font, fill="white", anchor="mm")
    output = BytesIO()
    grid.save(output, format="JPEG", quality=88)
    return output.getvalue()
