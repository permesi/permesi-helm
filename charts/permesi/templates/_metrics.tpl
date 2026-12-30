{{/* vim: set filetype=mustache: */}}
{{/* The metrics have no TLS and ask nobody who they are, so only the collector may reach them. */}}

{{- define "permesi.metricsIngress" -}}
{{- if not .Values.metrics.from -}}
{{- fail "permesi: metrics.enabled requires metrics.from: who may read them, as in the from of a NetworkPolicy" -}}
{{- end -}}
- from:
    {{- toYaml .Values.metrics.from | nindent 4 }}
  ports:
    - port: {{ .Values.metrics.port }}
      protocol: TCP
{{- end -}}

{{/* Nothing but metrics.from may open the port of the metrics. */}}
{{- define "permesi.validateMetrics" -}}
{{- range .Values.extraEnv -}}
{{- if eq (toString .name) "PERMESI_EMAIL_METRICS_ADDR" -}}
{{- fail "permesi: PERMESI_EMAIL_METRICS_ADDR is gone since Permesi 0.7.3, which does not start with it; use the metrics values" -}}
{{- end -}}
{{- if has (toString .name) (list "PERMESI_PORT" "PERMESI_METRICS_ADDR") -}}
{{- fail "permesi: use config.port and the metrics values, not extraEnv, for the ports" -}}
{{- end -}}
{{- end -}}
{{- $metrics := .Values.metrics | default dict -}}
{{- if $metrics.enabled -}}
{{- $port := int $metrics.port -}}
{{- if and (not .Values.config.socketPath) (eq $port (int .Values.config.port)) -}}
{{- fail "permesi: metrics.port must not be config.port" -}}
{{- end -}}
{{- if .Values.networkPolicy.enabled -}}
{{- range .Values.networkPolicy.ingress -}}
{{- if not .ports -}}
{{- fail "permesi: with metrics.enabled every networkPolicy.ingress rule needs ports, or it opens the metrics too" -}}
{{- end -}}
{{- range .ports -}}
{{- $first := int .port -}}
{{- if or (not .port) (eq (toString .port) "metrics") (and (le $first $port) (ge (int (default $first .endPort)) $port)) -}}
{{- fail "permesi: networkPolicy.ingress must not open metrics.port; name who may read the metrics in metrics.from" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- else if ($metrics.podMonitor | default dict).enabled -}}
{{- fail "permesi: metrics.podMonitor.enabled requires metrics.enabled" -}}
{{- end -}}
{{- end -}}
