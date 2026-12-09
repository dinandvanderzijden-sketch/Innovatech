#!/usr/bin/env bash
# Bouw de AWS-resources voor de identity lifecycle.
# Gebruik: ./scripts/deploy.sh [--auto-approve]
set -euo pipefail

HIER="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HIER/../infra"

if ! aws sts get-caller-identity >/dev/null 2>&1; then
  echo "Geen geldige AWS-credentials. Doe eerst 'aws configure sso' of 'aws configure'." >&2
  exit 1
fi

terraform init -input=false
terraform fmt -check
terraform validate
terraform plan -out=tfplan

if [[ "${1:-}" == "--auto-approve" ]]; then
  terraform apply -auto-approve tfplan
else
  terraform apply tfplan
fi
rm -f tfplan

cat <<'EOF'

Klaar. Laad de omgeving en controleer:

  eval "$(./scripts/aws-env.sh)"
  python3 -m pip install -r requirements.txt
  python3 scripts/preflight.py

Daarna:

  python3 lifecycle.py --provider aws --cognito aws --audit s3 setup
  python3 lifecycle.py --provider aws --cognito aws --audit s3 join 1004
EOF
