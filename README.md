# antigravity-remote

Run Google Antigravity CLI (`agy`) on a Docker host and use Gemini models
from the [Antigravity web app](https://antigravity.google.com). The container
keeps the remote session available around the clock and reconnects after
network interruptions.

The container runs as root and mounts the Docker socket, which is
root-equivalent on the host — run it only on a host you would give the agent
full control of, and don't expose it to untrusted networks.

```
antigravity-remote/
├── compose.yaml                  # the hub container
├── Dockerfile                    # image: tools + docker CLI + verified `agy` release
├── entrypoint.sh                 # container entrypoint launching the supervisor
├── supervisor.py                 # supervisor: reconnect, auth watch, alerts, updates
├── healthcheck.sh                # docker healthcheck (state machine aware)
├── antigravity-login.sh          # guided OAuth sign-in, baked into the image (docker exec)
├── recreate.sh                   # apply staged compose/.env changes via sibling handoff
├── build.sh                      # build locally with verified release SHA256 digests
├── persist-native-config.py      # one-time helper to preserve /root/.config/antigravity
├── .env                          # configuration switches (copy of .env.example)
└── data/
    ├── antigravity/              # /root/.gemini — auth, identity, projects, conversations
    └── antigravity-config/       # /root/.config/antigravity — native client config
```

## First deployment

For an existing installation, read [Moving existing state](#moving-existing-state)
before starting a new container.

```bash
git clone https://github.com/markfrancisonly/antigravity-remote.git
cd antigravity-remote
cp .env.example .env              # optional: set ANTIGRAVITY_DEVICE_NAME, ANTIGRAVITY_TZ, git identity
docker compose up -d              # pulls the published image
docker exec -it antigravity antigravity-login
```

Choose Google OAuth, open the printed URL on your own device, and paste the
returned code into the terminal. The supervisor detects the saved sign-in
automatically even if SSH disconnects; use `/exit` when done to close the login
session. Then open <https://antigravity.google.com> with the same Google account
and select `antigravity-docker` (or your configured `ANTIGRAVITY_DEVICE_NAME`).

No inbound ports, proxy routes, callback listeners, or plaintext network APIs
are exposed. Google manages the outbound authenticated TLS relay using standard
provider CA validation and account authentication.

**Auth & persistence notes:**

- Native Remote Control requires a Google account with access to that feature.
  API keys and Application Default Credentials (ADC) do not replace this
  sign-in.
- Native CLI account state, remote identity, preferences, projects, and
  conversations persist under `./data/antigravity`, mounted at `/root/.gemini`.
- A second native directory, `./data/antigravity-config`, is mounted at
  `/root/.config/antigravity`. It preserves the native `credential-user-scope`
  marker and any additional client config stored there. Back up and restore
  both directories under `./data/` together, and never commit or share `./data/`
  — it contains account credentials.
- The first boot seeds only `cliRemoteControlHostname` in
  `~/.gemini/config/config.json` when absent. Existing persisted config is
  preserved, so changing `ANTIGRAVITY_DEVICE_NAME` later does not overwrite a paired
  identity.
- `agy` stays baked into the image with automatic updates disabled so live
  sessions are not mutated underneath you.

## Why it stays connected (design)

`supervisor.py` runs `agy remote-control serve` directly in the foreground
instead of using `agy`'s OS-service wrapper commands (`start`/`status`). The
`serve` contract is verified during every image build; an incompatible upstream
release fails the build loudly.

Key supervisor behaviors:

- **Network gate:** before launching or retrying, waits until
  `ANTIGRAVITY_NETWORK_PROBE_URL` (default `https://antigravity.google`) answers any
  HTTP response, reporting `network-wait` without burning through retry streaks.
- **Bounded backoff & crash-loop detection:** exponential backoff between
  `ANTIGRAVITY_RECONNECT_BACKOFF_MIN` and `ANTIGRAVITY_RECONNECT_BACKOFF_MAX`, resetting
  after stable runs (≥5 minutes). Five consecutive exits under 60 seconds mark
  backoff unhealthy.
- **Auth & policy parking:** `not signed in` / `invalid_grant` / revoked token
  errors park in `login-required` (unhealthy) without hammering Google, watching
  for saved credential updates or `antigravity-login` completion to resume
  automatically. Account policy blocks park in `policy-blocked`.
- **Clean process-group shutdown:** `SIGTERM`/`SIGINT` forward to the entire
  service process group with a `ANTIGRAVITY_STOP_TIMEOUT` grace period before
  `SIGKILL`, reaping descendants cleanly under `init: true`.
- **Webhook alerts & update notifications:** optional `ANTIGRAVITY_NOTIFY_URL`
  (`text` or `json` via `ANTIGRAVITY_NOTIFY_FORMAT`) alerts on `login-required`,
  `policy-blocked`, and newer upstream `agy` releases (non-mutating GitHub
  Releases check every `ANTIGRAVITY_UPDATE_INTERVAL_HOURS`).
- **Structured container logs:** emits `<RFC3339> LEVEL [supervisor|agy]` lines
  on stdout/stderr for `docker logs` and log viewers; set
  `ANTIGRAVITY_LOG_LEVEL=debug` (default `info`) for state-transition, network-probe,
  credential-watch, and release-check diagnostics.

## The image

CI publishes the image to the GitHub Container Registry for **linux/amd64**
and **linux/arm64** (AArch64, including Raspberry Pi with a 64-bit OS and Apple
Silicon running Linux containers). Each architecture is built and smoke-tested
on a native runner, including `agy` (verified by SHA256 digest and build-time
`remote-control serve` probe), Docker CLI and plugins, Node.js, Python, and
Git. Shared tags are published only after the script checks, Compose
validation, offline tests, and both architecture smoke tests pass:

| Tag | Points at |
|---|---|
| `latest` | the newest build of `main` or of a stable release (also rebuilt weekly for base-image security updates, keeping the SHA256-verified `agy` version pinned) |
| `sha-<commit>` | one exact commit; it never moves |
| `1.2.3`, `1.2`, `1` | the release tag `v1.2.3` |

`compose.yaml` pulls `ghcr.io/markfrancisonly/antigravity-remote`, tagged by
`DOCKER_ANTIGRAVITY_IMAGE_TAG` in `.env` (default `latest`). Docker automatically
selects the matching architecture, so ARM64 hosts use the same Compose file and
tags without a `platform` override. A 64-bit OS is required; 32-bit ARM
(`arm/v7`) is not supported.

The GHCR package must be **Public** so these pulls work without a GitHub login.
A new package published from a public repository normally inherits **Public**
visibility automatically; if yours comes up **Private**, select **Public**
under **Package settings → Change visibility** (see
[GitHub's package visibility instructions](https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility#configuring-visibility-of-packages-for-your-personal-account)).
CI checks anonymous access to the published manifest and fails if the image
cannot be pulled publicly. After changing visibility, rerun the failed job.

To build locally against a specific `agy` release (resolving verified SHA256
digests for both architectures from GitHub Releases):

```bash
bash build.sh 1.5.24
```

Or build the pinned release from `Dockerfile` directly with
`docker compose up -d --build`.

Host-only settings (extra mounts, networks, memory limits, labels, or
`pull_policy: never` to always build this checkout) belong in a
`compose.override.yaml` next to `compose.yaml`: it is gitignored, and Docker
Compose merges it automatically.

## Applying config changes from inside a session

Recreating this container from a session running *inside* it would kill Compose
mid-recreate, so `./recreate.sh` hands `docker compose up -d --remove-orphans`
to a short-lived sibling container (`antigravity-recreate`). Pass `--force-recreate`
when a mounted config change requires replacing the container even without a
Compose diff. Active sessions are interrupted while the container is replaced,
so run it only when sessions can be safely stopped.

## Operations cheat-sheet

```bash
docker logs -f antigravity                              # supervisor + service logs
docker ps                                          # healthy = running/transient grace
docker exec -it antigravity bash                        # shell next to the service
docker exec antigravity healthcheck.sh                  # detailed health status
docker exec antigravity cat /run/antigravity/state           # current supervisor state
docker exec antigravity cat /run/antigravity/state-history   # timestamped state transitions
docker exec -it antigravity antigravity-login                # interactive Google OAuth login
bash recreate.sh                                   # recreate safely (supports --force-recreate)
```

**Healthcheck states:** `running` (live `agy` PID; does not prove relay or
account reachability — verify authenticated access after sign-in), `starting`,
`network-wait`, and `backoff` (transient states, healthy while fresh for <5
minutes and under 5 consecutive fast exits), `login-required`, `policy-blocked`,
`fatal`, and `stopped` (unhealthy).

## Moving existing state

Back up your settings and both state directories while the previous host is
idle. Use a fresh clone for this repository. Map the previous CLI home to
`./data/antigravity` and the native configuration to
`./data/antigravity-config`. Keep both directories private. The CLI reads
its account and project data from `/root/.gemini` inside the container.

Start from `.env.example` and transfer your settings to the matching
`ANTIGRAVITY_*` variables. Set `DOCKER_ANTIGRAVITY_IMAGE_TAG` if you pin an
image tag. Review local overrides for the `antigravity` service, then run
`docker compose config -q`. Only one running container should use this
account state at a time.

### Preserving native configuration from an older container

If you are upgrading a previously running container that predates the
`./data/antigravity-config:/root/.config/antigravity` bind mount, preserve the
container's existing directory **before** recreating with the new mount (while
`antigravity` is running and idle):

```bash
python3 persist-native-config.py
docker compose config -q
```

The helper copies `/root/.config/antigravity` into a private staging directory
under `./data/` and atomically renames it into `./data/antigravity-config`. It
never overwrites existing nonempty state, never prints file contents, and never
restarts the container. Fresh installs do not need this step.

## Official references

- [Antigravity Remote Control (CLI)](https://antigravity.google/docs/remote-control/?tab=cli)
- [Installation and authentication](https://antigravity.google/docs/install/)
- [CLI reference](https://antigravity.google/docs/cli/reference/)
- [Antigravity CLI releases](https://github.com/google-antigravity/antigravity-cli/releases)

## Contributing

Offline regression checks (use a fake CLI and Docker; no live sessions or
network calls):

```bash
bash tests/test-recreate.sh
python3 -m unittest discover -s tests
```

See [HUMAN_POLICY.md](HUMAN_POLICY.md).

## License

MIT — see [LICENSE](LICENSE).
