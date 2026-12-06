# HandBrakeCLI comes from the HandBrake base image
# (https://github.com/TXCJulian/HandBrake_CLI-Base): stock HandBrakeCLI with
# NVENC/NVDEC/QSV/VCE, HandBrakeCLI-hdr (SVT-AV1-HDR), the virtual encoder map
# app/encoder_map.py reads, license notices, and the NVIDIA runtime env that
# lets NVENC load. Pinned to a version tag: the base rebuilds that tag weekly
# with Ubuntu security updates, but a HandBrake or SVT-AV1-HDR version change
# only arrives by changing this line.
FROM ghcr.io/txcjulian/handbrake-base:1.11.2-svthdr4.3.1
ARG DEBIAN_FRONTEND=noninteractive

# util-linux provides setpriv for entrypoint.sh's privilege drop; python3 runs
# the service. The HandBrake runtime libraries come with the base image.
RUN apt-get update && apt-get install -y --no-install-recommends \
      util-linux python3 python3-venv ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Vendor userspace drivers. The base image's libva2/libva-drm2 are only the *API*; without
# a driver behind them /usr/lib/x86_64-linux-gnu/dri is empty and every hardware
# encoder fails at init even with /dev/dri passed through and a working GPU.
#
# Resolute's archive provides intel-media-va-driver-non-free and
# libmfx-gen1.2 at 26.1.2. Ubuntu 26.04 supports Battlemage with that stack;
# this image opts into Intel's PPA for its newer 26.2.2 media userspace.
# The sibling Whisper_Lyric-Transcriber service uses the same PPA for its
# compute stack.
#   https://dgpu-docs.intel.com/installation-guides/installing-packages-from-the-intel-ppa.html
#
#   intel-media-va-driver-non-free  iHD VA driver (QSV). The non-free build
#                                   carries codecs the -free one omits.
#   libmfx-gen1.2                   Intel oneVPL GPU Runtime — the actual QSV
#                                   implementation for Gen12+ / Arc / Battlemage.
#   libvpl2                         oneVPL dispatcher; it only *finds* a runtime,
#                                   so it is not sufficient on its own.
#   Ubuntu 26.04 no longer publishes libmfx1, the legacy Media SDK runtime
#   for Gen8-11. This image therefore targets the oneVPL runtime on Gen12+
#   Intel GPUs, including Arc and Battlemage.
#   mesa-va-drivers                 radeonsi VAAPI, for AMD decode/VAAPI encode.
#   vainfo                          Diagnostics. Tiny, and the first thing worth
#                                   running when a GPU host reports no encoders.
#
# NVENC needs no package here: libnvidia-encode.so.1 is injected at runtime by
# the NVIDIA container runtime (`--gpus`), which is why a plain `docker run`
# logs "Cannot load libnvidia-encode.so.1" and is expected.
#
# AMD VCE is NOT made to work by this. HandBrake's vce_* encoders require AMD's
# proprietary AMF runtime (libamfrt64.so) from amdgpu-pro, which is not in the
# Ubuntu archive. Those encoders are compiled in but will not initialise on a
# stock image; mesa-va-drivers gives AMD hosts VAAPI, not VCE. See README.
RUN apt-get update && apt-get install -y --no-install-recommends \
      software-properties-common \
    && add-apt-repository -y ppa:kobuk-team/intel-graphics \
    && apt-get update && apt-get install -y --no-install-recommends \
      intel-media-va-driver-non-free libmfx-gen1.2 libvpl2 \
      mesa-va-drivers vainfo \
    && apt-get purge -y software-properties-common \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

# PEP 668: Ubuntu's system Python is externally managed and refuses a bare
# `pip install`, so the dependencies live in a venv that is first on PATH.
ENV VIRTUAL_ENV=/opt/venv PATH="/opt/venv/bin:$PATH"
RUN python3 -m venv "$VIRTUAL_ENV"

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ app/
COPY entrypoint.sh /entrypoint.sh

# Ubuntu 26.04 (unlike 22.04 and Debian) ships a stock `ubuntu` account holding
# UID/GID 1000, which must go before appuser can take those ids.
#
# The build-time symptom is just "groupadd: GID '1000' already exists". The
# runtime consequence is worse and is the real reason this matters: entrypoint.sh
# force-remaps appuser onto PUID/PGID via `usermod -o` (allow-non-unique), so
# both accounts end up on UID 1000; `setpriv --init-groups` then resolves that
# shared UID back to "ubuntu" and loads ITS groups instead of appuser's,
# silently dropping the render-group membership the entrypoint just granted for
# /dev/dri. The service would start, look healthy, and report no GPU encoders.
# Diagnosed in the sibling Whisper_Lyric-Transcriber service (commit 35ccb0b),
# where the same base image hid the same collision behind a torch.xpu device
# count of zero.
#
# So UID 1000 is not cosmetic: entrypoint.sh defaults PUID/PGID to it, outputs
# land in a shared media library whose ownership must match the renamer's, and
# it is the near-universal first-user id on the hosts this runs on.
RUN userdel -r ubuntu 2>/dev/null || true; \
    groupdel ubuntu 2>/dev/null || true; \
    groupadd -g 1000 appgroup && \
    useradd -u 1000 -g appgroup -M -s /bin/false appuser && \
    chmod +x /entrypoint.sh

ENV PORT=3335
EXPOSE 3335

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import os,urllib.request;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"3335\")}/health').read()"

ENTRYPOINT ["/entrypoint.sh"]
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-3335}"]
