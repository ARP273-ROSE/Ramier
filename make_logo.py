#!/usr/bin/env python3
"""Logo de Ramier : UNE source SVG (logo.svg), tout le reste en est rendu.

    QT_QPA_PLATFORM=offscreen python make_logo.py      (PyQt6 + Pillow)

Un pigeon ramier (collier vert et blanc) qui porte un pli, sur fond
ardoise. Sorties : logo.svg (la source),
logo_{16,32,64,128,256,512,1024}.png, logo.png (= 256), logo.ico (installeur
Windows, multi-tailles) et logo.icns (macOS).
"""
import sys
from pathlib import Path

ICI = Path(__file__).resolve().parent
ARDOISE, ARDOISE_SOMBRE, PLUME, PLUME_OMBRE, VERT, BLANC, BEC, PAPIER = (
    "#3B4C63", "#26313F", "#DCE2EA", "#AEB9C6", "#2FB58A", "#FFFFFF", "#E8A23A", "#F7F3EA")


def construire_svg() -> str:
    n = 512
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<svg width="{n}" height="{n}" viewBox="0 0 {n} {n}" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <linearGradient id="fond" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="{ARDOISE}"/>
      <stop offset="100%" stop-color="{ARDOISE_SOMBRE}"/>
    </linearGradient>
  </defs>
  <rect x="16" y="16" width="480" height="480" rx="96" fill="url(#fond)"/>
  <!-- le pli : une feuille au coin corné, portée sous le ramier -->
  <g transform="rotate(-8 300 372)">
    <path d="M232 318 h108 l34 34 v92 h-142 z" fill="{PAPIER}"/>
    <path d="M340 318 v34 h34 z" fill="{PLUME_OMBRE}"/>
    <rect x="252" y="370" width="98" height="9" rx="4" fill="{PLUME_OMBRE}"/>
    <rect x="252" y="392" width="78" height="9" rx="4" fill="{PLUME_OMBRE}"/>
    <rect x="252" y="414" width="90" height="9" rx="4" fill="{PLUME_OMBRE}"/>
  </g>
  <!-- aile arrière -->
  <path d="M250 220 C 300 120, 380 84, 452 92 C 420 140, 380 196, 300 244 Z" fill="{PLUME_OMBRE}"/>
  <!-- corps -->
  <path d="M120 230 C 150 190, 230 186, 300 214 C 350 234, 392 262, 420 300
           C 370 300, 330 296, 290 300 C 220 308, 150 290, 120 262 Z" fill="{PLUME}"/>
  <!-- queue -->
  <path d="M400 282 L 470 300 L 462 318 L 392 304 Z" fill="{PLUME_OMBRE}"/>
  <!-- tête -->
  <circle cx="140" cy="216" r="44" fill="{PLUME}"/>
  <path d="M98 208 L 70 220 L 100 226 Z" fill="{BEC}"/>
  <circle cx="134" cy="206" r="8" fill="{ARDOISE_SOMBRE}"/>
  <!-- collier du ramier : reflet vert et tache blanche -->
  <path d="M150 248 C 168 236, 176 212, 172 192" fill="none" stroke="{VERT}" stroke-width="12" stroke-linecap="round"/>
  <path d="M172 252 C 186 240, 192 226, 190 212" fill="none" stroke="{BLANC}" stroke-width="10" stroke-linecap="round"/>
  <!-- aile avant, levée -->
  <path d="M206 226 C 230 128, 300 64, 380 48 C 368 110, 330 186, 262 250 Z" fill="{BLANC}"/>
  <path d="M232 214 C 262 150, 300 112, 344 92" fill="none" stroke="{PLUME_OMBRE}" stroke-width="6" stroke-linecap="round"/>
</svg>
'''


def rendre(svg: Path, sortie: Path, taille: int) -> None:
    from PyQt6.QtCore import QRectF
    from PyQt6.QtGui import QImage, QPainter
    from PyQt6.QtSvg import QSvgRenderer
    img = QImage(taille, taille, QImage.Format.Format_ARGB32)
    img.fill(0)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    QSvgRenderer(str(svg)).render(p, QRectF(0, 0, taille, taille))
    p.end()
    img.save(str(sortie), "PNG")


def main():
    from PyQt6.QtWidgets import QApplication
    app = QApplication(sys.argv)  # noqa: F841 — requis pour le rendu
    svg = ICI / "logo.svg"
    svg.write_text(construire_svg(), encoding="utf-8")
    for taille in (16, 32, 64, 128, 256, 512, 1024):
        rendre(svg, ICI / f"logo_{taille}.png", taille)
    (ICI / "logo.png").write_bytes((ICI / "logo_256.png").read_bytes())
    from PIL import Image
    img = Image.open(ICI / "logo_1024.png").convert("RGBA")
    img.save(ICI / "logo.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                                      (64, 64), (128, 128), (256, 256)])
    img.save(ICI / "logo.icns")
    print("logo.svg -> logo_*.png, logo.png, logo.ico, logo.icns")


if __name__ == "__main__":
    main()
