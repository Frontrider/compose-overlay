import re


def resolver_settings(text):
    """Return effective resolver values from a container resolv.conf.

    Docker uses an embedded DNS proxy and records the real upstreams in an
    ``ExtServers`` comment. udocker writes those upstreams directly.
    """

    nameservers = []
    search = []
    options = []
    ext_servers = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            match = re.search(r"ExtServers:\s*\[([^\]]*)\]", line)
            if match:
                ext_servers = match.group(1).split()
            continue
        parts = line.split()
        if parts[0] == "nameserver" and len(parts) > 1:
            if parts[1] != "127.0.0.11":
                nameservers.append(parts[1])
        elif parts[0] == "search":
            search = parts[1:]
        elif parts[0] == "options":
            options = parts[1:]

    if ext_servers:
        nameservers = ext_servers
    return nameservers, search, options
