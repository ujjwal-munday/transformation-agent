# Container deployment

Build from the project root (Linux containers, CPU model):

```sh
docker build -t transformation-agent:1.0 .
```

Create a private `deploy.env` outside the repository. Supply `DATABASE_URL`,
`GATEWAY_SHARED_SECRET` (at least 32 bytes), `CORS_ORIGINS` (explicit approved
origin), and `JAVA_RUNTIME_URL`. See `handoff/gateway.env.example` for other
settings. Database and Java URLs must be reachable from inside the container;
localhost refers to the container itself. No Java renderer or PostgreSQL server
is bundled in this image.

## UAT: settings from config.yaml

Copy `config.yaml.example` to `config.yaml`, fill in the UAT values and keep it out of Git and the image.
Use one `KEY: "value"` per line, without nesting or comments after a value. The API, migrations,
scripts and training worker all read it from `/app/backend/config.yaml`, or from the path in `CONFIG_FILE`.

It holds the database password and Sculpt token, so store it as a Secret:

```sh
kubectl -n biller create secret generic transformation-agent-config-file --from-file=config.yaml
```

```yaml
# Deployment, under spec.template.spec
containers:
  - name: transformation-agent
    volumeMounts:
      - {name: config-file, mountPath: /app/backend/config.yaml, subPath: config.yaml, readOnly: true}
volumes:
  - name: config-file
    secret: {secretName: transformation-agent-config-file}
```

A non-blank environment variable overrides the same key in the file. For file-only settings, remove `envFrom`
for `transformation-agent-config`; otherwise its values, including `REPLACE_` placeholders, win.
`APP_ENV` is always `production` in the image, which keeps the startup safety checks on.
Restart the pods after changing the file.

## Migrations and start

Run database migrations once before deploying the API:

```sh
docker run --rm --env-file /secure/deploy.env transformation-agent:1.0 python -m alembic upgrade head
docker volume create transformation-models
docker run -d --name transformation-api --env-file /secure/deploy.env -p 8000:8000 -v transformation-models:/app/model-runs transformation-agent:1.0
```

The new named volume is initialized from the image's bundled model files.
Do not bind-mount an empty host directory over `/app/model-runs`: it would hide
the checkpoint. Existing volumes are not refreshed on image updates. Retain
backups and ensure UID/GID 10001 can write the shared model storage.

For feedback training, configure `FEEDBACK_AUTO_TRAIN=true`,
`TRAINING_OPERATOR_IDS`, and an approved fixed benchmark as described in
`docs/FEEDBACK_RETRAINING.md`. Start one worker with the same configuration
and volume:

```sh
docker run -d --name transformation-worker --no-healthcheck --env-file /secure/deploy.env -v transformation-models:/app/model-runs transformation-agent:1.0 python -m scripts.serve_feedback_jobs --poll-seconds 10
```

The API healthcheck uses `/transformation-agent/health` for liveness; use
`/transformation-agent/ready` for deployment
readiness. Monitor worker process/logs separately. Logs go to stderr. Keep the
backend behind the organisation's authenticated gateway; do not expose it
directly to the public internet. No credentials are embedded in the image.

Model training creates candidates; it does not automatically promote them.
This Dockerfile has not been container-build tested locally. Runtime dependency
ranges are used; produce a Linux-specific lock and scan the built image before
production deployment.
