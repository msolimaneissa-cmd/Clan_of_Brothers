"""Explicit Pillow image lifetimes and input bounds for card rendering."""
from contextlib import contextmanager
from io import BytesIO

_MAX_AVATAR_BYTES = 2 * 1024 * 1024
_MAX_AVATAR_PIXELS = 1024 * 1024
_MAX_AVATAR_DIMENSION = 1024
_MAX_ASSET_DIMENSION = 4096
_MAX_AVATAR_SIZE = 512


def load_rgba_asset(path, *, max_pixels=4_000_000,
                    max_dimension=_MAX_ASSET_DIMENSION):
    """Load an RGBA copy while closing Pillow's file-backed source immediately."""
    from PIL import Image

    with Image.open(path) as source:
        _validate_dimensions(
            source.size, max_pixels=max_pixels, max_dimension=max_dimension)
        source.load()
        converted = source.convert("RGBA")
    return converted


@contextmanager
def open_rgba_bytes(data, *, max_bytes=_MAX_AVATAR_BYTES,
                    max_pixels=_MAX_AVATAR_PIXELS,
                    max_dimension=_MAX_AVATAR_DIMENSION):
    """Yield a decoded RGBA image and close both image and byte stream on exit."""
    from PIL import Image

    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("Image bytes are required")
    if not data or len(data) > max_bytes:
        raise ValueError("Image payload exceeds its safe byte limit")
    stream = BytesIO(data)
    try:
        with Image.open(stream) as source:
            _validate_dimensions(
                source.size, max_pixels=max_pixels, max_dimension=max_dimension)
            source.load()
            converted = source.convert("RGBA")
            try:
                yield converted
            finally:
                converted.close()
    finally:
        stream.close()


def paste_circular_avatar(canvas, data, xy, size):
    """Decode, mask, paste and immediately close all temporary avatar images."""
    from PIL import Image, ImageDraw

    if type(size) is not int or not 1 <= size <= _MAX_AVATAR_SIZE:
        raise ValueError("Avatar render size is outside its safe bounds")
    with open_rgba_bytes(data) as rgba:
        with rgba.resize((size, size), Image.Resampling.LANCZOS) as avatar:
            with Image.new("L", (size, size), 0) as mask:
                ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
                canvas.paste(avatar, xy, mask)


def encode_rgb_png(image, *, optimize=True):
    """Encode a temporary RGB copy to an owned BytesIO and close the copy."""
    out = BytesIO()
    try:
        with image.convert("RGB") as rgb:
            rgb.save(out, format="PNG", optimize=optimize)
        out.seek(0)
        return out
    except BaseException:
        out.close()
        raise


def _validate_dimensions(size, *, max_pixels, max_dimension):
    width, height = size
    if (type(max_pixels) is not int or max_pixels < 1
            or type(max_dimension) is not int or max_dimension < 1
            or type(width) is not int or type(height) is not int or width < 1 or height < 1
            or width > max_dimension or height > max_dimension
            or width * height > max_pixels):
        raise ValueError("Image dimensions exceed their safe limits")
