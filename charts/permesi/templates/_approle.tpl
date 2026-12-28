{{/* AppRole auto-auth for the managed OpenBao Agent. The mount, role names and
     file names follow the application's Agent AppRole guide and its delivery
     helper, which hardcode them. */}}

{{/* "kubernetes" when absent, so upgrades with --reuse-values keep their login. */}}
{{- define "permesi.agentAuthMethod" -}}
{{- dig "method" "kubernetes" .Values.openbao.agent.auth -}}
{{- end -}}

{{- define "permesi.agentApprole" -}}
{{- if and .Values.openbao.agent.enabled (eq (include "permesi.agentAuthMethod" .) "approle") -}}true{{- end -}}
{{- end -}}

{{/* UID of the issuer containers. It differs from the application and Agent UID. */}}
{{- define "permesi.issuerUid" -}}10002{{- end -}}

{{/* Arguments: namespace, role, roleIdFile, secretIdFile. */}}
{{- define "permesi.approleMethodHCL" -}}
  method "approle" {
{{- with .namespace }}
    namespace   = {{ . | quote }}
{{- end }}
    mount_path  = "auth/approle"
    exit_on_err = true
    config = {
      role_id_file_path                   = {{ .roleIdFile | quote }}
      secret_id_file_path                 = {{ .secretIdFile | quote }}
      remove_secret_id_file_after_reading = false
      secret_id_response_wrapping_path    = {{ printf "auth/approle/role/%s/secret-id" .role | quote }}
    }
  }
{{- end -}}

{{- define "permesi.issuerAgentHCL" -}}
pid_file = "/tmp/openbao-agent.pid"

vault {
  address = {{ .Values.openbao.agent.address | quote }}
{{- if .Values.openbao.agent.ca.existingConfigMap }}
  ca_cert = {{ printf "/openbao/ca/%s" .Values.openbao.agent.ca.key | quote }}
{{- end }}
}

auto_auth {
  {{ include "permesi.approleMethodHCL" (dict "namespace" .Values.openbao.namespace "role" "permesi-agent-secret-id-issuer" "roleIdFile" "/var/run/secrets/openbao-issuer/role-id" "secretIdFile" "/var/run/openbao-issuer/wrapped") }}

  sink "file" {
    config = {
      path = "/var/run/openbao-issuer/token"
      mode = 0600
    }
  }
}
{{- end -}}

{{/* ConfigMap entries used only in AppRole mode. None holds a credential. */}}
{{- define "permesi.approleConfigData" -}}
issuer-agent.hcl: |
  {{- include "permesi.issuerAgentHCL" . | nindent 2 }}
issuer-agent-start.sh: |
  {{- .Files.Get "files/issuer-agent-start.sh" | nindent 2 }}
secret-id-start.sh: |
  {{- .Files.Get "files/secret-id-start.sh" | nindent 2 }}
receive-bootstrap.sh: |
  {{- .Files.Get "files/receive-bootstrap.sh" | nindent 2 }}
openbao-agent-secret-id-issuer.py: |
  {{- .Files.Get "files/openbao-agent-secret-id-issuer.py" | nindent 2 }}
{{- end -}}

{{- define "permesi.issuerSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ include "permesi.issuerUid" . }}
runAsGroup: {{ include "permesi.issuerUid" . }}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop:
    - ALL
{{- end -}}

{{/* Native sidecars that must start before the workload Agent: the issuer's own
     Agent, then the delivery helper. Kubernetes starts each one after the
     previous startup probe succeeds. */}}
{{- define "permesi.approleInitContainers" -}}
{{- $agent := .Values.openbao.agent -}}
{{- $approle := $agent.auth.approle -}}
- name: openbao-issuer-agent
  image: {{ include "permesi.image" $agent.image | quote }}
  imagePullPolicy: {{ $agent.image.pullPolicy }}
  command: ["sh", "/openbao/config/issuer-agent-start.sh"]
  restartPolicy: Always
  securityContext:
    {{- include "permesi.issuerSecurityContext" . | nindent 4 }}
  env:
    - name: HOME
      value: /tmp
    - name: POD_UID
      valueFrom:
        fieldRef:
          fieldPath: metadata.uid
  volumeMounts:
    - name: openbao-agent-config
      mountPath: /openbao/config
      readOnly: true
    {{- if $agent.ca.existingConfigMap }}
    - name: openbao-agent-ca
      mountPath: /openbao/ca
      readOnly: true
    {{- end }}
    - name: openbao-issuer-role-id
      mountPath: /var/run/secrets/openbao-issuer
      readOnly: true
    - name: openbao-issuer
      mountPath: /var/run/openbao-issuer
    - name: openbao-issuer-scratch
      mountPath: /tmp
  # A token file means that the first login succeeded. Waiting for a wrapper is not a
  # failure, and killing the container would only delay it, so the limit is very high.
  startupProbe:
    exec:
      command: ["test", "-s", "/var/run/openbao-issuer/token"]
    periodSeconds: 2
    timeoutSeconds: 5
    failureThreshold: 100000000
  resources:
    {{- toYaml $approle.issuer.resources | nindent 4 }}
- name: openbao-secret-id
  image: {{ include "permesi.image" $approle.delivery.image | quote }}
  imagePullPolicy: {{ $approle.delivery.image.pullPolicy }}
  command: ["sh", "/openbao/config/secret-id-start.sh"]
  args:
    - --service=permesi
    {{- with $.Values.openbao.namespace }}
    - {{ printf "--namespace=%s" . | quote }}
    {{- end }}
    - {{ printf "--openbao-url=%s" $agent.address | quote }}
    {{- if $agent.ca.existingConfigMap }}
    - {{ printf "--ca-file=/openbao/ca/%s" $agent.ca.key | quote }}
    {{- end }}
    - --token-file=/var/run/openbao-issuer/token
  restartPolicy: Always
  securityContext:
    {{- include "permesi.issuerSecurityContext" . | nindent 4 }}
  volumeMounts:
    - name: openbao-agent-config
      mountPath: /openbao/config
      readOnly: true
    {{- if $agent.ca.existingConfigMap }}
    - name: openbao-agent-ca
      mountPath: /openbao/ca
      readOnly: true
    {{- end }}
    - name: openbao-issuer
      mountPath: /var/run/openbao-issuer
      readOnly: true
    - name: openbao-secret-id
      mountPath: /var/run/openbao-secret-id
  startupProbe:
    exec:
      command: ["test", "-s", "/var/run/openbao-secret-id/agent/wrapped"]
    periodSeconds: 1
    timeoutSeconds: 5
    failureThreshold: 600
  resources:
    {{- toYaml $approle.delivery.resources | nindent 4 }}
{{- end -}}

{{- define "permesi.approleAgentMounts" -}}
- name: openbao-agent-role-id
  mountPath: /var/run/secrets/openbao-approle
  readOnly: true
- name: openbao-secret-id
  mountPath: /var/run/openbao-secret-id
  subPath: agent
  readOnly: true
{{- end -}}

{{/* A RoleID file from an existing Secret or ConfigMap. */}}
{{- define "permesi.roleIdVolume" -}}
- name: {{ .name }}
  {{- if .source.existingSecret }}
  secret:
    secretName: {{ .source.existingSecret | quote }}
  {{- else }}
  configMap:
    name: {{ .source.existingConfigMap | quote }}
  {{- end }}
    defaultMode: 0440
    items:
      - key: {{ .source.key | quote }}
        path: role-id
{{- end -}}

{{- define "permesi.approleVolumes" -}}
{{- $approle := .Values.openbao.agent.auth.approle -}}
{{ include "permesi.roleIdVolume" (dict "name" "openbao-agent-role-id" "source" $approle.roleId) }}
{{ include "permesi.roleIdVolume" (dict "name" "openbao-issuer-role-id" "source" $approle.issuer.roleId) }}
{{- range list "openbao-secret-id" "openbao-issuer" "openbao-issuer-scratch" }}
- name: {{ . }}
  emptyDir:
    medium: Memory
{{- end }}
{{- end -}}

{{- define "permesi.validateAgentAuth" -}}
{{- $auth := .Values.openbao.agent.auth -}}
{{- $approle := dig "approle" dict $auth -}}
{{- $sources := dict "roleId" (dig "roleId" dict $approle) "issuer.roleId" (dig "issuer" "roleId" dict $approle) -}}
{{- if ne (include "permesi.agentAuthMethod" .) "approle" -}}
{{- if eq (default "" $auth.role) "" -}}
{{- fail "permesi: openbao.agent.auth.role must be set when openbao.agent.enabled" -}}
{{- end -}}
{{- range $name, $source := $sources -}}
{{- if or (dig "existingSecret" "" $source) (dig "existingConfigMap" "" $source) -}}
{{- fail (printf "permesi: openbao.agent.auth.approle.%s requires openbao.agent.auth.method=approle" $name) -}}
{{- end -}}
{{- end -}}
{{- else -}}
{{- /* 3600 was the default until 0.7.6; helm upgrade --reuse-values still passes it. */ -}}
{{- if or $auth.role (ne $auth.mount "kubernetes") (ne $auth.audience "openbao") (not (has (int $auth.tokenExpirationSeconds) (list 3600 86400))) -}}
{{- fail "permesi: openbao.agent.auth.mount/role/audience/tokenExpirationSeconds apply only to openbao.agent.auth.method=kubernetes" -}}
{{- end -}}
{{- range $name, $source := $sources -}}
{{- if eq (empty (dig "existingSecret" "" $source)) (empty (dig "existingConfigMap" "" $source)) -}}
{{- fail (printf "permesi: set exactly one of openbao.agent.auth.approle.%s.existingSecret and existingConfigMap" $name) -}}
{{- end -}}
{{- end -}}
{{- if not (regexMatch "^https://[^/?#@]+/?$" .Values.openbao.agent.address) -}}
{{- fail "permesi: openbao.agent.address must be an https:// origin when openbao.agent.auth.method=approle" -}}
{{- end -}}
{{- if empty (dig "delivery" "image" "digest" "" $approle) -}}
{{- fail "permesi: openbao.agent.auth.approle.delivery.image requires a pinned digest" -}}
{{- end -}}
{{- if eq (int .Values.securityContext.runAsUser) (int (include "permesi.issuerUid" .)) -}}
{{- fail "permesi: securityContext.runAsUser must differ from the SecretID issuer's UID 10002" -}}
{{- end -}}
{{- end -}}
{{- end -}}
