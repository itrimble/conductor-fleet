"""Render the product mark as packaged operating-system icons."""
from pathlib import Path
import re
from xml.etree.ElementTree import parse

from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
MARK = ROOT / "conductor_fleet/web/mark.svg"


def render():
    n = 2048
    square = Image.new("L", (n,n))
    ImageDraw.Draw(square).rounded_rectangle((132,132,n-132,n-132), radius=400, fill=255)
    shadow = Image.new("RGBA", (n,n))
    shadow.paste((1, 12, 24, 85), (0, 34, n, n+34), square.filter(ImageFilter.GaussianBlur(28)))
    base = Image.new("RGBA", (n,n))
    brush = ImageDraw.Draw(base)
    for y in range(n):
        part = 1 - y/n
        brush.line([(0,y), (n,y)], fill=(7 + round(15*part), 20 + round(26*part), 32 + round(28*part)))
    brush.rounded_rectangle((133,133,n-133,n-133), radius=399, outline=(68,94,112), width=5)
    shadow.paste(base,(0,0),square)
    mark = Image.new("RGBA", (n,n))
    for path in parse(MARK).getroot().findall("{http://www.w3.org/2000/svg}path"):
        coords = [int(x)*21 + 352 for x in re.findall(r"\d+", path.attrib["d"])]
        ImageDraw.Draw(mark).polygon(list(zip(coords[::2],coords[1::2],strict=True)), path.attrib["fill"])
    shadow.alpha_composite(mark)
    return shadow.resize((1024,1024),Image.Resampling.LANCZOS)


def icons(out):
    out.mkdir(exist_ok=True, parents=True)
    icon = render()
    icon.save(out / "Conductor.icns")
    icon.save(out / "Conductor.ico", sizes=[(n,n) for n in (16,24,32,48,64,128,256)])
    icon.save(out / "Conductor.png")


if __name__ == "__main__":
    icons(ROOT / "build/icons")
