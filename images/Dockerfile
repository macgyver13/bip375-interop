# Baseline kit image: the BIP-375 reference validator, btclib-wallet and SPDK, plus the harness,
# built by `sp-interop init --kit`. No ESP-IDF, QEMU or Coldcard toolchain, and no
# bitcoind, so the regtest chain backend is not available in this image.
#   docker build --target kit --build-arg HARNESS_REF=<commit> --build-arg BASELINE=baseline \
#     -t bip375-interop:kit -f images/Dockerfile <empty dir>
#   docker run --rm bip375-interop:kit --config baseline/interop.fetched.yaml projects status
# TODO: no device image (Coldcard simulator, Jade QEMU): sp-interop init builds only the kit.
FROM ubuntu:24.04 AS kit-toolchain
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential git python3 python3-dev python3-venv python-is-python3 pkg-config \
      ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

ARG RUST_VERSION=1.97.1
RUN curl -sSf https://sh.rustup.rs | sh -s -- -y -q --profile minimal --default-toolchain ${RUST_VERSION}
ENV PATH=/root/.cargo/bin:$PATH CARGO_TARGET_DIR=/opt/rust-target

# The harness from GitHub at a commit. sp_interop imports embit when it loads
# (vectors.py); the harness venv uses an unpublished fork, so the closest release is installed.
ARG HARNESS_REPO=https://github.com/macgyver13/bip375-interop.git
ARG HARNESS_REF
RUN test -n "${HARNESS_REF}" \
    && git init -q /harness && git -C /harness fetch -q --depth 1 ${HARNESS_REPO} ${HARNESS_REF} \
    && git -C /harness checkout -q --detach FETCH_HEAD \
    && python3 -m venv /opt/h && /opt/h/bin/pip install -q -e /harness embit==0.8.0
ENV PATH=/opt/h/bin:$PATH
WORKDIR /harness

FROM kit-toolchain AS kit-built
ARG BASELINE=baseline
RUN sp-interop --config ${BASELINE}/interop.yaml init --kit

# Only what the kit runs: the checkouts and their venvs, the Rust binaries, and the harness.
FROM ubuntu:24.04 AS kit
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      git python3 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=kit-built /opt/rust-target/release/spdk-cli /opt/rust-target/release/spdk-coordinator \
     /opt/rust-target/release/tx-verify /opt/rust-target/release/
COPY --from=kit-built /opt/h /opt/h
COPY --from=kit-built /harness /harness
ENV PATH=/opt/h/bin:$PATH CARGO_TARGET_DIR=/opt/rust-target
WORKDIR /harness
ENTRYPOINT ["sp-interop"]
