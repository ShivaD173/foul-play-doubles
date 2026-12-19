"""Bound usage downloads by the time available for preview setup."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from time import monotonic

import requests


_downloads = ThreadPoolExecutor(max_workers=4)


def fetch_usage(url, *, timeout, deadline):
    if deadline is None:
        return requests.get(url, timeout=timeout)

    # A requests timeout only limits socket inactivity. Bound the whole wait,
    # including DNS and redirects. Late downloads cannot mutate battle data.
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise requests.Timeout("Preview usage deadline reached")
    task = _downloads.submit(requests.get, url, timeout=min(timeout or 3, remaining))
    try:
        return task.result(timeout=max(0, deadline - monotonic()))
    except TimeoutError as exc:
        task.cancel()
        raise requests.Timeout("Preview usage deadline reached") from exc
