# Multi-arch image (amd64 + arm64; the node is arm64, ADR 0001): a slim base keeps both small and
# there are no compiled wheels to cross-build.
FROM python:3.15-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /srv

# Pull in Debian security fixes the floating base tag has not caught up with yet
# (the Trivy gate). Scoped to the named package so builds stay predictable;
# delete this layer once the upstream python image ships the fix. Runs as root,
# before USER, and leaves no apt lists.
# 2026-11-27, python:3.15-slim (Debian 13.8): the scan fails on libzstd1
# (CVE-2026-124851, HIGH, fixed in 1.5.7+dfsg-1+deb13u1) without this. The same
# test showed the earlier zlib1g upgrade (demo #112, #187) is no longer needed:
# the base now ships that fix and the scan passes without it.
# 2026-12-08, same base (Debian 13): the scan also fails on libssl3t64 and openssl
# (CVE-2026-107494 and CVE-2026-124709, OpenSSL QUIC denial of service, HIGH; installed
# 3.5.9-1~deb13u1, fixed in 3.5.10-1~deb13u1). No version is pinned: --only-upgrade
# takes whatever the Debian security archive has and is a no-op once the base image
# already carries it. Remove openssl and libssl3t64 from this line (demo #306) when
# the base image catches up; the next scan failure will name the next package.
# 2026-12-10, glibc (libc6, libc-bin, CVE-2026-136270, HIGH, fixed in 2.41-12+deb13u6):
# NOT named here on purpose. python:3.15-slim already ships 2.41-12+deb13u6 on amd64
# and arm64 (checked with dpkg-query), so a fresh build passes the scan without it. The
# image deployed on 2026-12-08 still had 2.41-12+deb13u5, so it needed a rebuild, not a
# package line (demo #320). Name libc6 and libc-bin here only if a scan fails on them.
RUN apt-get update     && apt-get install -y --no-install-recommends --only-upgrade libzstd1 openssl libssl3t64     && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
# pip is removed in the SAME layer as the install, so no layer keeps it. The
# base image's pip vendors its own copies of msgpack, setuptools and urllib3,
# and Trivy fails the build on their HIGH CVEs (demo #187). Upgrading pip is not
# enough: even pip 26.3 still vendors setuptools 70.3.0. The app never runs pip,
# so removing it is safe and also shrinks the image's attack surface. If the
# uninstall ever fails, the build stops: a loud failure, never a silent one.
RUN pip install -r requirements.txt && pip uninstall -y pip

COPY app ./app

# Non-root with a numeric UID, so Kubernetes runAsNonRoot can verify it.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin appuser
USER 10001

# uvicorn reads any of its options from UVICORN_* variables (UVICORN_PORT,
# UVICORN_LOG_LEVEL, ...), so `docker run -e UVICORN_PORT=8080` changes the
# port. A command-line flag would override the variable, so none is passed.
ENV UVICORN_HOST=0.0.0.0 UVICORN_PORT=8000
# On SIGTERM uvicorn finishes the requests in flight; without a limit one client
# that never completes its request holds the process until it is killed. This
# plus the Deployment's preStop sleep must stay under its grace period (demo #279).
ENV UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN=15

# 8000: the app (default). 9000: Prometheus metrics, kept off the public Service.
EXPOSE 8000 9000
CMD ["uvicorn", "app.main:app"]
