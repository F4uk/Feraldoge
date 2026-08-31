"""Run V1.2 Top-10 followability analysis without modifying V1/V1.1 reports."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from main import load_dotenv
from src.followability import run_v1_2
from src.okx_client import MissingCredentialsError, OkxClient, OkxClientError
from src.scanner import load_config


PROJECT_ROOT = Path(__file__).resolve().parent


def main() -> int:
    try:
        config = load_config(PROJECT_ROOT / "config.yaml")
        load_dotenv(PROJECT_ROOT / ".env")
        client = OkxClient(
            os.getenv("OKX_API_KEY", "").strip(),
            os.getenv("OKX_SECRET_KEY", "").strip(),
            os.getenv("OKX_PASSPHRASE", "").strip(),
        )
        summary = run_v1_2(PROJECT_ROOT, client, config.chain_index)
    except (OSError, ValueError, MissingCredentialsError, OkxClientError) as exc:
        print(f"V1.2 failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not summary["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
