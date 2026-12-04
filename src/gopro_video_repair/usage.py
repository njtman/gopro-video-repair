"""Allowlisted, anonymous aggregate usage metrics; never takes file/job identifiers."""
import json
from pathlib import Path

CATALOG = json.loads(Path(__file__).parent.joinpath("resources/usage-catalog.json").read_text())
CONSENT_VERSION = CATALOG["consent_version"]


def permitted(name, attributes):
    fields = CATALOG['metrics'].get(name)
    if fields is None or not isinstance(attributes, dict) or set(attributes) - set(fields) or set(CATALOG['required'][name]) - set(attributes):
        return False
    return all(type(value) in (str, bool) and value in CATALOG['attributes'][key]
               for key, value in attributes.items())


def duration_bucket(seconds):
    for limit, label in ((60, 'under_1m'), (300, '1_to_5m'), (900, '5_to_15m'), (3600, '15_to_60m')):
        if seconds < limit:
            return label
    return 'over_60m'
