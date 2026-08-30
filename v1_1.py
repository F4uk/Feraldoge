"""Run V1.1 wallet profiling without modifying the V1 scanner or reports."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from main import load_dotenv
from src.okx_client import MissingCredentialsError, OkxClient, OkxClientError
from src.scanner import load_config
from src.wallet_profiler import run_v1_1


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
        summary = run_v1_1(
            PROJECT_ROOT,
            client,
            config.chain_index,
            config.min_profitable_tokens,
        )
    except (OSError, ValueError, MissingCredentialsError, OkxClientError) as exc:
        print(f"V1.1 failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not summary["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
