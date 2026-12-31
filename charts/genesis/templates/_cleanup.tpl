{{/* vim: set filetype=mustache: */}}
{{/* The optional daily cleanup of a database without pg_cron. */}}

{{- define "genesis.cleanupScript" -}}
# The login may call this function and nothing else. It fails if another cleanup is still running.
set -eu
PGUSER=$(cat /login/user)
export PGUSER PGPASSFILE=/login/pgpass
psql -X -w -q -v ON_ERROR_STOP=1 -o /dev/null -c 'SELECT public.daily_cleanup()'
echo "The cleanup is done."
{{- end -}}

{{/* A CronJob name may have 52 characters: Kubernetes adds the time to it for each Job. */}}
{{- define "genesis.cleanupName" -}}
{{- printf "%s-cleanup" (include "genesis.fullname" . | trunc 44 | trimSuffix "-") -}}
{{- end -}}

{{- define "genesis.cleanupServiceAccountName" -}}
{{- .Values.cleanup.serviceAccount.name | default (include "genesis.cleanupName" .) -}}
{{- end -}}

{{/* Not the labels of the service's own pods, or its Service would send requests to the Job. */}}
{{- define "genesis.cleanupSelectorLabels" -}}
app.kubernetes.io/name: {{ printf "%s-cleanup" (include "genesis.name" . | trunc 55 | trimSuffix "-") }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "genesis.cleanupLabels" -}}
helm.sh/chart: {{ include "genesis.chart" . }}
{{ include "genesis.cleanupSelectorLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}
