"""CLI entry point for the Robinhood Chain wallet scanner V1."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from src.okx_client import MissingCredentialsError, OkxClient
from src.scanner import Scanner, load_config
from src.storage import JsonStorage
from src.wallet_ranker import aggregate_wallets, write_reports


PROJECT_ROOT = Path(__file__).resolve().parent


def load_dotenv(path: Path) -> None:
    """Load simple KEY=VALUE entries without overwriting process environment."""

    if not path.exists():
        return
    with path.open("r", encoding="utf-8-sig") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if (value.startswith('"') and value.endswith('"')) or (
                value.startswith("'") and value.endswith("'")
            ):
                value = value[1:-1]
            if key:
                os.environ.setdefault(key, value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Cross-rank profitable wallets from Robinhood Chain hot tokens."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="scan once and exit")
    mode.add_argument("--watch", action="store_true", help="scan continuously")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        config = load_config(PROJECT_ROOT / "config.yaml")
        storage = JsonStorage(PROJECT_ROOT)
        storage.initialize()
        load_dotenv(PROJECT_ROOT / ".env")
        client = OkxClient(
            os.getenv("OKX_API_KEY", "").strip(),
            os.getenv("OKX_SECRET_KEY", "").strip(),
            os.getenv("OKX_PASSPHRASE", "").strip(),
        )
    except (OSError, ValueError, MissingCredentialsError) as exc:
        _ensure_empty_reports_if_needed(locals().get("storage"), locals().get("config"))
        print(f"Configuration error: {exc}", file=sys.stderr)
        print("Copy .env.example to .env and fill in the three OKX credentials.", file=sys.stderr)
        return 2

    scanner = Scanner(config, client, storage)
    if args.once:
        summary = scanner.run_once()
        _print_summary(summary)
        return 0 if not summary["errors"] else 1

    try:
        while True:
            summary = scanner.run_once()
            _print_summary(summary)
            if summary["hotTokensStatus"] in {
                "AUTH_REQUIRED",
                "PAYMENT_REQUIRED",
                "UNSUPPORTED",
            } or summary["topTraderStatus"] in {
                "AUTH_REQUIRED",
                "PAYMENT_REQUIRED",
                "UNSUPPORTED",
            }:
                print("Stopped because the API returned a terminal status.", file=sys.stderr)
                return 1
            time.sleep(config.scan_interval_minutes * 60)
    except KeyboardInterrupt:
        print("Stopped.")
        return 0


def _ensure_empty_reports_if_needed(storage: object, config: object) -> None:
    if not isinstance(storage, JsonStorage):
        return
    storage.initialize()
    rankings = aggregate_wallets(storage.load_token_wallets())
    minimum = getattr(config, "min_profitable_tokens", 3)
    write_reports(storage.reports_dir, rankings, int(minimum), "NOT_SCANNED")


def _print_summary(summary: dict[str, object]) -> None:
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
