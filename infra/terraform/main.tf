# -----------------------------------------------------------------------------
# Despliegue del centro de control ferroviario con el proveedor Docker de Terraform
# (kreuzwerker/docker). Reproduce lo mismo que docker-compose.yml de forma declarativa:
# red privada, volúmenes persistentes y cuatro contenedores (api, ui, prometheus, grafana).
#
# Uso:
#   cd infra/terraform
#   export TF_VAR_grafana_admin_password='...'      # obligatorio
#   export TF_VAR_anthropic_api_key='...'           # opcional (vacío = modo offline)
#   terraform init && terraform apply
#
# Para un servidor remoto basta con docker_host = "ssh://usuario@servidor" y
# build_local = false + image_name apuntando a la imagen publicada en GHCR por la CI.
# Las claves nunca se escriben en el código: llegan por variables marcadas como sensitive.
# Nota: el estado de Terraform contiene esos valores; guárdalo en un backend cifrado si es real.
# -----------------------------------------------------------------------------

provider "docker" {
  host = var.docker_host
}

locals {
  repo_root = abspath("${path.module}/../..")
  image_id  = var.build_local ? docker_image.app_local[0].image_id : docker_image.app_remote[0].image_id
  common_env = [
    "CCF_DATA_MODE=${var.data_mode}",
    "CCF_DB_PATH=/app/data/ccf.sqlite3",
    "ANTHROPIC_API_KEY=${var.anthropic_api_key}",
    "CCF_API_KEY=${var.ccf_api_key}",
  ]
}

resource "docker_network" "ccf" {
  name = "ccf-net"
}

resource "docker_volume" "data" {
  name = "ccf-data"
}

resource "docker_volume" "prometheus" {
  name = "ccf-prometheus-data"
}

resource "docker_volume" "grafana" {
  name = "ccf-grafana-data"
}

# --- Imagen de la aplicación ---------------------------------------------------
resource "docker_image" "app_local" {
  count = var.build_local ? 1 : 0
  name  = var.image_name
  build {
    context    = local.repo_root
    dockerfile = "Dockerfile"
  }
  # Reconstruye cuando cambian el código o las dependencias.
  triggers = {
    src = sha1(join("", [
      for f in concat(tolist(fileset(local.repo_root, "src/**")), tolist(fileset(local.repo_root, "ui/**")), ["pyproject.toml", "Dockerfile"]) :
      filesha1("${local.repo_root}/${f}") if !strcontains(f, "__pycache__")
    ]))
  }
}

resource "docker_image" "app_remote" {
  count = var.build_local ? 0 : 1
  name  = var.image_name
}

resource "docker_image" "prometheus" {
  name = "prom/prometheus:v2.55.1"
}

resource "docker_image" "grafana" {
  name = "grafana/grafana:11.3.0"
}

# --- Contenedores ---------------------------------------------------------------
resource "docker_container" "api" {
  name    = "ccf-api"
  image   = local.image_id
  restart = "unless-stopped"
  env     = local.common_env
  networks_advanced {
    name    = docker_network.ccf.name
    aliases = ["api"]
  }
  ports {
    internal = 8000
    external = var.ports.api
  }
  volumes {
    volume_name    = docker_volume.data.name
    container_path = "/app/data"
  }
  healthcheck {
    test         = ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"]
    interval     = "30s"
    timeout      = "5s"
    start_period = "60s"
    retries      = 3
  }
}

resource "docker_container" "ui" {
  name    = "ccf-ui"
  image   = local.image_id
  restart = "unless-stopped"
  command = ["streamlit", "run", "ui/app.py", "--server.port=8501", "--server.address=0.0.0.0"]
  env = concat(local.common_env, [
    "CCF_API_URL=http://api:8000",
    "CCF_GRAFANA_URL=http://localhost:${var.ports.grafana}",
    "CCF_PROMETHEUS_URL=http://localhost:${var.ports.prometheus}",
  ])
  networks_advanced {
    name = docker_network.ccf.name
  }
  ports {
    internal = 8501
    external = var.ports.ui
  }
  depends_on = [docker_container.api]
}

resource "docker_container" "prometheus" {
  name    = "ccf-prometheus"
  image   = docker_image.prometheus.image_id
  restart = "unless-stopped"
  command = ["--config.file=/etc/prometheus/prometheus.yml", "--storage.tsdb.retention.time=7d"]
  networks_advanced {
    name    = docker_network.ccf.name
    aliases = ["prometheus"]
  }
  ports {
    internal = 9090
    external = var.ports.prometheus
  }
  # Se copia el fichero al contenedor (funciona también con un docker_host remoto).
  upload {
    file    = "/etc/prometheus/prometheus.yml"
    content = file("${local.repo_root}/monitoring/prometheus.yml")
  }
  volumes {
    volume_name    = docker_volume.prometheus.name
    container_path = "/prometheus"
  }
}

resource "docker_container" "grafana" {
  name    = "ccf-grafana"
  image   = docker_image.grafana.image_id
  restart = "unless-stopped"
  env = [
    "GF_SECURITY_ADMIN_PASSWORD=${var.grafana_admin_password}",
    "GF_AUTH_ANONYMOUS_ENABLED=true",
    "GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer",
    "GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH=/etc/grafana/provisioning/dashboards/centro-control-ferroviario.json",
  ]
  networks_advanced {
    name = docker_network.ccf.name
  }
  ports {
    internal = 3000
    external = var.ports.grafana
  }
  dynamic "upload" {
    for_each = fileset("${local.repo_root}/monitoring/grafana/provisioning", "**")
    content {
      file    = "/etc/grafana/provisioning/${upload.value}"
      content = file("${local.repo_root}/monitoring/grafana/provisioning/${upload.value}")
    }
  }
  volumes {
    volume_name    = docker_volume.grafana.name
    container_path = "/var/lib/grafana"
  }
  depends_on = [docker_container.prometheus]
}
