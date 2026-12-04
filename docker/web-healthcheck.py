"""Probe the local container socket using the configured browser Host header."""
import os
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

origin = os.environ.get('GOPRO_WEB_ORIGIN', 'http://127.0.0.1:8080')
request = Request('http://127.0.0.1:8080/api/version', headers={'Host': urlsplit(origin).netloc})
with urlopen(request, timeout=3) as response:
    if response.status != 200:
        raise SystemExit(1)
