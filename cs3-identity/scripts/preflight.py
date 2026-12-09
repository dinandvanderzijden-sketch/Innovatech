#!/usr/bin/env python3
"""Read-only controle van de AWS-omgeving voor de identity lifecycle.

Gebruik:
  python3 scripts/preflight.py --region eu-central-1 \
      --pool-id <pool-id> --identity-store-id <d-...> [--audit-bucket <naam>]

Zonder argumenten worden AWS_REGION, ILM_COGNITO_POOL_ID,
ILM_IDENTITY_STORE_ID en CS3_AUDIT_BUCKET gebruikt.
"""
from __future__ import annotations

import argparse
import os
import sys


def ok(tekst: str) -> None:
    print(f"  OK    {tekst}")


def fout(tekst: str) -> None:
    print(f"  FOUT  {tekst}")


def waarschuwing(tekst: str) -> None:
    print(f"  LET OP {tekst}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Controleer de AWS-omgeving.")
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "eu-central-1"))
    parser.add_argument("--pool-id", default=os.environ.get("ILM_COGNITO_POOL_ID", ""))
    parser.add_argument("--identity-store-id", default=os.environ.get("ILM_IDENTITY_STORE_ID", ""))
    parser.add_argument("--audit-bucket", default=os.environ.get("CS3_AUDIT_BUCKET", ""))
    parser.add_argument("--require-identity-center", action="store_true",
                        help="laat de controle mislukken als Identity Center ontbreekt")
    args = parser.parse_args()

    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        fout("boto3 ontbreekt. Voer uit: python3 -m pip install -r requirements.txt")
        return 1

    print(f"boto3 {boto3.__version__}, regio {args.region}")
    fouten = 0

    session = boto3.session.Session(region_name=args.region)
    try:
        identiteit = session.client("sts").get_caller_identity()
        ok(f"AWS-identiteit: {identiteit['Arn']}")
    except (ClientError, BotoCoreError) as exc:
        fout(f"geen geldige AWS-credentials: {exc}")
        return 1

    sso = session.client("sso-admin")
    try:
        instanties = sso.list_instances().get("Instances", [])
        if not instanties:
            melding = "geen IAM Identity Center-instance gevonden"
            if args.require_identity_center:
                fout(melding)
                print("        Zet Identity Center aan in de console (organization instance).")
                fouten += 1
            else:
                waarschuwing(melding + "; Cognito-only fallback is toegestaan")
        else:
            store = instanties[0]["IdentityStoreId"]
            ok(f"Identity Center: {instanties[0]['InstanceArn']} (store {store})")
            if args.identity_store_id and args.identity_store_id != store:
                waarschuwing(f"ILM_IDENTITY_STORE_ID wijkt af van de gevonden store ({store})")
    except ClientError as exc:
        melding = f"Identity Center niet leesbaar: {exc}"
        if args.require_identity_center:
            fout(melding)
            print("        Fontys-accounts kunnen sso:* via een SCP blokkeren. Gebruik een eigen account.")
            fouten += 1
        else:
            waarschuwing(melding + "; Cognito-only fallback is toegestaan")

    if args.identity_store_id:
        try:
            client = session.client("identitystore")
            try:
                client.get_group_id(
                    IdentityStoreId=args.identity_store_id,
                    AlternateIdentifier={"UniqueAttribute": {
                        "AttributePath": "displayName",
                        "AttributeValue": "ino-alle-medewerkers",
                    }},
                )
                ok("Identity Store-groep ino-alle-medewerkers gevonden")
            except client.exceptions.ResourceNotFoundException:
                waarschuwing("groep ino-alle-medewerkers bestaat nog niet; voer `setup` uit")
        except (ClientError, BotoCoreError) as exc:
            fout(f"Identity Store niet leesbaar: {exc}")
            fouten += 1

    if args.pool_id:
        try:
            cognito = session.client("cognito-idp")
            pool = cognito.describe_user_pool(UserPoolId=args.pool_id)["UserPool"]
            ok(f"Cognito user pool: {pool['Name']} ({pool['Id']})")
            groepen = cognito.list_groups(UserPoolId=args.pool_id).get("Groups", [])
            ok(f"Cognito-groepen: {', '.join(g['GroupName'] for g in groepen) or '(geen)'}")
        except (ClientError, BotoCoreError) as exc:
            fout(f"Cognito user pool niet leesbaar: {exc}")
            fouten += 1
    else:
        waarschuwing("geen Cognito pool-id; sla de Cognito-controle over")

    if args.audit_bucket:
        try:
            session.client("s3").head_bucket(Bucket=args.audit_bucket)
            ok(f"audit-bucket bereikbaar: {args.audit_bucket}")
        except (ClientError, BotoCoreError) as exc:
            fout(f"audit-bucket niet bereikbaar: {exc}")
            fouten += 1

    print()
    if fouten:
        print(f"{fouten} controle(s) mislukt.")
        return 1
    print("Preflight OK.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
