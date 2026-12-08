"""Print an Agora RTC token (publisher role) for one channel and uid, for hand-running the worker container.

    uv run python scripts/mint_rtc_token.py <channel> [uid] [ttl_seconds]     # defaults: uid 2, 600 s

Reads AGORA_APP_ID and AGORA_APP_CERTIFICATE by name from .env (or AGORA_ENV_SECRETS_FILE, or the process
environment). Only the token is printed to stdout; it expires after the ttl, treat it like a secret until then.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import capture_run as cr  # noqa: E402

from ojin_agora_gateway.adapters import RtcTokenMinter  # noqa: E402


def mint(channel: str, uid: str = "2", ttl_s: int = 600, creds: dict[str, str] | None = None, generate=None) -> str:
    creds = cr.load_secrets(cr.REQUIRED_ENV) if creds is None else creds
    missing = [n for n in cr.REQUIRED_ENV if n not in creds]
    if missing:
        raise SystemExit("missing credentials (names): " + ", ".join(missing))
    minter = RtcTokenMinter(creds["AGORA_APP_ID"], creds["AGORA_APP_CERTIFICATE"], generate)
    return minter.mint(channel, uid, ttl_s)


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    print(mint(argv[0], argv[1] if len(argv) > 1 else "2", int(argv[2]) if len(argv) > 2 else 600))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
