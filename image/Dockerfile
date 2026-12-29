# pr-autopilot's sandbox: AWS's Claude Managed Agents tool runner plus what the agent needs to clone,
# test and push. CDK builds and pushes this as an image asset; AgentCore runs Linux ARM64 only.

# AWS's tool runner bundle, pinned by checksum. To take a newer bundle, update both values.
FROM --platform=linux/arm64 public.ecr.aws/docker/library/debian:bookworm-slim AS bundle
ARG BUNDLE_URL=https://docs.aws.amazon.com/bedrock/latest/userguide/samples/claude-managed-agents-tool-runner.zip
ARG BUNDLE_SHA256=d39a0b0e131fbfd42c5bcba853f7bbe4e66d6f488a2b18774ae4f4e6ab2fcb97
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl unzip \
 && curl -fsSL -o /tmp/bundle.zip "$BUNDLE_URL" \
 && echo "$BUNDLE_SHA256  /tmp/bundle.zip" | sha256sum -c - \
 && unzip -q /tmp/bundle.zip -d /tmp/bundle

FROM --platform=linux/arm64 public.ecr.aws/docker/library/debian:bookworm-slim
ARG NODE_VERSION=22.12.0

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash ca-certificates coreutils curl git gh jq make python3 python3-boto3 python3-pip python3-venv \
      pipx ripgrep unzip xz-utils \
 && rm -rf /var/lib/apt/lists/* \
 && curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-arm64.tar.xz" \
    | tar -xJ -C /usr/local --strip-components=1 \
 && PIPX_HOME=/opt/pipx PIPX_BIN_DIR=/usr/local/bin pipx install hatch

COPY --from=bundle --chown=65534:65534 --chmod=755 /tmp/bundle/tool-runner/bin/cma-tool-runner-linux-arm64 /opt/cma/bin/cma-tool-runner
COPY --from=bundle /tmp/bundle/tool-runner/LICENSE /tmp/bundle/tool-runner/NOTICE /tmp/bundle/tool-runner/THIRD-PARTY-NOTICES /opt/cma/
COPY --chmod=755 bin/pr_state.py /usr/local/bin/pr_state.py
COPY --chmod=755 bin/github-token /usr/local/bin/github-token
COPY --chown=65534:65534 --chmod=644 gitconfig /workspace/.gitconfig
RUN mkdir -p /mnt/workspace && chown 65534:65534 /mnt/workspace /workspace && chmod 755 /workspace

# AgentCore reaches the container on 0.0.0.0:8080; only InvokeAgentRuntime (IAM-signed) reaches that port.
ENV CMA_TOOL_RUNNER_BIND=0.0.0.0:8080
ENV HOME=/workspace
ENV PATH=/workspace/.local/bin:${PATH}
USER 65534:65534
WORKDIR /workspace
EXPOSE 8080
ENTRYPOINT ["/opt/cma/bin/cma-tool-runner", "agentcore"]
