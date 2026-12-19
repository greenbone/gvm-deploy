{{/*
SPDX-FileCopyrightText: 2026 Greenbone AG
SPDX-License-Identifier: AGPL-3.0-only
*/}}
{{- define "lite.release" -}}
{{- if not (regexMatch "^[a-z][a-z0-9-]{0,38}[a-z0-9]$" .Release.Name) -}}
{{- fail "use a 2-40 character lowercase release name starting with a letter, without dots" -}}
{{- end -}}
{{- .Release.Name -}}
{{- end -}}

{{/* Do not adopt an unrelated pod or resume a differently configured release. */}}
{{- define "lite.instance" -}}
{{- printf "%s-%s-%s" .Release.Name .Chart.Version (toJson .Values | sha256sum | trunc 16) -}}
{{- end -}}

{{- define "lite.podLabels" -}}
io.greenbone.lite.instance: {{ include "lite.instance" . | quote }}
io.greenbone.lite.runtime: {{ .Values.runtimeMode | quote }}
{{- end -}}

{{/* Shared read-only feed view. Only the feed pod owns the write side. */}}
{{- define "lite.feedVolumes" -}}
- name: plugins
  persistentVolumeClaim: {claimName: {{ .Release.Name }}-plugins}
- name: notus
  persistentVolumeClaim: {claimName: {{ .Release.Name }}-notus}
- name: gvm
  persistentVolumeClaim: {claimName: {{ .Release.Name }}-gvm}
{{- end -}}

{{- define "lite.rendererAuth" -}}
- {name: GVMR_AUTH_MODE, value: jwt}
- {name: GVMR_JWT_ISSUER, value: gvmd-lite}
- {name: GVMR_JWT_AUDIENCE, value: gvmr-lite}
- name: GVMR_JWT_SECRET
  valueFrom:
    secretKeyRef: {name: {{ .Release.Name }}-renderer-key, key: GVMR_JWT_SECRET}
{{- end -}}
