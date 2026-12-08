"""Publish through Composio connected accounts.

BrightBean normally talks to each platform API with the account's own OAuth
token. Lumio already holds working Instagram, Facebook and YouTube
authorisations in a Composio project, and re-authorising every network for a
second tool is the step that kept failing. An account can instead be bound to a
Composio connected account: the binding is a small JSON document stored in
``SocialAccount.oauth_access_token`` and this module turns a publish into the
same Composio tool calls Lumio makes.

Accounts without a binding keep using the native provider, so the bridge is
opt-in per account.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import httpx
from django.conf import settings

from .exceptions import PublishError
from .facebook import FacebookProvider
from .instagram import InstagramProvider
from .types import PostType, PublishContent, PublishResult
from .youtube import YouTubeProvider

logger = logging.getLogger(__name__)

COMPOSIO_API = "https://backend.composio.dev/api"
REQUEST_TIMEOUT = 40.0

# Containers normally finish in seconds; a Reel can take most of a minute.
CONTAINER_WAIT_SECONDS = 90
CONTAINER_POLL_SECONDS = 3.0

INSTAGRAM_CREATE = "INSTAGRAM_POST_IG_USER_MEDIA"
INSTAGRAM_STATUS = "INSTAGRAM_GET_POST_STATUS"
INSTAGRAM_PUBLISH = "INSTAGRAM_POST_IG_USER_MEDIA_PUBLISH"


class ComposioUnavailable(RuntimeError):
    """The Composio API refused the call or could not be reached."""


def _setting(name: str) -> str:
    value = os.environ.get(name, "")
    if value:
        return value
    return str(getattr(settings, name, "") or "")


def api_key() -> str:
    return _setting("COMPOSIO_API_KEY")


def user_prefix() -> str:
    return _setting("COMPOSIO_USER_PREFIX") or "lumio"


def enabled() -> bool:
    """Whether a Composio binding can be used at all on this deployment."""
    return bool(api_key())


def _request(method: str, path: str, payload: dict | None = None) -> dict:
    key = api_key()
    if not key:
        raise ComposioUnavailable("COMPOSIO_API_KEY is not configured")
    try:
        response = httpx.request(
            method,
            COMPOSIO_API + path,
            headers={"X-API-Key": key, "Accept": "application/json"},
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )
    except httpx.HTTPError as exc:  # pragma: no cover - network failure path
        raise ComposioUnavailable(f"Composio request failed: {exc}") from exc
    if response.status_code >= 400:
        raise ComposioUnavailable(
            f"Composio returned {response.status_code}: {response.text[:200]}"
        )
    try:
        return response.json()
    except ValueError as exc:  # pragma: no cover - malformed response
        raise ComposioUnavailable("Composio returned a non-JSON body") from exc


def list_connected_accounts(toolkit: str | None = None) -> list[dict]:
    """Connected accounts in the Composio project, newest first."""
    query = "?limit=50" + (f"&toolkit_slugs={toolkit}" if toolkit else "")
    body = _request("GET", f"/v3/connected_accounts{query}")
    items = body.get("items") or body.get("data") or []
    return [item for item in items if isinstance(item, dict)]


def start_connection(toolkit: str, user_id: str, auth_config_id: str) -> dict:
    """Create a Composio authorisation link, exactly like Lumio does."""
    if not auth_config_id:
        raise ComposioUnavailable(f"No Composio auth config for {toolkit}")
    return _request(
        "POST",
        "/v3/connected_accounts/link",
        {"auth_config_id": auth_config_id, "user_id": user_id},
    )


def execute_tool(
    slug: str, user_id: str, connected_account_id: str, arguments: dict
) -> dict:
    body = _request(
        "POST",
        f"/v3.1/tools/execute/{slug}",
        {"user_id": user_id, "connected_account_id": connected_account_id,
         "arguments": arguments},
    )
    error = body.get("error") or (body.get("data") or {}).get("error")
    if not body.get("successful") or error:
        raise ComposioUnavailable(f"{slug} failed: {str(error)[:200]}")
    data = body.get("data")
    if isinstance(data, dict) and "data" in data and len(data) == 1:
        data = data["data"]
    if not isinstance(data, dict):
        raise ComposioUnavailable(f"{slug} returned an unexpected payload")
    return data


def build_binding(
    *, connected_account_id: str, user_id: str, platform_id: str, toolkit: str
) -> str:
    return json.dumps(
        {
            "composio_connected_account_id": connected_account_id,
            "composio_user_id": user_id,
            "platform_id": platform_id,
            "toolkit": toolkit,
        },
        separators=(",", ":"),
    )


def parse_binding(token: str) -> dict | None:
    """Read a Composio binding out of a stored token, or None if it is a token."""
    if not token or not token.lstrip().startswith("{"):
        return None
    try:
        data = json.loads(token)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if not data.get("composio_connected_account_id") or not data.get("composio_user_id"):
        return None
    return data


class ComposioInstagramProvider(InstagramProvider):
    """Instagram provider that publishes through a Composio connected account."""

    def publish_post(self, access_token: str, content: PublishContent) -> PublishResult:
        binding = parse_binding(access_token)
        if not binding:
            return super().publish_post(access_token, content)

        if not content.media_urls:
            raise PublishError(
                "Instagram requires at least one media item",
                platform=self.platform_name,
                retryable=False,
            )

        ig_user_id = str(binding.get("platform_id") or content.extra.get("ig_user_id") or "")
        if not ig_user_id:
            raise PublishError(
                "The Composio binding for this account has no Instagram user id",
                platform=self.platform_name,
                retryable=False,
            )

        is_carousel = content.post_type == PostType.CAROUSEL and len(content.media_urls) > 1
        try:
            if is_carousel:
                container_id = self._carousel_container(binding, ig_user_id, content)
            else:
                container_id = self._single_container(binding, ig_user_id, content)
            self._wait_for_ready(binding, container_id)
            return self._publish_container(binding, ig_user_id, container_id, content)
        except ComposioUnavailable as exc:
            logger.warning("Composio Instagram publish failed: %s", exc)
            raise PublishError(
                f"The Composio bridge could not publish to Instagram: {exc}",
                platform=self.platform_name,
                retryable=True,
            ) from exc

    # ------------------------------------------------------------------
    # Steps
    # ------------------------------------------------------------------

    def _call(self, binding: dict, slug: str, arguments: dict) -> dict:
        return execute_tool(
            slug,
            str(binding["composio_user_id"]),
            str(binding["composio_connected_account_id"]),
            arguments,
        )

    def _single_container(self, binding: dict, ig_user_id: str, content: PublishContent) -> str:
        arguments: dict[str, Any] = {"ig_user_id": ig_user_id}
        if content.text:
            arguments["caption"] = content.text

        url = content.media_urls[0]
        is_video = content.is_video(0)
        if content.post_type == PostType.STORY:
            arguments["media_type"] = "STORIES"
            arguments["video_url" if is_video else "image_url"] = url
        elif is_video or content.post_type in (PostType.REEL, PostType.VIDEO):
            arguments["media_type"] = "REELS"
            arguments["video_url"] = url
        else:
            arguments["image_url"] = url

        data = self._call(binding, INSTAGRAM_CREATE, arguments)
        container_id = str(data.get("id") or "")
        if not container_id:
            raise ComposioUnavailable("Instagram did not return a container id")
        return container_id

    def _carousel_container(self, binding: dict, ig_user_id: str, content: PublishContent) -> str:
        children: list[str] = []
        for index, url in enumerate(content.media_urls):
            arguments: dict[str, Any] = {"ig_user_id": ig_user_id, "is_carousel_item": True}
            if content.is_video(index):
                arguments["media_type"] = "VIDEO"
                arguments["video_url"] = url
            else:
                arguments["image_url"] = url
            data = self._call(binding, INSTAGRAM_CREATE, arguments)
            child_id = str(data.get("id") or "")
            if not child_id:
                raise ComposioUnavailable("Instagram did not return a carousel child id")
            self._wait_for_ready(binding, child_id)
            children.append(child_id)

        arguments = {"ig_user_id": ig_user_id, "media_type": "CAROUSEL", "children": children}
        if content.text:
            arguments["caption"] = content.text
        data = self._call(binding, INSTAGRAM_CREATE, arguments)
        container_id = str(data.get("id") or "")
        if not container_id:
            raise ComposioUnavailable("Instagram did not return a carousel container id")
        return container_id

    def _wait_for_ready(self, binding: dict, container_id: str) -> None:
        deadline = time.monotonic() + CONTAINER_WAIT_SECONDS
        while True:
            data = self._call(binding, INSTAGRAM_STATUS, {"creation_id": container_id})
            status = str(data.get("status_code") or data.get("status") or "")
            if status == "FINISHED":
                return
            if status in {"ERROR", "EXPIRED"}:
                raise ComposioUnavailable(f"Instagram reported {status} while preparing the media")
            if time.monotonic() >= deadline:
                raise ComposioUnavailable("Instagram is still processing the media")
            time.sleep(CONTAINER_POLL_SECONDS)

    def _publish_container(
        self, binding: dict, ig_user_id: str, container_id: str, content: PublishContent
    ) -> PublishResult:
        data = self._call(
            binding,
            INSTAGRAM_PUBLISH,
            {"ig_user_id": ig_user_id, "creation_id": container_id, "max_wait_seconds": 0},
        )
        media_id = str(data.get("id") or "")
        if not media_id:
            raise ComposioUnavailable("Instagram did not return a media id")
        return PublishResult(platform_post_id=media_id, url=None)


class ComposioFacebookProvider(FacebookProvider):
    """Facebook provider that publishes through a Composio connected account."""

    def publish_post(self, access_token: str, content: PublishContent) -> PublishResult:
        binding = parse_binding(access_token)
        if not binding:
            return super().publish_post(access_token, content)

        page_id = str(binding.get("platform_id") or "")
        if not page_id:
            raise PublishError(
                "The Composio binding for this account has no Facebook Page id",
                platform=self.platform_name,
                retryable=False,
            )

        try:
            if content.media_urls:
                arguments: dict[str, Any] = {
                    "page_id": page_id,
                    "url": content.media_urls[0],
                }
                if content.text:
                    arguments["message"] = content.text
                data = execute_tool(
                    "FACEBOOK_CREATE_PHOTO_POST",
                    str(binding["composio_user_id"]),
                    str(binding["composio_connected_account_id"]),
                    arguments,
                )
            else:
                arguments = {"page_id": page_id, "message": content.text or ""}
                if content.link_url:
                    arguments["link"] = content.link_url
                data = execute_tool(
                    "FACEBOOK_CREATE_POST",
                    str(binding["composio_user_id"]),
                    str(binding["composio_connected_account_id"]),
                    arguments,
                )
        except ComposioUnavailable as exc:
            logger.warning("Composio Facebook publish failed: %s", exc)
            raise PublishError(
                f"The Composio bridge could not publish to Facebook: {exc}",
                platform=self.platform_name,
                retryable=True,
            ) from exc

        post_id = str(data.get("id") or data.get("post_id") or "")
        if not post_id:
            raise PublishError(
                "Facebook did not return a post id",
                platform=self.platform_name,
                retryable=True,
            )
        return PublishResult(
            platform_post_id=post_id,
            url=f"https://www.facebook.com/{post_id}",
        )


def stage_file(toolkit: str, tool_slug: str, filename: str, mimetype: str, data: bytes) -> str:
    """Upload a file to Composio's staging area and return its key."""
    import hashlib

    md5 = hashlib.md5(data).hexdigest()
    staged = _request(
        "POST",
        "/v3.1/files/upload/request",
        {
            "toolkit_slug": toolkit,
            "tool_slug": tool_slug,
            "filename": filename,
            "mimetype": mimetype,
            "md5": md5,
        },
    )
    url = staged.get("new_presigned_url") or staged.get("newPresignedUrl")
    key = str(staged.get("key") or "")
    if not url or not key:
        raise ComposioUnavailable("Composio did not return an upload target")
    try:
        response = httpx.put(
            url,
            content=data,
            headers={"Content-Type": mimetype},
            timeout=180.0,
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:  # pragma: no cover - network failure path
        raise ComposioUnavailable(f"Upload to Composio failed: {exc}") from exc
    if response.status_code >= 400:
        raise ComposioUnavailable(f"Composio rejected the upload: {response.status_code}")
    return key


class ComposioYouTubeProvider(YouTubeProvider):
    """YouTube provider that uploads through a Composio connected account."""

    def publish_post(self, access_token: str, content: PublishContent) -> PublishResult:
        import os

        binding = parse_binding(access_token)
        if not binding:
            return super().publish_post(access_token, content)

        if not content.media_urls and not content.media_files:
            raise PublishError(
                "YouTube needs a video file",
                platform=self.platform_name,
                retryable=False,
            )

        local_path = content.media_files[0] if content.media_files else ""
        try:
            if local_path and os.path.exists(local_path):
                with open(local_path, "rb") as handle:
                    data = handle.read()
                filename = os.path.basename(local_path)
            else:
                media = httpx.get(content.media_urls[0], timeout=120.0, follow_redirects=True)
                media.raise_for_status()
                data = media.content
                filename = "video.mp4"

            key = stage_file("youtube", "YOUTUBE_UPLOAD_VIDEO", filename, "video/mp4", data)
            result = execute_tool(
                "YOUTUBE_UPLOAD_VIDEO",
                str(binding["composio_user_id"]),
                str(binding["composio_connected_account_id"]),
                {
                    "title": content.title or "Video",
                    "description": content.text or "",
                    "tags": [],
                    "categoryId": "22",
                    "privacyStatus": "public",
                    "videoFilePath": key,
                },
            )
        except ComposioUnavailable as exc:
            logger.warning("Composio YouTube publish failed: %s", exc)
            raise PublishError(
                f"The Composio bridge could not publish to YouTube: {exc}",
                platform=self.platform_name,
                retryable=True,
            ) from exc

        video_id = str(result.get("id") or (result.get("video") or {}).get("id") or "")
        if not video_id:
            raise PublishError(
                "YouTube did not return a video id",
                platform=self.platform_name,
                retryable=True,
            )
        return PublishResult(
            platform_post_id=video_id,
            url=f"https://youtu.be/{video_id}",
        )


def apply_bridge(registry: dict) -> None:
    """Point the platforms that have a bridge at their Composio provider."""
    if not enabled():
        return
    registry["instagram"] = ComposioInstagramProvider
    registry["facebook"] = ComposioFacebookProvider
    registry["youtube"] = ComposioYouTubeProvider
