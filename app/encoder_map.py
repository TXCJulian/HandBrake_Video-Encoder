"""Virtual encoder names and the HandBrake binary each one runs on.

The base image ships two HandBrakeCLI builds: the stock one and one with
SVT-AV1 swapped for the SVT-AV1-HDR fork. Both name their encoder
``svt_av1``, so a preset cannot tell them apart by HandBrake's own names. The
image's ``encoders.json`` maps *virtual* names (``svt_av1_hdr``,
``svt_av1_hdr_10bit``) to a binary and the real encoder name inside it; every
other name runs on the stock binary unchanged.

A missing file is normal outside the image (local runs, tests) and simply
means no virtual encoders. A broken file is reported through
:func:`load_error` so ``/health`` can say so. Neither case ever routes a
virtual name to the stock binary: an unmapped ``svt_av1_hdr`` stays
``svt_av1_hdr``, which no binary offers, so it is refused as unavailable.
The fork allocates bits differently, so a silent fallback would produce
different-quality output without anyone noticing.
"""

import json
import logging
import threading
from dataclasses import dataclass

from app import config

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Target:
    """Where an encoder name actually runs."""

    binary: str
    """argv[0] to run."""
    encoder: str
    """The real HandBrake encoder name inside that binary."""


class EncoderMapError(ValueError):
    """Raised when an encoder map document is malformed."""


_lock = threading.Lock()
_loaded = False
_virtual: dict[str, Target] = {}
_hdr_version = ""
_error: str | None = None


def parse(doc: object) -> dict[str, Target]:
    """The virtual encoders in an ``encoders.json`` document, in file order."""
    if not isinstance(doc, dict):
        raise EncoderMapError("the document is not a JSON object")
    if doc.get("schema") != 1:
        raise EncoderMapError(f"unsupported schema {doc.get('schema')!r}; expected 1")
    entries = doc.get("virtual_encoders")
    if not isinstance(entries, dict):
        raise EncoderMapError("virtual_encoders must be an object")
    virtual: dict[str, Target] = {}
    for name, entry in entries.items():
        if not isinstance(entry, dict):
            raise EncoderMapError(f"virtual encoder {name!r} must map to an object")
        binary, encoder = entry.get("binary"), entry.get("encoder")
        if not isinstance(binary, str) or not binary:
            raise EncoderMapError(f"virtual encoder {name!r} needs a non-empty string 'binary'")
        if not isinstance(encoder, str) or not encoder:
            raise EncoderMapError(f"virtual encoder {name!r} needs a non-empty string 'encoder'")
        virtual[name] = Target(binary, encoder)
    return virtual


def _load() -> None:
    global _loaded, _virtual, _hdr_version, _error
    with _lock:
        if _loaded:
            return
        virtual: dict[str, Target] = {}
        version = ""
        error: str | None = None
        try:
            with open(config.ENCODER_MAP_PATH, encoding="utf-8") as fh:
                doc = json.load(fh)
            virtual = parse(doc)
            raw_version = doc.get("svt_av1_hdr_version")
            version = raw_version if isinstance(raw_version, str) else ""
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            # json.JSONDecodeError and EncoderMapError are both ValueErrors.
            error = f"{config.ENCODER_MAP_PATH}: {exc}"
            logger.error("Encoder map unusable; no virtual encoders offered: %s", error)
        _virtual, _hdr_version, _error, _loaded = virtual, version, error, True


def virtual_encoders() -> dict[str, Target]:
    """Virtual name -> target, in map order; empty if the map is missing or broken."""
    _load()
    return dict(_virtual)


def load_error() -> str | None:
    """Why the map exists but could not be used, or None."""
    _load()
    return _error


def svt_av1_hdr_version() -> str:
    """The SVT-AV1-HDR version the map was built with, or ""."""
    _load()
    return _hdr_version


def resolve(name: str) -> Target:
    """The binary and real encoder name to use for *name*."""
    target = virtual_encoders().get(name)
    if target is not None:
        return target
    return Target(config.HANDBRAKE_BIN, name)


def reset_cache() -> None:
    """Forget the loaded map. For tests."""
    global _loaded
    with _lock:
        _loaded = False
