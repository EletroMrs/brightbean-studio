"""Bind a BrightBean social account to a Composio connected account.

The Lumio connections already hold working Instagram, Facebook and YouTube
authorisations. This command lists them, prints a fresh authorisation link for
one that is missing, and stores a binding on the BrightBean account so
publishing goes through Composio instead of a second OAuth app.
"""

from __future__ import annotations

import re

from django.core.management.base import BaseCommand, CommandError

from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers import composio_bridge as bridge

AUTH_CONFIG_ENV = {
    "instagram": "COMPOSIO_INSTAGRAM_AUTH_CONFIG_ID",
    "facebook": "COMPOSIO_FACEBOOK_AUTH_CONFIG_ID",
    "youtube": "COMPOSIO_YOUTUBE_AUTH_CONFIG_ID",
    "tiktok": "COMPOSIO_TIKTOK_AUTH_CONFIG_ID",
}


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-") or "account"


class Command(BaseCommand):
    help = "List Composio connections, create an authorisation link, or bind an account."

    def add_arguments(self, parser):
        parser.add_argument("--list", action="store_true", help="List Composio connected accounts.")
        parser.add_argument("--platform", choices=sorted(AUTH_CONFIG_ENV), help="Platform to link or bind.")
        parser.add_argument("--workspace", help="Workspace uuid or name.")
        parser.add_argument("--connected-account", help="Composio connected account id (ca_...).")
        parser.add_argument("--account-id", help="Native platform account id (e.g. Instagram user id).")
        parser.add_argument("--name", help="Display name for the account.")
        parser.add_argument("--handle", default="", help="Handle, without the @.")
        parser.add_argument("--user", help="Composio user id; defaults to PREFIX-<handle or name>.")
        parser.add_argument("--link", action="store_true", help="Only print a new authorisation link.")

    def handle(self, *args, **options):
        if not bridge.enabled():
            raise CommandError("COMPOSIO_API_KEY is not set on this deployment.")

        if options["list"]:
            for item in bridge.list_connected_accounts():
                toolkit = (item.get("toolkit") or {}).get("slug") or "?"
                self.stdout.write(
                    f"{toolkit:12} {item.get('status','?'):10} {item.get('id','')[:16]:18} {item.get('user_id','')}"
                )
            return

        platform = options["platform"]
        if not platform:
            raise CommandError("Use --list, or pass --platform with --link or a binding.")

        auth_config = bridge._setting(AUTH_CONFIG_ENV[platform])
        user_id = options["user"] or f"{bridge.user_prefix()}-{_slug(options.get('handle') or options.get('name') or platform)}"

        if options["link"]:
            if not auth_config:
                raise CommandError(f"{AUTH_CONFIG_ENV[platform]} is not set.")
            result = bridge.start_connection(platform, user_id, auth_config)
            self.stdout.write(result.get("redirect_url", ""))
            self.stdout.write(f"user_id={user_id} connected_account_id={result.get('connected_account_id','')}")
            return

        missing = [name for name in ("workspace", "connected_account", "account_id", "name") if not options[name]]
        if missing:
            raise CommandError("Missing " + ", ".join("--" + name.replace("_", "-") for name in missing))

        workspace = Workspace.objects.filter(id=options["workspace"]).first() if re.fullmatch(
            r"[0-9a-f-]{36}", options["workspace"]
        ) else None
        if workspace is None:
            workspace = Workspace.objects.filter(name__iexact=options["workspace"]).first()
        if workspace is None:
            raise CommandError("Workspace not found.")

        binding = bridge.build_binding(
            connected_account_id=options["connected_account"],
            user_id=user_id,
            platform_id=options["account_id"],
            toolkit=platform,
        )

        account, created = SocialAccount.objects.update_or_create(
            workspace=workspace,
            platform=platform,
            account_platform_id=options["account_id"],
            defaults={
                "account_name": options["name"],
                "account_handle": options["handle"],
                "oauth_access_token": binding,
                "connection_status": SocialAccount.ConnectionStatus.CONNECTED,
                "last_error": "",
            },
        )
        action = "created" if created else "updated"
        self.stdout.write(f"{action} {account.account_name} ({platform}) in {workspace.name}")
