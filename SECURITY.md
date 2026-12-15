# Security policy

Sidewit is intended for private, single-team deployments. It proposes SQL Operations;
it is not an execution sandbox or a user/tenant authorization boundary.

## Deployment responsibilities

- Keep the API behind a private administrative ingress or your application. Set
  `SIDEWIT_API_KEY` and use HTTPS for remote access. The key also grants management access;
  do not distribute it to end users. The web UI uses a separate administrator cookie session;
  it does not store the API key in localStorage.
- Web credentials default to `admin/admin`, including when `.env` is absent. Keep the supplied
  loopback bindings for local use. Before remote exposure, set non-default
  `SIDEWIT_ADMIN_USERNAME` and `SIDEWIT_ADMIN_PASSWORD`, a nonempty `SIDEWIT_API_KEY`, and
  `SIDEWIT_ADMIN_COOKIE_SECURE=true` behind HTTPS. Web login alone does not protect the public
  `/api/v1` API when the API key is unset. See [credential recovery](docs/DEPLOYMENT.md#web-login-and-recovery).
- The API and web UI answer only Host headers listed in `SIDEWIT_ALLOWED_HOSTS` (loopback
  names by default) and return 421 otherwise. Loopback port bindings alone do not stop a web
  page that rebinds its own hostname to 127.0.0.1; keep the list to hosts you serve, and avoid
  `"*"` unless an ingress in front already enforces the Host.
- Failed web sign-ins are limited per client address. The API accepts forwarded addresses only
  from proxies listed in `FORWARDED_ALLOW_IPS` (in Compose, the bundled web container, which
  replaces client-supplied `X-Forwarded-For`). Never list a proxy that appends to that header.
  See [client addresses behind a proxy](docs/DEPLOYMENT.md#client-addresses-behind-a-proxy).
- MCP is disabled by default. If enabled, configure its separate `SIDEWIT_MCP_KEY` or keep it
  private: enabling it with an empty key permits unauthenticated discovery, generation and
  invocation across the instance. REST API keys and web sessions do not authenticate MCP.
  Keep MCP Host/Origin allowlists restricted. MCP exposes no administrative writes or SQL
  execution; see [MCP security and deployment](docs/MCP.md).
- Enforce user and tenant authorization in the application and database. Bind parameters
  through the database driver and set appropriate role/function privileges and resource limits.
  SELECT statements can have side effects; a read-only role alone is not a complete sandbox.
- Review generated SQL and values. Context content and questions are untrusted model inputs;
  prompts and static validation do not establish business correctness or prevent every injection.

## Data handling

Sidewit connects to no database and requires no database credentials. Contexts and saved Tools
persist in the data directory and may contain private schema details, SQL literals and values.
Protect that directory and its backups. The API container runs as a non-root user that owns the
directory; files are created with the usual umask-based mode (`0644` by default), so restrict
access with the directory's permissions (for example `chmod 700`).

Generation questions, SQL, parameters and rejected SQL stay in bounded process memory and are
lost on restart. Sidewit logs request/Generation metadata, not this content or raw exception
text. Request IDs correlate logs with calling-application records; Sidewit does not maintain
a durable business audit trail. Restrict log access and configure retention; see
[operational logging](docs/OBSERVABILITY.md). Questions and Context
content are sent to the configured provider; review its data-handling terms before use.

## Reporting a vulnerability

If the repository offers **Security → Report a vulnerability**, use it for a private report.
A dedicated security email address has not been configured. If private reporting is unavailable,
open an issue requesting a private contact channel, without including the vulnerability details.

Share the affected revision, deployment assumptions and a minimal synthetic reproduction only
through a private channel. Never publish credentials, personal data or exploit details in an issue.

The project is pre-release. Response times and security backports are not guaranteed.
See [deployment and recovery](docs/DEPLOYMENT.md) and the [validation contract](docs/SPEC.md).
