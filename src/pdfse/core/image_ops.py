"""Изображения: фильтры (ЧБ, яркость/контраст/насыщенность/резкость), загрузка
любых форматов (вкл. HEIC/HEIF) и «изображение → PDF».

Ключевые моменты:
- ``ImageOps.exif_transpose`` обязателен: HEIC из телефонов приходит с EXIF-поворотом;
- ICC-профиль (Display P3 и др.) конвертируется в sRGB — иначе «розоватый» цвет;
- альфа-канал сплющивается на белый фон (в PDF прозрачности нет).
"""

import io
import logging
import threading
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Union

import fitz
from PIL import Image, ImageCms, ImageEnhance, ImageFile, ImageOps

from . import PdfStudioError
from .pdf_ops import _open_reader
from .render import _open_doc

log = logging.getLogger(__name__)

ImageFile.LOAD_TRUNCATED_IMAGES = True

PathLike = Union[str, Path]

_MIN_FACTOR = 0.0
_MAX_FACTOR = 2.0


def to_grayscale(img: Image.Image) -> Image.Image:
    """Цвет → ЧБ (режим L). Вход не изменяется."""
    if img.mode == "L":
        return img.copy()
    return img.convert("L")


def adjust(
    img: Image.Image,
    brightness: float = 1.0,
    contrast: float = 1.0,
    saturation: float = 1.0,
    sharpness: float = 1.0,
) -> Image.Image:
    """Фильтры с коэффициентами 0…2 (1.0 — без изменений). Вход не изменяется."""
    for name, value in (
        ("яркость", brightness),
        ("контраст", contrast),
        ("насыщенность", saturation),
        ("резкость", sharpness),
    ):
        if not (_MIN_FACTOR <= value <= _MAX_FACTOR):
            raise PdfStudioError(
                "Коэффициент «{}» должен быть в диапазоне 0…2: {}".format(name, value)
            )
    result = img.copy()
    if brightness != 1.0:
        result = ImageEnhance.Brightness(result).enhance(brightness)
    if contrast != 1.0:
        result = ImageEnhance.Contrast(result).enhance(contrast)
    if saturation != 1.0:
        result = ImageEnhance.Color(result).enhance(saturation)
    if sharpness != 1.0:
        result = ImageEnhance.Sharpness(result).enhance(sharpness)
    return result


def _has_exif_rotation(img: Image.Image) -> bool:
    try:
        exif = img.getexif()
    except Exception:
        return False
    if not exif:
        return False
    orientation = exif.get(0x0112)
    return orientation is not None and orientation != 1


def _convert_color_profile(img: Image.Image) -> Image.Image:
    """ICC-профиль изображения (Display P3, AdobeRGB…) → sRGB."""
    profile_bytes = img.info.get("icc_profile")
    if not profile_bytes:
        return img
    try:
        src = ImageCms.ImageCmsProfile(io.BytesIO(profile_bytes))
        dst = ImageCms.createProfile("sRGB")
        mode = img.mode
        if mode == "CMYK":
            mode = "RGB"
        return ImageCms.profileToProfile(
            img, src, dst, renderingIntent=ImageCms.Intent.PERCEPTUAL, outputMode=mode
        )
    except Exception as exc:
        log.warning("Не удалось применить ICC-профиль (%s); использую изображение как есть", exc)
        return img


def _jpeg_truncated(path: Path) -> bool:
    """True, если в хвосте JPEG нет EOI-маркера (FFD9) — файл обрезан по передаче.

    В scan-данных baseline/progressive JPEG байт FF экранируется парой FF 00,
    поэтому последовательность FFD9 внутри потока невозможна и встречается
    только как маркер конца изображения. Читаем хвост (64 КБ): у целого файла
    FFD9 находится в самом конце; если кодировщик дописал служебные данные ПОСЛЕ
    EOI, они тоже укладываются в это окно — тогда просто идёт медленный путь
    (перекодирование), что безвредно.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return True
    with open(path, "rb") as fh:
        fh.seek(max(0, size - 65536))
        tail = fh.read()
    return b"\xff\xd9" not in tail


def _flatten_alpha(img: Image.Image) -> Image.Image:
    """Прозрачность → белый фон, результат RGB."""
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(background, rgba).convert("RGB")
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def load_image(path: PathLike) -> Image.Image:
    """Читает изображение любого поддерживаемого формата (вкл. HEIC/HEIF).

    Применяет EXIF-поворот, конвертирует ICC-профиль в sRGB, сплющивает альфу.
    Результат — RGB (или L для ч/б), готов к вставке в PDF.
    """
    p = Path(path)
    if not p.is_file():
        raise PdfStudioError("Файл не найден", file=str(p))
    try:
        img = Image.open(str(p))
        img.load()
    except Exception as exc:
        raise PdfStudioError(
            "Не удалось открыть изображение (неизвестный или повреждённый формат): {}".format(exc),
            file=str(p),
        ) from exc
    img = ImageOps.exif_transpose(img)
    if img.mode == "CMYK" and not img.info.get("icc_profile"):
        img = img.convert("RGB")
    img = _convert_color_profile(img)
    img = _flatten_alpha(img)
    return img


def _encode_for_pdf(img: Image.Image, jpeg_quality: int = 90) -> bytes:
    """Обработанное изображение → байты для PDF: меньшее из lossless-PNG и JPEG (q=90).

    Для скриншотов/текста выигрывает PNG (lossless); для фото — JPEG в разы меньше
    (реальные HEIC-фото: 5 шт. ~2MB -> PDF ~2.3MB вместо ~14MB при чистом PNG).
    """
    b_png = io.BytesIO()
    img.save(b_png, format="PNG")
    b_jpg = io.BytesIO()
    (img if img.mode == "RGB" else img.convert("RGB")).save(
        b_jpg, format="JPEG", quality=jpeg_quality
    )
    png = b_png.getvalue()
    jpg = b_jpg.getvalue()
    return jpg if len(jpg) < len(png) else png


_A4_W_PT = 595.28
_A4_H_PT = 841.89


def a4_page_size(orientation: Optional[str], img_w: Optional[int] = None,
                 img_h: Optional[int] = None) -> tuple:
    """Размер A4-страницы в пунктах (ширина, высота).

    orientation: "portrait" — книжная, "landscape" — альбомная, None — авто по
    соотношению сторон изображения (legacy; нужны img_w/img_h).
    """
    if orientation == "landscape":
        return _A4_H_PT, _A4_W_PT
    if orientation == "portrait":
        return _A4_W_PT, _A4_H_PT
    if img_w is not None and img_h is not None and img_w > img_h:
        return _A4_H_PT, _A4_W_PT
    return _A4_W_PT, _A4_H_PT


def place_on_a4(img_w: int, img_h: int, page_w_pt: float, page_h_pt: float) -> tuple:
    """Размещение изображения на A4-странице (пункты): (scale, x0, y0).

    Вписать ВНУТРЬ страницы БЕЗ растягивания малых изображений (scale ≤ 1);
    x — всегда по центру; y — по центру сверху («как в документах»), кроме
    альбомной страницы, которую изображение заполняет (тогда — по центру).
    Те же правила, что и в images_to_pdf (превью изображения должно совпадать
    с результатом сохранения).
    """
    scale = min(page_w_pt / img_w, page_h_pt / img_h, 1.0)
    w, h = img_w * scale, img_h * scale
    x0 = (page_w_pt - w) / 2.0
    if page_w_pt > page_h_pt and scale < 1.0:
        y0 = (page_h_pt - h) / 2.0
    else:
        y0 = 0.0
    return scale, x0, y0


def images_to_pdf(
    images: Sequence[PathLike],
    out: PathLike,
    on_progress: Optional[Callable[[int, int], None]] = None,
    page_format: Optional[str] = None,
    orientation: Optional[str] = None,
) -> Path:
    """Изображения → PDF, по одному на страницу (порядок как в списке).

    Целый JPEG без EXIF-поворота/профиля/альфы встраивается без перекодирования
    (обрезанный — перекодируется, см. _jpeg_truncated);
    остальное обрабатывается (load_image) и вставляется в меньшем из lossless-PNG
    или JPEG q90 (фото — JPEG, скриншоты — PNG).
    page_format=None — размер страницы из DPI метаданных изображения (по умолчанию 72 dpi);
    "a4" — страница A4, изображение вписывается ВНУТРЬ страницы БЕЗ растягивания
    малых изображений (масштаб ≤ 1): книжная страница — по центру сверху («как в
    документах»), альбомная — по центру, если изображение заполняет страницу,
    иначе тоже по центру сверху. Для операторского кейса «фото писем/заявлений →
    единый PDF» страницы обязаны быть A4.
    orientation (только с page_format="a4"): "portrait" — книжная, "landscape" —
    альбомная; None — авто по соотношению сторон фото (legacy).
    on_progress(done_images, total_images).
    """
    if page_format not in (None, "a4"):
        raise PdfStudioError(
            "Неизвестный формат страниц: {} (допустимы: без параметра или 'a4')".format(page_format)
        )
    if orientation not in (None, "portrait", "landscape"):
        raise PdfStudioError(
            "Неизвестная ориентация: {} (допустимы: None, 'portrait', 'landscape')".format(orientation)
        )
    if orientation is not None and page_format != "a4":
        raise PdfStudioError("Ориентация задаётся только для формата A4")
    image_list = list(images)
    if not image_list:
        raise PdfStudioError("Список изображений пуст")
    out_p = Path(out)
    doc = fitz.open()
    try:
        for path in image_list:
            p = Path(path)
            if not p.is_file():
                raise PdfStudioError("Файл не найден", file=str(p))
            try:
                raw = Image.open(str(p))
                raw.load()
            except Exception as exc:
                raise PdfStudioError(
                    "Не удалось открыть изображение: {}".format(exc), file=str(p)
                ) from exc
            fast_path = (
                p.suffix.lower() in (".jpg", ".jpeg")
                and raw.mode in ("RGB", "L")
                and not _has_exif_rotation(raw)
                and not raw.info.get("icc_profile")
                and not _jpeg_truncated(p)
            )
            dpi = 72.0
            if fast_path:
                stream = p.read_bytes()
                dpi_info = raw.info.get("dpi")
                if dpi_info:
                    dpi = float(dpi_info[0]) or 72.0
                img_size = raw.size
            else:
                img = load_image(p)
                stream = _encode_for_pdf(img)
                dpi_info = img.info.get("dpi")
                if dpi_info:
                    dpi = float(dpi_info[0]) or 72.0
                img_size = img.size
            if page_format == "a4":
                width_pt, height_pt = a4_page_size(orientation, *img_size)
                scale, x0, y0 = place_on_a4(*img_size, width_pt, height_pt)
                w, h = img_size[0] * scale, img_size[1] * scale
                rect = fitz.Rect(x0, y0, x0 + w, y0 + h)
            else:
                width_pt = max(1.0, img_size[0] / dpi * 72.0)
                height_pt = max(1.0, img_size[1] / dpi * 72.0)
                rect = None
            page = doc.new_page(width=width_pt, height=height_pt)
            page.insert_image(rect if rect is not None else page.rect, stream=stream)
            if on_progress is not None:
                on_progress(len(doc), len(image_list))
        try:
            out_p.parent.mkdir(parents=True, exist_ok=True)
            doc.save(str(out_p))
        except Exception as exc:
            raise PdfStudioError("Не удалось записать PDF: {}".format(exc), file=str(out_p)) from exc
    finally:
        doc.close()
    return out_p


def _encode_filtered_image(img: Image.Image, jpeg_quality: int = 85) -> bytes:
    """Отфильтрованная страница → байты для Page.insert_image.

    Всегда JPEG (DCTDecode): insert_image сохраняет JPEG-сжатие как есть, но
    PNG-кодирование НЕ сохраняет — пишет декодированные пиксели БЕЗ фильтра
    (raw w*h*ncomp). Поэтому сравнение «меньшее из PNG/JPEG» по размеру ПОТОКА
    неверно: на текстовой странице PNG=57KB < JPEG=130KB, а в PDF это 2.1MB
    (вход 905KB → выход 4.9MB). Для фото-сканов JPEG и так меньше
    lossless-PNG — единое правило работает для обоих случаев.
    """
    b = io.BytesIO()
    if img.mode != "RGB":
        img.convert("RGB").save(b, format="JPEG", quality=jpeg_quality)
    else:
        img.save(b, format="JPEG", quality=jpeg_quality)
    return b.getvalue()


def _filtered_page_image(
    doc, page_num: int, dpi: int, grayscale: bool, brightness: float, contrast: float,
    saturation: float, sharpness: float,
) -> Image.Image:
    """Страница (1-based) → отфильтрованное изображение."""
    pix = doc[page_num - 1].get_pixmap(
        matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0), alpha=False
    )
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    if grayscale:
        img = to_grayscale(img)
    return adjust(img, brightness=brightness, contrast=contrast, saturation=saturation, sharpness=sharpness)


def apply_filters(
    src: PathLike,
    out: PathLike,
    brightness: float = 1.0,
    contrast: float = 1.0,
    saturation: float = 1.0,
    sharpness: float = 1.0,
    grayscale: bool = False,
    pages: Optional[Sequence[int]] = None,
    dpi: int = 150,
    password: Optional[str] = None,
    ask_password=None,
    cancel_event: Optional[threading.Event] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Path:
    """Применяет фильтры (ЧБ/ползунки) к PDF: ко всем страницам или выбранным.

    Все страницы: документ перерисовывается (страница → изображение с фильтром).
    Часть страниц: оригинальные страницы копируются (pypdf), выбранные заменяются
    отфильтрованными изображениями.
    on_progress(done_pages, total_pages).
    """
    p = Path(src)
    if not p.is_file():
        raise PdfStudioError("Файл не найден", file=str(p))
    out_p = Path(out)
    adjust(Image.new("RGB", (1, 1)), brightness=brightness, contrast=contrast,
           saturation=saturation, sharpness=sharpness)
    doc = _open_doc(p, password, ask_password)
    try:
        total = len(doc)
        if pages is None:
            page_nums = list(range(1, total + 1))
        else:
            page_nums = list(pages)
            for num in page_nums:
                if num < 1 or num > total:
                    raise PdfStudioError(
                        "Страница {} вне документа (страниц: {})".format(num, total), file=str(p)
                    )
        filtered_set = set(page_nums)
        result = fitz.open()
        try:
            if len(filtered_set) == total:
                for num in range(1, total + 1):
                    if cancel_event is not None and cancel_event.is_set():
                        raise PdfStudioError("Операция отменена")
                    img = _filtered_page_image(doc, num, dpi, grayscale, brightness, contrast,
                                               saturation, sharpness)
                    page = doc[num - 1]
                    new_page = result.new_page(width=page.rect.width, height=page.rect.height)
                    new_page.insert_image(new_page.rect, stream=_encode_filtered_image(img))
                    if on_progress is not None:
                        on_progress(num, total)
            else:
                from pypdf import PdfReader, PdfWriter

                reader = _open_reader(p, password, ask_password)
                writer = PdfWriter()
                for page in reader.pages:
                    writer.add_page(page)
                for seq, num in enumerate(sorted(filtered_set, reverse=True), start=1):
                    if cancel_event is not None and cancel_event.is_set():
                        raise PdfStudioError("Операция отменена")
                    img = _filtered_page_image(doc, num, dpi, grayscale, brightness, contrast,
                                               saturation, sharpness)
                    page = doc[num - 1]
                    tmp = fitz.open()
                    try:
                        new_page = tmp.new_page(width=page.rect.width, height=page.rect.height)
                        new_page.insert_image(new_page.rect, stream=_encode_filtered_image(img))
                        page_bytes = io.BytesIO()
                        tmp.save(page_bytes)
                    finally:
                        tmp.close()
                    other = PdfReader(io.BytesIO(page_bytes.getvalue()), strict=False)
                    writer.remove_page(num - 1)
                    writer.insert_page(other.pages[0], num - 1)
                    if on_progress is not None:
                        on_progress(seq, len(filtered_set))
                try:
                    out_p.parent.mkdir(parents=True, exist_ok=True)
                    with out_p.open("wb") as fh:
                        writer.write(fh)
                except Exception as exc:
                    raise PdfStudioError(
                        "Не удалось записать PDF: {}".format(exc), file=str(out_p)
                    ) from exc
                return out_p
            try:
                out_p.parent.mkdir(parents=True, exist_ok=True)
                result.save(str(out_p))
            except Exception as exc:
                raise PdfStudioError("Не удалось записать PDF: {}".format(exc), file=str(out_p)) from exc
        finally:
            result.close()
    finally:
        doc.close()
    return out_p


__all__ = [
    "to_grayscale", "adjust", "load_image", "images_to_pdf", "apply_filters",
    "a4_page_size", "place_on_a4",
]
