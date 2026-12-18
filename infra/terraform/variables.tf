# Variables del despliegue. Los valores sensibles se pasan por TF_VAR_* o terraform.tfvars
# (terraform.tfvars está en infra/terraform/.gitignore; NUNCA lo subas con claves).

variable "docker_host" {
  description = "Socket o host del daemon Docker (p. ej. unix:///var/run/docker.sock o ssh://usuario@servidor)."
  type        = string
  default     = "unix:///var/run/docker.sock"
}

variable "image_name" {
  description = "Imagen de la aplicación. Si build_local=true se construye con este nombre; si no, se descarga (p. ej. ghcr.io/usuario/centro-control-ferroviario:latest)."
  type        = string
  default     = "centro-control-ferroviario:tf"
}

variable "build_local" {
  description = "Construir la imagen desde el repositorio local (true) o usar una publicada en GHCR (false)."
  type        = bool
  default     = true
}

variable "anthropic_api_key" {
  description = "Clave de la API de Anthropic. Vacía = agentes en modo offline."
  type        = string
  default     = ""
  sensitive   = true
}

variable "ccf_api_key" {
  description = "Clave opcional que protege /api/chat, /api/alerts/analysis y /api/ingest/run (cabecera X-API-Key)."
  type        = string
  default     = ""
  sensitive   = true
}

variable "data_mode" {
  description = "Modo de datos: live | sample | auto."
  type        = string
  default     = "auto"
  validation {
    condition     = contains(["live", "sample", "auto"], var.data_mode)
    error_message = "data_mode debe ser live, sample o auto."
  }
}

variable "grafana_admin_password" {
  description = "Contraseña del administrador de Grafana."
  type        = string
  sensitive   = true
}

variable "ports" {
  description = "Puertos publicados en el host."
  type = object({
    api        = number
    ui         = number
    prometheus = number
    grafana    = number
  })
  default = { api = 8000, ui = 8501, prometheus = 9090, grafana = 3000 }
}
