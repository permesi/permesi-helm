#!/bin/sh
# Render the exact fixture identity into a single atomically replaced RAM file.
# Agent owns the projected JWT. Listeners can only read their current bundle.
set -eu
umask 077
wget -q -O /tls/ca.new "$BAO_ADDR/v1/pki-root/ca/pem"
grep -q '^-----BEGIN CERTIFICATE-----' /tls/ca.new
mv /tls/ca.new /tls/ca.pem
cat > /tmp/leaf.tpl <<TEMPLATE
{{- with pkiCert "pki-int/issue/$FIXTURE_ROLE" "common_name=$FIXTURE_HOST" "ttl=$FIXTURE_TTL" }}
{{ .Data.Cert }}
{{ with secret "pki-int/cert/ca_chain" }}{{ .Data.certificate }}{{ end }}
{{ .Data.Key }}
{{- end }}
TEMPLATE
cat > /tmp/agent.hcl <<CONFIG
vault { address = "$BAO_ADDR" }
auto_auth {
  method "kubernetes" {
    config = { role = "$FIXTURE_ROLE", token_path = "/identity/token", audience = "$FIXTURE_AUDIENCE" }
  }
}
template {
  source = "/tmp/leaf.tpl"
  destination = "/tls/bundle.pem"
  perms = "0600"
  error_on_missing_key = true
  backup = false
}
template_config { lease_renewal_threshold = 0.6 }
CONFIG
exec bao agent -config=/tmp/agent.hcl
