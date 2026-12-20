from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import httpx


def load_events(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"{path}:{line_number}: invalid JSON: {error}") from error
            if not isinstance(event, dict):
                raise ValueError(f"{path}:{line_number}: event must be a JSON object")
            events.append(event)
    return events


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Importa eventos JSONL a la API de urgencias."
    )
    parser.add_argument("path", type=Path, help="Archivo de eventos JSONL")
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8000",
        help="URL base de la API",
    )
    parser.add_argument(
        "--outage-id",
        help="Importa como contingencia con este identificador",
    )
    args = parser.parse_args()

    try:
        events = load_events(args.path)
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    endpoint = (
        f"{args.base_url.rstrip('/')}/reconciliation/import"
        if args.outage_id
        else f"{args.base_url.rstrip('/')}/events/batch"
    )
    payload = (
        {"outage_id": args.outage_id, "events": events}
        if args.outage_id
        else {"events": events}
    )
    try:
        response = httpx.post(endpoint, json=payload, timeout=30)
        response.raise_for_status()
    except httpx.HTTPError as error:
        print(f"API request failed: {error}", file=sys.stderr)
        return 1

    print(json.dumps(response.json(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
