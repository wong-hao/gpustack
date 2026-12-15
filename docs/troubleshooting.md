# Troubleshooting

## View GPUStack Logs

You can view GPUStack logs with the following commands for the default setup:

```bash
docker logs -f gpustack
```

## Enable Debug Mode

You can enable the `DEBUG` mode by setting the `--debug` flag when running GPUStack:

```diff
sudo docker run -d --name gpustack \
    ...
    gpustack/gpustack \
+    --debug
    ...
```

You can also enable GPUStack's debug mode at runtime by running the following command inside the **server container**:

```bash
gpustack reload-config --set debug=true
```

`--debug` enables verbose logging without starting Python memory allocation tracing. To enable memory profiling, set `GPUSTACK_DEBUG_ENABLE_TRACEMALLOC=true` before starting GPUStack. This setting defaults to `false`, works independently of `--debug`, and requires a restart. Enable it when investigating memory usage, since tracing adds CPU and memory overhead.

## Configure Log Level

The log level endpoints require authentication.

You can configure log level of the GPUStack server at runtime by running the following command inside the **server container**. Authenticate with an admin API key:

```bash
curl -X PUT http://localhost/debug/log_level \
    -H "Authorization: Bearer <YOUR_API_KEY>" \
    -d "debug"
```

The same applies to GPUStack workers. Authenticate with the local worker token (defaults to `/var/lib/gpustack/worker_token`):

```bash
curl -X PUT http://localhost:10150/debug/log_level \
    -H "Authorization: Bearer $(cat /var/lib/gpustack/worker_token)" \
    -d "debug"
```

The available log levels are: `trace`, `debug`, `info`, `warning`, `error`, `critical`.

## Reset Admin Password

In case you forgot the admin password, you can reset it by running the following command inside the **server container**:

```bash
gpustack reset-admin-password
```

If you changed the default port using `--port` when starting GPUStack, specify the GPUStack URL using the `--server-url` parameter. It must be run locally on the server and accessed via `localhost`:

```bash
gpustack reset-admin-password --server-url http://localhost:9090
```

## Assist in Accelerators Detection Diagnosis

After successfully deploying the GPUStack Worker as described in the [installation guide](./installation/requirements.md),  
if the Worker fails to detect any devices,  
please enter the corresponding Worker container, run the following command, and report the results to [GPUStack](https://github.com/gpustack/gpustack/issues).

```bash
time GPUSTACK_RUNTIME_LOG_LEVEL=debug GPUSTACK_RUNTIME_LOG_EXCEPTION=1 gpustack-runtime detect --format json
```

## Assist in Model Deployment Diagnosis

If you experience issues after deploying a model, 
please enter the corresponding Worker container, run the following command, and report the results to [GPUStack](https://github.com/gpustack/gpustack/issues).

```bash
gpustack-runtime inspect <model instance name>
```

## Recover from a Database Migration That Was Stamped but Not Applied

An image built from a newer source tree can run against a database created by an older release. In that case Alembic may already be stamped at the current bundle revision while some steps of that bundle never ran, so `upgrade head` has nothing to do on startup.

The symptom is a server that logs `Database migration completed` almost instantly and then exits with a missing column, restarting in a loop; a reverse proxy in front of it returns `502 Bad Gateway`.

```
Database migration completed.
...
column workers.gpu_device_configs does not exist
```

Check the stamped revision and the reported column:

```bash
docker exec gpustack-server psql -h 127.0.0.1 -U root -d gpustack -c "SELECT * FROM alembic_version;"
docker exec gpustack-server psql -h 127.0.0.1 -U root -d gpustack -c \
  "SELECT column_name FROM information_schema.columns WHERE table_name='workers' AND column_name='gpu_device_configs';"
```

If the version is the current head but the column is missing, follow the steps below. The bundle migration checks every object before creating it, so replaying it is safe.

1. Back up the database. The container is restarting, so Postgres is only reachable during part of each cycle — retry until the dump succeeds:

   ```bash
   for i in $(seq 1 120); do
     docker exec gpustack-server pg_dump -h 127.0.0.1 -U root gpustack > gpustack-backup.sql && break
     sleep 2
   done
   ```

2. Stamp back to the revision before the bundle and upgrade again. Take the stamped revision from `alembic_version` and its `down_revision` from `gpustack/migrations/versions/` (for the v2.4 bundle `b6e37a509d24`, the parent is `f8c4a291bd65`):

   ```bash
   docker exec -i gpustack-server python3 - <<'PY'
   import os
   import gpustack
   from alembic import command
   from alembic.config import Config

   cfg = Config()
   cfg.set_main_option(
       "script_location",
       os.path.join(os.path.dirname(gpustack.__file__), "migrations"),
   )
   cfg.set_main_option(
       "sqlalchemy.url", "postgresql://root@127.0.0.1:5432/gpustack"
   )

   command.stamp(cfg, "f8c4a291bd65")
   command.upgrade(cfg, "head")
   PY
   ```

   For an external database configured with `--database-url`, adapt the URL; the embedded database is only reachable from inside the container.

3. Confirm the column exists and restart the container. The log should reach `GPUStack Server is ready.`:

   ```bash
   docker exec gpustack-server psql -h 127.0.0.1 -U root -d gpustack -c \
     "SELECT column_name FROM information_schema.columns WHERE table_name='workers' AND column_name='gpu_device_configs';"
   docker restart gpustack-server
   ```

After the upgrade the database is on the newer schema. Rolling the container back to an older image requires restoring the dump taken in step 1.
