"""Publish through Zernio, the scheduler Lumio is already connected to.

Zernio holds the TikTok account Lumio uses (``nobrakeclips``). A BrightBean
account can be bound to that Zernio account: the binding is a small JSON
document in ``SocialAccount.oauth_access_token`` and publishing becomes one
Zernio post request. Accounts without a binding keep using the native provider.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import httpx
from django.conf import settings

from .exceptions import PublishError
from .tiktok import TikTokProvider
from .types import PostType, PublishContent, PublishResult

logger = logging.getLogger(__name__)

ZERNIO_API = "https://api.zernio.com/v1"
REQUEST_TIMEOUT = 60.0


class ZernioUnavailable(RuntimeError):
    """Zernio refused the call or could not be reached."""


def _key() -> str:
    return os.environ.get("ZERNIO_API_KEY", "") or str(getattr(settings, "ZERNIO_API_KEY", "") or "")


def enabled() -> bool:
    return bool(_key())


def _request(method: str, path: str, payload: dict | None = None) -> dict:
    key = _key()
    if not key:
        raise ZernioUnavailable("ZERNIO_API_KEY is not configured")
    try:
        response = httpx.request(
            method,
            ZERNIO_API + path,
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )
    except httpx.HTTPError as exc:  # pragma: no cover - network failure path
        raise ZernioUnavailable(f"Zernio request failed: {exc}") from exc
    try:
        body = response.json()
    except ValueError:  # pragma: no cover - malformed response
        raise ZernioUnavailable(f"Zernio returned {response.status_code} without JSON")
    if response.status_code >= 400:
        message = body.get("error") or body.get("message") or response.text[:200]
        raise ZernioUnavailable(f"Zernio returned {response.status_code}: {message}")
    return body if isinstance(body, dict) else {}


def accounts() -> list[dict]:
    body = _request("GET", "/accounts")
    items = body.get("accounts") or []
    return [item for item in items if isinstance(item, dict)]


def create_post(payload: dict) -> dict:
    return _request("POST", "/posts", payload)


def build_binding(*, zernio_account_id: str, platform_id: str, toolkit: str) -> str:
    return json.dumps(
        {
            "zernio_account_id": zernio_account_id,
            "platform_id": platform_id,
            "toolkit": toolkit,
        },
        separators=(",", ":"),
    )


def parse_binding(token: str) -> dict | None:
    if not token or not token.lstrip().startswith("{"):
        return None
    try:
        data = json.loads(token)
    except ValueError:
        return None
    if isinstance(data, dict) and data.get("zernio_account_id"):
        return data
    return None


def _platform_entry(body: dict) -> dict:
    post = body.get("post") if isinstance(body.get("post"), dict) else body
    entries = post.get("platforms") if isinstance(post, dict) else None
    if isinstance(entries, list) and entries:
        return entries[0] if isinstance(entries[0], dict) else {}
    return {}


class ZernioTikTokProvider(TikTokProvider):
    """TikTok provider that publishes through a Zernio account."""

    def publish_post(self, access_token: str, content: PublishContent) -> PublishResult:
        binding = parse_binding(access_token)
        if not binding:
            return super().publish_post(access_token, content)

        if not content.media_urls:
            raise PublishError(
                "TikTok needs a video file",
                platform=self.platform_name,
                retryable=False,
            )

        payload: dict[str, Any] = {
            "content": content.text or "",
            "mediaItems": [
                {"type": "video", "url": url, "mimeType": "video/mp4"}
                for url in content.media_urls
            ],
            "platforms": [
                {"platform": "tiktok", "accountId": str(binding["zernio_account_id"])}
            ],
            "publishNow": True,
        }
        if content.title:
            payload["title"] = content.title

        try:
            body = create_post(payload)
        except ZernioUnavailable as exc:
            logger.warning("Zernio TikTok publish failed: %s", exc)
            raise PublishError(
                f"The Zernio bridge could not publish to TikTok: {exc}",
                platform=self.platform_name,
                retryable=True,
            ) from exc

        entry = _platform_entry(body)
        post_id = str(entry.get("platformPostId") or entry.get("id") or "")
        if not post_id:
            reason = entry.get("errorMessage") or "TikTok did not return a post id"
            raise PublishError(str(reason), platform=self.platform_name, retryable=True)
        return PublishResult(
            platform_post_id=post_id,
            url=entry.get("platformPostUrl") or None,
        )


def apply_bridge(registry: dict) -> None:
    if not enabled():
        return
    registry["tiktok"] = ZernioTikTokProvider
