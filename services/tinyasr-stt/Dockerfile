# SPEC-W120: tinyasr-stt — Rust build + slim runtime.
# Model weights are NOT baked into the image: scripts/fetch-models.sh
# populates the models volume (see docker-compose.yml `tinyasr-stt-models`).
FROM rust:1.101-bookworm AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY vendor ./vendor
COPY src ./src
RUN cargo build --release --locked

FROM debian:bookworm-slim
RUN useradd -r -u 10001 tinyasr
COPY --from=build /src/target/release/tinyasr-stt /usr/local/bin/tinyasr-stt
COPY NOTICE /usr/local/share/tinyasr-stt/NOTICE
USER tinyasr
ENV PORT=7014 \
    TINYASR_MODELS_DIR=/models \
    TINYASR_REGISTRY_PATH=/models/registry.json
EXPOSE 7014
ENTRYPOINT ["/usr/local/bin/tinyasr-stt"]
