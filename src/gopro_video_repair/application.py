"""Shared application identity for diagnostics and future usage events."""
import json
import os
from pathlib import Path

_DEFAULTS = json.loads(Path(__file__).parent.joinpath("resources/application-metadata.json").read_text())


def application_metadata():
    environment = os.environ.get("GOPRO_APP_ENVIRONMENT", _DEFAULTS["environment"])
    if environment not in _DEFAULTS["environments"]:
        environment = _DEFAULTS["environment"]
    release = os.environ.get("GOPRO_APP_RELEASE", _DEFAULTS["release"])
    if not release or len(release) > 200 or any(ord(c) < 32 for c in release):
        release = _DEFAULTS["release"]
    return {"environment": environment, "release": release}


def worker_environment():
    metadata = application_metadata()
    return {"GOPRO_APP_ENVIRONMENT": metadata["environment"],
            "GOPRO_APP_RELEASE": metadata["release"]}
