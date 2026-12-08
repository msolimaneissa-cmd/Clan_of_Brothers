"""Image size and resource-lifetime tests restricted to synthetic image data."""
import io

import pytest
from PIL import Image

import image_resources


def _png_bytes(size, color="white"):
    buffer = io.BytesIO()
    with Image.new("RGB", size, color) as image:
        image.save(buffer, format="PNG")
    payload = buffer.getvalue()
    buffer.close()
    return payload


def test_open_rgba_bytes_accepts_configured_limits_and_converts_image():
    payload = _png_bytes((12, 8), color="red")
    with image_resources.open_rgba_bytes(
            payload, max_pixels=96, max_dimension=12) as decoded:
        assert decoded.mode == "RGBA"
        assert decoded.size == (12, 8)
        assert decoded.getpixel((0, 0)) == (255, 0, 0, 255)


def test_open_rgba_bytes_rejects_oversized_and_invalid_inputs():
    with pytest.raises(OSError):
        with image_resources.open_rgba_bytes(b"not a png"):
            pass
    with pytest.raises(ValueError):
        with image_resources.open_rgba_bytes(_png_bytes((13, 8)), max_dimension=12):
            pass
    with pytest.raises(ValueError):
        with image_resources.open_rgba_bytes(_png_bytes((12, 9)), max_pixels=100):
            pass
    with pytest.raises(ValueError):
        with image_resources.open_rgba_bytes(_png_bytes((1, 1)), max_dimension=True):
            pass


def test_paste_circular_avatar_closes_temporaries_and_pastes_pixels():
    canvas = Image.new("RGBA", (12, 12), (0, 0, 0, 0))
    try:
        image_resources.paste_circular_avatar(canvas, _png_bytes((4, 4), color="blue"), (2, 2), 8)
        assert canvas.getpixel((6, 6)) == (0, 0, 255, 255)
        assert canvas.getpixel((2, 2)) == (0, 0, 0, 0)
    finally:
        canvas.close()


def test_encode_rgb_png_returns_owned_buffer_with_rgb_copy():
    image = Image.new("RGBA", (16, 10), (1, 2, 3, 255))
    try:
        encoded = image_resources.encode_rgb_png(image)
        try:
            with Image.open(encoded) as decoded:
                assert decoded.mode == "RGB"
                assert decoded.size == (16, 10)
                decoded.load()
        finally:
            encoded.close()
        assert image.mode == "RGBA"
        assert image.size == (16, 10)
    finally:
        image.close()


def test_load_rgba_asset_closes_source_file_and_limits_dimensions(tmp_path):
    path = tmp_path / "asset.png"
    path.write_bytes(_png_bytes((4, 3)))
    image = image_resources.load_rgba_asset(path, max_pixels=12, max_dimension=4)
    try:
        assert image.mode == "RGBA"
        assert image.size == (4, 3)
        with pytest.raises(ValueError):
            image_resources.load_rgba_asset(path, max_dimension=3)
    finally:
        image.close()
