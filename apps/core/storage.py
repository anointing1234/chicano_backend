"""
DatabaseStorage: Django file storage that keeps uploads in the StoredFile table.

* Every saved file gets a random name (``avatars/3f2a...e1.jpg``), so URLs can't be guessed.
* Images are shrunk before saving (longest side 1600 px, 800 px for profile photos, JPEG quality 82)
  and turned upright using their EXIF orientation. A 4 MB phone photo becomes about 150-400 KB.
* Anything that isn't a readable image (e.g. a PDF) is stored as-is.

Select it with STORAGES["default"] (see settings: MEDIA_STORAGE=database, the default).
"""
from __future__ import annotations

import io
import mimetypes
import os
import uuid

from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.utils.deconstruct import deconstructible
from django.utils.encoding import filepath_to_uri

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif", ".bmp"}
MAX_SIDE = 1600
MAX_SIDE_BY_FOLDER = {"avatars": 800}


def shrink_image(data: bytes, max_side: int) -> bytes | None:
    """Return the image re-encoded as an upright JPEG no larger than max_side, or None if it isn't an image."""
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data)) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode not in ("RGB", "L"):
                # Flatten transparency onto white (PNG screenshots, WebP stickers).
                background = Image.new("RGB", im.size, (255, 255, 255))
                rgba = im.convert("RGBA")
                background.paste(rgba, mask=rgba.split()[3])
                im = background
            im.thumbnail((max_side, max_side), Image.LANCZOS)
            out = io.BytesIO()
            im.convert("RGB").save(out, format="JPEG", quality=82, optimize=True, progressive=True)
            return out.getvalue()
    except Exception:  # not an image Pillow can read: keep the original bytes
        return None


@deconstructible
class DatabaseStorage(Storage):
    def __init__(self, base_url: str | None = None):
        from django.conf import settings

        self.base_url = base_url or settings.MEDIA_URL

    # ---- helpers
    @staticmethod
    def _model():
        from apps.core.models import StoredFile

        return StoredFile

    # ---- Storage API
    def _open(self, name, mode="rb"):
        row = self._model().objects.get(name=name)
        f = ContentFile(bytes(row.content), name=name)
        f.content_type = row.content_type
        return f

    def _save(self, name, content):
        content.seek(0) if hasattr(content, "seek") else None
        data = content.read()
        folder = os.path.dirname(name)
        ext = os.path.splitext(name)[1].lower()
        if ext in IMAGE_EXTENSIONS or (getattr(content, "content_type", "") or "").startswith("image/"):
            top = folder.split("/")[0] if folder else ""
            shrunk = shrink_image(data, MAX_SIDE_BY_FOLDER.get(top, MAX_SIDE))
            if shrunk is not None:
                data, ext = shrunk, ".jpg"
        name = f"{folder}/{uuid.uuid4().hex}{ext}" if folder else f"{uuid.uuid4().hex}{ext}"
        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        self._model().objects.create(name=name, content=data, content_type=content_type, size=len(data))
        return name

    def get_available_name(self, name, max_length=None):
        return name  # _save always picks a fresh random name

    def exists(self, name):
        return self._model().objects.filter(name=name).exists()

    def delete(self, name):
        if name:
            self._model().objects.filter(name=name).delete()

    def size(self, name):
        return self._model().objects.values_list("size", flat=True).get(name=name)

    def url(self, name):
        return f"{self.base_url}{filepath_to_uri(name)}"

    def listdir(self, path):
        prefix = f"{path.rstrip('/')}/" if path else ""
        files, dirs = [], set()
        for n in self._model().objects.filter(name__startswith=prefix).values_list("name", flat=True):
            rest = n[len(prefix):]
            if "/" in rest:
                dirs.add(rest.split("/")[0])
            else:
                files.append(rest)
        return sorted(dirs), sorted(files)


def validate_upload_size(file):
    """Serializer validator: refuse files above MAX_UPLOAD_BYTES with a message the apps can show."""
    from django.conf import settings
    from rest_framework import serializers

    limit = settings.MAX_UPLOAD_BYTES
    if file is not None and getattr(file, "size", 0) > limit:
        raise serializers.ValidationError(f"This file is too large. Please choose one under {limit // (1024 * 1024)} MB.")
    return file
