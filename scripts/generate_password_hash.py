"""Generate a bcrypt hash of an admin password.

Usage:
    python scripts/generate_password_hash.py
    (you'll be prompted for the password; the hash prints to stdout)

Or non-interactively:
    python scripts/generate_password_hash.py --password '<the password>'

Take the output and store it in Secret Manager as `anses_admin_password_hash`
(if not already set; this hash is shared with the pipeline repo).
"""

import argparse
import getpass

import bcrypt


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--password",
        help="Password to hash. Omit to be prompted (recommended).",
    )
    args = parser.parse_args()

    pwd = args.password or getpass.getpass("Password: ")
    if not pwd:
        raise SystemExit("Empty password rejected")

    salt = bcrypt.gensalt()
    hashed = bcrypt.hashpw(pwd.encode("utf-8"), salt)
    print(hashed.decode("utf-8"))


if __name__ == "__main__":
    main()
