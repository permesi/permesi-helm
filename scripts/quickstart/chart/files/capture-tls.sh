#!/bin/sh
# Each fixture has its own audience-bound login, exact PKI name and RAM-only key.
set -eu
umask 077
export BAO_TOKEN
BAO_TOKEN=$(bao write -field=token auth/kubernetes/login role="$FIXTURE_ROLE" jwt=@/identity/token)
bundle=/tls/issued.pem
trap 'rm -f "$bundle"' EXIT
bao write -field=certificate "pki-int/issue/$FIXTURE_ROLE" common_name="$FIXTURE_HOST" \
  format=pem_bundle ttl="$FIXTURE_TTL" > "$bundle"
awk '/^-----BEGIN .*PRIVATE KEY-----/{key=1} key; /^-----END .*PRIVATE KEY-----/{key=0}' "$bundle" > /tls/key.pem
awk '/^-----BEGIN CERTIFICATE-----/{cert=1} cert; /^-----END CERTIFICATE-----/{cert=0}' "$bundle" > /tls/chain.pem
test -s /tls/key.pem && test -s /tls/chain.pem
wget -q -O /tls/ca.pem "$BAO_ADDR/v1/pki-root/ca/pem"
grep -q '^-----BEGIN CERTIFICATE-----' /tls/ca.pem
