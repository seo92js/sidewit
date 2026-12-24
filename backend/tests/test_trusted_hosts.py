"""Host allowlist for REST and web routes: the DNS-rebinding defence for loopback deployments."""

import pytest
from pydantic import ValidationError

from sidewit.api.hosts import host_allowed
from sidewit.config import LOOPBACK_HOSTS, Settings, get_settings

REBIND = {"Host": "rebind.attacker.example:3000"}


@pytest.fixture
def allowed_hosts(monkeypatch):
    def install(value: str):
        monkeypatch.setenv("SIDEWIT_ALLOWED_HOSTS", value)
        get_settings.cache_clear()

    yield install
    monkeypatch.delenv("SIDEWIT_ALLOWED_HOSTS", raising=False)
    get_settings.cache_clear()


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("localhost", True),
        ("localhost:8000", True),
        ("LOCALHOST:3000", True),
        ("127.0.0.1:8000", True),
        ("[::1]", True),
        ("[::1]:3000", True),
        (None, False),
        ("", False),
        ("localhost:", False),
        ("localhost:evil", False),
        ("localhost.attacker.example", False),
        ("attacker.example", False),
        ("127.0.0.1.nip.io", False),
        ("[::1]x:80", False),
    ],
)
def test_default_hosts(host, allowed):
    assert host_allowed(host, LOOPBACK_HOSTS) is allowed


def test_exact_entries_need_their_port_and_star_allows_all():
    assert host_allowed("sidewit.example.com", ["sidewit.example.com"])
    assert not host_allowed("sidewit.example.com:8443", ["sidewit.example.com"])
    assert host_allowed("anything.example:1", ["*"])


def test_ports_must_be_ascii_digits():
    assert not host_allowed("localhost:\u00b2", LOOPBACK_HOSTS)


HOST_LISTS = ["allowed_hosts", "mcp_allowed_hosts"]


@pytest.mark.parametrize("setting", HOST_LISTS)
def test_setting_is_normalised(setting):
    settings = Settings(**{setting: [" Sidewit.Example.com ", "localhost:*", "*"]})
    assert getattr(settings, setting) == ["sidewit.example.com", "localhost:*", "*"]


@pytest.mark.parametrize("setting", HOST_LISTS)
@pytest.mark.parametrize(
    "bad",
    [
        [],
        [""],
        ["two words"],
        [":*"],
        ["https://sidewit.example.com"],
        ["*.example.com"],
        ["host:8000:*:*"],
        ["sidewit.example.com/api"],
    ],
)
def test_entries_that_could_never_match_are_rejected(setting, bad):
    with pytest.raises(ValidationError):
        Settings(**{setting: bad})


def test_origins_are_normalised_and_may_be_empty():
    origins = [" https://Client.Example.com ", "http://localhost:*", "http://[::1]:3000", "*"]
    assert Settings(mcp_allowed_origins=origins).mcp_allowed_origins == [
        *["https://client.example.com", "http://localhost:*", "http://[::1]:3000", "*"]
    ]
    assert Settings(mcp_allowed_origins=[]).mcp_allowed_origins == []


@pytest.mark.parametrize(
    "bad",
    [
        *["", "client.example.com", "localhost:*", "https://", "https://client.example.com/"],
        *["https://client.example.com/app", "https://*.example.com", "https://a b"],
        *["https://client.example.com:*:*", "://client.example.com", "null"],
    ],
)
def test_origins_that_could_never_match_are_rejected(bad):
    with pytest.raises(ValidationError):
        Settings(mcp_allowed_origins=[bad])


async def test_rebound_hosts_are_refused_on_rest_and_web_routes(client):
    for method, path in [
        ("GET", "/api/v1/contexts"),
        ("POST", "/api/v1/contexts"),
        ("GET", "/api/v1/generations"),
        ("POST", "/api/web/session"),
        ("GET", "/api/web/v1/contexts"),
        ("GET", "/openapi.json"),
    ]:
        res = await client.request(method, path, headers=REBIND | {"X-Sidewit-Web": "1"}, json={})
        assert res.status_code == 421, path
        assert res.json() == {
            "error": "host_not_allowed",
            "message": "This Host is not allowed. Add it to SIDEWIT_ALLOWED_HOSTS.",
            "details": {},
        }


async def test_health_and_mcp_are_not_subject_to_this_list(client):
    assert (await client.get("/api/v1/health", headers=REBIND)).status_code == 200
    # /mcp keeps SIDEWIT_MCP_ALLOWED_HOSTS (here MCP is disabled, so the route is absent).
    assert (await client.get("/mcp", headers=REBIND)).status_code == 404


async def test_listed_hosts_are_served(client, allowed_hosts):
    allowed_hosts('["sidewit.example.com"]')
    ok = await client.get("/api/v1/contexts", headers={"Host": "Sidewit.Example.com"})
    assert ok.status_code == 200
    refused = await client.get("/api/v1/contexts", headers={"Host": "localhost"})
    assert refused.status_code == 421


async def test_several_host_headers_are_refused(client):
    res = await client.get(
        "/api/v1/contexts", headers=[("Host", "localhost"), ("Host", "rebind.example")]
    )
    assert res.status_code == 421


async def test_host_is_checked_before_the_body_is_read(client):
    res = await client.post("/api/v1/contexts", headers=REBIND, content=b"x" * (2 * 1024 * 1024))
    assert res.status_code == 421
