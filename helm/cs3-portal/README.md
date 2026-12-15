# Helm-chart CS3-portaal (doelplatform EKS)

Deze chart is de deploy-eenheid voor het portaal op **Amazon EKS** (ontwerp 4.2
en 4.10): twee replica's, rolling update, HPA 2–10, PodDisruptionBudget,
non-root/read-only container, NetworkPolicy (default-deny), probes en secrets
via een bestaande Kubernetes-secret (External Secrets Operator).

De werkende demo draait op dit moment op **ECS Fargate achter de interne ALB**.
De chart is daarom nog niet in de pipeline uitgevoerd: het EKS-cluster heeft in
het ontwerp een **prive API-endpoint**, en de GitHub-hosted runner kan dat niet
bereiken. De self-hosted runner in de Platform-VPC (of een CodeBuild-project in
de VPC) is de logische plek om `helm upgrade` uit te voeren zodra het cluster
is aangezet. Zie `docs/CS3-IMPLEMENTATIE.md` voor de afweging en vervolgstappen.

## Uitrollen (op de runner in de VPC)

```bash
aws eks update-kubeconfig --region eu-central-1 --name cs2-dev-cs3
helm upgrade --install portal helm/cs3-portal \
  --namespace hr-portal --create-namespace \
  --set image.repository="$(terraform -chdir=infra output -raw portal_ecr_repository_url)" \
  --set image.tag="$GITHUB_SHA"
```

De secrets (`DB_HOST`, `DB_USER`, `DB_PASSWORD`, `SECRET_KEY`,
`COGNITO_DOMAIN`, `COGNITO_CLIENT_ID`, `COGNITO_CLIENT_SECRET`,
`IMPORT_API_TOKEN`) komen uit Secrets Manager via External Secrets Operator in
de Kubernetes-secret `cs3-portal-secrets`.
