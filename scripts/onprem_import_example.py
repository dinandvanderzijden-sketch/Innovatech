#!/usr/bin/env python3
"""Voorbeeldclient voor de on-prem import-API (alleen Python-standaardbibliotheek).

Gebruik:
  PORTAL_URL=http://localhost:8081 IMPORT_TOKEN=... python3 scripts/onprem_import_example.py \
      --batch-id hr-export-2026-12-15-001 --email nora.deboer@innovatech.example

Dit script is bedoeld als referentie voor de on-prem HR-bron die jij zelf bouwt.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request


def verzoek(url: str, token: str, methode: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=methode,
        headers={"Content-Type": "application/json", "X-Import-Token": token},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as antwoord:
            return antwoord.status, json.loads(antwoord.read().decode("utf-8"))
    except urllib.error.HTTPError as fout:
        body = fout.read().decode("utf-8", errors="replace")
        try:
            return fout.code, json.loads(body)
        except ValueError:
            return fout.code, {"fout": body}


def main() -> int:
    parser = argparse.ArgumentParser(description="Importeer een fictieve medewerker via de CS3 import-API.")
    parser.add_argument("--batch-id", default="hr-export-2026-12-15-001")
    parser.add_argument("--email", default="nora.deboer@innovatech.example")
    parser.add_argument("--batch-status", action="store_true",
                        help="vraag alleen de status van de batch op")
    args = parser.parse_args()

    base = os.environ.get("PORTAL_URL", "http://localhost:8081").rstrip("/")
    token = os.environ.get("IMPORT_TOKEN", "")
    if not token:
        print("Zet IMPORT_TOKEN in de omgeving.", file=sys.stderr)
        return 2

    if args.batch_status:
        status, body = verzoek(f"{base}/api/v1/import/batches/{args.batch_id}", token)
        print(status, json.dumps(body, indent=2, ensure_ascii=False))
        return 0 if status == 200 else 1

    payload = {
        "batch_id": args.batch_id,
        "source": "onprem-hr",
        "employees": [{
            "voornaam": "Nora",
            "achternaam": "de Boer",
            "email": args.email,
            "afdeling": "Finance",
            "rol": "hr-medewerker",
            "startdatum": "2027-01-04",
        }],
    }
    status, body = verzoek(f"{base}/api/v1/import/employees", token, "POST", payload)
    print(status, json.dumps(body, indent=2, ensure_ascii=False))
    return 0 if status in (200, 202) else 1


if __name__ == "__main__":
    raise SystemExit(main())
