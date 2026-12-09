#!/usr/bin/env bash
# Print de omgevingsvariabelen uit de Terraform-output.
# Gebruik: eval "$(./scripts/aws-env.sh)"
set -euo pipefail

HIER="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HIER/../infra"

if ! terraform output -json >/dev/null 2>&1; then
  echo "Terraform-output niet gevonden. Voer eerst 'terraform apply' uit in $HIER/../infra." >&2
  exit 1
fi

terraform output -json | python3 -c '
import json, shlex, sys

data = json.load(sys.stdin)

def waarde(naam):
    return data.get(naam, {}).get("value", "")

waarden = {
    "AWS_REGION": waarde("aws_region"),
    "ILM_IDENTITY_STORE_ID": waarde("identity_store_id"),
    "ILM_COGNITO_POOL_ID": waarde("cognito_user_pool_id"),
    "CS3_AUDIT_BUCKET": waarde("audit_bucket"),
    "CS3_COGNITO_DOMAIN": waarde("cognito_domain"),
}

for naam, waarde_ in waarden.items():
    print(f"export {naam}={shlex.quote(str(waarde_))}")
'
