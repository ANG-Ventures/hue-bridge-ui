# Hue Bridge UI v0.1: the control plane. One listener: 0.0.0.0:8791 in the container netns,
# published by compose on 127.0.0.1:8791 ONLY. Not EXPOSEd; never published on the LAN.
# Pinned to bookworm: python-mbedtls 2.10.1 (host-streamed effects DTLS, hue_bridge_ui/stream/transport.py) has no
# wheel and builds only against Mbed TLS 2.28.x; trixie ships 3.6 (no mbedtls/ssl_internal.h) and the build fails.
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN useradd --system --uid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin hue-bridge-ui \
 && install -d -o hue-bridge-ui -g hue-bridge-ui -m 0750 /data
WORKDIR /app
COPY pyproject.toml README.md requirements.lock ./
COPY hue_bridge_ui ./hue_bridge_ui
# Every dependency, direct and transitive, at the version and hash requirements.lock gives (README: "Dependency
# versions"); the package itself goes on top with --no-deps, and `pip check` fails a lock that misses a dependency.
RUN apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends gcc libc6-dev libmbedtls-dev \
 && pip install --no-cache-dir --require-hashes -r requirements.lock \
 && pip install --no-cache-dir --no-deps . \
 && pip check \
 && apt-get purge -y -qq gcc libc6-dev libmbedtls-dev \
 && apt-get install -y -qq --no-install-recommends libmbedtls14 libmbedx509-1 libmbedcrypto7 \
 && apt-get autoremove -y -qq && rm -rf /var/lib/apt/lists/* /root/.cache \
 && python -c "import mbedtls.tls"
# Fixtures only for `--offline` smoke runs (tokenised; no key material).
COPY tests/fixtures/house-a /app/fixtures/house-a
# COPY keeps the checkout's modes: a clone made under umask 077 leaves /app unreadable to hue_bridge_ui. Read-only for all.
RUN chmod -R a+rX,go-w /app
USER hue-bridge-ui
ENV HUE_BRIDGE_UI_LISTEN=0.0.0.0:8791 HUE_BRIDGE_UI_CONTAINER=1 HUE_BRIDGE_UI_DB=/data/state.db
ENTRYPOINT ["python", "-m", "hue_bridge_ui"]
CMD ["serve"]
