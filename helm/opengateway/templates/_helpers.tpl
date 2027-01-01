{{- define "opengateway.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "opengateway.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "opengateway.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "opengateway.labels" -}}
helm.sh/chart: {{ include "opengateway.chart" . }}
app.kubernetes.io/name: {{ include "opengateway.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "opengateway.selectorLabels" -}}
app.kubernetes.io/name: {{ include "opengateway.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "opengateway.componentSelectorLabels" -}}
{{ include "opengateway.selectorLabels" .root }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "opengateway.componentLabels" -}}
{{ include "opengateway.labels" .root }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "opengateway.image" -}}
{{- if .Values.image.digest -}}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest -}}
{{- else -}}
{{- printf "%s:%s" .Values.image.repository (default .Chart.AppVersion .Values.image.tag) -}}
{{- end -}}
{{- end -}}

{{- define "opengateway.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "opengateway.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "opengateway.secretName" -}}
{{- if .Values.secrets.create -}}
{{- default (printf "%s-secrets" (include "opengateway.fullname" .)) .Values.secrets.name -}}
{{- else -}}
{{- required "gateway.existingSecret must be set when secrets.create=false" .Values.gateway.existingSecret -}}
{{- end -}}
{{- end -}}

{{- define "opengateway.postgresName" -}}
{{- printf "%s-postgres" (include "opengateway.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "opengateway.postgresSecretName" -}}
{{- if .Values.postgres.auth.existingSecret -}}
{{- .Values.postgres.auth.existingSecret -}}
{{- else -}}
{{- printf "%s-auth" (include "opengateway.postgresName" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "opengateway.redisName" -}}
{{- printf "%s-redis" (include "opengateway.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "opengateway.kekPvcName" -}}
{{- if .Values.credentialKek.file.existingClaim -}}
{{- .Values.credentialKek.file.existingClaim -}}
{{- else -}}
{{- printf "%s-kek" (include "opengateway.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "opengateway.kekFilePath" -}}
{{- printf "%s/%s" (trimSuffix "/" .Values.credentialKek.mountPath) .Values.credentialKek.fileName -}}
{{- end -}}

{{- define "opengateway.databaseEnabled" -}}
{{- if ne .Values.deploymentMode "managed" -}}
false
{{- else if .Values.postgres.enabled -}}
true
{{- else if or .Values.postgres.external.url .Values.postgres.external.existingSecret -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{- define "opengateway.redisEnabled" -}}
{{- if ne .Values.deploymentMode "managed" -}}
false
{{- else if .Values.redis.enabled -}}
true
{{- else if or .Values.redis.external.url .Values.redis.external.existingSecret -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{- define "opengateway.validatePublicUrl" -}}
{{- $u := trim .Values.gateway.publicUrl -}}
{{- if not (regexMatch "^https?://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?/?$" $u) -}}
{{- fail (printf "gateway.publicUrl must be scheme://host[:port] with no path or query, got %q" $u) -}}
{{- end -}}
{{- if not .Values.gateway.allowInsecureHttp -}}
{{- if not (hasPrefix "https://" $u) -}}
{{- fail "gateway.publicUrl must use https:// (set gateway.allowInsecureHttp=true only for local smoke tests)" -}}
{{- end -}}
{{- end -}}
{{- if not (or (eq .Values.credentialKek.mode "file") (eq .Values.credentialKek.mode "kms")) -}}
{{- fail (printf "credentialKek.mode must be file or kms, got %q" .Values.credentialKek.mode) -}}
{{- end -}}
{{- if and (eq .Values.credentialKek.mode "kms") (not .Values.credentialKek.kms.keyId) -}}
{{- fail "credentialKek.kms.keyId is required when credentialKek.mode=kms" -}}
{{- end -}}
{{- if and (eq .Values.credentialKek.mode "kms") (not .Values.credentialKek.kms.region) -}}
{{- fail "credentialKek.kms.region is required when credentialKek.mode=kms" -}}
{{- end -}}
{{- if not (or (eq .Values.deploymentMode "managed") (eq .Values.deploymentMode "static")) -}}
{{- fail (printf "deploymentMode must be managed or static, got %q" .Values.deploymentMode) -}}
{{- end -}}
{{- if not (or (eq .Values.migrations.mode "manual") (eq .Values.migrations.mode "hook")) -}}
{{- fail (printf "migrations.mode must be manual or hook, got %q" .Values.migrations.mode) -}}
{{- end -}}
{{- end -}}

{{- define "opengateway.publicHost" -}}
{{- $u := trim .Values.gateway.publicUrl -}}
{{- $noScheme := regexReplaceAll "^https?://" $u "" -}}
{{- regexReplaceAll "[:/].*$" $noScheme "" -}}
{{- end -}}

{{- define "opengateway.kmsServiceAccountAnnotations" -}}
{{- $annotations := dict -}}
{{- if .Values.serviceAccount.annotations -}}
{{- $annotations = mergeOverwrite $annotations .Values.serviceAccount.annotations -}}
{{- end -}}
{{- if and (eq .Values.credentialKek.mode "kms") .Values.credentialKek.kms.serviceAccountAnnotations -}}
{{- $annotations = mergeOverwrite $annotations .Values.credentialKek.kms.serviceAccountAnnotations -}}
{{- end -}}
{{- toYaml $annotations -}}
{{- end -}}
