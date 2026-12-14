"""Argument types shared by the command-line tools."""

import argparse
import math
from urllib.parse import urlsplit

import httpx


def api_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        # Accessing port also validates numeric syntax and range.
        _ = parsed.port
        url = httpx.URL(value)
    except (httpx.InvalidURL, ValueError) as e:
        raise argparse.ArgumentTypeError("API URL is malformed.") from e
    if url.scheme not in {"http", "https"} or not url.host:
        raise argparse.ArgumentTypeError("API URL must be an absolute HTTP(S) URL.")
    if url.userinfo or url.query or url.fragment:
        raise argparse.ArgumentTypeError("API URL must not include credentials, query or fragment.")
    return value


def positive_timeout(value: str) -> float:
    try:
        result = float(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError("timeout must be a positive number") from e
    if not math.isfinite(result) or result <= 0:
        raise argparse.ArgumentTypeError("timeout must be a positive number")
    return result
