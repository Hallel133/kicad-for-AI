# KiCad-for-AI: headless KiCad fork + kicad-mcp server.
#
# Build from the repository root:
#   docker build -f ai/docker/Dockerfile -t kicad-for-ai-mcp .
# Use from an MCP client (stdio):
#   docker run -i --rm -v "$HOME/pcb:/work" kicad-for-ai-mcp

ARG UBUNTU=ubuntu:24.04

# ---------------------------------------------------------------------------- build KiCad
FROM ${UBUNTU} AS build
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        cmake ninja-build build-essential pkg-config ccache git ca-certificates gettext \
        libcairo2-dev libpng-dev libglu1-mesa-dev libgl1-mesa-dev libx11-dev mesa-common-dev libgtk-3-dev \
        libglm-dev libwxgtk3.2-dev libwxgtk-webview3.2-dev libbz2-dev libssl-dev libzstd-dev zlib1g-dev \
        python3-dev libocct-modeling-algorithms-dev libocct-modeling-data-dev libocct-data-exchange-dev \
        libocct-visualization-dev libocct-foundation-dev libocct-ocaf-dev libgit2-dev libsecret-1-dev \
        libboost-all-dev libcurl4-openssl-dev libngspice0-dev unixodbc-dev libsqlite3-dev libspnav-dev \
        libnng-dev libprotobuf-dev protobuf-compiler shared-mime-info libzint-dev libpoppler-dev \
        libpoppler-glib-dev libharfbuzz-dev libglew-dev glslang-tools spirv-tools spirv-cross libvulkan-dev \
    && rm -rf /var/lib/apt/lists/*

COPY . /src
RUN --mount=type=cache,target=/root/.cache/ccache \
    cmake -S /src -B /build -G Ninja \
        -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/opt/kicad-ai \
        -DCMAKE_C_COMPILER_LAUNCHER=ccache -DCMAKE_CXX_COMPILER_LAUNCHER=ccache \
        -DKICAD_BUILD_QA_TESTS=OFF -DKICAD_SPICE_QA=OFF -DKICAD_SIGNAL_INTEGRITY=OFF \
        -DKICAD_UPDATE_CHECK=OFF -DKICAD_BUILD_I18N=OFF -DKICAD_INSTALL_DEMOS=OFF \
    && cmake --build /build --parallel \
    && cmake --install /build --strip

# List the distribution packages that the installed binaries link against, for the runtime stage. The
# editors are kifaces: shared objects without a .so name or an executable bit, so they are named here.
RUN set -e; \
    find /opt/kicad-ai -type f \( -name '*.so*' -o -name '*.kiface' -o -perm -u+x \) -exec ldd {} \; 2>/dev/null \
        | awk '/=> \//{ print $3 }' | sort -u > /tmp/libs; \
    : > /opt/kicad-ai/runtime-packages.txt; \
    while read -r lib; do \
        case "$lib" in /opt/kicad-ai/*) continue;; esac; \
        ( dpkg -S "$lib" || dpkg -S "$(realpath "$lib")" || dpkg -S "/usr$lib" ) 2>/dev/null \
            | grep -v diversion | head -1 | cut -d: -f1 >> /opt/kicad-ai/runtime-packages.txt || true; \
    done < /tmp/libs; \
    sort -u -o /opt/kicad-ai/runtime-packages.txt /opt/kicad-ai/runtime-packages.txt

# ---------------------------------------------------------------------------- libraries
FROM ${UBUNTU} AS libraries
ARG KICAD_LIBS_REF=master
ARG WITH_3D_MODELS=0
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch "${KICAD_LIBS_REF}" https://gitlab.com/kicad/libraries/kicad-symbols.git /libs/symbols \
    && git clone --depth 1 --branch "${KICAD_LIBS_REF}" https://gitlab.com/kicad/libraries/kicad-footprints.git /libs/footprints \
    && if [ "${WITH_3D_MODELS}" = "1" ]; then \
         git clone --depth 1 --branch "${KICAD_LIBS_REF}" https://gitlab.com/kicad/libraries/kicad-packages3D.git /libs/3dmodels; \
       else mkdir -p /libs/3dmodels; fi \
    && rm -rf /libs/*/.git

# ---------------------------------------------------------------------------- python package
FROM ${UBUNTU} AS python
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /opt/kicad-mcp && /opt/kicad-mcp/bin/pip install --no-cache-dir grpcio-tools build
COPY api/proto /src/api/proto
COPY ai /src/ai
RUN cd /src/ai && /opt/kicad-mcp/bin/python -m kicad_mcp.proto_gen /src/api/proto \
    && /opt/kicad-mcp/bin/pip install --no-cache-dir . \
    && /opt/kicad-mcp/bin/pip uninstall -y grpcio-tools build

# ---------------------------------------------------------------------------- runtime
FROM ${UBUNTU}
ENV DEBIAN_FRONTEND=noninteractive
ARG FREEROUTING_VERSION=2.1.0
ARG FREEROUTING_SHA256=2c07d58f75dac03782664081e7a58b41c25400d871a9fcf166a2ea6fe60d5def

COPY --from=build /opt/kicad-ai /opt/kicad-ai
# libatomic1 is needed by the arm64 build of pynng; libngspice0 is loaded at run time, so ldd does not list it
RUN apt-get update \
    && xargs -a /opt/kicad-ai/runtime-packages.txt apt-get install -y --no-install-recommends \
    && apt-get install -y --no-install-recommends python3 libatomic1 libngspice0 openjdk-21-jre-headless curl ca-certificates \
        fonts-dejavu-core \
    && curl -fsSL -o /opt/freerouting.jar \
        "https://github.com/freerouting/freerouting/releases/download/v${FREEROUTING_VERSION}/freerouting-${FREEROUTING_VERSION}.jar" \
    && echo "${FREEROUTING_SHA256}  /opt/freerouting.jar" | sha256sum -c - \
    && apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

# Every library the binaries and editors load must now resolve
RUN missing=$( find /opt/kicad-ai -type f \( -name '*.so*' -o -name '*.kiface' -o -perm -u+x \) \
                   -exec env LD_LIBRARY_PATH=/opt/kicad-ai/lib ldd {} \; 2>/dev/null | grep "not found" | sort -u ); \
    if [ -n "$missing" ]; then echo "Unresolved libraries:"; echo "$missing"; exit 1; fi

COPY --from=libraries /libs /usr/share/kicad
COPY --from=python /opt/kicad-mcp /opt/kicad-mcp

ENV PATH=/opt/kicad-ai/bin:/opt/kicad-mcp/bin:$PATH \
    LD_LIBRARY_PATH=/opt/kicad-ai/lib \
    KICAD_CLI=/opt/kicad-ai/bin/kicad-cli \
    FREEROUTING_JAR=/opt/freerouting.jar \
    KICAD10_SYMBOL_DIR=/usr/share/kicad/symbols \
    KICAD10_FOOTPRINT_DIR=/usr/share/kicad/footprints \
    KICAD10_3DMODEL_DIR=/usr/share/kicad/3dmodels \
    KICAD_MCP_CACHE=/cache \
    QT_QPA_PLATFORM=offscreen \
    HOME=/home/kicad

RUN useradd -m -d /home/kicad kicad && mkdir -p /work /cache && chown kicad /work /cache
USER kicad
WORKDIR /work
# Build the library search index once at image build time
RUN \
    /opt/kicad-mcp/bin/python -c "from kicad_mcp.server import STATE; STATE.lib"
VOLUME ["/work"]
ENTRYPOINT ["kicad-mcp"]
