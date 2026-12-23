#!/usr/bin/python3 -I
"""Supply forwarded HTTP tools to Omnigent's native Claude sessions.

In VMs started by ,omni up, also reject worktree launches and leave the
permission mode to the guest policy.
"""
import json
import os
from pathlib import Path
import re
import sys
import tomllib
from urllib.parse import urlsplit


def forwarded_servers(config, ports):
    """Share only plain loopback URLs. Never import commands, headers or tokens."""
    servers = {}
    for name, entry in config.items():
        if not isinstance(entry, dict) or set(entry) != {'url'}:
            continue
        url = entry['url']
        if not isinstance(url, str) or not re.fullmatch(r'http://(127\.0\.0\.1|localhost):[0-9]{1,5}/[\w./-]*', url):
            continue
        try:
            port = urlsplit(url).port
        except ValueError:
            continue
        if port in ports:
            servers[name] = {'type': 'http', 'url': url.replace('://localhost:', '://127.0.0.1:', 1)}
    return servers


def launch_args(args, home, cwd, ports):
    # The native bridge supplies its own MCP config. Leave probes and
    # enterprise-managed launches without a bridge config untouched.
    if '--strict-mcp-config' in args or '--mcp-config' not in args or not ports:
        return args
    with (home/'.config/codex/config.toml').open('rb') as stream:
        config = tomllib.load(stream).get('mcp_servers', {})
    if not isinstance(config, dict):
        return args
    servers = forwarded_servers(config, ports)
    if not servers:
        return args

    # Keep native Claude definitions, including the Omnigent bridge, authoritative.
    sources = [home/'.claude/.claude.json']
    for folder in [cwd, *cwd.parents]:
        sources.append(folder/'.mcp.json')
    for path in sources:
        if path.is_file():
            data = json.loads(path.read_text())
            for name in data.get('mcpServers', {}):
                servers.pop(name, None)
            for name in data.get('projects', {}).get(str(cwd), {}).get('mcpServers', {}):
                servers.pop(name, None)
    for i, arg in enumerate(args):
        if arg == '--mcp-config':
            if i+1 >= len(args) or not args[i+1].startswith('{'):
                return args
            for name in json.loads(args[i+1]).get('mcpServers', {}):
                servers.pop(name, None)
    if not servers:
        return args
    index = args.index('--mcp-config')
    return [*args[:index], '--mcp-config', json.dumps({'mcpServers': servers}), *args[index:]]


def without_permission_mode(args):
    """An explicit mode would defeat the full access policy.

    The runner hook covers stored sessions. This also covers Omnigent's SDK
    agents, which always pass a mode.
    """
    kept = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == '--':
            return kept + args[index:]
        if arg == '--permission-mode':
            index += 2
            continue
        if not arg.startswith('--permission-mode='):
            kept.append(arg)
        index += 1
    return kept


def requests_worktree(args):
    """True for --worktree and -w, alone, with a value or after -p and -c."""
    for arg in args:
        if arg == '--':
            return False
        if arg == '--worktree' or arg.startswith('--worktree=') or re.match(r'-[pc]*w', arg):
            return True
    return False


def main():
    args = sys.argv[1:]
    session = {}
    try:
        session = json.loads(Path('/mnt/seed/session.json').read_text())
    except (OSError, ValueError):
        pass
    if isinstance(session, dict) and session.get('explicit'):
        if requests_worktree(args):
            print('Worktrees are disabled in this workspace. All sessions share one checkout.', file=sys.stderr)
            return 2
        args = without_permission_mode(args)
    try:
        ports = session.get('mcp_ports', [])
        args = launch_args(args, Path.home(), Path.cwd(), ports)
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        # A missing or malformed optional config must not prevent a native launch.
        pass
    os.execvp('claude', ['claude', *args])


if __name__ == '__main__':
    raise SystemExit(main())
