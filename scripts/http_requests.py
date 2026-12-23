"""Direct HTTP requests, including redirects; never inherit local proxy settings."""
from urllib.request import ProxyHandler, build_opener


def direct_open(request, timeout):
    return build_opener(ProxyHandler({})).open(request, timeout=timeout)
