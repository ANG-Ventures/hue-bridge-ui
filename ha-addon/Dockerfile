# The Home Assistant add-on image: the Compose image (the repository's Dockerfile) plus the add-on start.
# Build the Compose image first, then this folder on top of it:
#   docker build -t hue-bridge-ui:base .
#   docker build --build-arg BUILD_FROM=hue-bridge-ui:base -t hue-bridge-ui-addon ha-addon
# .github/workflows/addon-image.yml does exactly this per architecture on a release.
ARG BUILD_FROM
FROM ${BUILD_FROM}
# The Compose image runs as hue-bridge-ui (uid 10001). The add-on starts as root only so run.sh can hand the
# root-owned /data to that user; run.sh then drops to it before the app starts.
USER root
COPY run.sh /run.sh
RUN chmod 0755 /run.sh
ENV HUE_BRIDGE_UI_INGRESS=1 HUE_BRIDGE_UI_HOME=/data
ENTRYPOINT ["/run.sh"]
CMD []
