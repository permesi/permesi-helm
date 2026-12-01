#!/bin/sh
# Publish only the root certificate. The projected Kubernetes token is available
# to this init container alone and can patch only the named public ConfigMap.
set -eu
umask 077
{ printf '{"binaryData":{"ca.pem":"'; base64 /fixture-ca.pem | tr -d '\n'; printf '"}}'; } > /tmp/ca.patch
{ printf 'Authorization: Bearer '; cat /kubernetes/token; printf '\n'; } > /tmp/api.header
curl --fail --silent --show-error --output /dev/null --cacert /kubernetes/ca.crt \
  --request PATCH --header @/tmp/api.header --header 'Content-Type: application/merge-patch+json' \
  --data-binary @/tmp/ca.patch "https://kubernetes.default.svc/api/v1/namespaces/$NAMESPACE/configmaps/$PUBLIC_CA"
rm -f /tmp/api.header /tmp/ca.patch
