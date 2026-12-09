"""Local operator commands for the HTTP MCP API key store."""

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime

from stash_mcp.api_keys import APIKeySettings, APIKeyStore, APIKeyStoreError, owner_for_subject
from stash_mcp.config import Config


def _timestamp(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="stash-mcp-keys",
        description="Manage MCP API keys in the local server's private store.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Create an operator-owned key and print it once")
    create.add_argument("--name", required=True, help="A descriptive name for the client")
    create.add_argument("--days", type=int, default=90, help="Lifetime in days (1–365, default 90)")
    listing = commands.add_parser("list", help="List key metadata across owners")
    listing.add_argument("--subject", help="Show only keys owned by this OIDC subject")
    revoke = commands.add_parser("revoke", help="Revoke a key by its public ID")
    revoke.add_argument("key_id", metavar="KEY_ID")
    args = parser.parse_args(argv)

    try:
        settings = APIKeySettings.from_env(Config.CONTENT_DIR)
        if settings is None:
            print("Set STASH_MCP_API_KEYS_ENABLED=true to manage MCP API keys.", file=sys.stderr)
            return 1
        owner = None
        if args.command == "list" and args.subject is not None:
            issuer = os.environ.get("STASH_OAUTH_ISSUER")
            if not issuer:
                raise ValueError("Set STASH_OAUTH_ISSUER to list keys by OIDC subject.")
            if not args.subject:
                raise ValueError("Provide a nonempty OIDC subject.")
            owner = owner_for_subject(issuer, args.subject)
        store = APIKeyStore(settings)
        if args.command == "create":
            info, token = store.create(args.name, owner="operator", days=args.days)
            print(f"Created {info.id}, expires {_timestamp(info.expires_at)}.", file=sys.stderr)
            print(token)
        elif args.command == "list":
            rows = store.list_keys(owner=owner)
            print("ID\tNAME\tOWNER\tCREATED_UTC\tEXPIRES_UTC\tSTATUS")
            now = time.time()
            for key in rows:
                if key.revoked_at is not None:
                    status = "revoked"
                elif key.expires_at <= now:
                    status = "expired"
                else:
                    status = "active"
                # JSON quoting keeps user names and identity-provider subjects on one safe line.
                print(
                    key.id,
                    json.dumps(key.name),
                    json.dumps(key.owner),
                    _timestamp(key.created_at),
                    _timestamp(key.expires_at),
                    status,
                    sep="\t",
                )
        elif store.revoke(args.key_id):
            print("Key revoked.", file=sys.stderr)
        else:
            print("No matching unrevoked key.", file=sys.stderr)
            return 1
    except (OSError, ValueError, APIKeyStoreError) as exc:
        print(f"Error: {ascii(str(exc))[1:-1]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
