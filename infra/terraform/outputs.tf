output "urls" {
  description = "Direcciones de los servicios desplegados."
  value = {
    api        = "http://localhost:${var.ports.api}/docs"
    ui         = "http://localhost:${var.ports.ui}"
    prometheus = "http://localhost:${var.ports.prometheus}"
    grafana    = "http://localhost:${var.ports.grafana}"
  }
}
