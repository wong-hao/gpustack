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

An image built from a newer source tree can run against a database created by an older release, or against one that ran an earlier build of the same unreleased release: an unreleased bundle revision keeps its revision id as new steps are folded into it, so Alembic sees the database stamped at the current bundle revision while some steps of that bundle never ran, and `upgrade head` has nothing to do on startup.

A server records a fingerprint of the head revision's script the first time it migrates a database, and on later starts it replays the head revision automatically when the stamped revision's script changed while the revision id stayed the same. A head that is an unreleased bundle revision is replayed once even without a recorded fingerprint, so a database stamped by a server predating the fingerprint check is repaired on the next start. The manual recovery below is for a database whose head is a released revision, or whose missing schema fails startup before the replay runs.

The symptom is a server that logs `Database migration completed` almost instantly — well under a second, rather than the seconds a full bundle takes — followed by missing-column errors. If the server touches the missing object during startup it exits and restarts in a loop, and a reverse proxy in front of it returns `502 Bad Gateway`:

```
Database migration completed.
...
column workers.gpu_device_configs does not exist
```

If the server does not touch it during startup it keeps serving, and only the features that read the new schema fail. API requests come back with an error such as `Unexpected error occurred: ... column catalog_model_entries.payload_hash does not exist`, and background tasks log the same error:

```
2026-12-18 15:25:14.299584+08:00 - gpustack.api.middlewares - ERROR - Unhandled exception in request GET /v2/model-sets
asyncpg.exceptions.UndefinedColumnError: column catalog_model_entries.payload_hash does not exist
```

Check the stamped revision and the column named in the error (add a table check when the error names a missing table):

```bash
docker exec gpustack-server psql -h 127.0.0.1 -U root -d gpustack -c "SELECT * FROM alembic_version;"
docker exec gpustack-server psql -h 127.0.0.1 -U root -d gpustack -c \
  "SELECT column_name FROM information_schema.columns WHERE table_name='workers' AND column_name='gpu_device_configs';"
```

If the version is the current head but the column is missing, follow the steps below. The bundle migration checks every object before creating it, so replaying it is safe.

1. Back up the database. A container that is restarting in a loop means Postgres is only reachable during part of each cycle — retry until the dump succeeds; a server that stays up needs only the single `pg_dump`:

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

   If the container is up, you can instead stamp the version with SQL and restart it, so the startup migration runs the bundle:

   ```bash
   docker exec gpustack-server psql -h 127.0.0.1 -U root -d gpustack -c "UPDATE alembic_version SET version_num='f8c4a291bd65';"
   docker restart gpustack-server
   ```

   Wait for the migration to finish — this time `Database migration completed` takes as long as the bundle needs — before checking the schema.

3. Confirm the column exists and restart the container. The log should reach `GPUStack Server is ready.`:

   ```bash
   docker exec gpustack-server psql -h 127.0.0.1 -U root -d gpustack -c \
     "SELECT column_name FROM information_schema.columns WHERE table_name='workers' AND column_name='gpu_device_configs';"
   docker restart gpustack-server
   ```

After the upgrade the database is on the newer schema. Rolling the container back to an older image requires restoring the dump taken in step 1.
## Tunnel Worker Stays Unreachable After Re-registering on the Same Address

A worker in [tunnel proxy mode](user-guide/cluster-management.md#tunnel-mode-worker-behind-a-firewall-or-nat) shows
`Not Ready` with this message after it was removed and re-registered on the same machine with
the same `--worker-ip`:

```text
Server cannot access the worker's health check endpoint at http://<advertise_address>:<port>/healthz.
Please verify the port requirements in the documentation
```

Heartbeats keep working, and the worker stays in this state until the server restarts.

The server log shows the cause every few seconds, on the `gpustack.websocket_proxy.message_server`
logger:

```text
[Server] Rejecting client <worker-uuid> claiming CIDRs owned by another client: <ip>/32 (owner <other-worker-uuid>)
```

Each address can be served by one tunnel at a time. The previous worker still holds the claim for
`<ip>`: either its row was deleted while its process kept running, or its tunnel went half-open
(cut off behind NAT without the server noticing) and never reported a disconnect. The `owner` id is
the `worker_uuid` of the worker holding the claim; on a cluster with several servers, run the next
step on the server that worker is connected to.

1. Find the owner by its `worker_uuid`. If it is still listed, remove it in the UI. Removing a worker
   releases its tunnel on every server, and closes the tunnel of its process if that is still running.
2. If the owner is no longer listed, its tunnel is half-open. A server with the tunnel liveness check
   reaps it once the tunnel has been silent for the read timeout; otherwise restart the server.
3. The rejected worker reconnects on its own and goes `Ready`. No restart of the worker is needed.

Rejections with other reasons are logged with other wording, and mean something else:

```text
[Server] Rejecting client <worker-uuid> with invalid claims: [...]
[Server] Rejecting client <worker-uuid> claiming CIDRs outside its addresses: [...]
[Server] Rejecting client <worker-uuid>: its worker is no longer registered
```

The first two are a worker announcing an address or socket path it is not allowed to serve, and
point at a wrong `--worker-ip` or a modified client. The third is a worker whose row was deleted:
its process keeps reconnecting and is refused until it is registered again.

Releases that predate these messages log all of the above as
`Rejecting client <worker-uuid> with out-of-policy claims: [...]`, without naming the owner. There,
restart the server to clear the stale claim, or re-register the worker with a different `--worker-ip`.

## Kubernetes Cluster Settings Cannot Be Saved

Editing any field of a `Kubernetes` cluster fails with:

```text
The first k8s_options.volumeMounts entry is reserved for the gpustack data dir (/var/lib/gpustack) and is required. Send back the entry the cluster already carries, or omit k8s_options entirely to leave the stored options unchanged.
```

The first `volumeMounts` entry of a Kubernetes cluster is the reserved gpustack data dir, and every
submitted `k8s_options` has to carry it — see
[Volume Mounts](user-guide/cluster-management.md#kubernetes-cluster-options). This cluster has no
such entry stored, so there is nothing to send back: `GET /v2/clusters/<id>` either leaves
`k8s_options` out of the response or returns it without `volumeMounts`. The settings form attaches a
`k8s_options` object on every save, so every edit is refused; only a `PUT` that leaves `k8s_options`
out entirely is accepted.

It affects installs whose Default Cluster was created by the server itself as a Kubernetes cluster
(the Helm chart sets `GPUSTACK_DEFAULT_CLUSTER_KUBERNETES=true`) before the release that seeds the
entry at bootstrap. The backfill that repairs older clusters runs before the Default Cluster is
created, so it never saw the row, and once stamped it never runs again — the empty options survive
upgrades. Serving is unaffected: worker manifests still render with the data dir, and chart-managed
workers take their volumes from the chart. Only saving settings is blocked.

Repair the stored row through the API. Read the cluster first: `PUT` replaces `k8s_options`
wholesale, so any other key it carries (`namespace`, `gpuInstanceOptions`, …) has to be merged into
the payload, and `name` must match the cluster's current name.

```bash
# Read the cluster.
curl -s http://<server>/v2/clusters/<id> \
  -H "Authorization: Bearer <YOUR_API_KEY>"

# Send it back with the reserved entry in the first slot.
curl -X PUT http://<server>/v2/clusters/<id> \
  -H "Authorization: Bearer <YOUR_API_KEY>" -H "Content-Type: application/json" \
  -d '{
    "name": "<current cluster name>",
    "k8s_options": {
      "volumeMounts": [{
        "name": "gpustack-data-dir",
        "mountPath": "/var/lib/gpustack",
        "readOnly": false,
        "volumeSource": {"hostPath": {"path": "/var/lib/gpustack", "type": "DirectoryOrCreate"}}
      }]
    }
  }'
```

The validation rejects an *empty* `volumeMounts`; it does not require the entry to already exist in
storage, so this writes it. Afterwards `GET` returns the entry, the settings form's round trip
passes validation, and saving works again — no restart needed. Clusters created by a release that
seeds the entry are never in this state.
