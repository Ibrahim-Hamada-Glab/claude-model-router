FROM mcr.microsoft.com/dotnet/sdk:10.0

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git gnupg python3 python3-pip python3-venv \
    && curl -fsSL https://deb.nodesource.com/setup_lts.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -d /home/agent -s /bin/bash agent \
    && mkdir -p /work && chown agent:agent /work

USER agent
ENV HOME=/home/agent \
    PATH="/home/agent/.local/bin:${PATH}"

ARG AGY_INSTALL
RUN test -n "$AGY_INSTALL" && /bin/bash -c "$AGY_INSTALL"

# The sign-in volume mounts here; the folder must exist in the image, owned by agent, so Docker seeds a new
# volume with agent's ownership (a missing folder becomes a root-owned mount point that agy cannot write to)
RUN mkdir -p /home/agent/.gemini

WORKDIR /work
