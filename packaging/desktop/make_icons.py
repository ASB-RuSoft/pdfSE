"""Генератор иконок pdfSE (PNG) — офлайн, только Pillow.

Запуск:  python packaging/desktop/make_icons.py        (из корня проекта или отсюда)
         QT_QPA_PLATFORM=offscreen python packaging/desktop/make_icons.py --actions
           — дополнительно перегенерировать PNG кнопок из системных глифов
             (заморозка рендера, см. секцию action_icons ниже).

Источник правды — мастер-иконка 512×512 `pdfse_source_512.png` (рядом с этим
скриптом). Все остальные размеры — её LANCZOS-ресайз:

- packaging/desktop/icons/<size>x<size>/apps/pdfSE.png — hicolor-набор для RPM
  (меню приложений, файловый менеджер; ставится в /usr/share/icons/hicolor).
  ВАЖНО: GTK/Cinnamon понимает только каталоги вида `48x48` (freedesktop-конвенция);
  суффикс `px` (`48px`) — KDE-стиль, GTK такие иконки НЕ находит.
- src/pdfse/icons/pdfse_<size>.png — runtime-иконки внутри Python-пакета
  (package_data): иконка окна (левый верхний угол/панель задач) и стартовый
  экран.
- src/pdfse/icons/{drive,net}_<size>.png — fallback-иконки дисков в сайдбаре
  файл-диалога: рисуются кодом (draw_drive/draw_net), без мастер-файла;
  используются, когда системной иконки темы нет (QIcon.fromTheme пуст).

При замене дизайна: положить новый мастер 512×512 в pdfse_source_512.png
и перезапустить этот скрипт.
"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
SOURCE = HERE / "pdfse_source_512.png"

HCOLOR_SIZES = [16, 24, 32, 48, 64, 128, 256, 512]
RUNTIME_SIZES = [16, 24, 32, 48, 64, 128, 256]

_DRIVE_BODY = (120, 144, 156, 255)
_DRIVE_DARK = (69, 90, 100, 255)
_DRIVE_LED = (102, 187, 106, 255)
_NET_GLOBE = (100, 181, 246, 255)
_NET_LINE = (30, 136, 229, 255)


def draw_drive(size: int = 512) -> Image.Image:
    """Глиф жёсткого диска: горизонтальный бокс + щель + индикатор."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([32, 140, 480, 372], radius=48, fill=_DRIVE_BODY)
    d.rounded_rectangle([84, 292, 340, 332], radius=20, fill=_DRIVE_DARK)
    d.ellipse([398, 290, 442, 334], fill=_DRIVE_LED)
    return img


def draw_net(size: int = 512) -> Image.Image:
    """Глиф сети: глобус (шар + меридиан + экватор + две параллели)."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c, r = size // 2, 200
    d.ellipse([c - r, c - r, c + r, c + r], fill=_NET_GLOBE)
    d.ellipse([c - 90, c - r, c + 90, c + r], outline=_NET_LINE, width=16)
    d.line([c - r, c, c + r, c], fill=_NET_LINE, width=16)
    d.arc([c - r, c - 120, c + r, c + 120], start=200, end=340, fill=_NET_LINE, width=16)
    d.arc([c - r, c - 120, c + r, c + 120], start=20, end=160, fill=_NET_LINE, width=16)
    return img




_ACTION_LIGHT = (59, 110, 165, 255)
_ACTION_DARK = (116, 169, 224, 255)
_ACTION_LW = 24


def _action_canvas() -> Image.Image:
    return Image.new("RGBA", (512, 512), (0, 0, 0, 0))


_ACTION_FONT = "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf"


def _draw_text(d: ImageDraw.ImageDraw, cx: float, cy: float, s: str,
               size: int, color) -> None:
    """Текст по центру (cx, cy) — базовая линия/середна строчки."""
    try:
        font = ImageFont.truetype(_ACTION_FONT, size)
    except OSError:
        font = ImageFont.load_default()
    d.text((cx, cy), s, font=font, fill=color, anchor="mm")


def _hash_sym(d: ImageDraw.ImageDraw, cx: float, cy: float, s: float,
              color, w: int) -> None:
    """Решётка «#»: две вертикали (слегка наклонены) + две горизонтали.

    Геометрия (не текст) — читается на малом размере кнопки."""
    off = s * 0.20
    vh = s * 0.52
    hh = s * 0.48
    tilt = s * 0.10
    d.line([cx - off + tilt, cy - vh, cx - off - tilt, cy + vh], fill=color, width=w)
    d.line([cx + off + tilt, cy - vh, cx + off - tilt, cy + vh], fill=color, width=w)
    d.line([cx - hh, cy - off, cx + hh, cy - off], fill=color, width=w)
    d.line([cx - hh, cy + off, cx + hh, cy + off], fill=color, width=w)


ACTION_GLYPHS = {
    "add": "\\u2795",
    "folder": "\\U0001F5BC",
    "camera": "\U0001F4F8",
    "clear": "\U0001F9F9",
    "delete": "\U0001F5D1",
    "sign": "\u270D\uFE0F",
    "save": "\U0001F4BE",
    "search": "\U0001F50E",
    "print": "\U0001F5A8",
    "close": "\\u2715",
    "rotate_ccw": "\\u21BA",
    "rotate_cw": "\\u21BB",
    "watermark": "",
    "page_number": "",
}

ACTION_RENDER_FONTS = "'Noto Color Emoji','Noto Emoji','DejaVu Sans'"
def draw_add_thick(color) -> Image.Image:
    """«Добавить файлы»: жирный плюс (heavy).

    Системный глиф ➕ U+2795 на 16-20px рендерится «кракозяброй» (тонкая
    рамка + мелкий плюс), поэтому иконка рисуется кодом в стиле прочих action-глифов."""
    img = _action_canvas()
    d = ImageDraw.Draw(img)
    w = 76
    d.rounded_rectangle([256 - w // 2, 84, 256 + w // 2, 428], radius=w // 2, fill=color)
    d.rounded_rectangle([84, 256 - w // 2, 428, 256 + w // 2], radius=w // 2, fill=color)
    return img


def draw_folder_plain(color) -> Image.Image:
    """«Добавить папку»: папка с вкладкой (без плюса — «добавление» в контексте ряда)."""
    img = _action_canvas()
    d = ImageDraw.Draw(img)
    lw = _ACTION_LW
    d.line([104, 168, 216, 168], fill=color, width=lw)
    d.line([216, 168, 256, 120], fill=color, width=lw)
    d.line([256, 120, 376, 120], fill=color, width=lw)
    d.line([376, 120, 416, 168], fill=color, width=lw)
    d.rounded_rectangle([80, 168, 432, 408], radius=32, outline=color, width=lw)
    d.line([80, 216, 432, 216], fill=color, width=18)
    return img


def draw_rotate_ccw_thick(color) -> Image.Image:
    """Стрелка поворота «против часовой» (канонический рисунок пары): окружная
    дуга с зазором сверху + треугольный наконечник по направлению вращения.

    Системные ⟲/⟳ (BMP-математический блок) тонкие и рендерятся «кракозяброй» —
    рисуем кодом в стиле action-глифов."""
    import math

    img = _action_canvas()
    d = ImageDraw.Draw(img)
    lw = 56
    r_out = 208
    r_in = r_out - lw
    box_o = [256 - r_out, 256 - r_out, 256 + r_out, 256 + r_out]
    gap = 34
    d.pieslice(box_o, start=90 + gap, end=90 - gap, fill=color)
    d.pieslice([256 - r_in, 256 - r_in, 256 + r_in, 256 + r_in],
               start=90 + gap, end=90 - gap, fill=(0, 0, 0, 0))
    a = math.radians(90 + gap)
    cx, cy = 256 + (r_out + r_in) / 2 * math.cos(a), 256 + (r_out + r_in) / 2 * math.sin(a)
    t = (math.sin(a), -math.cos(a))
    n = (-t[1], t[0])
    tip = (cx + 74 * t[0], cy + 74 * t[1])
    w = 58
    d.polygon([tip, (cx + w * n[0], cy + w * n[1]), (cx - w * n[0], cy - w * n[1])],
              fill=color)
    return img


def draw_watermark(color) -> Image.Image:
    """«Водяной знак» (выбранный дизайн — вариант 10): контур листа + монограмма
    «W» полупрозрачная по центру (эффект водяного знака: видно сквозь лист)."""
    img = _action_canvas()
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([120, 72, 392, 440], radius=28, outline=color, width=_ACTION_LW)
    faint = color[:3] + (int(color[3] * 0.5),)
    _draw_text(d, 256, 252, "W", 210, faint)
    return img


def draw_page_number(color) -> Image.Image:
    """«Нумерация страниц» (выбранный гибрид): контур листа + тонкая решётка «#»
    по центру + голая цифра «1» в правом нижнем углу (без бейджа/кружка).

    «#» — геометрия (читается на 20px); «1» — акцент в углу."""
    img = _action_canvas()
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([120, 72, 392, 440], radius=28, outline=color, width=_ACTION_LW)
    _hash_sym(d, 256, 244, 140, color, w=20)
    _draw_text(d, 348, 386, "1", 72, color)
    return img



DRAWN_GLYPHS = {
    "add": draw_add_thick,
    "folder": draw_folder_plain,
    "rotate_ccw": draw_rotate_ccw_thick,
    "watermark": draw_watermark,
    "page_number": draw_page_number,
}

import math as _math


def draw_gear(color, teeth=8, style="solid", hole=0.32, tooth_h=0.16,
              tooth_w=0.45, inner_ring=False, cross_hole=False, size=512):
    """Шестерёнка: зубчатое колесо + центральное отверстие.

    teeth     — число зубьев; style "solid" — закрашенное колесо, "outline" — контур;
    hole      — радиус центрального отверстия (доля R); cross_hole — крестовина;
    tooth_h   — высота зуба (доля R); tooth_w — ширина зуба (доля шага).
    """
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c = size / 2.0
    r_body = 0.62 * size / 2.0
    r_tip = r_body * (1 + tooth_h)
    lw = max(4, int(size * 0.05))

    def gear_polygon(r_out, r_in):
        pts = []
        step = 2 * _math.pi / teeth
        for i in range(teeth):
            a0 = i * step
            half_tooth = step * tooth_w / 2.0
            half_valley = step / 2.0
            pts.append((c + r_out * _math.cos(a0 - half_tooth), c + r_out * _math.sin(a0 - half_tooth)))
            pts.append((c + r_out * _math.cos(a0 + half_tooth), c + r_out * _math.sin(a0 + half_tooth)))
            va = a0 + step / 2.0
            pts.append((c + r_in * _math.cos(va - half_valley * (1 - tooth_w)), c + r_in * _math.sin(va - half_valley * (1 - tooth_w))))
            pts.append((c + r_in * _math.cos(va + half_valley * (1 - tooth_w)), c + r_in * _math.sin(va + half_valley * (1 - tooth_w))))
        return pts

    poly = gear_polygon(r_tip, r_body)
    if style == "solid":
        d.polygon(poly, fill=color)
    else:
        d.polygon(poly, outline=color)
        for i in range(len(poly)):
            d.line([poly[i], poly[(i + 1) % len(poly)]], fill=color, width=lw)

    r_hole = r_body * hole
    if cross_hole:
        arm = r_hole * 0.42
        d.rectangle([c - arm, c - r_hole, c + arm, c + r_hole], fill=(0, 0, 0, 0))
        d.rectangle([c - r_hole, c - arm, c + r_hole, c + arm], fill=(0, 0, 0, 0))
        if style == "outline":
            for rect in ([c - arm, c - r_hole, c + arm, c + r_hole],
                         [c - r_hole, c - arm, c + r_hole, c + arm]):
                d.rectangle(rect, outline=color, width=lw)
    else:
        box = [c - r_hole, c - r_hole, c + r_hole, c + r_hole]
        if style == "solid":
            d.ellipse(box, fill=(0, 0, 0, 0))
        else:
            d.ellipse(box, outline=color, width=lw)
    if inner_ring and style == "solid":
        rr = r_body * 0.72
        d.ellipse([c - rr, c - rr, c + rr, c + rr], outline=(0, 0, 0, 0), width=0)
        thin = r_body * 0.12
        mask = Image.new("L", (size, size), 0)
        dm = ImageDraw.Draw(mask)
        dm.ellipse([c - rr, c - rr, c + rr, c + rr], fill=255)
        dm.ellipse([c - rr + thin, c - rr + thin, c + rr - thin, c + rr - thin], fill=0)
        img.paste(Image.new("RGBA", (size, size), (0, 0, 0, 0)), (0, 0), mask)
    return img


_TILE_LIGHT = (59, 110, 165, 255)
_TILE_DARK = (116, 169, 224, 255)

GEAR_SETTINGS = dict(teeth=8, style="solid", hole=0.50, tooth_h=0.16,
                     tooth_w=0.5, inner_ring=True)


def render_tile_gear(tile_dir: Path) -> None:
    """Иконка плитки «Настройки» (tile_icons/settings-{light,dark}.png, 256px)."""
    tile_dir.mkdir(parents=True, exist_ok=True)
    for theme, color in (("light", _TILE_LIGHT), ("dark", _TILE_DARK)):
        glyph = draw_gear(color, **GEAR_SETTINGS)
        path = tile_dir / "settings-{}.png".format(theme)
        resize(glyph, 256).save(path)
        print("ok:", path)


GEAR_VARIANTS = [
    dict(teeth=8,  style="solid",   hole=0.34, tooth_h=0.16, tooth_w=0.5),
    dict(teeth=8,  style="outline", hole=0.34, tooth_h=0.16, tooth_w=0.5),
    dict(teeth=6,  style="solid",   hole=0.32, tooth_h=0.20, tooth_w=0.55),
    dict(teeth=6,  style="outline", hole=0.32, tooth_h=0.20, tooth_w=0.55),
    dict(teeth=10, style="solid",   hole=0.30, tooth_h=0.14, tooth_w=0.45),
    dict(teeth=10, style="outline", hole=0.30, tooth_h=0.14, tooth_w=0.45),
    dict(teeth=12, style="solid",   hole=0.28, tooth_h=0.12, tooth_w=0.4),
    dict(teeth=12, style="outline", hole=0.28, tooth_h=0.12, tooth_w=0.4),
    dict(teeth=8,  style="solid",   hole=0.50, tooth_h=0.16, tooth_w=0.5),
    dict(teeth=8,  style="outline", hole=0.50, tooth_h=0.16, tooth_w=0.5),
    dict(teeth=8,  style="solid",   hole=0.34, tooth_h=0.24, tooth_w=0.6),
    dict(teeth=8,  style="outline", hole=0.34, tooth_h=0.24, tooth_w=0.6),
    dict(teeth=9,  style="solid",   hole=0.32, tooth_h=0.18, tooth_w=0.5, inner_ring=True),
    dict(teeth=7,  style="solid",   hole=0.34, tooth_h=0.18, tooth_w=0.55),
    dict(teeth=8,  style="solid",   hole=0.36, tooth_h=0.16, tooth_w=0.5, cross_hole=True),
    dict(teeth=8,  style="outline", hole=0.36, tooth_h=0.16, tooth_w=0.5, cross_hole=True),
    dict(teeth=6,  style="solid",   hole=0.26, tooth_h=0.28, tooth_w=0.6),
    dict(teeth=10, style="solid",   hole=0.44, tooth_h=0.14, tooth_w=0.45),
    dict(teeth=12, style="solid",   hole=0.34, tooth_h=0.10, tooth_w=0.35),
    dict(teeth=8,  style="outline", hole=0.26, tooth_h=0.20, tooth_w=0.45),
]


def render_gear_sheet(out_dir: Path) -> Path:
    """Отрендерить все 20 вариантов шестерёнки (light, 128px) в контактный лист."""
    cell = 140
    cols = 5
    rows = (len(GEAR_VARIANTS) + cols - 1) // cols
    sheet = Image.new("RGBA", (cols * cell, rows * cell), (245, 245, 245, 255))
    from PIL import ImageDraw as _ID
    dd = _ID.Draw(sheet)
    for i, kw in enumerate(GEAR_VARIANTS):
        g = draw_gear((55, 71, 79, 255), **kw)
        g = resize(g, 120)
        x, y = (i % cols) * cell, (i // cols) * cell
        sheet.alpha_composite(g, (x + 10, y + 10))
        dd.text((x + 6, y + 4), str(i + 1), fill=(200, 30, 30, 255))
    path = out_dir / "gear_sheet.png"
    sheet.convert("RGB").save(path)
    return path


def resize(master: Image.Image, size: int) -> Image.Image:
    if master.size != (size, size):
        return master.resize((size, size), Image.Resampling.LANCZOS)
    return master


def main() -> None:
    import sys

    qt_app = None
    if "--actions" in sys.argv:
        from PySide6.QtWidgets import QApplication

        qt_app = QApplication.instance() or QApplication([])

    if not SOURCE.is_file():
        raise SystemExit("нет мастер-иконки: {}".format(SOURCE))
    master = Image.open(SOURCE).convert("RGBA")
    if master.size != (512, 512):
        raise SystemExit(
            "мастер должен быть 512x512, а он {}x{}".format(*master.size)
        )

    for size in HCOLOR_SIZES:
        out = HERE / "icons" / "{}x{}".format(size, size) / "apps"
        out.mkdir(parents=True, exist_ok=True)
        path = out / "pdfSE.png"
        resize(master, size).save(path)
        print("ok:", path)

    runtime_dir = ROOT / "src" / "pdfse" / "icons"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    for size in RUNTIME_SIZES:
        path = runtime_dir / "pdfse_{}.png".format(size)
        resize(master, size).save(path)
        print("ok:", path)

    for key, drawer in (("drive", draw_drive), ("net", draw_net)):
        master_glyph = drawer(512)
        for size in RUNTIME_SIZES:
            path = runtime_dir / "{}_{}.png".format(key, size)
            resize(master_glyph, size).save(path)
            print("ok:", path)

    render_tile_gear(runtime_dir / "tile_icons")

    if qt_app is not None:
        _generate_action_icons(runtime_dir / "action_icons")


def _render_glyph_to_pil(ch: str, px: int):
    """Отрисовать глиф системным Qt (QTextDocument — тот же путь, что кнопки UI)
    и вернуть PIL-изображение, обрезанное по альфе. Требует QGuiApplication."""
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QImage, QPainter, QTextDocument
    from PySide6.QtWidgets import QApplication

    if QApplication.instance() is None:
        raise SystemExit(
            "action-иконки требуют GUI-приложения: запускай так — "
            "QT_QPA_PLATFORM=offscreen python packaging/desktop/make_icons.py")
    doc = QTextDocument()
    doc.setHtml('<span style="font-family:{}; font-size:{}px;">{}</span>'.format(
        ACTION_RENDER_FONTS, px, ch))
    doc.setTextWidth(4 * px)
    img = QImage(4 * px, 4 * px, QImage.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    doc.drawContents(painter)
    painter.end()
    minx, miny, maxx, maxy = img.width(), img.height(), -1, -1
    for y in range(img.height()):
        for x in range(img.width()):
            if img.pixelColor(x, y).alpha() > 8:
                minx = min(minx, x)
                maxx = max(maxx, x)
                miny = min(miny, y)
                maxy = max(maxy, y)
    if maxx < 0:
        return None
    pad = px // 12
    rect = QRectF(max(0, minx - pad), max(0, miny - pad),
                  (maxx - minx) + 2 * pad + 1, (maxy - miny) + 2 * pad + 1)
    cropped = img.copy(rect.toAlignedRect())
    scaled = cropped.scaled(512, 512, Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation)
    qimg = scaled.convertToFormat(QImage.Format_RGBA8888)
    return Image.frombytes("RGBA", (qimg.width(), qimg.height()),
                           bytes(qimg.constBits()), "raw", "RGBA", qimg.bytesPerLine())


def _generate_action_icons(action_dir: Path) -> None:
    """PNG-иконки кнопок UI из системных глифов (заморозка рендера).

    Вызывается из main(); требует QGuiApplication — без GUI-платформы Qt не
    рисует. Глиф, недоступный ни в одном шрифте стека, — ошибка генерации
    (молча положить пустую кнопку нельзя)."""
    action_dir.mkdir(parents=True, exist_ok=True)
    _keys = sorted(ACTION_GLYPHS.keys(),
                   key=lambda k: (0 if (k in DRAWN_GLYPHS or k == "rotate_cw") else 1))
    for key in _keys:
        if key == "rotate_cw":
            continue
        ch = ACTION_GLYPHS[key]
        drawer = DRAWN_GLYPHS.get(key)
        if drawer is not None:
            for theme, color in (("light", _ACTION_LIGHT), ("dark", _ACTION_DARK)):
                glyph = drawer(color)
                for size in RUNTIME_SIZES:
                    path = action_dir / "action_{}_{}_{}.png".format(key, theme, size)
                    resize(glyph, size).save(path)
                    print("ok:", path)
            if key == "rotate_ccw":
                for theme in ("light", "dark"):
                    for size in RUNTIME_SIZES:
                        src = action_dir / "action_rotate_ccw_{}_{}.png".format(theme, size)
                        Image.open(src).transpose(Image.Transpose.FLIP_LEFT_RIGHT).save(
                            action_dir / "action_rotate_cw_{}_{}.png".format(theme, size))
                        print("ok (mirror):", src.name)
            continue
        master_glyph = _render_glyph_to_pil(ch, 256)
        if master_glyph is None:
            raise SystemExit(
                "глиф {!r} ({}) не отрисован ни одним шрифтом стека {} — "
                "допишите шрифт в ACTION_RENDER_FONTS".format(ch, key, ACTION_RENDER_FONTS))
        for size in RUNTIME_SIZES:
            path = action_dir / "action_{}_{}.png".format(key, size)
            resize(master_glyph, size).save(path)
            print("ok:", path)


if __name__ == "__main__":
    main()
