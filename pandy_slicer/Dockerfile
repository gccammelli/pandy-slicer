# Pandy Slicer: Bambu Studio's and OrcaSlicer's command-line slicers behind a small HTTP API, for Pandy's "print this
# MakerWorld model". Runs anywhere Docker does (x86-64: Bambu Studio is published for x86-64 Linux only), and as a
# Home Assistant add-on. The base is fixed here (not Home Assistant's BUILD_FROM): the AppImages need a glibc distribution.

# OrcaSlicer, prepared in its own stage: its official AppImage without what only the desktop windows use, plus Bambu's
# presets as JSON from the matching source (the AppImage ships them only as caches, which can't be read here).
FROM ubuntu:26.04 AS orca
ARG ORCA_VERSION=2.5.5
ARG ORCA_COMMIT=3c88cf761ea11187b6b7fb48b2e0dd85ddf8a49a
# The asset's SHA-256 as GitHub reports it: a swapped download fails the build.
ARG ORCA_SHA256=9b54233d2d9bea7f670a5a80db4b4c27c8368e9f07950832caf476ea811586d6
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates curl git \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL -o /tmp/orca.AppImage "https://github.com/OrcaSlicer/OrcaSlicer/releases/download/v${ORCA_VERSION}/OrcaSlicer_Linux_AppImage_Ubuntu2404_V${ORCA_VERSION}.AppImage" \
    && echo "${ORCA_SHA256}  /tmp/orca.AppImage" | sha256sum -c - \
    && chmod +x /tmp/orca.AppImage && cd /opt && /tmp/orca.AppImage --appimage-extract >/dev/null \
    && mv squashfs-root orca-slicer && rm /tmp/orca.AppImage
RUN git clone -q --depth 1 --branch "v${ORCA_VERSION}" --filter=blob:none --sparse https://github.com/OrcaSlicer/OrcaSlicer.git /tmp/src \
    && cd /tmp/src && test "$(git rev-parse HEAD)" = "${ORCA_COMMIT}" \
    && git sparse-checkout set resources/profiles/BBL src/libslic3r \
    && mkdir -p /opt/orca-slicer/pandy \
    && cp -r resources/profiles/BBL /opt/orca-slicer/pandy/BBL \
    && find /opt/orca-slicer/pandy/BBL -type f ! -name '*.json' -delete \
    && { grep -ohE 'add(_nullable)?\("[a-z0-9_]+"' src/libslic3r/PrintConfig.cpp | cut -d'"' -f2; \
         sed -n '/filament_extruder_override_keys = {/,/};/p' src/libslic3r/PrintConfig.cpp | grep -oE '"filament_[a-z0-9_]+"' | tr -d '"'; \
         for axis in x y z e; do for limit in speed acceleration jerk; do echo "machine_max_${limit}_${axis}"; done; done; \
       } | sort -u > /opt/orca-slicer/pandy/settings.txt \
    && grep -qx filament_retraction_length /opt/orca-slicer/pandy/settings.txt \
    && echo "${ORCA_VERSION}" > /opt/orca-slicer/pandy/version \
    && cd /opt/orca-slicer/resources && rm -rf web hms images model tooltip i18n shaders \
    && find profiles -mindepth 1 -maxdepth 1 ! -name 'BBL*' -exec rm -rf {} + \
    && chmod -R a+rX /opt/orca-slicer

FROM ubuntu:26.04

ARG BAMBU_VERSION=02.09.02.65
ARG BAMBU_ASSET=BambuStudio_ubuntu24.04-v02.09.02.65-20261208142859.AppImage
# The asset's SHA-256 as GitHub reports it (the release API's "digest"): a swapped download fails the build.
ARG BAMBU_SHA256=7a94fed5e851157dd6ec18877a7657dd6d6407284c592736d3144555ed5bc04c

RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates curl python3 \
        libgl1 libegl1 libglu1-mesa libopengl0 libsm6 libice6 \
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
COPY --from=orca /opt/orca-slicer /opt/orca-slicer

ENV LANG=en_US.UTF-8 BAMBU_STUDIO=/opt/bambu-studio/AppRun ORCA_SLICER=/opt/orca-slicer/AppRun PANDY_SLICER_PORT=8737
COPY server.py /server.py
COPY orca.py /orca.py
COPY sequence.py /sequence.py
COPY certs /certs
COPY entrypoint.sh /entrypoint.sh
# Untrusted projects are parsed by the slicers, so they run as an unprivileged user. Bambu Studio gets the merged printer
# presets written into its own profile folders, so those belong to that user. OrcaSlicer's stay read-only.
RUN useradd --system --create-home --uid 10001 pandy && chown -R pandy /opt/bambu-studio/resources/profiles \
    && chmod +x /entrypoint.sh
# Not `USER pandy`: Home Assistant writes /data/options.json as root, mode 600, so the entrypoint reads it first and
# only then drops to the unprivileged user.
EXPOSE 8737
CMD ["/entrypoint.sh"]
