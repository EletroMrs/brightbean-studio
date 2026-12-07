"""The Composio bridge publishes with the connected account, not a raw token."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from providers.composio_bridge import ComposioInstagramProvider, parse_binding
from providers.types import PublishContent, PostType

BINDING = json.dumps(
    {
        "composio_connected_account_id": "ca_test",
        "composio_user_id": "lumio-mensagens",
        "platform_id": "17841400000000000",
        "toolkit": "instagram",
    }
)


def test_parse_binding_ignores_plain_tokens():
    assert parse_binding("IGAA123") is None
    assert parse_binding('{"foo":"bar"}') is None
    assert parse_binding(BINDING)["composio_connected_account_id"] == "ca_test"


@patch("providers.composio_bridge.time.sleep", lambda _seconds: None)
@patch("providers.composio_bridge.execute_tool")
def test_image_post_creates_waits_and_publishes(execute_tool):
    execute_tool.side_effect = [
        {"id": "container-1"},
        {"status_code": "IN_PROGRESS"},
        {"status_code": "FINISHED"},
        {"id": "media-9"},
    ]
    provider = ComposioInstagramProvider()
    content = PublishContent(
        text="Legenda",
        media_urls=["https://example.com/a.jpg"],
        post_type=PostType.IMAGE,
    )

    result = provider.publish_post(BINDING, content)

    assert result.platform_post_id == "media-9"
    slugs = [call.args[0] for call in execute_tool.call_args_list]
    assert slugs == [
        "INSTAGRAM_POST_IG_USER_MEDIA",
        "INSTAGRAM_GET_POST_STATUS",
        "INSTAGRAM_GET_POST_STATUS",
        "INSTAGRAM_POST_IG_USER_MEDIA_PUBLISH",
    ]
    first_args = execute_tool.call_args_list[0].args[3]
    assert first_args["ig_user_id"] == "17841400000000000"
    assert first_args["image_url"] == "https://example.com/a.jpg"
    assert first_args["caption"] == "Legenda"


@patch("providers.composio_bridge.execute_tool")
def test_plain_token_still_uses_native_instagram(execute_tool):    provider = ComposioInstagramProvider()
    content = PublishContent(
        text="Legenda",
        media_urls=["https://example.com/a.jpg"],
        post_type=PostType.IMAGE,
    )
    with patch(
        "providers.instagram.InstagramProvider.publish_post",
        return_value="native",
    ) as native:
        assert provider.publish_post("IGAA123", content) == "native"
    native.assert_called_once()
    execute_tool.assert_not_called()


FACEBOOK_BINDING = json.dumps(
    {
        "composio_connected_account_id": "ca_fb",
        "composio_user_id": "lumio-mensagens",
        "platform_id": "1566675909854260",
        "toolkit": "facebook",
    }
)


@patch("providers.composio_bridge.execute_tool")
def test_facebook_text_post_uses_page(execute_tool):
    from providers.composio_bridge import ComposioFacebookProvider

    execute_tool.return_value = {"id": "1566675909854260_999"}
    provider = ComposioFacebookProvider()
    content = PublishContent(text="Ola", post_type=PostType.TEXT)

    result = provider.publish_post(FACEBOOK_BINDING, content)

    assert result.platform_post_id == "1566675909854260_999"
    assert result.url == "https://www.facebook.com/1566675909854260_999"
    slug = execute_tool.call_args.args[0]
    assert slug == "FACEBOOK_CREATE_POST"
    arguments = execute_tool.call_args.args[3]
    assert arguments == {"page_id": "1566675909854260", "message": "Ola"}


@patch("providers.composio_bridge.execute_tool")
def test_facebook_photo_post_sends_url(execute_tool):
    from providers.composio_bridge import ComposioFacebookProvider

    execute_tool.return_value = {"id": "1_2"}
    provider = ComposioFacebookProvider()
    content = PublishContent(
        text="Foto",
        media_urls=["https://example.com/a.jpg"],
        post_type=PostType.IMAGE,
    )

    provider.publish_post(FACEBOOK_BINDING, content)

    slug = execute_tool.call_args.args[0]
    assert slug == "FACEBOOK_CREATE_PHOTO_POST"
    arguments = execute_tool.call_args.args[3]
    assert arguments["url"] == "https://example.com/a.jpg"
    assert arguments["message"] == "Foto"
