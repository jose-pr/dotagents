"""Read MCP server and skill declarations from overlay manifests (``overlay.cfg``).

A stdio server starts in its overlay's root. Its ``env`` values are AOS env
values: a literal, a path under the root, or a secret reference resolved
through the overlay's grants. ``env_passthrough`` and ``headers_env`` read
the gateway's own environment only for the variables the overlay's store
grants it (``grants.env``); the others are not passed.

A stdio server gets the session's environment: what every active overlay
leaves, in composition order, over a few variables of the gateway's own
(:data:`BASE_ENV`). Any other variable the gateway holds is the user's, not
the session's, and reaches a server only through a grant."""

from __future__ import annotations

import logging
import math
import os
import re
import urllib.parse
from pathlib import Path

from dotagents._vendor import coqui_aos

from dotagents import _aos

_LOG = logging.getLogger("dotagents.mcp")
_MAX_LINE = 16 * 1024 * 1024
_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_HTTP_PROTOCOLS = _PROTOCOLS[:-1]
_TOOL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


#: The gateway's own variables every stdio server gets: what a process needs to start, and which
#: session it is in.
BASE_ENV = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TEMP", "TMP", "AGENTS_HOME", "AGENTS_PROJECT_ROOT",
            "AGENTS_HARNESS", "AGENT")


class GatewayConfigError(ValueError):
    """An overlay's MCP section is invalid."""


class _ServerSpec:
    __slots__ = (
        "overlay", "name", "transport", "command", "args", "url", "env",
        "env_passthrough", "headers_env", "timeout", "skills", "root", "secrets", "resolved",
        "scope", "source",
    )

    def __init__(self, overlay, data):
        self.overlay = overlay
        self.name = data["name"]
        self.transport = data["transport"]
        self.command = data.get("command")
        self.args = data.get("args", [])
        self.url = data.get("url")
        self.env = data.get("env", {})
        self.env_passthrough = data.get("env_passthrough", [])
        self.headers_env = data.get("headers_env", {})
        self.timeout = float(data.get("timeout", 60))
        self.skills = []
        #: The overlay's root (the working directory) and its secrets.
        self.root = None
        self.secrets = _aos.Secrets()
        #: Values resolved from the gateway's environment or a secret, kept
        #: only to remove them from error messages.
        self.resolved = []
        #: The scope the gateway serves and the :class:`Overlay` that declares this server.
        self.scope = None
        self.source = None

    def granted(self, variable):
        """Whether the overlay may read ``variable`` from the gateway's environment."""
        return variable in self.secrets.grants.get("env", ())

    def session_env(self, host_env):
        """The finished stack a server of this overlay starts over, and the variables in it that
        hold a secret. Raises RuntimeError when the overlay's own environment cannot be applied."""
        from dotagents import _env

        windows = os.name == "nt"
        own = _aos.Environment({}, windows)
        for name in BASE_ENV:
            if name in host_env:
                own.set(name, host_env[name])
        if self.source is None:
            return own.values, set()
        secret, assigned = set(), set()
        full = _env.overlay_process_env(self.scope, self.source, base_env=host_env, secret=secret,
                                        assigned=assigned, logger=_LOG)
        if full is None:
            raise RuntimeError("the environment of overlay %s cannot be applied" % self.overlay)
        fold = str.upper if windows else str
        keep = {fold(name) for name in assigned.union(BASE_ENV)}
        return {name: value for name, value in full.items() if fold(name) in keep}, secret

    def _facts(self, session, host_env, windows):
        """What ``coqui_aos`` needs to know of the overlay for this server. Only the references its
        ``env`` names are read from the store, and only the granted ones."""
        secrets, files = {}, {}
        for entry in self.env.values():
            if not _aos.is_reference(entry) or not self.secrets.granted(entry):
                continue
            if "secret" in entry:
                target, key, value = secrets, entry["secret"], self.secrets.named(entry["secret"])
            elif entry["provider"] == "file" and _aos.valid_relpath(entry["key"]):
                target, key, value = files, entry["key"], self.secrets.read_file(entry["key"])
            else:
                continue
            if value is not None:
                target[key] = value
        return coqui_aos.Facts(
            os="windows" if windows else _aos.current_os(), root=str(self.root or ""), identity=self.overlay,
            state=session.get("AOS_OVERLAY_STATE"), host_env=dict(host_env or {}),
            grants={provider: sorted(keys) for provider, keys in self.secrets.grants.items()},
            secrets=secrets, secret_files=files, providers=sorted(self.secrets.providers),
            provider_values=self.secrets.provider_values)

    def server_env(self, session, host_env=None, secret=(), windows=None):
        """The whole environment the server starts with, and the references and variables not
        granted (``<provider>:<key>``), as ``coqui_aos.server_environment`` answers over
        ``session``, whose ``secret`` variables no text reads. Raises :class:`_aos.Refused` naming
        the variable."""
        windows = os.name == "nt" if windows is None else windows
        fold = str.upper if windows else str
        hidden = {fold(name) for name in secret}
        before = coqui_aos.Environment(None, windows)
        for name, value in session.items():
            before.set(name, value, fold(name) in hidden)
        manifest = {"mcp": {"servers": [{"name": self.name, "transport": "stdio", "env": self.env,
                                         "env_passthrough": self.env_passthrough}]}}
        try:
            found = coqui_aos.server_environment(before, manifest, self._facts(session, host_env, windows), self.name)
        except coqui_aos.Error as error:
            entry = self.env.get(error.subject)
            named = _aos.reference_name(entry) if _aos.is_reference(entry) else ""
            raise _aos.Refused(error.class_.value, error.subject, named)
        env = found.env.values()
        self.resolved.extend(value for name, value in env.items() if found.env.is_secret(name))
        return env, found.ungranted

    def prefix(self, name=None, template=None):
        namespace = name or self.name
        return (template.format(name=namespace) if template is not None else namespace) + "."


def _valid_name(value):
    return isinstance(value, str) and _TOOL_NAME.fullmatch(value) is not None


def _read_specs(overlay_name, raw, origin):
    if not isinstance(raw, dict):
        raise GatewayConfigError("mcp in %s must be a table" % origin)
    unknown = set(raw) - {"servers", "skills"}
    if unknown:
        raise GatewayConfigError("unknown mcp setting %r in %s" % (sorted(unknown)[0], origin))
    raw_servers = raw.get("servers", [])
    raw_skills = raw.get("skills", [])
    if not isinstance(raw_servers, list) or not isinstance(raw_skills, list):
        raise GatewayConfigError("mcp.servers and mcp.skills in %s must be arrays of tables" % origin)
    servers = {}
    for item in raw_servers:
        if not isinstance(item, dict):
            raise GatewayConfigError("each mcp.servers entry in %s must be a table" % origin)
        name = item.get("name")
        if not _valid_name(name) or name in servers:
            raise GatewayConfigError("mcp server names in %s must be unique tool-name segments" % origin)
        transport = item.get("transport")
        if transport not in ("stdio", "streamable-http"):
            raise GatewayConfigError("mcp server %s transport must be stdio or streamable-http" % name)
        common = {"name", "transport", "timeout"}
        if transport == "stdio":
            allowed = common | {"command", "args", "env", "env_passthrough"}
            command = item.get("command")
            args = item.get("args", [])
            env = item.get("env", {})
            env_passthrough = item.get("env_passthrough", [])
            if not isinstance(command, str) or not command.strip():
                raise GatewayConfigError("stdio MCP server %s needs a command" % name)
            if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
                raise GatewayConfigError("stdio MCP server %s args must be strings" % name)
            if not isinstance(env, dict) or any(
                not isinstance(var, str) or not _ENV_NAME.fullmatch(var)
                or not isinstance(value, (str, dict)) for var, value in env.items()
            ):
                raise GatewayConfigError("stdio MCP server %s env must map names to env values" % name)
            if not isinstance(env_passthrough, list) or any(
                not isinstance(var, str) or not _ENV_NAME.fullmatch(var) for var in env_passthrough
            ) or len(set(env_passthrough)) != len(env_passthrough):
                raise GatewayConfigError("stdio MCP server %s env_passthrough must list unique variable names" % name)
        else:
            allowed = common | {"url", "headers_env"}
            url = item.get("url")
            try:
                parsed = urllib.parse.urlsplit(url) if isinstance(url, str) else None
            except ValueError:
                parsed = None
            if parsed is None or parsed.scheme not in ("https", "http") or not parsed.netloc:
                raise GatewayConfigError("HTTP MCP server %s needs an absolute HTTP(S) url" % name)
            if parsed.username or parsed.password or parsed.fragment:
                raise GatewayConfigError("HTTP MCP server %s url cannot include credentials or a fragment" % name)
            headers_env = item.get("headers_env", {})
            if not isinstance(headers_env, dict) or any(
                not isinstance(key, str) or not _HEADER_NAME.fullmatch(key)
                or not isinstance(var, str) or not _ENV_NAME.fullmatch(var)
                for key, var in headers_env.items()
            ):
                raise GatewayConfigError("HTTP MCP server %s headers_env maps header names to env names" % name)
        unknown = set(item) - allowed
        if unknown:
            raise GatewayConfigError("unknown setting %r for MCP server %s" % (sorted(unknown)[0], name))
        timeout = item.get("timeout", 60)
        try:
            valid_timeout = (
                not isinstance(timeout, bool)
                and isinstance(timeout, (int, float))
                and math.isfinite(float(timeout))
                and timeout > 0
            )
        except (OverflowError, ValueError):
            valid_timeout = False
        if not valid_timeout:
            raise GatewayConfigError("MCP server %s timeout must be a positive number of seconds" % name)
        servers[name] = _ServerSpec(overlay_name, item)

    used_skills = set()
    for item in raw_skills:
        if not isinstance(item, dict) or set(item) != {"name", "server"}:
            raise GatewayConfigError("each mcp.skills entry in %s needs name and server" % origin)
        name, server_name = item["name"], item["server"]
        if not _valid_name(name) or name in used_skills:
            raise GatewayConfigError("mcp skill names in %s must be unique tool-name segments" % origin)
        if server_name not in servers:
            raise GatewayConfigError("MCP skill %s refers to an undeclared server" % name)
        used_skills.add(name)
        servers[server_name].skills.append(name)
    return list(servers.values())


def discover(scope):
    """Resolve MCP servers and skill links for the active overlays, in
    composition order. An overlay whose manifest was refused declares
    nothing."""
    from dotagents import _activate

    specs = []
    for overlay in sorted(scope.overlays, key=lambda o: o.sort_key):
        raw = overlay.document().get("mcp")
        if raw is None:
            continue
        root = overlay.path
        secrets = _activate.context(overlay).secrets
        for spec in _read_specs(overlay.name, raw, overlay.manifest_path):
            for skill in spec.skills:
                if not (root / "skills" / skill / "SKILL.md").is_file():
                    raise GatewayConfigError(
                        "MCP skill %s has no SKILL.md in overlay %s" % (skill, overlay.name)
                    )
            spec.root = root
            spec.secrets = secrets
            spec.scope, spec.source = scope, overlay
            specs.append(spec)
    return specs
