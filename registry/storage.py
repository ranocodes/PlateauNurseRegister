import mimetypes
import time
from io import BytesIO
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.files.storage import Storage


class SupabaseStorage(Storage):
    def __init__(
        self,
        project_url=None,
        service_key=None,
        bucket=None,
        timeout=None,
    ):
        self.project_url = (project_url or settings.SUPABASE_PROJECT_URL).rstrip("/")
        self.service_key = service_key or settings.SUPABASE_SERVICE_ROLE_KEY
        self.bucket = bucket or settings.SUPABASE_STORAGE_BUCKET
        self.timeout = timeout or settings.SUPABASE_STORAGE_TIMEOUT

        if not self.project_url or not self.service_key or not self.bucket:
            raise ImproperlyConfigured(
                "SUPABASE_PROJECT_URL, SUPABASE_SERVICE_ROLE_KEY, and SUPABASE_STORAGE_BUCKET are required."
            )

    def _url(self, name):
        bucket = quote(self.bucket, safe="")
        object_name = quote(name.lstrip("/"), safe="/")
        return f"{self.project_url}/storage/v1/object/{bucket}/{object_name}"

    def _headers(self, extra=None):
        headers = {
            "Authorization": f"Bearer {self.service_key}",
            "apikey": self.service_key,
        }
        if extra:
            headers.update(extra)
        return headers

    def _urlopen(self, request):
        last_error = None
        for attempt in range(5):
            try:
                return urlopen(request, timeout=self.timeout)
            except (URLError, ConnectionResetError, TimeoutError) as exc:
                last_error = exc
                if attempt < 4:
                    time.sleep(0.5 * (attempt + 1))
        raise last_error

    @staticmethod
    def _is_missing(exc):
        body = exc.read()
        return b"NoSuchKey" in body or b'"statusCode":"404"' in body

    def _request(self, method, name, data=None, extra_headers=None):
        request = Request(
            self._url(name),
            data=data,
            method=method,
            headers=self._headers(extra_headers),
        )
        try:
            return self._urlopen(request)
        except HTTPError as exc:
            if exc.code == 404 or (exc.code == 400 and self._is_missing(exc)):
                raise FileNotFoundError(name) from exc
            raise OSError(f"Supabase Storage request failed: HTTP {exc.code}") from exc
        except URLError as exc:
            raise OSError(f"Supabase Storage request failed: {exc.reason}") from exc

    def _save(self, name, content):
        content.seek(0)
        content_type = getattr(content, "content_type", None)
        if not content_type or content_type == "application/octet-stream":
            content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        with self._request(
            "POST",
            name,
            data=content.read(),
            extra_headers={
                "Content-Type": content_type,
                "x-upsert": "true",
            },
        ):
            pass
        return name

    def _open(self, name, mode="rb"):
        if mode != "rb":
            raise NotImplementedError("Supabase Storage only supports binary reads.")
        with self._request("GET", name) as response:
            return BytesIO(response.read())

    def delete(self, name):
        if not name:
            return
        request = Request(self._url(name), method="DELETE", headers=self._headers())
        try:
            with self._urlopen(request):
                return
        except HTTPError as exc:
            if exc.code == 404 or (exc.code == 400 and self._is_missing(exc)):
                return
            raise OSError(f"Supabase Storage delete failed: HTTP {exc.code}") from exc
        except URLError as exc:
            raise OSError(f"Supabase Storage delete failed: {exc.reason}") from exc

    def _metadata(self, name):
        request = Request(
            self._url(name),
            method="GET",
            headers=self._headers({"Range": "bytes=0-0"}),
        )
        try:
            with self._urlopen(request) as response:
                response.read(1)
                return response.headers
        except HTTPError as exc:
            if exc.code == 404 or (exc.code == 400 and self._is_missing(exc)):
                return None
            raise OSError(f"Supabase Storage lookup failed: HTTP {exc.code}") from exc
        except URLError as exc:
            raise OSError(f"Supabase Storage lookup failed: {exc.reason}") from exc

    def exists(self, name):
        return self._metadata(name) is not None

    def size(self, name):
        headers = self._metadata(name)
        if headers is None:
            return 0
        content_range = headers.get("Content-Range", "")
        if "/" in content_range:
            return int(content_range.rsplit("/", 1)[1])
        return int(headers.get("Content-Length", 0))

    def url(self, name):
        return f"{settings.MEDIA_URL}{quote(name.lstrip('/'), safe='/')}"
