"""Fit vendor constraints before approval, without changing the master image."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO

from PIL import Image, ImageOps

MAX_BYTES = 12 * 1024 * 1024
MAX_PIXELS = 25_000_000
FORMATS = {"JPEG", "PNG", "WEBP"}
IMAGE_CHANNELS = {"wordpress", "facebook", "instagram", "linkedin"}
WORDPRESS_TARGET = 300_000


class ImageInputError(ValueError):
    pass


@dataclass(frozen=True)
class ImageFile:
    data: bytes
    format: str
    size: tuple[int, int]
    operations: tuple[str, ...] = ()

    @property
    def mime(self):
        return Image.MIME[self.format]

    @property
    def metadata(self):
        width, height = self.size
        return {"width": width, "height": height, "ratio": round(width / height, 5),
                "format": self.format, "bytes": len(self.data), "sha256": sha256(self.data).hexdigest(),
                "operations": self.operations}


def inspect_image(data):
    if len(data) > MAX_BYTES:
        raise ImageInputError("La imagen supera el límite de 12 MiB.")
    with Image.open(BytesIO(data)) as image:
        if image.format not in FORMATS or image.width * image.height > MAX_PIXELS:
            raise ImageInputError("Solo se admiten JPEG, PNG y WebP de hasta 25 megapíxeles.")
        if getattr(image, "n_frames", 1) != 1:
            raise ImageInputError("Adjunta una imagen estática para la publicación editorial.")
        original = ImageFile(data, image.format, image.size)
        image.verify()
    return original


def _encode(image, format_name, quality):
    output = BytesIO()
    options = {"optimize": True, "quality": quality} if format_name == "JPEG" else {}
    if format_name == "WEBP":
        options = {"quality": quality, "method": 4}
    elif format_name == "PNG":
        options = {"optimize": True}
    if image.info.get("icc_profile"):
        options["icc_profile"] = image.info["icc_profile"]
    image.save(output, format_name, **options)
    return output.getvalue()


def _render(original, image, format_name, *, max_width=None, target=None, oriented=False):
    operations = ["exif_transpose"] if oriented else []
    if format_name != original.format:
        operations.append(f"convert_to_{format_name.lower()}")
    if format_name == "JPEG" and ("A" in image.getbands() or "transparency" in image.info):
        rgba = image.convert("RGBA")
        # Composite existing transparent pixels only. The image bounds do not change.
        background = Image.new("RGBA", rgba.size, "white")
        image = Image.alpha_composite(background, rgba).convert("RGB")
        if rgba.info.get("icc_profile"):
            image.info["icc_profile"] = rgba.info["icc_profile"]
        operations.append("flatten_alpha_on_white")
    elif format_name == "JPEG" and image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
        operations.append("convert_color_to_rgb")
    if max_width and image.width > max_width:
        image = _scale_width(image, max_width)
        operations.append("resize_proportional")

    if not operations and (target is None or len(original.data) <= target):
        return original
    qualities = (90, 84, 76, 68) if target else (90,)
    data = b""
    # Keep a floor on resolution for a soft size target. Never distort or pad.
    while True:
        for quality in qualities:
            data = _encode(image, format_name, quality)
            if target is None or len(data) <= target:
                break
        if target is None or len(data) <= target or image.width <= 640:
            break
        image = _scale_width(image, max(640, round(image.width * 0.8)))
        if "resize_proportional" not in operations:
            operations.append("resize_proportional")
    if not operations:
        operations.append("compress")
    return ImageFile(data, format_name, image.size, tuple(operations))


def _scale_width(image, width):
    return image.resize((width, max(1, round(image.height * width / image.width))), Image.Resampling.LANCZOS)


def prepare_images(data, channels):
    """Return original bytes and independent upload variants for selected channels."""
    original = inspect_image(data)
    variants = {}
    blocked = {}
    with Image.open(BytesIO(data)) as image:
        oriented = image.getexif().get(274, 1) in range(2, 9)
        pixels = ImageOps.exif_transpose(image) if oriented else image
        for channel in sorted(set(channels) & IMAGE_CHANNELS):
            output_format = original.format
            width_limit = target = None
            if channel == "instagram":
                width, height = pixels.size
                if width < round(0.8 * height) or width > round(1.91 * height):
                    blocked[channel] = ("Instagram requiere una proporción entre 4:5 y 1,91:1 "
                                        "para fotos del feed. Usa otro encuadre para Instagram.")
                    continue
                output_format, width_limit, target = "JPEG", 1440, 8_000_000
            elif channel == "wordpress" and len(data) > WORDPRESS_TARGET:
                output_format = ("WEBP" if "A" in pixels.getbands() or "transparency" in pixels.info else "JPEG")
                target = WORDPRESS_TARGET
            elif channel in ("facebook", "linkedin") and output_format == "WEBP":
                output_format = "PNG" if "A" in pixels.getbands() or "transparency" in pixels.info else "JPEG"
            if channel == "facebook":
                target = 10_000_000
                if len(data) > target and output_format == "PNG" and "A" not in pixels.getbands() and "transparency" not in pixels.info:
                    output_format = "JPEG"
            variant = _render(original, pixels, output_format, max_width=width_limit, target=target, oriented=oriented)
            if channel in ("facebook", "instagram") and len(variant.data) > target:
                blocked[channel] = "La imagen supera el límite de tamaño de este canal."
                continue
            if channel == "wordpress" and not oriented and len(variant.data) >= len(data):
                variant = original
            variants[channel] = variant
    return original, variants, blocked


def optimize_temp_image(data, max_dimension, target):
    """Optional transport optimization only. Transparent originals stay intact."""
    original = inspect_image(data)
    with Image.open(BytesIO(data)) as image:
        if "A" in image.getbands() or "transparency" in image.info:
            return original
        oriented = image.getexif().get(274, 1) in range(2, 9)
        pixels = ImageOps.exif_transpose(image) if oriented else image
        width_limit = min(pixels.width, round(max_dimension * pixels.width / max(pixels.size)))
        optimized = _render(original, pixels, "JPEG", max_width=max(1, width_limit),
                            target=target, oriented=oriented)
        return optimized if len(optimized.data) < len(data) else original
