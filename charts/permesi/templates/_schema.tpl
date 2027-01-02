{{/* vim: set filetype=mustache: */}}
{{/* The optional Job that upgrades the database schema. */}}

{{- define "permesi.schemaServiceAccountName" -}}
{{- if .Values.schemaUpgrade.serviceAccount.name -}}
{{- .Values.schemaUpgrade.serviceAccount.name -}}
{{- else -}}
{{- printf "%s-upgrade" (include "permesi.fullname" . | trunc 55 | trimSuffix "-") -}}
{{- end -}}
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
until psql -X -w -f /sql/upgrade_permesi.sql >/tmp/printed 2>/tmp/said; do
  cat /tmp/printed
  cat /tmp/said >&2
  # Any other reason is final. The old schema is still in place. The errors can contain names that
  # other database logins choose, so only this whole line of the script itself counts.
  grep -qxF 'permesi-upgrade: service-connected' /tmp/printed || exit 1
  sleep 5
done
cat /tmp/printed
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
{{- include "permesi.validateDatabaseJob" (dict "root" . "job" .Values.schemaUpgrade "key" "schemaUpgrade"
    "what" "the schema upgrade" "account" (include "permesi.schemaServiceAccountName" .)
    "danger" "Permesi itself could change tables") -}}
{{- $cleanup := .Values.cleanup | default dict -}}
{{- if and $cleanup.enabled (eq (include "permesi.schemaServiceAccountName" .) (include "permesi.cleanupServiceAccountName" .)) -}}
{{- fail "permesi: the cleanup must not share the ServiceAccount of the schema upgrade" -}}
{{- end -}}
{{- if not (.Files.Glob "files/db/upgrade_permesi.sql") -}}
{{- fail "permesi: this chart has no SQL files" -}}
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

{{- define "permesi.schemaPodTemplate" -}}
{{- $sql := include "permesi.schemaSqlName" . -}}
{{- $upgrade := .Values.schemaUpgrade -}}
{{- $context := dict "root" . "job" $upgrade "account" (include "permesi.schemaServiceAccountName" .) -}}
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
  {{- include "permesi.databaseJobPod" $context | nindent 2 }}
    - name: upgrade
      image: {{ include "permesi.image" $upgrade.image | quote }}
      imagePullPolicy: {{ $upgrade.image.pullPolicy }}
      command: ["/bin/sh", "-c", {{ include "permesi.schemaUpgradeScript" . | toJson }}]
      securityContext:
        {{- toYaml .Values.securityContext | nindent 8 }}
      env:
        {{- include "permesi.databaseJobEnv" $context | nindent 8 }}
      volumeMounts:
        - name: sql
          mountPath: /sql
          readOnly: true
        {{- include "permesi.databaseJobVolumeMounts" $context | nindent 8 }}
      resources:
        {{- toYaml $upgrade.resources | nindent 8 }}
  containers:
    - name: finish
      {{- include "permesi.databaseJobOpenbaoContainer" $context | nindent 6 }}
      command: ["/bin/sh", "-c", {{ include "permesi.databaseJobFinishScript" . | toJson }}]
  volumes:
    - name: sql
      projected:
        sources:
          - configMap:
              name: {{ $sql }}
          - configMap:
              name: {{ $sql }}-tables
    {{- include "permesi.databaseJobVolumes" $context | nindent 4 }}
{{- end -}}
