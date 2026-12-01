"""Raster exports from the simple SVG master. Developer-only dependency: Pillow."""
from pathlib import Path
import re
import xml.etree.ElementTree as ET
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
ICONS = ROOT / "web/icons"


def build():
    svg = ET.parse(ICONS / "favicon.svg").getroot()
    scale = 4
    image = Image.new("RGB", (512 * scale, 512 * scale), "#171b19")
    draw = ImageDraw.Draw(image)
    for element in svg:
        if element.tag.endswith("title"):
            continue
        children = list(element) if element.tag.endswith("g") else [element]
        for shape in children:
            if shape.tag.endswith("rect"):
                x, y, width, height = (float(shape.get(k, 0)) * scale for k in ("x", "y", "width", "height"))
                color = shape.get("fill", element.get("fill", "#171b19"))
                draw.rounded_rectangle((x, y, x + width, y + height), radius=float(shape.get("rx", 0)) * scale, fill=color)
            elif shape.tag.endswith("path"):
                # The master uses a single relative straight stroke for the accent.
                x, y, dx, dy = map(float, re.findall(r"-?\d+(?:\.\d+)?", shape.get("d")))
                points = [(x * scale, y * scale), ((x + dx) * scale, (y + dy) * scale)]
                width = int(float(shape.get("stroke-width")) * scale)
                color = shape.get("stroke")
                draw.line(points, fill=color, width=width)
                for px, py in points:
                    r = width / 2
                    draw.ellipse((px - r, py - r, px + r, py + r), fill=color)
    for name, size in (("favicon-32.png", 32), ("apple-touch-icon.png", 180), ("icon-192.png", 192), ("icon-512.png", 512)):
        image.resize((size, size), Image.Resampling.LANCZOS).save(ICONS / name)
    image.resize((512, 512), Image.Resampling.LANCZOS).save(ICONS / "favicon.ico", sizes=[(16, 16), (32, 32), (48, 48)])


if __name__ == "__main__":
    build()
