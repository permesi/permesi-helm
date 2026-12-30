{{/* vim: set filetype=mustache: */}}
{{/* The optional Job that upgrades the database schema. */}}

{{- define "permesi.schemaServiceAccountName" -}}
{{- if .Values.schemaUpgrade.serviceAccount.name -}}
{{- .Values.schemaUpgrade.serviceAccount.name -}}
{{- else -}}
{{- printf "%s-upgrade" (include "permesi.fullname" . | trunc 55 | trimSuffix "-") -}}
{{- end -}}
{{- end -}}

{{/* The Agent already names the address, login mount and CA of OpenBao. */}}
{{- define "permesi.schemaOpenbaoAddress" -}}
{{- ternary .Values.openbao.agent.address .Values.openbao.url .Values.openbao.agent.enabled -}}
{{- end -}}

{{- define "permesi.schemaLoginScript" -}}
# Logs in as the ServiceAccount of this Job and fetches a database login that lasts minutes.
set -eu
umask 077
token=$(bao write -field=token "auth/$MOUNT/login" "role=$ROLE" jwt=@/var/run/secrets/openbao/token)
printf '%s' "$token" > /login/token
BAO_TOKEN=$token bao read -format=json "$CREDENTIALS" > /login/answer
field() { sed -n "s/^ *\"$1\": \"\([^\"]*\)\",*\$/\1/p" /login/answer; }
user=$(field username)
password=$(field password)
rm /login/answer
[ -n "$user" ] && [ -n "$password" ] || { echo "OpenBao returned no database login." >&2; exit 1; }
printf '%s' "$user" > /login/user
printf '*:*:*:%s:%s\n' "$user" "$password" > /login/pgpass
# The PostgreSQL image has no public certificate authorities.
cp /etc/ssl/certs/ca-certificates.crt /login/public-ca.pem
{{- end -}}

{{- define "permesi.schemaUpgradeScript" -}}
# Waits until no Permesi is connected, then upgrades the schema in one transaction.
set -eu
PGUSER=$(cat /login/user)
export PGUSER PGPASSFILE=/login/pgpass
target=$(sed -n 's/^ *target CONSTANT INTEGER := \([0-9]*\);$/\1/p' /sql/upgrade_permesi.sql)
[ -n "$target" ] || { echo "The SQL files name no schema revision." >&2; exit 1; }
found=$(psql -X -w -v ON_ERROR_STOP=1 -tAc 'SELECT max(revision) FROM public.schema_revisions')
if [ "${found:-0}" -gt "$target" ]; then
  echo "The schema has revision $found, which needs a newer chart than this one ($target). Nothing was changed." >&2
  exit 1
fi
if [ "${found:-0}" -eq "$target" ]; then
  echo "The schema has revision $found already; nothing to do."
  exit 0
fi
echo "Upgrading the schema from revision $found to $target."
until psql -X -w -f /sql/upgrade_permesi.sql 2>/tmp/said; do
  cat /tmp/said >&2
  # Any other reason is final. The old schema is still in place.
  grep -q 'Permesi is still connected' /tmp/said || exit 1
  sleep 5
done
{{- end -}}

{{- define "permesi.schemaFinishScript" -}}
# Ends the token, and the database login with it. Both expire anyway.
BAO_TOKEN=$(cat /login/token) bao token revoke -self || echo "The login stays valid until it expires."
{{- end -}}

{{- define "permesi.schemaSqlName" -}}
{{- /* Two releases whose long names begin alike need names of their own. */ -}}
{{- $content := include "permesi.fullname" . -}}
{{- range $path, $_ := .Files.Glob "files/db/*.sql" -}}
{{- $content = printf "%s%s\n%s" $content $path ($.Files.Get $path) -}}
{{- end -}}
{{- printf "%s-sql-%s" (include "permesi.fullname" . | trunc 42 | trimSuffix "-") ($content | sha256sum | trunc 8) -}}
{{- end -}}

{{/* Kubernetes cannot change a Job, so any change gives it another name. */}}
{{- define "permesi.schemaJobName" -}}
{{- printf "%s-upgrade-%s" (include "permesi.fullname" . | trunc 45 | trimSuffix "-") (include "permesi.schemaPodTemplate" . | sha256sum | trunc 8) -}}
{{- end -}}

{{- define "permesi.validateSchemaUpgrade" -}}
{{- with .Values.schemaUpgrade -}}
{{- if .enabled -}}
{{- $agent := $.Values.openbao.agent -}}
{{- if not .database.host -}}
{{- fail "permesi: schemaUpgrade.enabled requires schemaUpgrade.database.host" -}}
{{- end -}}
{{- if not (regexMatch "^https?://" (include "permesi.schemaOpenbaoAddress" $)) -}}
{{- fail "permesi: schemaUpgrade.enabled needs the address of OpenBao: set openbao.agent.address, or an http(s) openbao.url without the Agent" -}}
{{- end -}}
{{- if and (hasPrefix "http://" (include "permesi.schemaOpenbaoAddress" $)) (not $.Values.openbao.allowInsecureHttp) -}}
{{- fail "permesi: schemaUpgrade.enabled needs an https:// address of OpenBao, or openbao.allowInsecureHttp for development" -}}
{{- end -}}
{{- if or (empty .image.digest) (empty $agent.image.digest) -}}
{{- fail "permesi: the schema upgrade requires pinned images: set schemaUpgrade.image.digest and openbao.agent.image.digest" -}}
{{- end -}}
{{- $account := include "permesi.schemaServiceAccountName" $ -}}
{{- if or (ne $account (trim $account)) (eq $account "default") -}}
{{- fail "permesi: schemaUpgrade.serviceAccount.name must be the exact name of an account of its own, not default" -}}
{{- end -}}
{{- if and (ne .database.sslmode "verify-full") (not $.Values.database.allowUnverifiedTls) -}}
{{- fail "permesi: schemaUpgrade.database.sslmode other than verify-full requires database.allowUnverifiedTls" -}}
{{- end -}}
{{- if eq (include "permesi.schemaServiceAccountName" $) (include "permesi.serviceAccountName" $) -}}
{{- fail "permesi: the schema upgrade needs a ServiceAccount of its own, or Permesi itself could change tables" -}}
{{- end -}}
{{- if not ($.Files.Glob "files/db/upgrade_permesi.sql") -}}
{{- fail "permesi: this chart has no SQL files" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Not the labels of Permesi's own pods, or its Service would send requests to the Job. */}}
{{- define "permesi.schemaLabels" -}}
helm.sh/chart: {{ include "permesi.chart" . }}
{{ include "permesi.schemaSelectorLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "permesi.schemaSelectorLabels" -}}
app.kubernetes.io/name: {{ printf "%s-upgrade" (include "permesi.name" . | trunc 55 | trimSuffix "-") }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "permesi.schemaOpenbaoContainer" -}}
{{- $agent := .Values.openbao.agent -}}
image: {{ include "permesi.image" $agent.image | quote }}
imagePullPolicy: {{ $agent.image.pullPolicy }}
securityContext:
  {{- toYaml .Values.securityContext | nindent 2 }}
env:
  - name: HOME
    value: /tmp
  - name: BAO_ADDR
    value: {{ include "permesi.schemaOpenbaoAddress" . | quote }}
  {{- with .Values.openbao.namespace }}
  - name: BAO_NAMESPACE
    value: {{ . | quote }}
  {{- end }}
  {{- if $agent.ca.existingConfigMap }}
  - name: BAO_CACERT
    value: {{ printf "/openbao/ca/%s" $agent.ca.key | quote }}
  {{- end }}
  - name: MOUNT
    value: {{ ternary $agent.auth.mount .Values.openbao.kubernetes.authMount $agent.enabled | quote }}
  - name: ROLE
    value: {{ .Values.schemaUpgrade.openbao.role | quote }}
  - name: CREDENTIALS
    value: {{ .Values.schemaUpgrade.openbao.credentialsPath | quote }}
volumeMounts:
  - name: login
    mountPath: /login
  - name: scratch
    mountPath: /tmp
  - name: openbao-token
    mountPath: /var/run/secrets/openbao
    readOnly: true
  {{- if $agent.ca.existingConfigMap }}
  - name: openbao-ca
    mountPath: /openbao/ca
    readOnly: true
  {{- end }}
resources:
  {{- toYaml .Values.schemaUpgrade.resources | nindent 2 }}
{{- end -}}

{{- define "permesi.schemaPodTemplate" -}}
{{- $sql := include "permesi.schemaSqlName" . -}}
{{- $upgrade := .Values.schemaUpgrade -}}
{{- $agent := .Values.openbao.agent -}}
{{- $native := .Values.openbao.kubernetes -}}
metadata:
  labels:
    {{- include "permesi.schemaSelectorLabels" . | nindent 4 }}
    {{- with $upgrade.podLabels }}
    {{- toYaml . | nindent 4 }}
    {{- end }}
  annotations:
    kubectl.kubernetes.io/default-container: upgrade
    {{- with $upgrade.podAnnotations }}
    {{- toYaml . | nindent 4 }}
    {{- end }}
spec:
  restartPolicy: Never
  activeDeadlineSeconds: {{ $upgrade.timeoutSeconds }}
  serviceAccountName: {{ include "permesi.schemaServiceAccountName" . }}
  automountServiceAccountToken: false
  securityContext:
    {{- toYaml .Values.podSecurityContext | nindent 4 }}
  {{- with .Values.imagePullSecrets }}
  imagePullSecrets:
    {{- toYaml . | nindent 4 }}
  {{- end }}
  {{- with .Values.nodeSelector }}
  nodeSelector:
    {{- toYaml . | nindent 4 }}
  {{- end }}
  {{- with .Values.tolerations }}
  tolerations:
    {{- toYaml . | nindent 4 }}
  {{- end }}
  initContainers:
    - name: login
      {{- include "permesi.schemaOpenbaoContainer" . | nindent 6 }}
      command: ["/bin/sh", "-c", {{ include "permesi.schemaLoginScript" . | toJson }}]
    - name: upgrade
      image: {{ include "permesi.image" $upgrade.image | quote }}
      imagePullPolicy: {{ $upgrade.image.pullPolicy }}
      command: ["/bin/sh", "-c", {{ include "permesi.schemaUpgradeScript" . | toJson }}]
      securityContext:
        {{- toYaml .Values.securityContext | nindent 8 }}
      env:
        - name: PGHOST
          value: {{ $upgrade.database.host | quote }}
        - name: PGPORT
          value: {{ $upgrade.database.port | quote }}
        - name: PGDATABASE
          value: {{ $upgrade.database.name | quote }}
        - name: PGSSLMODE
          value: {{ $upgrade.database.sslmode | quote }}
        - name: PGSSLROOTCERT
          value: {{ ternary "/database-ca/ca.pem" "/login/public-ca.pem" (ne $upgrade.database.ca.existingConfigMap "") | quote }}
        - name: PGCONNECT_TIMEOUT
          value: "10"
      volumeMounts:
        - name: sql
          mountPath: /sql
          readOnly: true
        - name: login
          mountPath: /login
          readOnly: true
        - name: scratch
          mountPath: /tmp
        {{- if $upgrade.database.ca.existingConfigMap }}
        - name: database-ca
          mountPath: /database-ca
          readOnly: true
        {{- end }}
      resources:
        {{- toYaml $upgrade.resources | nindent 8 }}
  containers:
    - name: finish
      {{- include "permesi.schemaOpenbaoContainer" . | nindent 6 }}
      command: ["/bin/sh", "-c", {{ include "permesi.schemaFinishScript" . | toJson }}]
  volumes:
    - name: sql
      projected:
        sources:
          - configMap:
              name: {{ $sql }}
          - configMap:
              name: {{ $sql }}-tables
    - name: login
      emptyDir:
        medium: Memory
        sizeLimit: 2Mi
    - name: scratch
      emptyDir:
        sizeLimit: 16Mi
    - name: openbao-token
      projected:
        sources:
          - serviceAccountToken:
              path: token
              audience: {{ ternary $agent.auth.audience $native.audience $agent.enabled | quote }}
              expirationSeconds: 600
    {{- if $agent.ca.existingConfigMap }}
    - name: openbao-ca
      configMap:
        name: {{ $agent.ca.existingConfigMap }}
    {{- end }}
    {{- if $upgrade.database.ca.existingConfigMap }}
    - name: database-ca
      configMap:
        name: {{ $upgrade.database.ca.existingConfigMap }}
        items:
          - key: {{ $upgrade.database.ca.key }}
            path: ca.pem
    {{- end }}
{{- end -}}
