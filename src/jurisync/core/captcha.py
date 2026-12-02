"""What the CAPTCHA solvers share: a vision-model call on OpenRouter, pictures as base64 and cookie copying."""

import base64
import io
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from curl_cffi.requests import Session

if TYPE_CHECKING:
    from PIL.Image import Image

API = "https://openrouter.ai/api/v1/chat/completions"


def picture64(image: "Image", image_format: str, *, scale: float = 1, **options: object) -> str:
    """A PIL picture, enlarged ``scale`` times (LANCZOS) unless it is 1, saved as ``image_format`` in base64."""
    from PIL import Image

    if scale != 1:
        image = image.resize((int(image.width * scale), int(image.height * scale)), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format=image_format, **options)
    return base64.b64encode(buffer.getvalue()).decode()


def ask(content: Sequence[Mapping[str, object]], *, api_key: str, model: str, timeout: float) -> str:
    """The vision model's reply ("" when empty) to one user message made of ``content`` parts."""
    from curl_cffi import requests

    body = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": 4096,
        "reasoning": {"effort": "minimal"},
    }
    response = requests.post(API, headers={"Authorization": f"Bearer {api_key}"}, json=body, timeout=timeout)
    response.raise_for_status()
    return response.json()["choices"][0]["message"]["content"] or ""


def copy_cookies[S: Session](session: S, cookies: Iterable[Mapping[str, Any]]) -> S:
    """Copy browser cookies into a curl_cffi session."""
    for cookie in cookies:
        session.cookies.set(
            cookie["name"], cookie["value"], domain=cookie.get("domain") or "", path=cookie.get("path") or "/"
        )
    return session
