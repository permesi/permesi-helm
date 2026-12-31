{{/* vim: set filetype=mustache: */}}
{{/* The optional daily cleanup of a database without pg_cron. */}}

{{- define "permesi.cleanupScript" -}}
# The login may call this function and nothing else. It fails if another cleanup is still running.
set -eu
PGUSER=$(cat /login/user)
export PGUSER PGPASSFILE=/login/pgpass
psql -X -w -q -v ON_ERROR_STOP=1 -o /dev/null -c 'SELECT public.daily_cleanup()'
echo "The cleanup is done."
{{- end -}}

{{/* A CronJob name may have 52 characters: Kubernetes adds the time to it for each Job. */}}
{{- define "permesi.cleanupName" -}}
{{- printf "%s-cleanup" (include "permesi.fullname" . | trunc 44 | trimSuffix "-") -}}
{{- end -}}

{{- define "permesi.cleanupServiceAccountName" -}}
{{- .Values.cleanup.serviceAccount.name | default (include "permesi.cleanupName" .) -}}
{{- end -}}

{{/* Not the labels of the service's own pods, or its Service would send requests to the Job. */}}
{{- define "permesi.cleanupSelectorLabels" -}}
app.kubernetes.io/name: {{ printf "%s-cleanup" (include "permesi.name" . | trunc 55 | trimSuffix "-") }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "permesi.cleanupLabels" -}}
helm.sh/chart: {{ include "permesi.chart" . }}
{{ include "permesi.cleanupSelectorLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}
