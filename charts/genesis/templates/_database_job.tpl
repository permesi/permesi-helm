{{/* What the Jobs that work on the database have in common. The permesi and genesis charts have the
     same copy of this file, apart from the name of the chart. Each Job has its settings in the values:
     `job` is that part of them, and `root` is the usual context. */}}

{{/* The Agent already names the address, login mount and CA of OpenBao. */}}
{{- define "genesis.databaseJobOpenbaoAddress" -}}
{{- ternary .Values.openbao.agent.address .Values.openbao.url .Values.openbao.agent.enabled -}}
{{- end -}}

{{- define "genesis.databaseJobLoginScript" -}}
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

{{- define "genesis.databaseJobFinishScript" -}}
# Ends the token, and the database login with it. Both expire anyway.
BAO_TOKEN=$(cat /login/token) bao token revoke -self || echo "The login stays valid until it expires."
{{- end -}}

{{- define "genesis.databaseJobOpenbaoContainer" -}}
{{- $job := .job -}}
{{- with .root -}}
{{- $agent := .Values.openbao.agent -}}
image: {{ include "genesis.image" $agent.image | quote }}
imagePullPolicy: {{ $agent.image.pullPolicy }}
securityContext:
  {{- toYaml .Values.securityContext | nindent 2 }}
env:
  - name: HOME
    value: /tmp
  - name: BAO_ADDR
    value: {{ include "genesis.databaseJobOpenbaoAddress" . | quote }}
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
    value: {{ $job.openbao.role | quote }}
  - name: CREDENTIALS
    value: {{ $job.openbao.credentialsPath | quote }}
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
  {{- toYaml $job.resources | nindent 2 }}
{{- end -}}
{{- end -}}

{{/* The start of the pod: its identity, and the login that the next container uses. */}}
{{- define "genesis.databaseJobPod" -}}
{{- $context := . -}}
{{- $job := .job -}}
restartPolicy: Never
activeDeadlineSeconds: {{ $job.timeoutSeconds }}
serviceAccountName: {{ .account }}
automountServiceAccountToken: false
{{- with .root }}
securityContext:
  {{- toYaml .Values.podSecurityContext | nindent 2 }}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
initContainers:
  - name: login
    {{- include "genesis.databaseJobOpenbaoContainer" $context | nindent 4 }}
    command: ["/bin/sh", "-c", {{ include "genesis.databaseJobLoginScript" . | toJson }}]
{{- end }}
{{- end -}}

{{- define "genesis.databaseJobEnv" -}}
{{- $database := .job.database -}}
- name: PGHOST
  value: {{ $database.host | quote }}
- name: PGPORT
  value: {{ $database.port | quote }}
- name: PGDATABASE
  value: {{ $database.name | quote }}
- name: PGSSLMODE
  value: {{ $database.sslmode | quote }}
- name: PGSSLROOTCERT
  value: {{ ternary "/database-ca/ca.pem" "/login/public-ca.pem" (ne $database.ca.existingConfigMap "") | quote }}
- name: PGCONNECT_TIMEOUT
  value: "10"
{{- end -}}

{{- define "genesis.databaseJobVolumeMounts" -}}
- name: login
  mountPath: /login
  readOnly: true
- name: scratch
  mountPath: /tmp
{{- if .job.database.ca.existingConfigMap }}
- name: database-ca
  mountPath: /database-ca
  readOnly: true
{{- end }}
{{- end -}}

{{- define "genesis.databaseJobVolumes" -}}
{{- $database := .job.database -}}
{{- with .root -}}
{{- $agent := .Values.openbao.agent -}}
{{- $native := .Values.openbao.kubernetes -}}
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
{{- end }}
{{- if $database.ca.existingConfigMap }}
- name: database-ca
  configMap:
    name: {{ $database.ca.existingConfigMap }}
    items:
      - key: {{ $database.ca.key }}
        path: ca.pem
{{- end }}
{{- end -}}

{{/* `key` names the settings, `what` the Job, `account` its ServiceAccount and `danger` why that is its own. */}}
{{- define "genesis.validateDatabaseJob" -}}
{{- $key := .key -}}
{{- $agent := .root.Values.openbao.agent -}}
{{- $address := include "genesis.databaseJobOpenbaoAddress" .root -}}
{{- if not .job.database.host -}}
{{- fail (printf "genesis: %s.enabled requires %s.database.host" $key $key) -}}
{{- end -}}
{{- if not (regexMatch "^https?://" $address) -}}
{{- fail (printf "genesis: %s.enabled needs the address of OpenBao: set openbao.agent.address, or an http(s) openbao.url without the Agent" $key) -}}
{{- end -}}
{{- if and (hasPrefix "http://" $address) (not .root.Values.openbao.allowInsecureHttp) -}}
{{- fail (printf "genesis: %s.enabled needs an https:// address of OpenBao, or openbao.allowInsecureHttp for development" $key) -}}
{{- end -}}
{{- if or (empty .job.image.digest) (empty $agent.image.digest) -}}
{{- fail (printf "genesis: %s requires pinned images: set %s.image.digest and openbao.agent.image.digest" .what $key) -}}
{{- end -}}
{{- if or (ne .account (trim .account)) (eq .account "default") -}}
{{- fail (printf "genesis: %s.serviceAccount.name must be the exact name of an account of its own, not default" $key) -}}
{{- end -}}
{{- if and (ne .job.database.sslmode "verify-full") (not .root.Values.database.allowUnverifiedTls) -}}
{{- fail (printf "genesis: %s.database.sslmode other than verify-full requires database.allowUnverifiedTls" $key) -}}
{{- end -}}
{{- if eq .account (include "genesis.serviceAccountName" .root) -}}
{{- fail (printf "genesis: %s needs a ServiceAccount of its own, or %s" .what .danger) -}}
{{- end -}}
{{- end -}}
