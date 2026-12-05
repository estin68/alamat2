"""Manage resident confirmations for the Alamat pilot."""

import argparse
import json
import os
import sqlite3
from pathlib import Path

from address_resolver import registry_path
from alamat_codes import Unavailable, invite_resident, pending_requests, review_evidence, revoke_resident


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("pending", help="List active address claims for review")
    evidence = commands.add_parser("evidence", help="Read private entrance evidence for an active request")
    evidence.add_argument("request_id")
    evidence.add_argument("--photo-out", type=Path, help="Write the WebP photo to a new file with owner-only access")
    invite = commands.add_parser("invite", help="Issue a confirmation or recovery link after checking the resident")
    invite.add_argument("request_id")
    invite.add_argument("resident_id")
    invite.add_argument("address_id")
    revoke = commands.add_parser("revoke", help="Remove a resident binding and invalidate their sessions")
    revoke.add_argument("resident_id")
    args = parser.parse_args()
    path = registry_path()
    try:
        if args.command == "pending":
            for request in pending_requests(path):
                print(json.dumps(request, ensure_ascii=False))
        elif args.command == "evidence":
            address, pin, photo = review_evidence(path, args.request_id)
            if photo and args.photo_out:
                fd = os.open(args.photo_out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as file:
                    file.write(photo)
            print(json.dumps({"address": address, "pin": pin, "photoAvailable": photo is not None}, ensure_ascii=False))
        elif args.command == "invite":
            origin = os.environ.get("ALAMAT_PUBLIC_ORIGIN", "http://127.0.0.1:8101").rstrip("/")
            secret = invite_resident(path, args.request_id, args.resident_id, args.address_id)
            print(f"{origin}/alamat/address#invite={secret}")
        elif args.command == "revoke":
            revoke_resident(path, args.resident_id)
    except Unavailable:
        parser.exit(1, "The request is unavailable or expired.\n")
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
