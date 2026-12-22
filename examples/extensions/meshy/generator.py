import base64
import json
import os
import threading
import time
import uuid
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Callable, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from services.generators.base import BaseGenerator


API = "https://api.meshy.ai/openapi/v2"
USER_AGENT = "modly-meshy-extension/0.1.0"
REQUEST_TIMEOUT = 30
TASK_TIMEOUT = 900


def _image_data_uri(image: bytes) -> str:
    if image.startswith(b"\x89PNG\r\n\x1a\n"):
        subtype = "png"
    elif image.startswith(b"\xff\xd8\xff"):
        subtype = "jpeg"
    elif image.startswith(b"RIFF") and image[8:12] == b"WEBP":
        subtype = "webp"
    else:
        raise ValueError("Meshy requires a PNG, JPEG, or WebP input image.")
    return f"data:image/{subtype};base64,{base64.b64encode(image).decode('ascii')}"


def _open(request: Request):
    try:
        return urlopen(request, timeout=REQUEST_TIMEOUT)
    except HTTPError as exc:
        exc.close()
        raise RuntimeError(f"Meshy request failed (HTTP {exc.code}).") from None
    except (URLError, TimeoutError):
        raise RuntimeError("Could not connect to Meshy or the request timed out.") from None


def _task_request(path: str, key: str, payload: Optional[dict] = None) -> tuple[dict, int]:
    request = Request(f"{API}/{path}", headers={"User-Agent": USER_AGENT})
    request.add_unredirected_header("Authorization", f"Bearer {key}")
    if payload is not None:
        request.data = json.dumps(payload).encode("utf-8")
        request.add_header("Content-Type", "application/json")
    with _open(request) as response:
        task = json.load(response)
        try:
            poll_delay = max(1, int(response.headers.get("Retry-After", 5)))
        except ValueError:
            poll_delay = 5
    if not isinstance(task, dict):
        raise RuntimeError("Meshy returned an invalid task response.")
    return task, poll_delay


class MeshyGenerator(BaseGenerator):
    DISPLAY_NAME = "Meshy"

    def is_downloaded(self) -> bool:
        return True

    def load(self) -> None:
        self._model = True

    def generate(
        self,
        image_bytes: bytes,
        params: dict,
        progress_cb: Optional[Callable[[int, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Path:
        self._check_cancelled(cancel_event)
        key = os.environ.get("MESHY_API_KEY", "").strip()
        if not key:
            raise RuntimeError("Set MESHY_API_KEY in Modly's environment, then restart Modly.")

        texture_option = params.get("should_texture", True)
        if texture_option not in (True, False, "on", "off"):
            raise ValueError("Choose On or Off for Meshy's Generate Texture option.")
        should_texture = texture_option in (True, "on")
        payload = {
            "image_url": _image_data_uri(image_bytes),
            "ai_model": "latest",
            "should_texture": should_texture,
        }
        if should_texture:
            payload["texture_model"] = "meshy-7"
        self._report(progress_cb, 0, "Uploading image to Meshy...")
        self._check_cancelled(cancel_event)
        task, poll_delay = _task_request("image-to-3d", key, payload)
        task_id = task.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise RuntimeError("Meshy did not return a task ID.")
        poll_path = f"tasks/{quote(task_id, safe='')}"
        deadline = time.monotonic() + TASK_TIMEOUT
        while True:
            self._check_cancelled(cancel_event)
            status = task.get("status")
            if status == "SUCCEEDED":
                break
            if status in ("FAILED", "EXPIRED", "CANCELED"):
                error = (task.get("task_error") or {}).get("message")
                detail = f": {error.replace(key, '[redacted]')}" if isinstance(error, str) else ""
                raise RuntimeError(f"Meshy task {status}{detail}")
            if status not in ("PENDING", "IN_PROGRESS"):
                raise RuntimeError("Meshy returned an unknown task status.")
            self._report(progress_cb, min(98, max(0, int(task.get("progress") or 0))), "Generating with Meshy...")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Timed out waiting for Meshy generation.")
            if cancel_event is None:
                time.sleep(min(poll_delay, remaining))
            else:
                cancel_event.wait(min(poll_delay, remaining))
            self._check_cancelled(cancel_event)
            if time.monotonic() >= deadline:
                raise RuntimeError("Timed out waiting for Meshy generation.")
            task, poll_delay = _task_request(poll_path, key)

        glb_url = ((task.get("output") or {}).get("model_urls") or {}).get("glb")
        if not isinstance(glb_url, str) or urlsplit(glb_url).scheme != "https":
            raise RuntimeError("Meshy did not return a valid GLB download URL.")
        self._report(progress_cb, 99, "Downloading GLB from Meshy...")
        self._check_cancelled(cancel_event)
        self.outputs_dir.mkdir(parents=True, exist_ok=True)
        output = self.outputs_dir / f"meshy_{uuid.uuid4().hex}.glb"
        request = Request(glb_url, headers={"User-Agent": USER_AGENT})
        temporary_path = None
        try:
            with _open(request) as response, NamedTemporaryFile(dir=self.outputs_dir, delete=False) as file:
                temporary_path = Path(file.name)
                magic = response.read(4)
                if magic != b"glTF":
                    raise RuntimeError("Meshy returned an invalid GLB download.")
                file.write(magic)
                while chunk := response.read(65536):
                    self._check_cancelled(cancel_event)
                    file.write(chunk)
            self._check_cancelled(cancel_event)
            temporary_path.replace(output)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        self._report(progress_cb, 100, "Done")
        return output
