# Pandy Slicer: Bambu Studio's command-line slicer behind a small HTTP API, for Pandy's "print this MakerWorld model".
# Runs anywhere Docker does (x86-64: Bambu Studio is published for x86-64 Linux only), and as a Home Assistant add-on.
# The base is fixed here (not Home Assistant's BUILD_FROM): Bambu Studio's AppImage needs a glibc distribution.
FROM ubuntu:26.04

ARG BAMBU_VERSION=02.09.02.65
ARG BAMBU_ASSET=BambuStudio_ubuntu24.04-v02.09.02.65-20261208142859.AppImage
# The asset's SHA-256 as GitHub reports it (the release API's "digest"): a swapped download fails the build.
ARG BAMBU_SHA256=7a94fed5e851157dd6ec18877a7657dd6d6407284c592736d3144555ed5bc04c

RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates curl python3 \
        libgl1 libegl1 libglu1-mesa \
        libgtk-3-0t64 libwebkit2gtk-4.1-0 libsoup-3.0-0 \
        libgstreamer1.0-0 libgstreamer-plugins-base1.0-0 \
        locales fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && locale-gen en_US.UTF-8

# The AppImage unpacks without FUSE.
RUN curl -fsSL -o /tmp/bs.AppImage "https://github.com/bambulab/BambuStudio/releases/download/v${BAMBU_VERSION}/${BAMBU_ASSET}" \
    && echo "${BAMBU_SHA256}  /tmp/bs.AppImage" | sha256sum -c - \
    && chmod +x /tmp/bs.AppImage && cd /opt && /tmp/bs.AppImage --appimage-extract >/dev/null \
    && mv squashfs-root bambu-studio && rm /tmp/bs.AppImage \
    && chmod -R a+rX /opt/bambu-studio

ENV LANG=en_US.UTF-8 BAMBU_STUDIO=/opt/bambu-studio/AppRun PANDY_SLICER_PORT=8737
COPY server.py /server.py
COPY sequence.py /sequence.py
COPY certs /certs
COPY entrypoint.sh /entrypoint.sh
# Untrusted projects are parsed by Bambu Studio, so it runs as an unprivileged user. It writes the merged printer
# presets into its own profile folders, so those belong to that user.
RUN useradd --system --create-home --uid 10001 pandy && chown -R pandy /opt/bambu-studio/resources/profiles \
    && chmod +x /entrypoint.sh
# Not `USER pandy`: Home Assistant writes /data/options.json as root, mode 600, so the entrypoint reads it first and
# only then drops to the unprivileged user.
EXPOSE 8737
CMD ["/entrypoint.sh"]
