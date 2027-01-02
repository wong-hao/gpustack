"""CAS entry behavior.

An unauthenticated browser at the console entry is handed to CAS, while the
local login fragment and a valid session still load the bundle untouched.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from gpustack.api.auth import SESSION_COOKIE_NAME
from gpustack.routes import auth as auth_mod
from gpustack.routes import ui as ui_routes
from gpustack.routes.ui import CACHE_REVALIDATE
from gpustack.schemas.principals import AuthProviderEnum
from gpustack.security import JWTManager

CONSOLE_INDEX = b"<html><head></head><body>console</body></html>"
CAS_SERVER_URL = "https://cas.example.edu.cn/cas"
SECRET = "0123456789abcdef0123456789abcdef"


def _console_app(tmp_path, monkeypatch, *, external_auth_type, cas_server_url):
    ui_dir = tmp_path / "ui"
    for name in ("css", "js", "static"):
        (ui_dir / name).mkdir(parents=True)
    (ui_dir / "index.html").write_bytes(CONSOLE_INDEX)
    monkeypatch.setattr(ui_routes, "PACKAGE_DIR", str(tmp_path))

    app = FastAPI()
    ui_routes.register(app)
    app.state.server_config = SimpleNamespace(
        external_auth_type=external_auth_type,
        cas_server_url=cas_server_url,
    )
    app.state.jwt_manager = JWTManager(secret_key=SECRET)
    return app


@pytest.fixture
def cas_console(tmp_path, monkeypatch):
    return TestClient(
        _console_app(
            tmp_path,
            monkeypatch,
            external_auth_type=AuthProviderEnum.CAS,
            cas_server_url=CAS_SERVER_URL,
        )
    )


def test_unauthenticated_entry_carries_the_cas_bootstrap(cas_console):
    response = cas_console.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "private, no-cache"
    # The bootstrap hands everything except the local login fragment to CAS.
    assert "/auth/cas/login" in response.text
    assert '"#/login"' in response.text
    # Only the exact login fragment is exempt: a mistyped "#/login232" must
    # still be handed to CAS instead of rendering the local form.
    assert 'hash === "#/login"' in response.text
    # The bundle itself still loads, and the script precedes the body so it runs
    # before the console renders: stitched in, never swapped for a redirect.
    assert response.text.index("/auth/cas/login") < response.text.index("<body>")
    assert "<body>console" in response.text


def test_bootstrap_lands_before_an_upper_cased_head_close(tmp_path, monkeypatch):
    client = TestClient(
        _console_app(
            tmp_path,
            monkeypatch,
            external_auth_type=AuthProviderEnum.CAS,
            cas_server_url=CAS_SERVER_URL,
        )
    )
    (tmp_path / "ui" / "index.html").write_bytes(
        b"<HTML><HEAD></HEAD><BODY>console</BODY></HTML>"
    )

    response = client.get("/")

    assert "/auth/cas/login" in response.text
    assert response.text.index("/auth/cas/login") < response.text.index("<BODY>")


def test_valid_session_cookie_serves_the_bundle_untouched(cas_console):
    token = cas_console.app.state.jwt_manager.create_jwt_token("admin", user_id=1)
    cas_console.cookies.set(SESSION_COOKIE_NAME, token)

    response = cas_console.get("/")

    assert response.status_code == 200
    assert response.content == CONSOLE_INDEX
    assert response.headers["cache-control"] == CACHE_REVALIDATE


def test_session_cookie_without_subject_carries_the_cas_bootstrap(cas_console):
    token = cas_console.app.state.jwt_manager.create_token({"purpose": "other"})
    cas_console.cookies.set(SESSION_COOKIE_NAME, token)

    response = cas_console.get("/")

    assert response.status_code == 200
    assert "/auth/cas/login" in response.text
    assert response.headers["cache-control"] == "private, no-cache"


def test_cas_without_server_url_serves_the_bundle_untouched(tmp_path, monkeypatch):
    client = TestClient(
        _console_app(
            tmp_path,
            monkeypatch,
            external_auth_type=AuthProviderEnum.CAS,
            cas_server_url=None,
        )
    )

    response = client.get("/")

    assert response.content == CONSOLE_INDEX


@pytest.mark.parametrize(
    "token_factory",
    [
        pytest.param(lambda: "not-a-jwt", id="malformed"),
        pytest.param(
            lambda: JWTManager(
                secret_key=SECRET, expires_delta=timedelta(seconds=-1)
            ).create_jwt_token("admin", user_id=1),
            id="expired",
        ),
    ],
)
def test_unusable_session_cookie_carries_the_cas_bootstrap(cas_console, token_factory):
    cas_console.cookies.set(SESSION_COOKIE_NAME, token_factory())

    response = cas_console.get("/")

    assert response.status_code == 200
    assert "/auth/cas/login" in response.text


@pytest.mark.parametrize(
    "external_auth_type",
    [None, AuthProviderEnum.OIDC, AuthProviderEnum.SAML],
)
def test_other_auth_modes_serve_the_bundle_untouched(
    tmp_path, monkeypatch, external_auth_type
):
    client = TestClient(
        _console_app(
            tmp_path,
            monkeypatch,
            external_auth_type=external_auth_type,
            cas_server_url=None,
        )
    )

    response = client.get("/")

    assert response.content == CONSOLE_INDEX


def _entry_client(external_auth_type, cas_server_url):
    app = FastAPI()
    app.include_router(auth_mod.cas_entry_router)
    app.state.server_config = SimpleNamespace(
        external_auth_type=external_auth_type,
        cas_server_url=cas_server_url,
    )
    return TestClient(app, follow_redirects=False)


def test_cas_entry_redirects_to_the_login_route():
    client = _entry_client(AuthProviderEnum.CAS, CAS_SERVER_URL)

    response = client.get("/cas")

    assert response.status_code == 302
    assert response.headers["location"] == "/auth/cas/login"


@pytest.mark.parametrize(
    "external_auth_type",
    [None, AuthProviderEnum.OIDC, AuthProviderEnum.SAML],
)
def test_cas_entry_falls_back_to_the_console_without_cas(external_auth_type):
    client = _entry_client(external_auth_type, None)

    response = client.get("/cas")

    assert response.status_code == 302
    assert response.headers["location"] == "/"
