# gpu-watch image, built by deploy-gpu-watch.yml on the GitHub runner and pulled by digest on the VM
# (the e2-micro VM never builds). A static musl binary on `scratch`: no shell, no package manager,
# no CA bundle (rustls ships its own roots). Runs as nobody; /state is the gpu-watch_state volume.
ARG RUST_VERSION=1.100.1
FROM rust:${RUST_VERSION}-alpine3.24 AS build
RUN apk add --no-cache gcc musl-dev
WORKDIR /src
COPY Cargo.toml Cargo.lock rust-toolchain.toml ./
COPY src ./src
RUN cargo build --release --locked \
 && install -D -m 0755 target/release/gpu-watch /out/gpu-watch \
 && install -d -o 65534 -g 65534 /out/state

FROM scratch
COPY --from=build /out/gpu-watch /gpu-watch
COPY --from=build --chown=65534:65534 /out/state /state
USER 65534:65534
ENTRYPOINT ["/gpu-watch"]
