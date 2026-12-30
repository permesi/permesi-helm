{{/* vim: set filetype=mustache: */}}
{{/* The metrics have no TLS and ask nobody who they are, so only the collector may reach them. */}}

{{- define "genesis.metricsIngress" -}}
{{- if not .Values.metrics.from -}}
{{- fail "genesis: metrics.enabled requires metrics.from: who may read them, as in the from of a NetworkPolicy" -}}
{{- end -}}
- from:
    {{- toYaml .Values.metrics.from | nindent 4 }}
  ports:
    - port: {{ .Values.metrics.port }}
      protocol: TCP
{{- end -}}
