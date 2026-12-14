from __future__ import annotations

import io
import random
import sys
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.editorial import EditorialError, begin, digest
from core.editorial_images import WORDPRESS_TARGET, prepare_images
from core.social_text import LIMITS, normalize_social_text, text_length


def image_bytes(format_name, size, mode="RGB", color=(149, 62, 18), **options):
    buffer = io.BytesIO()
    Image.new(mode, size, color).save(buffer, format_name, **options)
    return buffer.getvalue()


@pytest.mark.parametrize(("format_name", "size"), [
    ("PNG", (960, 960)), ("JPEG", (960, 960)), ("WEBP", (960, 960)),
    ("JPEG", (1600, 900)), ("PNG", (1146, 600)), ("PNG", (800, 1000)), ("PNG", (900, 1600)),
])
def test_image_variants_preserve_framing_and_master(format_name, size):
    data = image_bytes(format_name, size)
    master, variants, blocked = prepare_images(data, ["facebook", "instagram", "wordpress", "linkedin"])
    assert master.data == data and master.size == size
    assert variants["wordpress"].data == data
    if size == (900, 1600):
        assert set(blocked) == {"instagram"}
        assert set(variants) == {"facebook", "linkedin", "wordpress"}
    else:
        assert not blocked and variants["instagram"].format == "JPEG"
        assert variants["instagram"].size == (size if size[0] <= 1440 else (1440, 810))
    for candidate in variants.values():
        with Image.open(io.BytesIO(candidate.data)) as actual:
            assert actual.size == candidate.size and actual.format == candidate.format
            assert actual.width / actual.height == pytest.approx(size[0] / size[1], abs=.002)
            for point in [(0, 0), (actual.width - 1, actual.height - 1), (actual.width // 2, actual.height // 2)]:
                assert actual.convert("RGB").getpixel(point) == pytest.approx((149, 62, 18), abs=4)


def test_alpha_stays_in_master_and_flattens_only_in_instagram():
    original = image_bytes("PNG", (400, 400), "RGBA", (16, 200, 21, 0))
    master, variants, _ = prepare_images(original, ["facebook", "instagram", "wordpress"])
    assert master.data == variants["facebook"].data == variants["wordpress"].data == original
    final = variants["instagram"]
    with Image.open(io.BytesIO(final.data)) as image:
        assert image.getpixel((0, 0)) == (255, 255, 255)
        assert image.size == (400, 400)
    assert "flatten_alpha_on_white" in final.operations


def test_exif_orientation_is_applied_before_review_and_ratio_check():
    exif = Image.Exif()
    exif[274] = 6
    original = image_bytes("JPEG", (500, 400), exif=exif)
    master, variants, _ = prepare_images(original, ["facebook", "instagram"])
    assert master.data == original
    for variant in variants.values():
        with Image.open(io.BytesIO(variant.data)) as actual:
            assert actual.size == (400, 500)
            assert actual.getexif().get(274) is None
        assert "exif_transpose" in variant.operations


def test_wordpress_size_target_does_not_change_master_or_other_channels():
    size = (1200, 1200)
    image = Image.frombytes("RGB", size, random.Random(12).randbytes(3 * size[0] * size[1]))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    original = buffer.getvalue()
    master, variants, _ = prepare_images(original, ["facebook", "wordpress"])
    assert master.data == variants["facebook"].data == original
    wp = variants["wordpress"]
    assert len(wp.data) <= WORDPRESS_TARGET and wp.size[0] == wp.size[1]


@pytest.mark.parametrize(("source", "expected"), [
    ("**Reconocer una bicicleta no es lo mismo.**", "Reconocer una bicicleta no es lo mismo."),
    ("# Titular\n\n- **Primero**\n- _Segundo_\n\n---\n\n~~Tachado~~",
     "Titular\n\n- Primero\n- Segundo\n\n\n\nTachado"),
    ("\U0001f680 #IA @dani: [Enlace](https://site.test/a_(b)?x=1&y=2)",
     "\U0001f680 #IA @dani: Enlace (https://site.test/a_(b)?x=1&y=2)"),
    ("3 * 5, pre-entrenado, foo_bar, https://site.test/a*b*c",
     "3 * 5, pre-entrenado, foo_bar, https://site.test/a*b*c"),
    ("<strong>Texto</strong> <https://site.test/a_b> y `x -= 1`", "Texto https://site.test/a_b y x -= 1"),
    ("**texto en\ndos líneas**", "texto en\ndos líneas"),
    ("```py\nx = 3 * 5\n```", "x = 3 * 5"),
    (r"\*asteriscos literales\*", r"\*asteriscos literales\*"),
    ("[Art\u00edculo]([WORDPRESS_URL])", "Art\u00edculo ([WORDPRESS_URL])"),
    ("[Fuente][ref]\n\n[ref]: https://example.com/a_(b)", "Fuente (https://example.com/a_(b))\n\n"),
])
def test_normalization_is_loss_aware_and_idempotent(source, expected):
    assert normalize_social_text(source) == expected
    assert normalize_social_text(expected) == expected


def test_preparation_hashes_sanitized_copy_and_preserves_wordpress():
    item = {"id": "test", "contenido_markdown": "**Texto editorial original**"}
    channels = {channel: {"text": "**Texto**"} for channel in LIMITS}
    channels["wordpress"] = {"title": "Título", "content": "<p><strong>Texto</strong></p>"}
    begin(item, channels, "editor")
    editorial = item["editorial"]
    assert all(editorial["payloads"][channel] == {"text": "Texto"} for channel in LIMITS)
    assert channels["facebook"]["text"] == "**Texto**"
    assert editorial["payloads"]["wordpress"] == channels["wordpress"]
    assert editorial["payload_hash"] == digest(editorial["payloads"])
    assert item["contenido_markdown"] == "**Texto editorial original**"


@pytest.mark.parametrize("channel", sorted(LIMITS))
def test_character_limit_applies_after_normalization(channel):
    length = LIMITS[channel]
    item = {"id": "test", "contenido_markdown": "Texto"}
    begin(item, {channel: {"text": "**" + "a" * length + "**"}}, "editor")
    assert len(item["editorial"]["payloads"][channel]["text"]) == length
    with pytest.raises(EditorialError, match="límite"):
        begin(item, {channel: {"text": "a" * (length + 1)}}, "editor")


def test_x_uses_shortened_url_and_unicode_weights():
    assert text_length("x", "\U0001f469\u200d\U0001f4bb 日 https://site.test/" + "a" * 250) == 29
    assert text_length("x", "[WORDPRESS_URL]") == 23
    assert text_length("x", "Más aud.io/prueba") == 27
