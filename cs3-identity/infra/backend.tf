# Gedeelde state voor de GitHub Actions-deploy.
# De bucket bestaat al voor CS2; de sleutel is uniek voor CS3.
terraform {
  backend "s3" {
    bucket       = "cs2-dev-tfstate-491799435972"
    key          = "cs3/dev/identity/terraform.tfstate"
    region       = "eu-central-1"
    encrypt      = true
    use_lockfile = true
  }
}
