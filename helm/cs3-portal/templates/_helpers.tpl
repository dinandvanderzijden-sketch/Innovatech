{{- define "cs3-portal.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "cs3-portal.fullname" -}}
{{- printf "%s-%s" .Release.Name (include "cs3-portal.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "cs3-portal.labels" -}}
app.kubernetes.io/name: {{ include "cs3-portal.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: cs3-lifecycle
{{- end -}}

{{- define "cs3-portal.selectorLabels" -}}
app.kubernetes.io/name: {{ include "cs3-portal.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
