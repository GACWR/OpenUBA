'''
Copyright 2019-Present The OpenUBA Platform Authors
graphql unit tests: url helpers, PostGraphile process management, and an
optional live introspection suite (runs only when GRAPHQL_TEST_URL is set)
'''

import os
import json
import urllib.request
from unittest.mock import MagicMock, patch

import pytest

from core.graphql import PostGraphileServer, get_graphql_url, get_graphiql_url


def test_graphql_urls_default(monkeypatch):
    monkeypatch.delenv("POSTGRAPHILE_HOST", raising=False)
    monkeypatch.delenv("POSTGRAPHILE_PORT", raising=False)
    assert get_graphql_url() == "http://localhost:5000/graphql"
    assert get_graphiql_url() == "http://localhost:5000/graphiql"


def test_graphql_urls_from_env(monkeypatch):
    monkeypatch.setenv("POSTGRAPHILE_HOST", "postgraphile")
    monkeypatch.setenv("POSTGRAPHILE_PORT", "5001")
    assert get_graphql_url() == "http://postgraphile:5001/graphql"
    assert get_graphiql_url() == "http://postgraphile:5001/graphiql"


def test_server_start_builds_expected_command():
    server = PostGraphileServer("postgresql://u:p@db/x", schema="public", port=5055)
    proc = MagicMock()
    proc.poll.return_value = None
    with patch("core.graphql.postgraphile.subprocess.run"), \
         patch("core.graphql.postgraphile.subprocess.Popen", return_value=proc) as popen:
        server.start()
    cmd = popen.call_args[0][0]
    assert cmd[:2] == ["npx", "postgraphile"]
    assert cmd[cmd.index("-c") + 1] == "postgresql://u:p@db/x"
    assert cmd[cmd.index("--port") + 1] == "5055"
    assert "--subscriptions" in cmd
    assert server.is_running()


def test_server_start_without_node_is_graceful():
    server = PostGraphileServer("postgresql://x")
    with patch("core.graphql.postgraphile.subprocess.run", side_effect=FileNotFoundError):
        server.start()
    assert server.process is None
    assert not server.is_running()


def test_server_stop_terminates_process():
    server = PostGraphileServer("postgresql://x")
    proc = MagicMock()
    server.process = proc
    server.stop()
    proc.terminate.assert_called_once()
    assert server.process is None


def _gql(url: str, query: str) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps({"query": query}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


live = pytest.mark.skipif(
    not os.getenv("GRAPHQL_TEST_URL"),
    reason="set GRAPHQL_TEST_URL to a running PostGraphile /graphql endpoint",
)


@live
def test_live_typename():
    assert _gql(os.environ["GRAPHQL_TEST_URL"], "{ __typename }")["data"]["__typename"] == "Query"


@live
def test_live_schema_introspection_exposes_query_type():
    data = _gql(os.environ["GRAPHQL_TEST_URL"], "{ __schema { queryType { name } types { name } } }")
    assert data["data"]["__schema"]["queryType"]["name"] == "Query"
    assert len(data["data"]["__schema"]["types"]) > 0


@live
def test_live_invalid_query_returns_errors():
    assert "errors" in _gql(os.environ["GRAPHQL_TEST_URL"], "{ doesNotExist }")
