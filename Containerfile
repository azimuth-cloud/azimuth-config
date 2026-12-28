# Azimuth deployer image
#
# Contains Python, Ansible, the Azimuth collections and the tools required to
# run azimuth-ops playbooks. Collections come from Ansible Galaxy when it is
# available, otherwise from git, so that the build does not depend on Galaxy.
#
# The image does NOT contain any configuration: mount or check out an
# azimuth-config repository at /azimuth-config, then
#   source ./bin/activate <environment>
#
# Build args:
#   WITH_TEST_TOOLS=true      also installs firefox-esr for the Azimuth test suites
#   COLLECTIONS_SOURCE=auto   auto (Galaxy, else git) | galaxy | git,
#                             see bin/install-collections

ARG UBUNTU_VERSION=24.04

FROM ubuntu:${UBUNTU_VERSION} AS builder

ARG TARGETARCH

ENV DEBIAN_FRONTEND=noninteractive

# hadolint ignore=DL3008
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      ca-certificates curl git python3 python3-venv unzip && \
    rm -rf /var/lib/apt/lists/*

ENV PATH=/opt/azimuth/venv/bin:$PATH \
    ANSIBLE_COLLECTIONS_PATH=/usr/share/ansible/collections

COPY requirements.txt requirements.yml /build/
COPY bin/install-collections /build/bin/

RUN python3 -m venv /opt/azimuth/venv && \
    pip install --no-cache-dir -U pip && \
    pip install --no-cache-dir -r /build/requirements.txt

ARG COLLECTIONS_SOURCE=auto

RUN AZIMUTH_COLLECTIONS_SOURCE="$COLLECTIONS_SOURCE" \
    python /build/bin/install-collections \
      /build/requirements.yml "$ANSIBLE_COLLECTIONS_PATH"

# Install the OpenTofu version expected by azimuth_cloud.terraform, so that
# its install role finds it on the PATH and downloads nothing at runtime
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
RUN TOFU_VERSION="$(python -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["terraform_version_max"])' \
      "$ANSIBLE_COLLECTIONS_PATH/ansible_collections/azimuth_cloud/terraform/roles/install/defaults/main.yml")" && \
    base="https://github.com/opentofu/opentofu/releases/download/v${TOFU_VERSION}" && \
    zip="tofu_${TOFU_VERSION}_linux_${TARGETARCH}.zip" && \
    cd /tmp && \
    curl -fsSLO "$base/$zip" && \
    curl -fsSL "$base/tofu_${TOFU_VERSION}_SHA256SUMS" | grep " ${zip}\$" | sha256sum -c - && \
    unzip -o "$zip" tofu -d /usr/local/bin && \
    /usr/local/bin/tofu version


FROM ubuntu:${UBUNTU_VERSION}

ARG WITH_TEST_TOOLS=false

ENV DEBIAN_FRONTEND=noninteractive

# Same system packages as bin/ci-setup
# hadolint ignore=DL3008
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      ca-certificates curl git git-crypt jq openssh-client python3 \
      qemu-utils zip && \
    if [ "$WITH_TEST_TOOLS" = "true" ]; then \
      apt-get install -y --no-install-recommends software-properties-common && \
      add-apt-repository -y ppa:mozillateam/ppa && \
      apt-get install -y --no-install-recommends -t 'o=LP-PPA-mozillateam' firefox-esr; \
    fi && \
    rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/azimuth/venv /opt/azimuth/venv
COPY --from=builder /usr/share/ansible/collections /usr/share/ansible/collections
COPY --from=builder /usr/local/bin/tofu /usr/local/bin/tofu

# ANSIBLE_COLLECTIONS_PATH takes precedence over collections_path in the
# ansible.cfg of the environments. AZIMUTH_VENV is used by bin/activate.
ENV PATH=/opt/azimuth/venv/bin:$PATH \
    AZIMUTH_VENV=/opt/azimuth/venv \
    ANSIBLE_COLLECTIONS_PATH=/usr/share/ansible/collections

# The ubuntu image ships an unprivileged "ubuntu" user (uid 1000)
# CI systems that need root (e.g. GitHub Actions "container:") override it
USER ubuntu
WORKDIR /azimuth-config

CMD ["/bin/bash"]
