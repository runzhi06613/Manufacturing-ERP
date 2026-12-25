from functools import lru_cache
from io import BytesIO
from os import stat

from django import forms
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import UploadedFile
from django.utils.translation import gettext_lazy as _
from PIL import Image, ImageOps, UnidentifiedImageError


MAX_IMAGE_PIXELS = 20_000_000
MAX_IMAGE_SIDE = 1600
IMAGE_ACCEPT = "image/jpeg,image/png,image/webp"
THUMBNAIL_SIDE = 112  # Twice the 56px order thumbnail for high-density screens.


@lru_cache(maxsize=128)
def _product_thumbnail(path, version):
    # Only encoded derivatives are retained, at most 8 MiB of image data per process.
    with Image.open(path, formats=("JPEG", "PNG", "WEBP")) as image:
        if image.width * image.height > MAX_IMAGE_PIXELS:
            raise ValueError("Image too large for a thumbnail")
        image.thumbnail((THUMBNAIL_SIDE, THUMBNAIL_SIDE), Image.Resampling.LANCZOS)
        image = ImageOps.exif_transpose(image)
        with BytesIO() as output:
            image.save(output, format="WEBP", quality=80, method=2)
            if output.tell() > 64 * 1024:
                raise ValueError("Thumbnail exceeds size limit")
            return output.getvalue()


def product_thumbnail(image_field):
    """Call only after authorizing this product. Check even warm entries against storage."""
    path = image_field.path
    try:
        current = stat(path)
        version = (current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns)
        return _product_thumbnail(path, version)
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError):
        return None


def clean_uploaded_image(upload, *, max_mb=5):
    if not isinstance(upload, UploadedFile):
        return upload
    if upload.size > max_mb * 1024 * 1024:
        raise forms.ValidationError(_("图片不能超过 %(limit)s MB。") % {"limit": max_mb})
    try:
        with Image.open(upload) as source:
            if source.format not in {"JPEG", "PNG", "WEBP"}:
                raise forms.ValidationError(_("请选择 JPG、PNG 或 WebP 图片。"))
            if source.width * source.height > MAX_IMAGE_PIXELS:
                raise forms.ValidationError(_("图片像素过多，请缩小图片后重试。"))
            if getattr(source, "is_animated", False):
                raise forms.ValidationError(_("请选择静态图片。"))
            image = ImageOps.exif_transpose(source)
            image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
            mode = "RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB"
            with BytesIO() as output:
                image.convert(mode).save(output, format="WEBP", quality=86, method=4)
                return ContentFile(output.getvalue(), name="product.webp")
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as error:
        raise forms.ValidationError(_("无法读取图片，请重新上传。")) from error
