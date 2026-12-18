#!/usr/bin/env python3
"""
tools/make_icons.py - draw the app icon and write every size the app needs.

The artwork is code rather than a checked-in master image so that a colour
tweak is a one-line edit followed by a re-run, and so no binary needs to be
kept in sync by hand.  Run it after changing anything below:

    python3 tools/make_icons.py

Writes:
    ui/static/icon.png      512px, used as the page favicon
    ui/static/favicon.ico   16-256px, for browsers that still ask for it
    assets/PhotoLibrary.png 1024px master
    assets/PhotoLibrary.ico Windows: taskbar, window corner, shortcuts
    assets/PhotoLibrary.icns  macOS: the .app bundle's Dock icon
"""
from __future__ import annotations

import os
import sys

from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Sampled from ui/static/style.css so the icon and the window agree.
ACCENT = (91, 157, 255)      # --accent
ACCENT2 = (30, 74, 150)      # a touch darker than --accent2, for the gradient
INK = (16, 22, 34)
PAPER = (255, 255, 255)
SUN = (255, 200, 90)
HILL = (84, 192, 138)        # --ok
HILL2 = (46, 140, 99)

S = 1024                     # master size
SS = 4                       # supersampling factor; everything is drawn at S*SS


def _rounded(size, radius, fill):
    """A rounded-square mask/layer at full supersampled resolution."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(img).rounded_rectangle((0, 0, size - 1, size - 1),
                                          radius=radius, fill=fill)
    return img


def _gradient(size, top, bottom):
    """Vertical linear gradient, drawn one row at a time then stretched.

    Building it 1px wide and resizing is both faster and smoother than
    drawing size rows at supersampled scale.
    """
    strip = Image.new("RGB", (1, 256))
    px = strip.load()
    for y in range(256):
        t = y / 255
        px[0, y] = tuple(round(a + (b - a) * t) for a, b in zip(top, bottom))
    return strip.resize((size, size), Image.BICUBIC).convert("RGBA")


def _photo(w, h, radius, angle, fill, border=None):
    """One photo card: a white rounded rectangle, optionally rotated."""
    pad = max(w, h)                      # room for the corners to swing into
    card = Image.new("RGBA", (w + pad, h + pad), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    box = (pad // 2, pad // 2, pad // 2 + w, pad // 2 + h)
    d.rounded_rectangle(box, radius=radius, fill=fill,
                        outline=border, width=6 * SS if border else 0)
    if angle:
        card = card.rotate(angle, resample=Image.BICUBIC, expand=False)
    return card


def draw() -> Image.Image:
    n = S * SS
    r = int(n * 0.22)                    # squircle-ish; matches macOS/Windows

    # -- background ------------------------------------------------------
    icon = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    bg = _gradient(n, ACCENT, ACCENT2)
    icon.paste(bg, (0, 0), _rounded(n, r, (255, 255, 255, 255)))

    # -- the stack -------------------------------------------------------
    # Two tilted cards peek out behind the front one: "a library", not "a
    # photo".  They are dimmed rather than pure white so the front card still
    # reads as the subject at 16px.
    cw, ch = int(n * 0.56), int(n * 0.46)
    cr = int(n * 0.045)
    for angle, dx, shade in ((-10, -int(n * 0.085), 140), (10, int(n * 0.085), 180)):
        card = _photo(cw, ch, cr, angle, (255, 255, 255, shade))
        icon.alpha_composite(card, ((n - card.width) // 2 + dx,
                                    (n - card.height) // 2 - int(n * 0.035)))

    # -- the front photo -------------------------------------------------
    fw, fh = int(n * 0.62), int(n * 0.50)
    fx, fy = (n - fw) // 2, (n - fh) // 2 + int(n * 0.03)
    front = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))
    ImageDraw.Draw(front).rounded_rectangle((0, 0, fw - 1, fh - 1),
                                            radius=cr, fill=PAPER)

    # Its contents are clipped to the card by compositing through the card's
    # own alpha, which keeps the rounded corners exact at every size.
    inset = int(n * 0.022)
    scene = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scene)
    ix0, iy0, ix1, iy1 = inset, inset, fw - inset, fh - inset
    sd.rectangle((ix0, iy0, ix1, iy1), fill=(232, 240, 252, 255))
    sun_r = int(fh * 0.13)
    sun_c = (ix0 + int((ix1 - ix0) * 0.26), iy0 + int((iy1 - iy0) * 0.28))
    sd.ellipse((sun_c[0] - sun_r, sun_c[1] - sun_r,
                sun_c[0] + sun_r, sun_c[1] + sun_r), fill=SUN)
    base = iy1
    sd.polygon([(ix0, base), (ix0 + int((ix1 - ix0) * 0.42), iy0 + int((iy1 - iy0) * 0.42)),
                (ix0 + int((ix1 - ix0) * 0.78), base)], fill=HILL2)
    sd.polygon([(ix0 + int((ix1 - ix0) * 0.34), base),
                (ix0 + int((ix1 - ix0) * 0.70), iy0 + int((iy1 - iy0) * 0.54)),
                (ix1, base)], fill=HILL)
    # Clip the scene to the inset rounded area of the card.
    clip = Image.new("L", (fw, fh), 0)
    ImageDraw.Draw(clip).rounded_rectangle((ix0, iy0, ix1 - 1, iy1 - 1),
                                           radius=int(cr * 0.6), fill=255)
    front.paste(scene, (0, 0), clip)

    # A soft drop shadow under the front card, so the stack has depth on both
    # light and dark desktops.
    shadow = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (fx, fy + int(n * 0.018), fx + fw, fy + fh + int(n * 0.018)),
        radius=cr, fill=(*INK, 130))
    shadow = shadow.filter(_blur(int(n * 0.016)))
    icon.alpha_composite(shadow)
    icon.alpha_composite(front, (fx, fy))

    return icon.resize((S, S), Image.LANCZOS)


def _blur(radius):
    from PIL import ImageFilter
    return ImageFilter.GaussianBlur(radius)


def main() -> int:
    master = draw()
    out = {
        "assets/PhotoLibrary.png": 1024,
        "ui/static/icon.png": 512,
    }
    for rel, size in out.items():
        path = os.path.join(ROOT, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        img = master if size == S else master.resize((size, size), Image.LANCZOS)
        img.save(path)
        print("wrote", rel)

    # bitmap_format="bmp" is not a detail to drop.  Pillow otherwise stores
    # every entry PNG-compressed, and .NET's System.Drawing.Icon - which is
    # what pywebview's WinForms backend hands the file to - rejects those at
    # the small sizes.  It throws from inside the Form constructor, so the
    # failure is a window that never finishes opening rather than a bad icon.
    ico_sizes = [(s, s) for s in (16, 24, 32, 48, 64, 128, 256)]
    for rel in ("assets/PhotoLibrary.ico", "ui/static/favicon.ico"):
        master.save(os.path.join(ROOT, rel), sizes=ico_sizes,
                    bitmap_format="bmp")
        print("wrote", rel)

    # Pillow writes .icns itself; no Xcode tooling required, so this stays
    # runnable from Windows or Linux when someone regenerates the set.
    icns = os.path.join(ROOT, "assets/PhotoLibrary.icns")
    try:
        master.save(icns, format="ICNS")
        print("wrote assets/PhotoLibrary.icns")
    except Exception as e:                                   # pragma: no cover
        print(f"could not write .icns ({e}); macOS bundle will fall back",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
