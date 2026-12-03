#!/usr/bin/env python3
"""
Export a base64 GARTH_TOKEN bundle for remote/Cloudflare MCP deployments.

Supports converting an existing local garth session directory (default: ~/.garth)
or performing an interactive one-time login (with MFA prompt support) without
putting your Garmin password in shell history or remote secrets.

Usage:
    python scripts/export_garth_token.py --from-session ~/.garth
    python scripts/export_garth_token.py --login
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Export a GARTH_TOKEN bundle for in-memory remote MCP auth."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--from-session",
        metavar="DIR",
        help="Path to an existing local garth session directory (e.g. ~/.garth)",
    )
    mode.add_argument(
        "--login",
        action="store_true",
        help="Prompt interactively for Garmin email, password, and MFA code",
    )
    args = parser.parse_args()

    import garth

    client = garth.Client()

    if args.from_session:
        session_dir = os.path.expanduser(args.from_session)
        if not os.path.isdir(session_dir):
            print(f"Error: session directory not found: {session_dir}", file=sys.stderr)
            return 1
        client.load(session_dir)
    else:
        email = input("Garmin email: ").strip()
        password = getpass.getpass("Garmin password: ")
        if not email or not password:
            print("Error: email and password are required", file=sys.stderr)
            return 1
        client.login(email, password, prompt_mfa=lambda: input("Garmin MFA code: ").strip())

    token = client.dumps()
    print("\nStore this value as the GARTH_TOKEN secret in GitHub Actions or your secret store (do not commit it):\n")
    print(token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
