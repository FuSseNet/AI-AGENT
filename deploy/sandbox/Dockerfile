# Versioned official SDK image includes PowerShell 7; runtime resolves our built
# local tag to an immutable image ID. No build/pull occurs from model tools.
FROM mcr.microsoft.com/dotnet/sdk:10.0.100-noble@sha256:c7445f141c04f1a6b454181bd098dcfa606c61ba0bd213d0a702489e5bd4cd71
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 bash git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && git --version && python3 --version \
    && pwsh -NoLogo -NoProfile -NonInteractive -Command 'if ($PSVersionTable.PSVersion.Major -lt 7) { exit 1 }'
ENV POWERSHELL_TELEMETRY_OPTOUT=1 DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1 HOME=/tmp/assistant-home XDG_CACHE_HOME=/tmp/assistant-cache
WORKDIR /work
USER 10001:10001
ENTRYPOINT ["python3"]
