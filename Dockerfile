FROM python:3.13-slim AS orca-runtime

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libopengl0 libsm6 libwebkit2gtk-4.1-0 && rm -rf /var/lib/apt/lists/*

FROM orca-runtime AS orca-build

ARG TARGETARCH
ARG ORCA_VERSION=2.5.3

WORKDIR /tmp/orca
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN set -eux; \
    case "$TARGETARCH" in \
      amd64) asset_arch="" ;; \
      arm64) asset_arch="_aarch64" ;; \
      *) echo "Unsupported OrcaSlicer architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    asset="OrcaSlicer_Linux_AppImage_Ubuntu2404${asset_arch}_V${ORCA_VERSION}.AppImage"; \
    curl -fsSL "https://github.com/OrcaSlicer/OrcaSlicer/releases/download/v${ORCA_VERSION}/${asset}" -o orca.AppImage; \
    chmod +x orca.AppImage; \
    ./orca.AppImage --appimage-extract; \
    mv squashfs-root /opt/orcaslicer; \
    chmod +x /opt/orcaslicer/libexec/orca-slicer-env; \
    printf 'OrcaSlicer %s is licensed under AGPL-3.0. Source and license: https://github.com/OrcaSlicer/OrcaSlicer/tree/v%s\n' \
      "$ORCA_VERSION" "$ORCA_VERSION" > /opt/orcaslicer/UPSTREAM-LICENSE.txt; \
    /opt/orcaslicer/AppRun --help >/dev/null
RUN set -eux; \
    curl -fsSL "https://github.com/OrcaSlicer/OrcaSlicer/archive/refs/tags/v${ORCA_VERSION}.tar.gz" \
      -o /tmp/orca-source.tar.gz; \
    mkdir -p /opt/orca-profile-catalog; \
    python - <<'PY'
import pathlib
import tarfile

target = pathlib.Path("/opt/orca-profile-catalog")
with tarfile.open("/tmp/orca-source.tar.gz", "r:gz") as archive:
    for member in archive:
        path = pathlib.PurePosixPath(member.name)
        if path.suffix != ".json":
            continue
        parts = path.parts
        try:
            profiles_index = parts.index("profiles", parts.index("resources") + 1)
        except (ValueError, IndexError):
            continue
        relative = pathlib.PurePosixPath(*parts[profiles_index + 1:])
        if not (relative.as_posix() == "BBL.json" or relative.as_posix().startswith("BBL/")):
            continue
        destination = target.joinpath(*relative.parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        source = archive.extractfile(member)
        if source is not None:
            destination.write_bytes(source.read())
PY

FROM orca-runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    QUILT_DATA_DIR=/data \
    QUILT_ORCA_SLICER=/opt/orcaslicer/AppRun \
    QUILT_ORCA_PROFILE_CATALOG_DIR=/opt/orca-profile-catalog

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --from=orca-build /opt/orcaslicer /opt/orcaslicer
COPY --from=orca-build /opt/orca-profile-catalog /opt/orca-profile-catalog
COPY quilt3d ./quilt3d

RUN find /opt/orcaslicer -type d -exec chmod 755 {} + \
    && find /opt/orcaslicer -type f -exec chmod a+r {} + \
    && chmod 755 /opt/orcaslicer/AppRun \
    && find /opt/orcaslicer/bin /opt/orcaslicer/libexec \( -type f -o -type l \) -exec chmod 755 {} + \
    && test -x /opt/orcaslicer/libexec/orca-slicer-env \
    && test -x /opt/orcaslicer/bin/orca-slicer

RUN useradd --system --uid 1000 quilt && mkdir -p /data && chown quilt /data
USER quilt

VOLUME /data
EXPOSE 8000
CMD ["python", "-m", "quilt3d"]
