{{/* Release-wide prefix. `helm install b2 …` with no overrides produces b2-api, b2-worker, b2-config. */}}
{{- define "b2.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else if .Values.nameOverride -}}
{{- printf "%s-%s" .Release.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "b2.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end -}}

{{- define "b2.image" -}}
{{- printf "%s:%s" .Values.image.repository (.Values.image.tag | toString) -}}
{{- end -}}

{{/* Pod-level security context shared by every workload: the image runs as uid 10001 and nothing runs as root. */}}
{{- define "b2.podSecurityContext" -}}
{{- toYaml .Values.podSecurityContext -}}
{{- end -}}

{{/* Name of the Secret to read env from: the one the operator manages, or the one this chart builds. */}}
{{- define "b2.secretName" -}}
{{- if .Values.secret.existingSecret -}}
{{- .Values.secret.existingSecret -}}
{{- else -}}
{{- printf "%s-secret" (include "b2.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/* Name of the claim holding the database, snapshots and clips. */}}
{{- define "b2.claimName" -}}
{{- if .Values.persistence.existingClaim -}}
{{- .Values.persistence.existingClaim -}}
{{- else -}}
{{- printf "%s-state" (include "b2.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/* envFrom block, identical for every workload so a new variable cannot land in only three of five places. */}}
{{- define "b2.envFrom" -}}
envFrom:
  - configMapRef:
      name: {{ printf "%s-config" (include "b2.fullname" .) }}
  - secretRef:
      name: {{ include "b2.secretName" . }}
{{- end -}}
