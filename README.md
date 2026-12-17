# HandBrake Video Encoder

Standalone HandBrakeCLI encoding service for
[Jellyfin_Media-Renamer](https://github.com/TXCJulian/Media-Helper). Runs on a
machine with a real GPU so the renamer backend does not have to encode video
itself.

## Why this is a separate service

An NVENC-capable HandBrakeCLI has to be built from source — distro packages
ship without it, because NVIDIA's codec SDK is proprietary. That is a large
image and a slow build, and most deployments of the renamer (episode renaming,
music tagging) have no use for it. Keeping it separate means those deployments
never build or pull it, and the encoding runs on whichever machine actually has
the hardware.

The HandBrake build itself lives in a separate base image,
[HandBrake_CLI-Base](https://github.com/TXCJulian/HandBrake_CLI-Base)
(`ghcr.io/txcjulian/handbrake-base`), which this image starts `FROM`. It ships
the stock `HandBrakeCLI` and a second build, `HandBrakeCLI-hdr`, with SVT-AV1
swapped for [SVT-AV1-HDR](https://github.com/juliobbv-p/svt-av1-hdr). This repo
only adds the GPU drivers and the service, so it builds in minutes.

Unlike the sibling
[Whisper_Lyric-Transcriber](https://github.com/TXCJulian/Whisper_Lyric-Transcriber)
service, this is a **single image for every GPU vendor**. A build spike
confirmed that one HandBrakeCLI binary carries NVENC, QSV, and VCE support
simultaneously — there is no per-vendor ML-stack incompatibility to work
around here, so there is no need for per-vendor images. Verified against the
built image: `nvenc_{h264,h265,h265_10bit,av1,av1_10bit}`,
`qsv_{h264,h265,h265_10bit,av1,av1_10bit}` and
`vce_{h264,h265,h265_10bit,av1}` are all present in the one binary.

## The one deployment rule

**Both containers must mount the media share at identical in-container paths.**

The renamer sends absolute paths and this service uses them verbatim. If the
renamer sees a file at `/media1/Movies/x.mkv`, this service must too — even
though the host side may be NFS on one machine and SMB on the other.

A mismatch produces `404 source_not_found_on_encoder`.

## Running

```bash
docker compose up -d                                                       # CPU
docker compose -f docker-compose.yml -f docker-compose.nvidia.yml up -d    # NVIDIA
docker compose -f docker-compose.yml -f docker-compose.intel.yml up -d     # Intel QSV
docker compose -f docker-compose.yml -f docker-compose.amd.yml up -d       # AMD (VAAPI)
```

Or pull the published image instead of building:

```bash
docker pull ghcr.io/txcjulian/handbrake-video-encoder:latest
```

The Intel and AMD overrides pass `/dev/dri` through; the entrypoint joins the
container user to the host's render group automatically. The image ships the
vendor userspace drivers those encoders need (`iHD` and the oneVPL GPU runtime
for Intel, mesa's `radeonsi` for AMD) — passing the device alone is not enough
without them. NVENC needs no driver package: the NVIDIA container runtime
injects `libnvidia-encode.so.1`, which is why a plain `docker run` logs
`Cannot load libnvidia-encode.so.1`.

**AMD VCE does not work on this image**, deliberately. HandBrake's `vce_*`
encoders need AMD's proprietary AMF runtime (`libamfrt64.so`) from
`amdgpu-pro`, which is not in the Ubuntu archive. They are compiled into the
binary but will not initialise, and HandBrake logs `vcn: not available on this
system`. The AMD override gives you VAAPI, not VCE.

`HandBrakeCLI --help` only reports encoders available at *runtime*, not what
was compiled in — so `/health`'s `encoders` list is a truthful reflection of
what this specific machine can actually do. A GPU-less host legitimately
reports software encoders only (`x264`, `x265`, `svt_av1`, ...); that is
expected, not a misconfiguration.

### SVT-AV1-HDR (`svt_av1_hdr`, `svt_av1_hdr_10bit`)

Two extra encoders run on the SVT-AV1-HDR build instead of stock SVT-AV1.
Choose them by name in the preset; nothing else changes:

```json
"VideoEncoder": "svt_av1_hdr_10bit",
"VideoPreset": "4",
"VideoOptionExtra": "tune=6:variance-boost-curve=3"
```

The service runs such a preset on `HandBrakeCLI-hdr` with the name translated
to the real one (`svt_av1_10bit`); the caller's document is not modified.
Fork-only settings go into `VideoOptionExtra`, which HandBrake passes to the
encoder as-is. SVT-AV1-HDR allocates bits differently from stock SVT-AV1, so
the same CRF does not give the same size or quality.

Which name runs where comes from the base image's
`/usr/local/share/handbrake/encoders.json`. A virtual encoder is only listed
in `/health` when its binary actually offers it. A preset asking for one that
isn't available is refused with `409 encoder_unavailable`. It is never encoded
with stock SVT-AV1 instead.

To debug a GPU host that reports no hardware encoders, `vainfo` is installed:

```bash
docker compose exec handbrake-encoder vainfo
```

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `ENCODER_ALLOWED_ROOTS` | *(empty)* | Comma-separated roots. **Required** — with none set, every request is rejected with `403 path_not_allowed` and `/health` reports `degraded`. |
| `ENCODER_WORKERS` | `1` | Concurrent encodes. Keep at 1 unless you know your NVENC session limit. |
| `ENCODER_JOB_TTL` | `3600` | Seconds after its finish time at which an uncollected terminal job (and its log) is evicted. |
| `ENCODER_DATA_DIR` | *(unset)* | Optional. Mount a volume here to keep jobs and HandBrake logs across restarts; unset, they live in a temp dir that is removed on shutdown. `/health` reports `persistent` and `data_dir`. |
| `ENCODER_MAX_QUEUE` | `100` | Jobs allowed to wait for a worker before `POST /jobs` refuses with `503 queue_full`. Bounds the backlog, not running jobs (already capped by `ENCODER_WORKERS`). Set `0` to disable. |
| `ENCODER_MAX_BODY_BYTES` | `1000000` | Largest accepted request body. Real preset documents are a few KB. |
| `ENCODER_GPU_NAME` | *(auto-detected)* | Optional display name for the GPU shown by `/health`; useful when the container cannot expose `nvidia-smi` or PCI information. |
| `HANDBRAKE_BIN` | `HandBrakeCLI` | Path to the stock binary. |
| `ENCODER_MAP_PATH` | `/usr/local/share/handbrake/encoders.json` | The base image's virtual encoder map. Missing means no `svt_av1_hdr*` encoders; invalid means the same plus `/health` `degraded` with the reason. |
| `PORT` | `3335` | HTTP port inside the container. |
| `PUID` / `PGID` | `1000` | User the process runs as (applied by `entrypoint.sh`, not read by the app itself). Match your media share's owner. |
| `UMASK` | `022` | Creation mask applied by `entrypoint.sh`. Use `002` with a shared group/setgid NAS so encoder outputs are group-writable (`0664` files, `0775` directories). |

For the shared-media model, set `PGID=2000` and `UMASK=002`; `entrypoint.sh` applies the mask before dropping privileges, and the encoder process inherits it.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Status, HandBrake version, probed encoders (including available virtual ones) and their supported speed presets, best-effort GPU model, allowed roots. Also `virtual_encoders` (virtual name → real encoder), `handbrake_hdr_available`, `handbrake_hdr_version` and `svt_av1_hdr_version` for the SVT-AV1-HDR build. |
| `POST` | `/jobs` | Queue an encode. `202` with `{"job_id": "..."}`. |
| `GET` | `/jobs/{id}` | Status, progress, `eta_seconds`, `started_at`, `encode_seconds`, `output_path`, encoder used, error, `error_code`, `has_log`. |
| `GET` | `/jobs/{id}/log` | The job's HandBrake log as `text/plain`, also while it runs (partial). `404 log_not_found` if none. |
| `DELETE` | `/jobs/{id}` | Cancel if running, then delete the job and its log. |

A job still queued or running when the service restarts is not resumed: it comes
back as `failed` with `error_code: interrupted` (its log, if any, is kept). All
`404` bodies from `/jobs` carry `code` and `reason`.

`eta_seconds` reports HandBrake's estimated remaining encoding time for a running
job. It is `null` while an estimate is unavailable and for queued or finished
jobs, or after 30 seconds without fresh telemetry. For multi-pass encodes it
becomes available during the final pass, because
HandBrake reports time remaining for the current pass. Final file publication is
not included in the estimate.

`encode_seconds` is how long a finished job ran, in whole seconds: from the
moment a worker picked it up (`started_at`) to `finished_at`, so time spent
waiting in the queue is not counted. It is `null` until the job finishes, and
for jobs cancelled before a worker started them.

`POST /jobs` takes `{source_path, preset_json, preset_name}`. **No output path
and no HandBrake arguments are accepted.** The output path is derived as
`<dirname(source)>/.hbenc-<job_id>.<ext>`, where the extension comes from the
preset's own `FileFormat`. The caller reads it back from `GET /jobs/{id}` and
performs the swap itself — this service never modifies or deletes the source.

### Error codes

| Status | `code` | Meaning |
| --- | --- | --- |
| 400 | `preset_not_found` | No such preset in the supplied document, or its container format is unsupported. |
| 400 | `invalid_video_preset` | The preset's `VideoPreset` is not one the encoder accepts. Speed presets are encoder-specific (x264 takes `ultrafast`…`placebo`, QSV takes `speed`/`balanced`/`quality`, NVENC takes `fastest`…`slowest`), so this is a malformed preset rather than a capability limit — it would fail on any machine. The response carries `valid_presets` so the caller can correct it without guessing. Presets omitting `VideoPreset` are fine; HandBrake uses the encoder's default. |
| 403 | `path_not_allowed` | Path resolves outside `ENCODER_ALLOWED_ROOTS`. |
| 404 | `source_not_found_on_encoder` | Mount paths differ between the machines. |
| 404 | `job_not_found` | Unknown or already-deleted job. |
| 409 | `encoder_unavailable` | The preset's encoder is not available on this machine right now. |
| 413 | `request_too_large` | Body exceeds `ENCODER_MAX_BODY_BYTES`. |
| 503 | `queue_full` | `ENCODER_MAX_QUEUE` jobs are already waiting. Transient — the service is healthy, just saturated — so a `Retry-After` header is sent and the request should be retried rather than treated as a failure. |
| 503 | `service_unavailable` | The job queue is not running (service starting up or shutting down); the job was never accepted or stored, so there is no `job_id` to poll or delete. |

## Development

```bash
pip install -r requirements-dev.txt
python -m pytest -v
uvicorn app.main:app --host 0.0.0.0 --port 3335 --reload
```

No test requires a GPU, HandBrake, or any media files — they all drive a
scriptable fake HandBrakeCLI.

That speed has a cost worth knowing about: the progress parser,
`--preset-import-file`, and the derived output path are checked against a fake
written by the same author as the code under test, so a shared misreading of
HandBrake's real behaviour would pass the whole suite. `scripts/e2e_encode.py`
closes that gap by running one real encode through the HTTP API, against real
HandBrakeCLI and a preset exported from HandBrake itself. CI runs it on every
push; to run it locally against a container:

```bash
mkdir -p /tmp/e2e && chmod 777 /tmp/e2e
# Keep this at 640x360 or larger. The hardware encoders reject small frames
# (NVENC H.265 needs >=129px wide, H.264 >=145), and a too-small clip fails in
# a way that looks like broken GPU passthrough.
ffmpeg -y -f lavfi -i testsrc=duration=3:size=640x360:rate=24 \
  -pix_fmt yuv420p /tmp/e2e/sample.mp4
docker run --rm -v /tmp/e2e:/work --entrypoint HandBrakeCLI \
  handbrake-video-encoder:latest -Z "Very Fast 1080p30" \
  --preset-export "E2E x264" --preset-export-file /work/preset.json
docker run -d --name hb-e2e -p 3335:3335 \
  -e ENCODER_ALLOWED_ROOTS=/media1 -v /tmp/e2e:/media1 \
  handbrake-video-encoder:latest
python scripts/e2e_encode.py --media-dir /tmp/e2e --preset-file /tmp/e2e/preset.json
docker rm -f hb-e2e
```

It covers the software x264 path only. Hardware encoders need real GPUs and
stay a deployment check.

## Updating HandBrake

HandBrake and SVT-AV1-HDR versions are set in the base image. To move this
service to a new one, change the `FROM` tag in the `Dockerfile` to the base
image's new `<HandBrake>-svthdr<SVT-AV1-HDR>` tag. The pinned tag itself is
rebuilt weekly with Ubuntu security updates, which this repo's weekly build
pulls automatically.
