{{- define "repokiln.name" -}}
{{- printf "%s-%s" .root.Release.Name .repo.name -}}
{{- end -}}
{{- define "repokiln.volume" -}}
{{- if eq .repo.storage.type "nfs" }}
nfs:
  server: {{ .repo.storage.nfs.server | quote }}
  path: {{ .repo.storage.nfs.path | quote }}
  readOnly: {{ .readOnly }}
{{- else }}
persistentVolumeClaim:
  claimName: {{ default (include "repokiln.name" .) .repo.storage.pvc.existingClaim }}
  readOnly: {{ .readOnly }}
{{- end }}
{{- end -}}

{{- define "repokiln.initStorage" -}}
- name: init-storage
  image: {{ printf "%s:%s" .root.Values.image.repository .root.Values.image.tag | quote }}
  imagePullPolicy: {{ .root.Values.image.pullPolicy }}
  command: [python3, -c]
  args:
    - |
      from pathlib import Path
      import sys
      directory = Path('/storage') / sys.argv[1]
      if directory.is_symlink():
          raise RuntimeError('Repository subdirectory must not be a symlink')
      directory.mkdir(exist_ok=True)
      {{- if and .root.Values.webapp.enabled .root.Values.webapp.logSpool.enabled }}
      (directory / '.log-spool').mkdir(exist_ok=True)
      {{- end }}
      content = directory / 'repository'
      {{- if has (default "mirror" .repo.mode) (list "hosted" "replica") }}
      generations = directory / '.generations'
      if generations.is_symlink() or (content.is_symlink() and content.resolve(strict=True).parent != generations.resolve()):
          raise RuntimeError('Hosted publication points outside its generation directory')
      {{- if dig "publishing" "enabled" false .repo }}
      (directory / '.incoming').mkdir(exist_ok=True)
      {{- end }}
      {{- else }}
      if content.is_symlink():
          raise RuntimeError('Repository content must not be a symlink')
      content.mkdir(exist_ok=True)
      {{- end }}
    - {{ default "." .repo.storage.subPath | quote }}
  securityContext:
    allowPrivilegeEscalation: false
    readOnlyRootFilesystem: true
    capabilities: {drop: [ALL]}
  volumeMounts:
    - name: {{ .volumeName }}
      mountPath: /storage
{{- end -}}

{{- define "repokiln.configHash" -}}
{{- dict "repository" (omit .repo "bootstrap" "category") "proxy" .root.Values.proxy | toJson | sha256sum -}}
{{- end -}}

{{- define "repokiln.identityEnv" -}}
- {name: INSTALLATION_ID, value: {{ .Values.webapp.identity.installationID | quote }}}
- {name: REPOSITORY_IDS, value: {{ .Values.webapp.identity.repositoryIDs | toJson | quote }}}
{{- end -}}

{{- define "repokiln.initAccess" -}}
- name: init-access
  image: {{ printf "%s:%s" .root.Values.image.repository .root.Values.image.tag | quote }}
  command: [python3, -c]
  args:
    - |
      from pathlib import Path
      import json, re, sys
      destination = Path('/auth-runtime')
      if sys.argv[1] == 'basic':
          content = Path('/credentials/htpasswd').read_text()
          accounts = [line for line in content.splitlines() if line.strip() and not line.startswith('#')]
          if not accounts:
              raise RuntimeError('Credential file contains no accounts')
          names=set()
          for account in accounts:
              fields = account.split(':')
              if len(fields) != 2 or not re.fullmatch(r'[A-Za-z0-9._-]{1,100}', fields[0]):
                  raise RuntimeError('Invalid credential file')
              if fields[0] in names:
                  raise RuntimeError('Duplicate credential account')
              names.add(fields[0])
              hashed = fields[1]
              if not (re.fullmatch(r'\$6\$(?:rounds=[0-9]+\$)?[./A-Za-z0-9]{1,16}\$[./A-Za-z0-9]{86}',hashed) or re.fullmatch(r'\$2[aby]\$(1[0-9]|2[0-9]|3[01])\$[./A-Za-z0-9]{53}', hashed)):
                  raise RuntimeError('Use SHA512-crypt or bcrypt cost 10+ credentials')
          (destination / 'htpasswd').write_text(content)
      else:
          token = Path('/credentials/token').read_text().strip()
          if not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', token):
              raise RuntimeError('Invalid internal authorization token')
          (destination / 'caller.conf').write_text('set $repo_auth_token ' + json.dumps(token) + ';\n')
    - {{ default "basic" .repo.access.mode | quote }}
  securityContext:
    allowPrivilegeEscalation: false
    readOnlyRootFilesystem: true
    capabilities: {drop: [ALL]}
  volumeMounts:
    - {name: credentials, mountPath: /credentials, readOnly: true}
    - {name: auth-runtime, mountPath: /auth-runtime}
{{- end -}}

{{- define "repokiln.auxName" -}}
{{- $name := printf "%s-%s" .base .suffix -}}
{{- if gt (len $name) 52 -}}
{{- printf "%s-%s-%s" (trunc 35 .base) (trunc 6 (sha256sum .base)) .suffix -}}
{{- else -}}{{ $name }}{{- end -}}
{{- end -}}

{{/* Normalised URL prefix a repository is served under: "/" or "/segment[/...]". */}}
{{- define "repokiln.ingressPath" -}}
{{- $path := trimSuffix "/" (default "/" .path) -}}
{{- if $path }}{{ $path }}{{ else }}/{{ end -}}
{{- end -}}

{{/* Public operational metadata only. Never include Secret contents or all values. */}}
{{- define "repokiln.publicIngress" -}}
{{- $annotations := default dict .annotations -}}
{{- dict "enabled" (default false .enabled) "className" (default "" .className) "host" (default "" .host) "entrypoints" (default "" (index $annotations "traefik.ingress.kubernetes.io/router.entrypoints")) "tlsEnabled" (or (not (empty .tls)) (eq (index $annotations "traefik.ingress.kubernetes.io/router.tls") "true")) | toJson -}}
{{- end -}}

{{- define "repokiln.deploymentSettings" -}}
{{- $app := .Values.webapp -}}
{{- $images := dict "worker" (printf "%s:%s" .Values.image.repository .Values.image.tag) "web" .Values.webImage "management" $app.image -}}
{{- $management := dict "databaseSecret" $app.database.existingSecret "migrationSecret" (default $app.database.existingSecret $app.databaseMigrationSecret) "authSecret" (default (printf "%s-app-auth" .Release.Name) $app.auth.existingSecret) "storage" (pick $app.storage "enabled" "capacitySeconds" "usageSeconds") "validation" (pick $app.validation "enabled") "logSpool" (pick $app.logSpool "enabled" "maxBytes") "retention" (pick $app.retention "logDays" "historyDays" "auditDays") "notifications" (dict "enabled" (not (empty $app.notifications.existingSecret)) "stalledMinutes" $app.notifications.stalledMinutes "lowSpacePercent" $app.notifications.lowSpacePercent) "ingress" (include "repokiln.publicIngress" $app.ingress | fromJson) "resources" $app.resources -}}
{{- dict "chartVersion" .Chart.Version "images" $images "jobs" .Values.jobs "proxy" (pick .Values.proxy "httpProxy" "httpsProxy" "noProxy" "existingSecret") "management" $management | toJson -}}
{{- end -}}
