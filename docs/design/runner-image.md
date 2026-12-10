# Runner image for ubuntu-latest

Status: implemented. `worker --runner-image` supplies one operator-built
digest when a submit or poll omits `image` and every selected job has
the literal `runs-on: ubuntu-latest`. An explicit `image` still wins.
The image contract is [images/ubuntu-runner/Dockerfile](../../images/ubuntu-runner/Dockerfile).
The capability version stays 12. A version 11 plan is not migrated.
No plan field is added. `.github/workflows/check.yml` is unchanged.
`run_job` still requires a digest and still does not select a default.
This is not a GitHub-equivalence claim. P5's credential is the
GitHub App Rookrunner-App, App ID 5201333, recorded in
[check runs](check-runs.md). This document does not install that App.

The implementation follows this document.

## Why this slice is a design

The local-worker answer is the implemented behavior above. Workflow
execution needs an image pinned by digest. `run_job` requires the
caller to pass one and does not select a default. The worker supplies
the operator digest from `--runner-image` when `image` is omitted.
Publishing stays rejected. Decision 0002 still marks provenance
pending for every other image
([PRD](../prd.md),
[decision 0002](../decisions/0002-m2-capture-and-backend.md)).

NS-4 accepts that caller digest. `runs-on` does not select an image.
`runs-on: ubuntu-latest` is an accepted label. The job container is
created with `--user` set to the caller uid and gid. The entrypoint is
`sh`. The container is not privileged. Host credential directories are
not mounted. The Docker socket stays unmounted unless the worker was
started with `--docker-socket`. When that socket is mounted, the image
must already contain the Docker client. This engine does not install
packages and does not pull a floating tag. The run record stores the
image digest with its `sha256:` prefix.

A step that runs `sudo` or `apt` needs both a Debian package manager
and a uid that `sudo` can resolve. The caller uid is chosen when the
container is created. It is not known when an image is built, and it
is not in the image's passwd. `sudo` then fails before `apt` runs.
This engine does not give the caller passwordless sudo unless the
worker is started with `--passwordless-sudo`. GitHub-hosted
`ubuntu-latest` avoids that because its `runner` user has passwordless
sudo. That image is a virtual-machine image from
[actions/runner-images](https://github.com/actions/runner-images), not
an OCI digest this engine can pin. Tool parity with it is a separate
environment milestone
([runner requirements](../research/actions-runner-requirements.md),
ER-23).

On 2026-10-05, GitHub's `ubuntu-latest` label is Ubuntu 24.04. GitHub's
changelog of 2026-09-17 says the label migrates to Ubuntu 26.04 between
2026-10-19 and 2026-11-19
(https://github.blog/changelog/2026-09-17-ubuntu-26-generally-available-and-latest-migration).
This engine does not follow that label. `.github/workflows/check.yml`
uses `ubuntu-latest` and does not run `sudo` or `apt`. Its identified
Rookrunner run already succeeded with a caller-pinned image. This
design does not change that workflow.

P5 posts one check run through the Rookrunner GitHub App when
`--app-key` is set, then posts the commit status with that
installation token ([check runs](check-runs.md)). Omitting `--app-key`
keeps the NS-40 token file. The plan schema is unchanged. The App
exists. Its name is Rookrunner-App and its App ID is 5201333. The
installation and the private key are still pending. This document
does not install it. P7 designs secrets, `GITHUB_TOKEN`, and
`write` permissions and does not change this image
([secrets](secrets.md)). MB2090 accepted the amended answers on 2026-10-05.

## Options

### A. A written image contract. The caller pin stays required

The repository documents the packages an image needs. The operator
builds it and passes the digest to `--image`, as today. `ubuntu-latest`
stays a label. The engine gains no flag and no default.

This keeps provenance with the operator and changes no submit path.
It does not answer the PRD's request for a project default. Every
submit and every poll still carries a digest.

### B. An operator digest on the worker. Recommended

The operator builds the image in option A and starts the worker with
that digest. A submit or poll that omits `image` uses the digest when
every job in the selected plan has `runs-on: ubuntu-latest`. An
explicit `image` still wins. The engine does not pull, build, or
publish. A missing local image is the existing setup failure
`image digest will not resolve`.

This is the same shape as `worker --node24`: the operator supplies the
bytes, and the worker does not download them. The plan shape does not
change. The run record stores whichever digest actually ran.

### C. The engine pulls or publishes a registry image

A later milestone could publish one digest and have the worker pull
it. Publishing packages is a separate milestone from this repository's
rules. The worker does not download Node. It should not download a
runner image either. This option is not the recommendation.

### D. GitHub's ubuntu-latest image, or a community mirror of it

`actions/runner-images` publishes virtual-machine images. They are
large, they gain and drop tools on a weekly cadence, and the
`ubuntu-latest` label moves on GitHub's calendar. Using one would
claim tool parity this project does not claim. This option is not the
recommendation.

### E. Run the job as root

Root can run `apt` without `sudo`. The accepted container is created
as the caller uid and is not privileged. Root steps would change that
model, and a root job that also has the Docker socket can drive the
host engine. This option is not the recommendation.

## Recommendation

Option B. The image contract is option A. Options C, D, and E are
recorded so a later slice does not reopen them.

The implementation does the following.

1. **Image contract.** One Dockerfile, built by the operator, not by
   this engine and not by `.github/workflows/check.yml`. The base is
   one Ubuntu LTS digest. The open decision below names the release.
   The packages are `bash`, `git`, `ca-certificates`, `sudo`, and the
   Docker client. `apt` is the base image's package manager. The image
   does not install language toolchains, a GitHub tool cache, or the
   `actions/runner` agent. The operator's build is the provenance.
   The base digest is recorded in the Dockerfile. Ubuntu is not
   vendored. A built image is not published.

2. **Worker flag.** `worker --runner-image DIGEST` stores one
   digest-pinned reference, the same forms `run_job` already accepts
   (`sha256:` plus 64 hex characters, or `name@sha256:` plus 64 hex
   characters). The worker does not pull it. `worker.describe` reports
   the digest only when the flag is set. A digest that does not match
   those forms fails worker start.

3. **Which image runs.** An explicit submit or poll `image` is the
   image, as today. When `image` is omitted and the flag is set, the
   flag's digest is used only if every job in the accepted plan has
   the literal `runs-on: ubuntu-latest`. Any other label, including
   `ubuntu-24.04`, `ubuntu-22.04`, `ubuntu-26.04`, and `macos-14`, is
   `CAPABILITY_UNSUPPORTED` and names `runs-on`. No run is created.
   When `image` is omitted and the flag is unset, the result is the
   existing rejection `image is not pinned by digest`, and no run is
   created. Service-container images stay caller pins. They are not
   this image.

4. **Local image only.** The job container is created only after the
   existing inspect path resolves the digest. A missing image is
   `SETUP_FAILED` with `image digest will not resolve`. There is no
   `docker pull`, `docker build`, or registry request on that path.

5. **Caller uid and sudo.** Steps stay `--user` of the caller uid and
   gid. The container stays unprivileged. When the resolved digest is
   the flag's digest, the passwd entry lives as a host file in a new
   attempt directory, `runner-account`, mode 0700, beside `home`,
   `runner-temp`, and `tool-cache`. That directory is outside the
   workspace, so it is not in the artifact manifest. `run_job` first
   runs one short root container, `--user 0:0`, `--rm`, entrypoint
   `sh`, the same shape as the socket-volume chown. The container
   bind-mounts `runner-account` read-write at `/runner-account` and
   mounts nothing else: not the workspace, not the Docker socket, and
   not host credentials. It copies the image's `/etc/passwd` to
   `/runner-account/passwd`, mode 0644, owned by uid 0. When the
   caller uid is missing from that copy, it appends one line. The
   line's name is `runner-` plus the decimal uid, its uid and gid are
   the caller's, its home is `/github/home`, and its shell is
   `/bin/sh`. The password field is empty. A name that is already
   present fails setup. Passwordless sudo is off by default, so this
   container does not require `sudo` and does not write a sudoers
   file. `--passwordless-sudo` writes `/runner-account/sudoers` as uid
   0, mode 0440, for that uid only: `<name> ALL=(ALL) NOPASSWD: ALL`.
   If `sudo` is missing on that opt-in, setup fails and no step runs.
   `--rm` deletes that container and not the host files. The job
   container bind-mounts `runner-account/passwd` read-only at
   `/etc/passwd`. The opt-in also bind-mounts
   `runner-account/sudoers` read-only at `/etc/sudoers.d/rookrunner`.
   sudo ignores a sudoers file that is not owned by uid 0, and the
   worker is not root. A different caller image does not get that
   command or those mounts. By default the job is created with
   `--security-opt no-new-privileges` and `--cap-drop ALL`. The opt-in
   omits no-new-privileges and keeps `SETUID`, `SETGID`,
   `AUDIT_WRITE`, `CHOWN`, `DAC_OVERRIDE`, and
   `FOWNER`. `DAC_READ_SEARCH` stays dropped: `DAC_OVERRIDE` already
   covers reading a mode-0700 workspace, and the engine default
   seccomp profile allows `open_by_handle_at` only when that
   capability is held. The worker warns that the job can become root in
   its container. With `--docker-socket` that is control of the host
   engine.
   `--job-privileges` is off by default. It adds only `CAP_SYS_CHROOT` and a `personality` seccomp allowance restricted to arg0 values 0 (PER_LINUX), 262144 (PER_LINUX|ADDR_NO_RANDOMIZE, the `setarch -R` value), and 0xffffffff (reading the current personality) for job containers, on top of Docker's default seccomp profile. It does not add other capabilities. It is intended for chroot smoke steps and setarch or callgrind bench steps. The shipped profile `seccomp-personality.json` is derived from the moby default seccomp profile (Apache-2.0) from `github.com/moby/profiles/seccomp` v0.2.3 `seccomp/default.json` (vendored in moby `docker-v29.7.2`), with `personality` restricted to those values. The `chroot` entry stays gated on `CAP_SYS_CHROOT`.

6. **What stays put.** The capability version stays 12. A version 11
   plan is not migrated. No plan field and no protocol version are
   added. The plan schema is unchanged. `worker.describe` gained an
   optional `runner_image`, reported only when the flag is set, because
   that result rejects unknown properties. Version 1 submit `image`
   stays in the schema and is no longer required. The run record
   already stores the image digest. `.github/workflows/check.yml` stays
   unchanged. The dogfood caller still passes `--image`. `GITHUB_TOKEN`
   stays unset. `security-events: write`
   and `actions: write` stay rejected. The secrets design does not
   change this image ([secrets](secrets.md)). MB2090 accepted the
   amended answers on 2026-10-05. macOS stays deferred.

## The image the workers run today

The contract file `images/ubuntu-runner/Dockerfile` is a minimal image that the
image tests build. The workers do not run it. They run an operator-built image
made in three steps, then given a project role by a further layer. This section
records what that image contains. It describes behavior; it is not a decision.

Layers from the bottom, read from the image history of a running worker image:

1. `ubuntu:24.04`, with `bash git ca-certificates curl python3` from apt.
2. A Docker CLI binary copied to `/usr/local/bin/docker` (version 29.7.2 when
   read, dynamically linked), mode 755. The repository image installs
   `docker.io` from apt instead.
3. Build packages from apt: `sudo python3-venv build-essential curl file
   pkg-config libssl-dev libayatana-appindicator3-dev librsvg2-dev
   libwebkit2gtk-4.1-dev libxdo-dev imagemagick xvfb xdotool`.
4. A copy of the `amazonlinux:2023` root file system at `/opt/amazonlinux-2023`
   (about 160 MB), for jobs that build against that userland.
5. Rust from rustup, default toolchain `stable`, profile `minimal`, installed
   under `/usr/local/rustup` and `/usr/local/cargo` with `chmod -R a+rwX` so
   any job uid can use and update it. `PATH`, `RUSTUP_HOME` and `CARGO_HOME`
   are set in the image. The toolchain is not pinned: the version is whatever
   `stable` was at build time (1.99.1 when read).
6. The Chromium system libraries `fonts-liberation libasound2t64 libnspr4
   libnss3`, from the repository image.

The image has no entrypoint, runs as root by default, and carries a role label.
Project images add layers on top of this one (for example Node and Chrome, or a
toolchain refresh with `RUSTUP_PERMIT_COPY_RENAME=1` so an update cannot fail
with a cross-device link error); those are outside this list.

Evidence. Read on 2026-12-10 from the image the workers run, image id
`sha256:51f0139c22bfcd1ee7adf7badfe8acf9256b16e48766914157a617f429f5da10`
(`docker image inspect`: no entrypoint, no user, command `/bin/bash`, 2.77 GB,
labels `org.moonbase2090.role=lightwell` and
`org.opencontainers.image.version=24.04`). `docker history --no-trunc` lists,
oldest first, with the layer size:

| size | layer command |
|---|---|
| 85.7 MB | base `ubuntu:24.04` root file system |
| 131 MB | `apt-get install -y --no-install-recommends bash git ca-certificates curl python3` |
| 29.3 MB | `COPY docker /usr/local/bin/docker` |
| 0 B | `chmod 755 /usr/local/bin/docker` |
| 0 B | `LABEL org.moonbase2090.role=lightwell` |
| 1.03 GB | `apt-get install -y --no-install-recommends sudo python3-venv build-essential curl file pkg-config libssl-dev libayatana-appindicator3-dev librsvg2-dev libwebkit2gtk-4.1-dev libxdo-dev imagemagick xvfb xdotool` |
| 165 MB | `COPY / /opt/amazonlinux-2023` |
| 0 B | `ENV RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo` and `PATH` |
| 643 MB | `curl ... https://sh.rustup.rs`, `rustup-init -y --default-toolchain stable --profile minimal --no-modify-path`, `chmod -R a+rwX /usr/local/cargo /usr/local/rustup`, `cargo --version` |
| 12.3 MB | `apt-get install -y --no-install-recommends fonts-liberation libasound2t64 libnspr4 libnss3` |

Versions came from running the image: `docker --version` printed
`Docker version 29.7.2, build a7dcaa6fdb`, `file /usr/local/bin/docker` printed
a dynamically linked x86-64 executable, `rustc --version` printed
`rustc 1.99.1 (58cf8f9c3 2026-10-13)`, `/etc/os-release` printed Ubuntu 24.04.5,
and `/opt/amazonlinux-2023` holds a 158 MB root file system.

Differences from the repository contract file:

| | contract file | running image |
|---|---|---|
| base | ubuntu pinned by digest | ubuntu 24.04 by tag |
| Docker CLI | `docker.io` from apt | a copied binary |
| compilers, Rust, build libraries, display tools | none | steps 3 to 5 |
| Amazon Linux root file system | none | step 4 |

Not reproducible from the repository alone: the Docker CLI binary (a build
context file) and the Rust `stable` version. Making the contract file produce
this image needs decisions on how to supply those two inputs and whether the
tests that build the contract file may require them. That is proposed work and
is not done here.

## Open owner decisions

The implementation takes each recommendation below.

1. **Base release.** Recommend Ubuntu 24.04, pinned by digest in the
   Dockerfile. On 2026-10-05 that is the release behind GitHub's
   `ubuntu-latest` label. Ubuntu 26.04 is generally available and
   becomes that label during 2026-10-19 through 2026-11-19. The
   implementation does not track the label. The owner can name 26.04
   instead.
2. **sudoers scope.** Passwordless sudo is off by default. The worker
   flag `--passwordless-sudo` writes `NOPASSWD` for every command, for
   the caller uid only, and warns. With `--docker-socket` that is
   control of the host engine. The credential choice in P5 inherits
   that warning.
3. **Docker client.** Recommend installing it. Socket jobs already
   require the client, and the unit tests in `check.yml` use it. The
   owner can omit it and keep a second image for socket jobs.
4. **Omitting `image`.** Recommend allowing the omission when
   `--runner-image` is set and the plan is all `ubuntu-latest`. The
   owner can keep `image` required on every submit and poll. The
   Dockerfile then stays a contract the operator pins by hand, which
   is option A.

## What the implementation proves

1. A worker started with `--runner-image` accepts a submit that omits
   `image` for a job whose `runs-on` is `ubuntu-latest`. The run
   record stores that digest with the `sha256:` prefix.
2. An explicit `image` is the digest that runs. The flag does not
   replace it.
3. An omitted `image` with no flag creates no run.
4. An omitted `image` and `runs-on: macos-14` is
   `CAPABILITY_UNSUPPORTED`, names `runs-on`, and creates no run.
5. A digest that is not present locally is `SETUP_FAILED`. The engine
   does not pull it.
6. On the runner image, the step uid is the caller uid. `sudo -n true`
   does not exit 0. `apt-get --version` without sudo exits 0. The step
   is not uid 0. `NoNewPrivs` is 1 and the effective capability set is
   empty. The container is not privileged. The passwd the step uses is
   the host file under `runner-account`, bind-mounted read-only. No
   sudoers file is written. Removing the root container does not
   remove that file. `--passwordless-sudo` is the only path that
   writes sudoers and lets `sudo -n id` print uid 0.
7. A different caller image does not gain a sudoers entry.
8. The capability version stays 12. `.github/workflows/check.yml` is
   unchanged. `security-events: write` and `actions: write` still fail
   planning.

## What this implementation does not do

The engine does not build, pull, or publish the image. The operator
builds the Dockerfile. No root job. No privileged container. No host
credential mount. No change to `runs-on` for a caller who passes
`image`. No macOS image. No `actions/runner` agent. No `GITHUB_TOKEN`.
The secrets design does not change this image
([secrets](secrets.md)). The default capture
still excludes the original commit. Decision 0002 still holds for every image that is
not this operator digest: the caller passes the pin.
