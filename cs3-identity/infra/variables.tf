variable "project" {
  description = "Projectnaam, gebruikt in resource-namen en SSM-paden."
  type        = string
  default     = "cs3"
}

variable "environment" {
  description = "Omgevingsnaam."
  type        = string
  default     = "dev"

  validation {
    condition     = contains(["dev", "prod"], var.environment)
    error_message = "Kies dev of prod."
  }
}

variable "aws_region" {
  description = "AWS-regio; het ontwerp gebruikt Frankfurt."
  type        = string
  default     = "eu-central-1"
}

variable "owner" {
  description = "Eigenaar voor de tags."
  type        = string
  default     = "Dinand van der Zijden"
}

variable "extra_tags" {
  description = "Extra tags bovenop de standaardtags."
  type        = map(string)
  default     = {}
}

variable "enable_identity_center" {
  description = "Beheer de Identity Center-groepen. Zet dit uit als Identity Center nog niet is aangezet."
  type        = bool
  default     = true
}

variable "manage_identity_store_groups" {
  description = "Maak de ino-* groepen aan in Identity Center."
  type        = bool
  default     = true
}

variable "identity_store_groups" {
  description = "Groepen die het script verwacht, met een omschrijving."
  type        = map(string)
  default = {
    "ino-alle-medewerkers" = "Iedereen in dienst"
    "ino-developers"       = "Ontwikkelaars"
    "ino-hr"               = "HR / P&O"
    "ino-platform-admins"  = "Beheer van cloud en cluster"
    "ino-auditors"         = "Audit en compliance"
  }
}

variable "cognito_domain_prefix" {
  description = "Cognito-domeinprefix. Leeg betekent cs3-<account-id>."
  type        = string
  default     = ""
}

variable "cognito_callback_urls" {
  description = "Toegestane callback-URL's voor de OIDC-client."
  type        = list(string)
  default     = ["http://localhost:8080/oauth2/idpresponse", "http://localhost:8081/oauth2/idpresponse"]
}

variable "cognito_logout_urls" {
  description = "Toegestane logout-URL's."
  type        = list(string)
  default     = ["http://localhost:8080/", "http://localhost:8081/"]
}

variable "cognito_generate_secret" {
  description = "Genereer een client secret (aanbevolen voor de ALB)."
  type        = bool
  default     = true
}

variable "cognito_mfa" {
  description = "MFA-instelling van de user pool: OFF, OPTIONAL of ON."
  type        = string
  default     = "OPTIONAL"

  validation {
    condition     = contains(["OFF", "OPTIONAL", "ON"], var.cognito_mfa)
    error_message = "Kies OFF, OPTIONAL of ON."
  }
}

variable "create_audit_bucket" {
  description = "Maak een S3-bucket voor het audit-log."
  type        = bool
  default     = true
}

variable "audit_force_destroy" {
  description = "Sta verwijderen van de audit-bucket met inhoud toe (alleen demo)."
  type        = bool
  default     = true
}

variable "enable_object_lock" {
  description = "Zet S3 Object Lock aan voor een onveranderlijk audit-log (productie)."
  type        = bool
  default     = false
}
