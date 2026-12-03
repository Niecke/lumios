{{- define "lumios.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "lumios.fullname" -}}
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

{{- define "lumios.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
{{ include "lumios.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "lumios.selectorLabels" -}}
app.kubernetes.io/name: {{ include "lumios.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "lumios.postgresHost" -}}
{{- printf "%s-postgres" (include "lumios.fullname" .) -}}
{{- end -}}

{{- define "lumios.redisHost" -}}
{{- printf "%s-redis" (include "lumios.fullname" .) -}}
{{- end -}}

{{/*
Full image reference for one of the application images. The tag has no default:
an unset tag fails the render instead of silently pulling whatever a floating
tag happens to point at. Call with (list "backend" .Values.backend.image).
*/}}
{{- define "lumios.image" -}}
{{- $name := index . 0 -}}
{{- $image := index . 1 -}}
{{- $tag := required (printf "%s.image.tag is required — set it to a promoted tag such as sha-<short>" $name) $image.tag -}}
{{- printf "%s:%s" $image.repository $tag -}}
{{- end -}}

{{/*
Environment shared by the backend Deployment, the workers, the cleanup CronJobs
and the migration Jobs, which run the same image against the same database.
Credentials come via envFrom (including REDIS_URL, which embeds the Redis
password), so they are not repeated here: the backend and the install Job read
the backend Secret, the workers and cleanup CronJobs the reduced worker Secret
(worker-secret.yaml).
*/}}
{{- define "lumios.backendEnv" -}}
- name: APP_VERSION
  value: {{ .Values.backend.image.tag | quote }}
- name: SENTRY_ENVIRONMENT
  value: {{ default .Release.Namespace .Values.sentry.environment | quote }}
- name: SENTRY_RELEASE
  value: {{ printf "lumios-backend@%s" .Values.backend.image.tag | quote }}
- name: SENTRY_TRACES_SAMPLE_RATE
  value: {{ .Values.sentry.tracesSampleRate | quote }}
- name: POSTGRES_HOST
  value: {{ include "lumios.postgresHost" . | quote }}
- name: POSTGRES_PORT
  value: "5432"
- name: POSTGRES_USER
  value: {{ .Values.postgres.username | quote }}
- name: POSTGRES_DB
  value: {{ .Values.postgres.database | quote }}
- name: PUBLIC_BASE_URL
  value: {{ printf "https://%s" .Values.ingress.hosts.backend | quote }}
- name: FRONTEND_URL
  value: {{ printf "https://%s" .Values.ingress.hosts.frontend | quote }}
- name: LANDINGPAGE_URL
  value: {{ printf "https://%s" .Values.ingress.hosts.landingpage | quote }}
- name: S3_ENDPOINT_URL
  value: {{ .Values.s3.endpointUrl | quote }}
- name: S3_PUBLIC_ENDPOINT_URL
  value: {{ default .Values.s3.endpointUrl .Values.s3.publicEndpointUrl | quote }}
- name: S3_BUCKET
  value: {{ .Values.s3.bucket | quote }}
- name: S3_REGION
  value: {{ .Values.s3.region | default "auto" | quote }}
{{- if .Values.backup.enabled }}
- name: BACKUP_GCS_ENDPOINT
  value: {{ .Values.backup.gcs.endpoint | quote }}
{{- if .Values.backup.database.enabled }}
- name: BACKUP_DATABASE_BUCKET
  value: {{ .Values.backup.database.gcs.bucket | quote }}
{{- end }}
{{- if .Values.backup.photos.enabled }}
- name: BACKUP_PHOTOS_BUCKET
  value: {{ .Values.backup.photos.gcs.bucket | quote }}
{{- end }}
{{- end }}
- name: METRICS_PORT
  value: {{ .Values.metrics.port | quote }}
- name: MAIL_SENDER_EMAIL
  value: {{ .Values.backend.mail.senderEmail | quote }}
- name: MAIL_SENDER_NAME
  value: {{ .Values.backend.mail.senderName | quote }}
{{- with .Values.backend.mail.adminEmail }}
- name: ADMIN_EMAIL
  value: {{ . | quote }}
{{- end }}
- name: BREVO_WAITLIST_LIST_ID
  value: {{ .Values.backend.mail.waitlistListId | quote }}
{{- with .Values.backend.google.clientId }}
- name: GOOGLE_CLIENT_ID
  value: {{ . | quote }}
{{- end }}
{{- with .Values.backend.google.frontendClientId }}
- name: GOOGLE_FRONTEND_CLIENT_ID
  value: {{ . | quote }}
{{- end }}
- name: MAX_USERS
  value: {{ .Values.backend.maxUsers | quote }}
- name: CURRENT_AGB_VERSION
  value: {{ .Values.backend.agbVersion | quote }}
- name: JWT_EXPIRY_SECONDS
  value: {{ .Values.backend.jwtExpirySeconds | quote }}
- name: WORKER_JOB_RETENTION_DAYS
  value: {{ .Values.backend.jobRetentionDays | quote }}
- name: NOTIFICATION_RETENTION_DAYS
  value: {{ .Values.backend.notificationRetentionDays | quote }}
- name: GDPR_EXPORT_ARCHIVE_MAX_GIB
  value: {{ .Values.backend.gdprExportArchiveMaxGib | quote }}
- name: GUNICORN_WORKERS
  value: {{ .Values.backend.gunicornWorkers | quote }}
- name: GUNICORN_THREADS
  value: {{ .Values.backend.gunicornThreads | quote }}
- name: VIDEO_UPLOADS_ENABLED
  value: {{ .Values.backend.videoUploadsEnabled | quote }}
- name: MAX_VIDEO_FILE_SIZE
  value: {{ .Values.backend.maxVideoFileSize | int64 | quote }}
{{- end -}}

{{/*
Pod spec fields for the ServiceAccount, argument: the account name. No pod of
the chart calls the Kubernetes API, so none gets a token. The pod field is set
as well as the account's: it wins over the account, so a later change to an
account cannot bring the token back.
*/}}
{{- define "lumios.podServiceAccount" -}}
serviceAccountName: {{ . }}
automountServiceAccountToken: false
{{- end -}}

{{/*
Spec of the migration Jobs (install Job and upgrade hook Job), shared so they
cannot drift apart. Arguments: dict "root" <root context> "secret" <name of the
credentials Secret> "component" <component label> "serviceAccount" <name of
the pod's ServiceAccount>.
*/}}
{{- define "lumios.migrateJobSpec" -}}
{{- $root := .root -}}
{{- $secret := .secret -}}
{{- $component := .component -}}
{{- $serviceAccount := .serviceAccount -}}
# Worst case: the entrypoint waits up to 30 x 5 s = 150 s for PostgreSQL,
# then runs `flask db upgrade` once. A failed upgrade is not retried, so
# backoffLimit is 0, and a hung one (lock wait) is killed after 300 s. The
# HelmReleases set timeout: 10m, above this deadline, so Helm never gives up
# and starts a rollback while the Job still runs.
backoffLimit: 0
activeDeadlineSeconds: 300
template:
  metadata:
    labels:
      {{- include "lumios.selectorLabels" $root | nindent 6 }}
      app.kubernetes.io/component: {{ $component }}
  spec:
    restartPolicy: Never
    {{- include "lumios.podServiceAccount" $serviceAccount | nindent 4 }}
    {{- with $root.Values.priorityClassName }}
    priorityClassName: {{ . | quote }}
    {{- end }}
    securityContext:
      # UID 65532, created by useradd in backend/Dockerfile.
      runAsNonRoot: true
      runAsUser: 65532
      runAsGroup: 65532
      seccompProfile:
        type: RuntimeDefault
    containers:
      - name: migrate
        securityContext:
          allowPrivilegeEscalation: false
          readOnlyRootFilesystem: true
          capabilities:
            drop: ["ALL"]
        image: {{ include "lumios.image" (list "backend" $root.Values.backend.image) | quote }}
        imagePullPolicy: {{ $root.Values.backend.image.pullPolicy }}
        # The command is the interpreter itself, no shell wrapper.
        command: ["/usr/bin/python3", "/entrypoint.py", "migrate"]
        envFrom:
          - secretRef:
              name: {{ $secret }}
        env:
          {{- include "lumios.backendEnv" $root | nindent 10 }}
        resources:
          {{- toYaml $root.Values.migration.resources | nindent 10 }}
        volumeMounts:
          # create_app() writes filesystem sessions here: there is no REDIS_URL.
          - name: tmp
            mountPath: /tmp
    volumes:
      - name: tmp
        emptyDir: {}
{{- end }}

{{/*
Pod spec field topologySpreadConstraints for a Deployment with more than one
replica (empty otherwise or when highAvailability.topologySpread.enabled is
false). Arguments: dict "root" <root context> "component" <component label>
"replicas" <replica count>.
*/}}
{{- define "lumios.topologySpread" -}}
{{- $root := .root -}}
{{- $ts := $root.Values.highAvailability.topologySpread -}}
{{- if and $ts.enabled (gt (int .replicas) 1) }}
topologySpreadConstraints:
  - topologyKey: {{ $ts.topologyKey }}
    maxSkew: {{ $ts.maxSkew }}
    whenUnsatisfiable: {{ $ts.whenUnsatisfiable }}
    labelSelector:
      matchLabels:
        {{- include "lumios.selectorLabels" $root | nindent 8 }}
        app.kubernetes.io/component: {{ .component }}
    {{- with $ts.matchLabelKeys }}
    matchLabelKeys:
      {{- toYaml . | nindent 6 }}
    {{- end }}
{{- end }}
{{- end -}}

{{/*
PodDisruptionBudget document for a Deployment with more than one replica
(empty otherwise or when highAvailability.podDisruptionBudget.enabled is
false). A single replica gets none: maxUnavailable 1 would protect nothing.
Arguments: as lumios.topologySpread.
*/}}
{{- define "lumios.pdb" -}}
{{- $root := .root -}}
{{- $pdb := $root.Values.highAvailability.podDisruptionBudget -}}
{{- if and $pdb.enabled (gt (int .replicas) 1) }}
---
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: {{ include "lumios.fullname" $root }}-{{ .component }}
  labels:
    {{- include "lumios.labels" $root | nindent 4 }}
    app.kubernetes.io/component: {{ .component }}
spec:
  maxUnavailable: {{ $pdb.maxUnavailable }}
  {{- with $pdb.unhealthyPodEvictionPolicy }}
  unhealthyPodEvictionPolicy: {{ . }}
  {{- end }}
  selector:
    matchLabels:
      {{- include "lumios.selectorLabels" $root | nindent 6 }}
      app.kubernetes.io/component: {{ .component }}
{{- end }}
{{- end -}}
