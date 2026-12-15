# Google Antigravity CLI remote-control hub (antigravity-remote).
FROM ubuntu:24.04
ARG AGY_VERSION=1.5.24
ARG AGY_SHA256_AMD64=65bbc9ed7e880eece4a7ff8a81c16fd7f469010384080708a531cf3f1fe1520e
ARG AGY_SHA256_ARM64=f52384af98841b81c8ed47748301688a3df011e47da67c5f0592c525a64f2a36
ARG TARGETARCH
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    bash build-essential ca-certificates curl dnsutils git iproute2 iputils-ping \
    jq less nano netcat-openbsd openssh-client procps python3 python3-pip \
    python3-venv ripgrep rsync sqlite3 tree util-linux zsh \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*
RUN install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc \
    && . /etc/os-release \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" > /etc/apt/sources.list.d/docker.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends docker-ce-cli docker-compose-plugin docker-buildx-plugin \
    && rm -rf /var/lib/apt/lists/*
RUN case "${TARGETARCH:-$(dpkg --print-architecture)}" in \
      amd64) arch=x64; digest="$AGY_SHA256_AMD64" ;; \
      arm64) arch=arm64; digest="$AGY_SHA256_ARM64" ;; \
      *) echo 'Unsupported architecture' >&2; exit 1 ;; \
    esac \
    && curl -fsSL --retry 3 "https://github.com/google-antigravity/antigravity-cli/releases/download/${AGY_VERSION}/agy_cli_linux_${arch}.tar.gz" -o /tmp/agy.tar.gz \
    && echo "$digest  /tmp/agy.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/agy.tar.gz -C /usr/local/bin antigravity \
    && mv /usr/local/bin/antigravity /usr/local/bin/agy \
    && chmod 755 /usr/local/bin/agy \
    && rm /tmp/agy.tar.gz
ENV HOME=/root \
    AGY_CLI_DISABLE_AUTO_UPDATE=true \
    AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1
# GitHub SSH trust: reviewed 2026-12-04 against GitHub's HTTPS-published keys
# https://api.github.com/meta and
# https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints
# Keep exact identities in source; key rotation requires an explicit review.
RUN set -eu; mkdir -p /root/.ssh /etc/ssh/ssh_config.d; \
    printf '%s\n' \
      'github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl' \
      'github.com ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6+PKCUXaDbC7qtbW8gIkhL7aGCsOr/C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXkE2YEFXV1JHnsKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMjA2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6XyvxvjJwbz0wQZ75XK5tKSb7FNyeIEs4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+EjqoTwvqNj4kqx5QUCI0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/WnwH6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk=' \
      > /root/.ssh/known_hosts; \
    fingerprints="$(ssh-keygen -lf /root/.ssh/known_hosts -E sha256 | awk '{print $2}')"; \
    test "$fingerprints" = "$(printf '%s\n' 'SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU' 'SHA256:uNiVztksCsDhcc0u9e8BujQXVUpKZIDTMczCvj3tD2s')"; \
    printf '%s\n' 'Host github.com' '    StrictHostKeyChecking yes' '    UpdateHostKeys no' > /etc/ssh/ssh_config.d/github.conf; \
    chmod 700 /root/.ssh; chmod 644 /root/.ssh/known_hosts /etc/ssh/ssh_config.d/github.conf
# End GitHub SSH trust.
RUN set -eu; mkdir -p /docker /root/.gemini; \
    git config --system --add safe.directory '*'; \
    agy --version; \
    agy --help >/tmp/agy-help 2>&1; grep -q remote-control /tmp/agy-help; \
    status=0; timeout 20 agy remote-control serve >/tmp/agy-probe 2>&1 || status=$?; \
    test "$status" = 3; grep -q 'not signed in' /tmp/agy-probe; \
    rm /tmp/agy-help /tmp/agy-probe
COPY supervisor.py /usr/local/lib/antigravity/supervisor.py
COPY entrypoint.sh healthcheck.sh /usr/local/bin/
COPY antigravity-login.sh /usr/local/bin/antigravity-login
RUN chmod 755 /usr/local/bin/entrypoint.sh /usr/local/bin/healthcheck.sh /usr/local/bin/antigravity-login
WORKDIR /docker
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
