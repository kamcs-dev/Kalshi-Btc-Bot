#!/usr/bin/env python3
"""Test Kalshi API authentication before going live.

Loads KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH from .env,
signs a request using RSA-PSS, and calls GET /portfolio/balance.

Usage:
    python scripts/test_connection.py
"""
from __future__ import annotations

import base64
import datetime
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
import requests

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

KALSHI_BASE_URL = "https://api.elections.kalshi.com"


def _sign(private_key, text: str) -> str:
    sig = private_key.sign(
        text.encode("utf-8"),
        padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()),
            salt_length=padding.PSS.DIGEST_LENGTH,
        ),
        hashes.SHA256(),
    )
    return base64.b64encode(sig).decode("utf-8")


def _headers(private_key, api_key_id: str, method: str, path: str) -> dict:
    ts_ms = str(int(datetime.datetime.now().timestamp() * 1000))
    msg = ts_ms + method.upper() + path.split("?")[0]
    return {
        "KALSHI-ACCESS-KEY": api_key_id,
        "KALSHI-ACCESS-SIGNATURE": _sign(private_key, msg),
        "KALSHI-ACCESS-TIMESTAMP": ts_ms,
        "Content-Type": "application/json",
    }


def main() -> None:
    api_key_id = os.getenv("KALSHI_API_KEY_ID", "")
    key_path_raw = os.getenv("KALSHI_PRIVATE_KEY_PATH", "kalshi-key.txt")
    key_path = Path(key_path_raw) if Path(key_path_raw).is_absolute() else ROOT / key_path_raw

    if not api_key_id:
        print("ERROR: KALSHI_API_KEY_ID not set in .env", file=sys.stderr)
        sys.exit(1)
    if not key_path.exists():
        print(f"ERROR: private key not found at {key_path}", file=sys.stderr)
        sys.exit(1)

    with open(key_path, "rb") as f:
        private_key = serialization.load_pem_private_key(
            f.read(), password=None, backend=default_backend()
        )

    print(f"Key file : {key_path}")
    print(f"Key ID   : {api_key_id}")
    print(f"Endpoint : {KALSHI_BASE_URL}")
    print()

    path = "/trade-api/v2/portfolio/balance"
    try:
        resp = requests.get(
            KALSHI_BASE_URL + path,
            headers=_headers(private_key, api_key_id, "GET", path),
            timeout=10,
        )
    except requests.RequestException as exc:
        print(f"Request failed: {exc}", file=sys.stderr)
        sys.exit(1)

    print(f"HTTP {resp.status_code}")
    if resp.ok:
        data = resp.json()
        cents = data.get("balance", 0)
        print(f"Balance  : ${cents / 100:.2f}")
    else:
        print(f"Error    : {resp.text}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
