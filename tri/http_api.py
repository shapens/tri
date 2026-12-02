"""HTTP adapters for the command runtime and the native-server worker."""
from __future__ import annotations

import http.server
import json
import sqlite3
import time
from socketserver import ThreadingMixIn
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from tri.cli import (
    API_BLOCKED_COMMANDS,
    LOOPBACK_HOSTS,
    SCHEMA_VERSION,
    Store,
    TokenAuthority,
    TriError,
    api_server_data,
    envelope,
    execute_argv,
    raise_actor_mismatch,
    response_json,
    run_batch_payload,
    storage_summary,
)


class TriHTTPServer(ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    authority: TokenAuthority | None = None

    def server_bind(self) -> None:
        # HTTPServer.server_bind resolves socket.getfqdn(host), a reverse DNS
        # lookup that can stall for ~30 s on hosts with slow resolvers (seen on
        # macOS CI). The name is only cosmetic, so use the host as given.
        import socketserver

        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class TriAPIHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "tri-api/0.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def write_json(self, status: int, payload: dict[str, Any]) -> None:
        data = response_json(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def read_json(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise TriError("invalid_command", "Invalid Content-Length header.")
        if length > 10 * 1024 * 1024:
            raise TriError("invalid_command", "Request body too large.")
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode() or "{}")
        except json.JSONDecodeError as exc:
            raise TriError("invalid_command", f"Invalid JSON body: {exc.msg}")

    pinned_actor: str | None = None
    # `tri worker` keeps one store open across requests; `tri serve` opens one per request.
    shared_store: Store | None = None

    def execute(self, argv: list[str], start: float, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        output, _ = execute_argv(argv, actor=self.actor_from_request(payload), start=start, store=self.shared_store, pack_on_close=False, pinned_actor=self.pinned_actor, server_paths_allowed=self.server_paths_allowed, forward_remote=False)
        return output

    def request_store(self) -> Store:
        return self.shared_store or Store(pack_on_close=False)

    def release_store(self, store: Store) -> None:
        if store is not self.shared_store:
            store.close()

    @property
    def server_paths_allowed(self) -> bool:
        """Server-local path arguments are only for an unauthenticated loopback
        server, whose callers already run on this machine."""
        host = str(self.server.server_address[0])
        return getattr(self.server, "authority", None) is None and host in LOOPBACK_HOSTS

    def authenticate(self, start: float) -> bool:
        """With a token file, bind the request to the token's actor or refuse it."""
        self.pinned_actor = None
        authority = getattr(self.server, "authority", None)
        if authority is None:
            return True
        header = self.headers.get("Authorization", "")
        token = header[7:].strip() if header[:7].lower() == "bearer " else None
        actor = authority.actor_for(token)
        if actor is None:
            self.write_json(
                401,
                envelope(
                    "tri.error",
                    ["tri", "serve", "request"],
                    ok=False,
                    actor="actor_local",
                    start=start,
                    diagnostics=[TriError("unauthenticated", "A valid bearer token is required.").diagnostic],
                ),
            )
            return False
        claimed = self.headers.get("X-Tri-Actor")
        if claimed and claimed != actor:
            self.write_json(
                403,
                envelope(
                    "tri.error",
                    ["tri", "serve", "request"],
                    ok=False,
                    actor=actor,
                    start=start,
                    diagnostics=[TriError("actor_mismatch", "This client is authenticated as a different actor.", object=claimed, authenticated_actor=actor).diagnostic],
                ),
            )
            return False
        self.pinned_actor = actor
        return True

    def actor_from_request(self, payload: dict[str, Any] | None = None) -> str | None:
        claimed = payload["actor"] if payload and isinstance(payload.get("actor"), str) else None
        if self.pinned_actor is not None:
            if claimed and claimed != self.pinned_actor:
                raise_actor_mismatch(claimed, self.pinned_actor)
            return self.pinned_actor
        if claimed:
            return claimed
        header = self.headers.get("X-Tri-Actor")
        return header if header else None

    def run_get_command(self, start: float, argv: list[str]) -> bool:
        self.write_json(200, self.execute(argv, start))
        return True

    def runner_metrics_get(self, start: float, parsed: Any) -> None:
        """Queue metrics for autoscalers; ?format=prometheus serves text exposition."""
        prometheus = parse_qs(parsed.query).get("format", ["json"])[-1] == "prometheus"
        argv = ["runner", "metrics", *(["--format", "prometheus"] if prometheus else [])]
        output, _ = execute_argv(argv, actor=self.actor_from_request(), start=start, pack_on_close=False, pinned_actor=self.pinned_actor, server_paths_allowed=self.server_paths_allowed, forward_remote=False)
        if not prometheus:
            self.write_json(200, output)
            return
        if not output["ok"]:
            self.write_json(403, output)
            return
        body = output["data"]["prometheus"].encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def diff_get_argv(self, object_id: str, parsed: Any) -> list[str]:
        argv = ["diff", object_id, *self.query_options(parsed, "mode")]
        for path in self.query_values(parsed, "path"):
            argv.extend(["--path", path])
        return argv

    def query_flag(self, parsed: Any, *names: str) -> bool:
        query = parse_qs(parsed.query)
        for name in names:
            for value in query.get(name, []):
                if value.lower() in ("1", "true", "yes", "on"):
                    return True
        return False

    def query_value(self, parsed: Any, *names: str) -> str | None:
        query = parse_qs(parsed.query)
        for name in names:
            values = query.get(name)
            if values:
                return values[-1]
        return None

    def query_values(self, parsed: Any, *names: str) -> list[str]:
        query = parse_qs(parsed.query)
        values: list[str] = []
        for name in names:
            values.extend(query.get(name, []))
        return values

    def query_options(self, parsed: Any, *names: str) -> list[str]:
        query = parse_qs(parsed.query)
        options = []
        for name in names:
            if name in query:
                options.extend([f"--{name}", query[name][-1]])
        return options

    def files_search_get_argv(self, object_id: str, parsed: Any) -> list[str]:
        argv = ["files", "search", object_id, self.query_value(parsed, "q", "query") or ""]
        argv.extend(self.query_options(parsed, "glob", "limit"))
        if self.query_flag(parsed, "case-sensitive", "case_sensitive"):
            argv.append("--case-sensitive")
        return argv

    def project_search_get_argv(self, project: str, parsed: Any) -> list[str]:
        argv = ["search", project, self.query_value(parsed, "q", "query") or ""]
        for scope in self.query_values(parsed, "scope"):
            argv.extend(["--scope", scope])
        argv.extend(self.query_options(parsed, "glob", "limit"))
        if self.query_flag(parsed, "case-sensitive", "case_sensitive"):
            argv.append("--case-sensitive")
        if self.query_flag(parsed, "include-history", "include_history"):
            argv.append("--include-history")
        return argv

    def events_list_get_argv(self, parsed: Any, *, project: str | None = None, workspace: str | None = None) -> list[str]:
        argv = ["events", "list"]
        project = project or self.query_value(parsed, "project")
        workspace = workspace or self.query_value(parsed, "workspace")
        if project:
            argv.extend(["--project", project])
        if workspace:
            argv.extend(["--workspace", workspace])
        return argv + self.query_options(parsed, "kind", "limit")

    def artifacts_list_get_argv(self, parsed: Any) -> list[str]:
        return ["artifacts", "list", *self.query_options(parsed, "kind", "label", "limit")]

    def export_list_get_argv(self, project: str, parsed: Any) -> list[str]:
        return ["export", "list", project, *self.query_options(parsed, "changeset", "kind", "limit")]

    def conflicts_list_get_argv(self, parsed: Any, *, workspace: str | None = None) -> list[str]:
        argv = ["conflicts", "list"]
        workspace = workspace or self.query_value(parsed, "workspace")
        if workspace:
            argv.extend(["--workspace", workspace])
        return argv + self.query_options(parsed, "status")

    def project_list_get_argv(self, group: str, parsed: Any, *options: str, project: str | None = None) -> list[str]:
        argv = [group, "list"]
        project = project or self.query_value(parsed, "project")
        if project:
            argv.append(project)
        return argv + self.query_options(parsed, *options, "status", "limit")

    def files_ls_get_argv(self, object_id: str, parsed: Any) -> list[str]:
        argv = ["files", "ls", object_id]
        directory = self.query_value(parsed, "dir", "path")
        if directory:
            argv.append(directory)
        return argv

    def route_object_get(self, start: float, parsed: Any) -> bool:
        if not parsed.path.startswith("/v0/"):
            return False
        segments = [unquote(segment) for segment in parsed.path.removeprefix("/v0/").split("/") if segment]
        if len(segments) == 1:
            collection = segments[0]
            if collection == "projects":
                return self.run_get_command(start, ["projects", "list"])
            if collection == "tasks":
                return self.run_get_command(start, self.project_list_get_argv("task", parsed))
            if collection == "changesets":
                return self.run_get_command(start, self.project_list_get_argv("changeset", parsed, "workspace"))
            if collection == "reviews":
                return self.run_get_command(start, self.project_list_get_argv("review", parsed, "changeset"))
            if collection == "artifacts":
                return self.run_get_command(start, self.artifacts_list_get_argv(parsed))
            if collection == "events":
                return self.run_get_command(start, self.events_list_get_argv(parsed))
            if collection == "conflicts":
                return self.run_get_command(start, self.conflicts_list_get_argv(parsed))
        if len(segments) == 2:
            collection, object_id = segments
            if collection == "objects":
                return self.run_get_command(start, ["objects", "inspect", object_id])
            if collection == "projects":
                return self.run_get_command(start, ["projects", "inspect", object_id])
            routes = {
                "actors": ["actors", "inspect", object_id],
                "packages": ["packages", "inspect", object_id],
                "tasks": ["task", "inspect", object_id],
                "task-runs": ["task", "run-inspect", object_id],
                "snapshots": ["snapshots", "inspect", object_id],
                "trees": ["trees", "inspect", object_id],
                "blobs": ["blobs", "inspect", object_id],
                "targets": ["targets", "inspect", object_id],
                "operations": ["operations", "inspect", object_id],
                "workspaces": ["workspace", "inspect", object_id],
                "leases": ["leases", "inspect", object_id],
                "changesets": ["changeset", "inspect", object_id],
                "reviews": ["review", "inspect", object_id],
                "review-actions": ["review", "action-inspect", object_id],
                "checks": ["checks", "inspect", object_id],
                "check-sets": ["checks", "set-inspect", object_id],
                "artifacts": ["artifacts", "inspect", object_id],
                "exports": ["export", "inspect", object_id],
                "events": ["events", "inspect", object_id],
                "releases": ["release", "inspect", object_id],
                "advisories": ["advisory", "inspect", object_id],
                "conflicts": ["conflicts", "inspect", object_id],
                "grants": ["policy", "grant-inspect", object_id],
                "secrets": ["secrets", "inspect", object_id],
            }
            argv = routes.get(collection)
            if argv:
                return self.run_get_command(start, argv)
        if len(segments) == 3:
            collection, object_id, subresource = segments
            if collection == "policy" and object_id == "decisions":
                return self.run_get_command(start, ["policy", "explain", subresource])
            if collection == "projects":
                routes = {
                    "targets": ["targets", "list", object_id],
                    "packages": ["packages", "list", object_id],
                    "snapshots": ["snapshots", "list", object_id],
                    "workspaces": ["workspace", "list", object_id],
                    "check-sets": ["checks", "set-list", object_id],
                    "advisories": ["advisory", "list", object_id],
                    "releases": ["release", "list", object_id],
                    "secrets": ["secrets", "list", object_id],
                }
                argv = routes.get(subresource)
                if argv:
                    return self.run_get_command(start, argv)
                if subresource == "search":
                    return self.run_get_command(start, self.project_search_get_argv(object_id, parsed))
                if subresource == "tasks":
                    return self.run_get_command(start, self.project_list_get_argv("task", parsed, project=object_id))
                if subresource == "changesets":
                    return self.run_get_command(start, self.project_list_get_argv("changeset", parsed, "workspace", project=object_id))
                if subresource == "reviews":
                    return self.run_get_command(start, self.project_list_get_argv("review", parsed, "changeset", project=object_id))
                if subresource == "events":
                    return self.run_get_command(start, self.events_list_get_argv(parsed, project=object_id))
                if subresource == "exports":
                    return self.run_get_command(start, self.export_list_get_argv(object_id, parsed))
            if collection == "tasks" and subresource == "attempts":
                return self.run_get_command(start, ["task", "attempts", object_id])
            if collection in ("workspaces", "changesets") and subresource == "diff":
                return self.run_get_command(start, self.diff_get_argv(object_id, parsed))
            if collection in ("workspaces", "changesets") and subresource == "operations":
                return self.run_get_command(start, ["operations", "list", object_id])
            if collection in ("workspaces", "changesets") and subresource == "checks":
                return self.run_get_command(start, ["checks", "list", object_id])
            if collection == "snapshots" and subresource == "files":
                return self.run_get_command(start, ["files", "list", object_id])
            if collection == "snapshots" and subresource == "tree":
                return self.run_get_command(start, self.files_ls_get_argv(object_id, parsed))
            if collection == "workspaces" and subresource == "files":
                return self.run_get_command(start, ["files", "list", object_id])
            if collection == "workspaces" and subresource == "tree":
                return self.run_get_command(start, self.files_ls_get_argv(object_id, parsed))
            if collection == "workspaces" and subresource == "search":
                return self.run_get_command(start, self.files_search_get_argv(object_id, parsed))
            if collection == "workspaces" and subresource == "conflicts":
                return self.run_get_command(start, self.conflicts_list_get_argv(parsed, workspace=object_id))
            if collection == "workspaces" and subresource == "leases":
                return self.run_get_command(start, ["workspace", "leases", object_id])
            if collection == "workspaces" and subresource == "events":
                return self.run_get_command(start, self.events_list_get_argv(parsed, workspace=object_id))
            if collection == "checks" and subresource == "artifacts":
                return self.run_get_command(start, ["checks", "artifacts", object_id])
            if collection == "artifacts" and subresource == "content":
                return self.run_get_command(start, ["artifacts", "read", object_id])
        if len(segments) >= 4:
            collection, object_id, subresource = segments[:3]
            rest = segments[3:]
            if collection == "projects" and subresource == "targets" and len(rest) == 1:
                return self.run_get_command(start, ["targets", "inspect", object_id, rest[0]])
            if collection == "projects" and subresource == "packages" and len(rest) == 1:
                return self.run_get_command(start, ["packages", "inspect", object_id, rest[0]])
            if collection == "snapshots" and subresource == "files":
                return self.run_get_command(start, ["files", "read", object_id, "/".join(rest)])
            if collection == "workspaces" and subresource == "files":
                return self.run_get_command(start, ["files", "read", object_id, "/".join(rest)])
            if collection == "checks" and subresource == "logs" and len(rest) == 1:
                query = parse_qs(parsed.query)
                argv = ["checks", "stream", object_id, "--log", rest[0]]
                for name in ("offset", "limit"):
                    values = query.get(name)
                    if values:
                        argv.extend([f"--{name}", values[-1]])
                return self.run_get_command(start, argv)
        return False

    def do_GET(self) -> None:
        start = time.time()
        parsed = urlparse(self.path)
        if parsed.path not in ("/health", "/v0/health", "/ready", "/v0/ready") and not self.authenticate(start):
            return
        if parsed.path in ("/ready", "/v0/ready"):
            self.write_json(200, envelope("tri.api.ready", ["tri", "serve", "ready"], actor=self.actor_from_request() or "actor_local", start=start, data={"status": "ready", "ready": True}))
            return
        if parsed.path in ("/v0", "/v0/"):
            host, port = self.server.server_address
            self.write_json(
                200,
                envelope(
                    "tri.api.server",
                    ["tri", "serve", "routes"],
                    actor=self.actor_from_request() or "actor_local",
                    start=start,
                    data=api_server_data(str(host), int(port)),
                ),
            )
            return
        if parsed.path in ("/health", "/v0/health"):
            try:
                store = self.request_store()
            except sqlite3.Error as exc:
                diagnostic = TriError("store_unavailable", f"The metadata store is unavailable: {exc}", retryable=True).diagnostic
                self.write_json(503, envelope("tri.error", ["tri", "serve", "health"], ok=False, actor="actor_local", start=start, diagnostics=[diagnostic]))
                return
            try:
                store.row("SELECT 1 AS ok", ())
                data = {"status": "ok", "home": None if self.server.authority else str(store.home), "schema_version": SCHEMA_VERSION, "auth": "bearer" if self.server.authority else "none", "storage": storage_summary(store)}
            except sqlite3.Error as exc:
                diagnostic = TriError("store_unavailable", f"The metadata store is unavailable: {exc}", retryable=True).diagnostic
                self.write_json(503, envelope("tri.error", ["tri", "serve", "health"], ok=False, actor="actor_local", start=start, diagnostics=[diagnostic]))
                return
            finally:
                self.release_store(store)
            self.write_json(200, envelope("tri.api.health", ["tri", "serve", "health"], actor=self.actor_from_request() or "actor_local", start=start, data=data))
            return
        if parsed.path == "/v0/commands":
            self.write_json(200, self.execute(["commands"], start))
            return
        if parsed.path == "/v0/schema":
            self.write_json(200, self.execute(["schema"], start))
            return
        if parsed.path.startswith("/v0/schema/"):
            name = unquote(parsed.path.removeprefix("/v0/schema/"))
            self.write_json(200, self.execute(["schema", name], start))
            return
        if parsed.path == "/v0/runners/metrics":
            self.runner_metrics_get(start, parsed)
            return
        if self.route_object_get(start, parsed):
            return
        self.write_json(
            404,
            envelope(
                "tri.error",
                ["tri", "serve", "request"],
                ok=False,
                actor=self.actor_from_request() or "actor_local",
                start=start,
                diagnostics=[TriError("path_not_found", "API endpoint not found.", object=parsed.path).diagnostic],
            ),
        )

    def do_POST(self) -> None:
        start = time.time()
        parsed = urlparse(self.path)
        if not self.authenticate(start):
            return
        if parsed.path not in ("/v0/command", "/v0/batch"):
            self.write_json(
                404,
                envelope(
                    "tri.error",
                    ["tri", "serve", "request"],
                    ok=False,
                    actor=self.actor_from_request() or "actor_local",
                    start=start,
                    diagnostics=[TriError("path_not_found", "API endpoint not found.", object=parsed.path).diagnostic],
                ),
            )
            return
        try:
            payload = self.read_json()
            if not isinstance(payload, dict):
                raise TriError("invalid_command", "Command request must be a JSON object.")
            if parsed.path == "/v0/batch":
                try:
                    store = self.request_store()
                except sqlite3.Error as exc:
                    raise TriError("store_unavailable", f"The metadata store is unavailable: {exc}", retryable=True) from None
                try:
                    actor = self.actor_from_request(payload) or "actor_local"
                    data, ok = run_batch_payload(store, payload, default_actor=actor, start=start, pinned_actor=self.pinned_actor, server_paths_allowed=self.server_paths_allowed)
                finally:
                    self.release_store(store)
                self.write_json(
                    200,
                    envelope(
                        "tri.api.batch",
                        ["tri", "serve", "batch"],
                        ok=ok,
                        actor=self.actor_from_request(payload) or "actor_local",
                        start=start,
                        data=data,
                    ),
                )
                return
            argv = payload.get("argv")
            if argv is None:
                argv = payload.get("command")
            if not isinstance(argv, list) or not all(isinstance(item, str) for item in argv):
                raise TriError("invalid_command", "Command request requires argv as a list of strings.")
            if argv and argv[0] == "tri":
                argv = argv[1:]
            if argv and argv[0] in API_BLOCKED_COMMANDS:
                raise TriError("invalid_command", "This command is not available through the API.", object=argv[0])
            output = self.execute(argv, start, payload)
            unavailable = not output.get("ok") and any(d.get("code") == "store_unavailable" for d in output.get("diagnostics", []))
            self.write_json(503 if unavailable else 200, output)
        except TriError as exc:
            self.write_json(
                503 if exc.diagnostic["code"] == "store_unavailable" else 200,
                envelope(
                    "tri.error",
                    ["tri", "serve", "request"],
                    ok=False,
                    actor=self.actor_from_request() or "actor_local",
                    start=start,
                    diagnostics=[exc.diagnostic],
                ),
            )
