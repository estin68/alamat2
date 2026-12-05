"""Draw the saved selection and its numbered frontages on the local georeferenced imagery."""
from io import BytesIO

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from shapely import transform
from shapely.geometry import shape

from facade_index import project_road
from satellite_frontage import raster_for


COLORS = {"verified": "#74ffb5", "inferred": "#ffcb68", "pending": "#e5eef2",
          "conflict": "#ff9289", "gap": "#e8b3ff"}


def selection_map(report, route=None):
    area = shape(report["geometry"])
    if route is None:
        scope, project, coordinate, _ = project_road(area, ())
    else:
        project, coordinate = route.project, route.coordinate
        scope = transform(area, project, interleaved=False)
    left, bottom, right, top = scope.bounds
    width = 1000
    scale = min(width / (right - left + 20), 700 / (top - bottom + 20))
    height = max(335, round((top - bottom + 20) * scale))
    west = (left + right - width / scale) / 2
    north = (top + bottom + height / scale) / 2
    canvas = Image.new("RGB", (width, height + 95), "#1a302e")
    raster = raster_for(area)
    if raster:
        xs, ys = np.meshgrid(west + (np.arange(width) + .5) / scale, north - (np.arange(height) + .5) / scale)
        pixels = Image.fromarray(raster.sample(xs, ys, coordinate))
        canvas.paste(pixels, (0, 48), pixels.getchannel("A"))
    draw = ImageDraw.Draw(canvas)
    title_font = ImageFont.load_default(size=23)
    font = ImageFont.load_default(size=15)
    def screen(x, y):
        return round((x-west)*scale), 48 + round((north-y)*scale)

    outlines = [(s, transform(shape(s["geometry"]), project, interleaved=False)) for s in report["households"]]
    draw.line([screen(*xy) for xy in scope.exterior.coords], fill="#40c7ff", width=5)
    for slot, outline in outlines:
        for piece in getattr(outline, "geoms", [outline]):
            draw.line([screen(*xy) for xy in piece.exterior.coords], fill=COLORS[slot["status"]], width=3)
    for slot, outline in outlines:
        status = slot["status"]
        label = {"verified": str(slot["number"]), "inferred": "~"+str(slot["number"]), "gap": "?",
                 "conflict": "!", "pending": "#"+str(slot.get("order", ""))}[status]
        p = outline.intersection(scope).representative_point()
        if p.is_empty:
            continue
        x, y = screen(p.x, p.y)
        x = max(24, min(width-24, x))
        y = max(60, min(height+34, y))
        box = draw.textbbox((x,y), label, font=font, anchor="mm")
        draw.rounded_rectangle((box[0]-3, box[1]-2, box[2]+3, box[3]+2), radius=3, fill="#16312c")
        draw.text((x,y), label, font=font, anchor="mm", fill=COLORS[status])
    street = report["street"]
    label = report.get("streetLabel", street)
    title = f"{label} (map: {street})" if label != street else street
    draw.text((16, 10), title, font=title_font, fill="white")
    credit = "Satellite imagery © Google" if raster else "Satellite imagery unavailable"
    draw.text((width-16, 15), credit, font=font, anchor="ra", fill="white")
    legend = {
        "road_unavailable": "Blue outline = saved selection     Household count unavailable in the current road catalogue",
        "cold_survey": "Blue outline = saved selection     # = locally counted home     ? = undivided     House numbers withheld",
    }.get(report.get("scopeStatus"), "Blue outline = selection     # = home in row     Green = directly read     ~ = inferred     ! = conflict     ? = undivided")
    draw.text((16, height+61), legend, font=font, fill="white")
    out = BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue()
