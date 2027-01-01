"""The web UI: minting, revoking, and who is allowed to reach any of it."""

from __future__ import annotations

import json
import os
import re
import time

import pytest
import server_fixture as sf
from fastapi.testclient import TestClient

from ccreport.server import pages, tokens
from ccreport.server.factory import create_app

UI_ROUTES = ["/", "/settings", "/settings/machines", "/settings/machines/laptop-1",
             "/settings/accounts", "/settings/projects"]


@pytest.fixture(autouse=True)
def isolate_server_globals(monkeypatch):
    """Undo what create_app changes process-wide, and keep the API off the wire."""
    from ccreport import exchange

    monkeypatch.setattr(exchange, "_store", exchange._store)
    monkeypatch.setattr(exchange, "load_rates", lambda dates, prefetch=None: {})


@pytest.fixture
def app(tmp_path):
    return create_app(sf.config(tmp_path))


@pytest.fixture
def client(app):
    return TestClient(app)


def _mint(client, machine_id="laptop-1", label="Laptop"):
    return client.post("/settings/machines/mint", data={"machine_id": machine_id, "label": label})


def _token_from(page: str) -> str:
    """The token out of the rendered connect command."""
    line = next(ln for ln in page.splitlines() if "--token" in ln)
    return line.split("--token", 1)[1].split()[0].removesuffix("</pre>")


def _command_from(page: str) -> str:
    """The whole connect command, policy flags included."""
    line = next(ln for ln in page.splitlines() if "--token" in ln)
    return line.split('<pre class="command">', 1)[-1].removesuffix("</pre>").strip()


class TestStaticAssetURLs:
    def test_the_stylesheet_link_carries_the_file_mtime(self, client):
        """StaticFiles sends no Cache-Control, so the URL is what busts the cache."""
        stamp = int((pages.STATIC_DIR / "app.css").stat().st_mtime)
        assert f"/static/app.css?mtime={stamp}" in client.get("/settings/machines").text

    def test_an_edited_file_gets_a_new_url(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pages, "STATIC_DIR", tmp_path)
        (tmp_path / "app.css").write_text("body{}")
        before = pages._asset("app.css")
        os.utime(tmp_path / "app.css", (0, 0))
        assert pages._asset("app.css") != before

    def test_a_file_that_is_not_there_still_gets_a_url(self, tmp_path, monkeypatch):
        """The 404 is StaticFiles' to report; raising here would take the page down."""
        monkeypatch.setattr(pages, "STATIC_DIR", tmp_path)
        assert pages._asset("gone.css") == "/static/gone.css"


class TestScriptEmbeddedJSON:
    """The chart JSON is inlined with | safe, so it must be inert to the tokenizer."""

    def test_a_closing_tag_in_a_label_cannot_end_the_script_element(self):
        hostile = {"account": "</script><script>alert(1)</script>"}
        out = pages._json_for_script(hostile)
        assert "</" not in out
        assert json.loads(out) == hostile


class TestStaticCaching:
    def test_a_stamped_asset_is_pinned_immutable(self, client):
        resp = client.get("/static/app.css?mtime=123")
        assert resp.headers["cache-control"] == "max-age=31536000, immutable"

    def test_an_unstamped_asset_is_not_pinned(self, client):
        assert "cache-control" not in client.get("/static/app.css").headers

    def test_a_missing_asset_is_not_pinned(self, client):
        resp = client.get("/static/no-such-file.css?mtime=123")
        assert resp.status_code == 404
        assert "cache-control" not in resp.headers


class TestMachinesPage:
    def test_an_empty_server_says_so(self, client):
        body = client.get("/settings/machines").text
        assert "No machine has a token yet." in body

    def test_a_minted_machine_shows_up_as_active(self, client):
        _mint(client)
        body = client.get("/settings/machines").text
        assert "Laptop" in body
        assert "active" in body

    def test_the_page_reports_what_that_machine_has_stored(self, app, client):
        token = _token_from(_mint(client).text)
        client.post("/v1/ingest", json=sf.batch(), headers=sf.auth(token))
        assert ">1<" in client.get("/settings/machines").text.replace(" ", "").replace("\n", "")

    def test_a_machine_page_lists_its_tokens(self, client):
        _mint(client)
        body = client.get("/settings/machines/laptop-1").text
        assert "Revoke" in body
        assert "active" in body

    def test_a_health_check_alone_moves_the_token_stamp(self, app, client):
        """Which is why that column is not called a push."""
        token = _token_from(_mint(client).text)
        client.get("/v1/health", headers=sf.auth(token))
        assert app.state.db.connect().execute(
            "SELECT last_used_at FROM machine_tokens").fetchone()[0] is not None

    def test_an_id_nothing_was_minted_for_is_a_404(self, client):
        """Rendering it would draw a machine that does not exist, with 0 records."""
        assert client.get("/settings/machines/never-minted").status_code == 404

    def test_the_token_column_is_named_for_what_stamps_it(self, client):
        """Any authenticated request moves last_used_at, health checks included."""
        _mint(client)
        body = client.get("/settings/machines").text
        assert "Token last used" in body
        assert "Last push" not in body


class TestMinting:
    def test_the_token_it_shows_is_one_ingest_accepts(self, client):
        token = _token_from(_mint(client).text)
        resp = client.post("/v1/ingest", json=sf.batch(), headers=sf.auth(token))
        assert resp.status_code == 200
        assert resp.json()["machine_id"] == "laptop-1"

    def test_the_token_cannot_be_recovered_from_the_database(self, app, client):
        """Only a hash is stored, which is what makes a database copy useless."""
        token = _token_from(_mint(client).text)
        rows = app.state.db.connect().execute("SELECT * FROM machine_tokens").fetchall()
        stored = " ".join(str(value) for row in rows for value in row)
        assert token not in stored
        assert tokens.token_hash(token) in stored

    def test_the_page_shows_the_command_that_consumes_it(self, client):
        page = _mint(client).text
        token = _token_from(page)
        assert f"ccreport server connect http://testserver --token {token}" in page

    def test_the_command_matches_what_the_connect_client_will_parse(self, client):
        """Guards the shape ccreport-xx2g has to accept: URL, then --token."""
        token = _token_from(_mint(client).text)
        command = tokens.connect_command("http://testserver/", token)
        assert command.split() == [
            "ccreport", "server", "connect", "http://testserver", "--token", token,
        ]

    def test_two_mints_for_one_machine_are_two_live_tokens(self, app, client):
        first = _token_from(_mint(client).text)
        second = _token_from(_mint(client).text)
        assert first != second
        for token in (first, second):
            assert client.get("/v1/health", headers=sf.auth(token)).status_code == 200

    def test_a_label_left_blank_falls_back_to_the_machine_id(self, client):
        client.post("/settings/machines/mint", data={"machine_id": "bare-1", "label": ""})
        assert "bare-1" in client.get("/settings/machines").text


class TestMintedPolicy:
    """The push policy is typed here and goes into the command, not into the database."""

    def _mint(self, client, **fields):
        data = {"machine_id": "laptop-1", "label": "Laptop"}
        data.update(fields)
        return client.post("/settings/machines/mint", data=data)

    def test_both_mint_forms_carry_the_policy_fields(self, client):
        _mint(client)
        for route in ("/settings/machines", "/settings/machines/laptop-1"):
            body = client.get(route).text
            assert 'name="networks"' in body
            assert 'name="restricted"' in body
            assert 'name="allow"' in body
            assert 'name="exclude"' in body

    def test_a_plain_mint_carries_no_policy_flag(self, client):
        command = _command_from(self._mint(client).text)
        assert "--only-on-network" not in command
        assert "--opt-in-repos" not in command

    def test_the_networks_field_becomes_one_comma_list(self, client):
        page = self._mint(client, networks="10.0.0.0/8, 192.168.1.0/24").text
        assert "--only-on-network 10.0.0.0/8,192.168.1.0/24" in _command_from(page)

    def test_the_checkbox_with_names_opts_those_projects_in(self, client):
        page = self._mint(client, restricted="1", allow="ccreport, intranet").text
        assert "--opt-in-repos ccreport,intranet" in _command_from(page)

    def test_the_checkbox_with_no_names_restricts_and_identifies_nothing(self, client):
        """The bare flag, which is what the CLI reads as restricted with an empty list."""
        command = _command_from(self._mint(client, restricted="1").text)
        assert command.endswith("--opt-in-repos")

    def test_names_without_the_checkbox_send_nothing(self, client):
        """Unchecked is an open machine, whatever is left in the names field."""
        assert "--opt-in-repos" not in _command_from(self._mint(client, allow="ccreport").text)

    def test_the_exclude_field_needs_no_checkbox(self, client):
        command = _command_from(self._mint(client, exclude="intranet, lonn").text)
        assert "--exclude-repos intranet,lonn" in command
        assert "--opt-in-repos" not in command

    def test_both_lists_reach_one_command(self, client):
        page = self._mint(client, restricted="1", allow="ccreport", exclude="intranet").text
        command = _command_from(page)
        assert "--exclude-repos intranet" in command
        assert command.endswith("--opt-in-repos ccreport")

    def test_a_refused_mint_echoes_the_exclusions_too(self, client):
        resp = self._mint(client, networks="nope", exclude="intranet")
        assert resp.status_code == 400
        assert 'value="intranet"' in resp.text

    def test_a_typo_in_a_cidr_refuses_to_mint(self, app, client):
        resp = self._mint(client, networks="10.0.0.0/8, not-a-network")
        assert resp.status_code == 400
        assert "not-a-network is not a network." in resp.text
        assert app.state.db.connect().execute(
            "SELECT COUNT(*) FROM machine_tokens").fetchone()[0] == 0

    def test_a_blank_machine_id_refuses_to_mint(self, app, client):
        resp = self._mint(client, machine_id="   ")
        assert resp.status_code == 400
        assert "A machine id is required." in resp.text
        assert app.state.db.connect().execute(
            "SELECT COUNT(*) FROM machine_tokens").fetchone()[0] == 0

    def test_a_refused_mint_echoes_what_was_typed(self, client):
        """A policy that took a minute to type is not retyped over one bad CIDR."""
        resp = self._mint(client, networks="10.0.0.0/8, nope", restricted="1", allow="ccreport")
        assert resp.status_code == 400
        assert 'value="10.0.0.0/8, nope"' in resp.text
        assert 'value="ccreport"' in resp.text
        assert "checked" in resp.text

    def test_the_minted_command_is_one_the_client_parses(self, client):
        page = self._mint(client, networks="10.0.0.0/8", restricted="1", allow="ccreport").text
        args = _command_from(page).split()
        assert args[:4] == ["ccreport", "server", "connect", "http://testserver"]
        assert args[-4:-2] == ["--only-on-network", "10.0.0.0/8"]
        assert args[-2:] == ["--opt-in-repos", "ccreport"]


class TestMintedPage:
    def test_the_form_says_where_the_policy_lives(self, client):
        """It is the machine's file, so the page has to point at where to edit it."""
        _mint(client)
        for route in ("/settings/machines", "/settings/machines/laptop-1"):
            body = client.get(route).text
            assert "push.toml" in body
            assert "ccreport server allow" in body

    def test_the_form_says_which_fields_allow_and_deny_reach(self, client):
        """They write the allow list alone; networks and restricted need connect."""
        assert "need connect run again" in client.get("/settings/machines").text

    def test_the_command_has_a_copy_control(self, client):
        page = _mint(client).text
        assert 'class="command-box"' in page
        assert 'class="ghost copy"' in page
        assert "/static/copy.js" in page


class TestConnectCommand:
    def test_a_shell_character_in_a_name_is_quoted(self):
        """The command is pasted into a shell, which would otherwise read it."""
        command = tokens.connect_command(
            "http://x/", "t", restricted=True, allow="a;rm -rf b",
        )
        assert command.endswith("--opt-in-repos 'a;rm,-rf,b'")

    def test_the_bare_flag_goes_last(self):
        """It takes an optional value, so anything after it would be read as that value."""
        command = tokens.connect_command(
            "http://x/", "t", networks="10.0.0.0/8", restricted=True,
        )
        assert command.endswith("--opt-in-repos")

    def test_an_exclusion_reaches_the_command_without_the_checkbox(self):
        """Redacting one project on an open server is what the checkbox misses."""
        command = tokens.connect_command("http://x/", "t", exclude="intranet, lonn")
        assert command.endswith("--exclude-repos intranet,lonn")
        assert "--opt-in-repos" not in command

    def test_the_bare_opt_in_flag_still_goes_last_beside_one(self):
        command = tokens.connect_command(
            "http://x/", "t", restricted=True, exclude="intranet",
        )
        assert command.endswith("--exclude-repos intranet --opt-in-repos")

    def test_an_empty_exclusion_adds_no_flag(self):
        assert "--exclude-repos" not in tokens.connect_command("http://x/", "t", exclude="  ")

    def test_csv_list_takes_commas_or_spaces(self):
        assert tokens.csv_list(" a, b  c,,d ") == "a,b,c,d"
        assert tokens.csv_list("  ") == ""


class TestRevoking:
    def test_revoking_stops_the_next_push(self, client):
        token = _token_from(_mint(client).text)
        assert client.post("/v1/ingest", json=sf.batch(), headers=sf.auth(token)).status_code == 200
        client.post(f"/tokens/{tokens.token_hash(token)}/revoke")
        assert client.post("/v1/ingest", json=sf.batch(mtime_ns=2), headers=sf.auth(token)
                           ).status_code == 401

    def test_a_revoked_token_reads_as_revoked_on_the_page(self, client):
        token = _token_from(_mint(client).text)
        client.post(f"/tokens/{tokens.token_hash(token)}/revoke")
        assert "revoked" in client.get("/settings/machines/laptop-1").text

    def test_revoking_one_token_leaves_the_other_working(self, client):
        first = _token_from(_mint(client).text)
        second = _token_from(_mint(client).text)
        client.post(f"/tokens/{tokens.token_hash(first)}/revoke")
        assert client.get("/v1/health", headers=sf.auth(first)).status_code == 401
        assert client.get("/v1/health", headers=sf.auth(second)).status_code == 200

    def test_revoking_twice_keeps_the_first_revocation_time(self, app, client):
        from ccreport.server import db

        token = _token_from(_mint(client).text)
        digest = tokens.token_hash(token)
        conn = app.state.db.connect()
        assert db.revoke_token(conn, digest, 100.0)
        assert not db.revoke_token(conn, digest, 200.0)
        assert conn.execute(
            "SELECT revoked_at FROM machine_tokens WHERE token_hash = ?", (digest,),
        ).fetchone()[0] == 100.0


class TestAccessControl:
    @pytest.fixture
    def gated(self, tmp_path):
        """A server whose allowlist admits nobody the TestClient can be."""
        return create_app(sf.config(tmp_path, networks=sf.ELSEWHERE))

    @pytest.mark.parametrize("route", UI_ROUTES)
    def test_a_disallowed_address_gets_403_on_every_ui_route(self, gated, route):
        assert TestClient(gated).get(route).status_code == 403

    def test_it_cannot_mint_either(self, gated):
        resp = TestClient(gated).post(
            "/settings/machines/mint", data={"machine_id": "x", "label": "x"},
        )
        assert resp.status_code == 403

    def test_it_cannot_revoke_either(self, gated):
        assert TestClient(gated).post("/tokens/abc/revoke").status_code == 403

    def test_it_cannot_read_the_assets_either(self, gated):
        """A mount takes no dependencies, so the files have the check themselves."""
        assert TestClient(gated).get("/static/app.css").status_code == 403

    def test_an_allowed_address_still_gets_the_asset(self, client):
        resp = client.get("/static/app.css")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/css")
        assert ".danger-zone" in resp.text

    def test_ingest_still_works_from_a_disallowed_address(self, gated):
        """A machine pushes from a hotel; its token is what admits it."""
        client = TestClient(gated)
        token = sf.mint_for(gated)
        assert client.post("/v1/ingest", json=sf.batch(), headers=sf.auth(token)).status_code == 200

    def test_health_works_from_a_disallowed_address_too(self, gated):
        """`ccreport server connect` runs on the machine, not on the network."""
        client = TestClient(gated)
        token = sf.mint_for(gated)
        assert client.get("/v1/health", headers=sf.auth(token)).status_code == 200


class TestAccountsPage:
    """Where the login email gets a name the server draws instead."""

    def _push(self, client, **over):
        """One record stamped now, so the dashboard's default range covers it."""
        token = _token_from(_mint(client).text)
        over.setdefault("ts", time.time())
        return client.post(
            "/v1/ingest", json=sf.batch([sf.record(**over)]), headers=sf.auth(token),
        )

    def test_an_empty_server_says_so(self, client):
        assert "No machine has pushed a record yet." in client.get("/settings/accounts").text

    def test_it_lists_the_account_with_its_label_records_and_cost(self, client):
        self._push(client)
        body = client.get("/settings/accounts").text
        assert "me@example.net" in body
        assert "acct-1" in body
        assert 'name="alias"' in body

    def test_the_nav_reaches_it(self, client):
        assert 'href="/settings/accounts"' in client.get("/settings/machines").text

    def test_setting_an_alias_renames_the_account_on_the_dashboard(self, client):
        self._push(client)
        resp = client.post("/settings/accounts/acct-1/alias", data={"alias": "personal"})
        assert resp.status_code == 200
        body = client.get("/").text
        assert "personal" in body
        assert "me@example.net" not in body

    def test_the_field_comes_back_holding_what_was_set(self, client):
        self._push(client)
        client.post("/settings/accounts/acct-1/alias", data={"alias": "personal"})
        assert 'value="personal"' in client.get("/settings/accounts").text

    def test_clearing_it_puts_the_label_back(self, client):
        self._push(client)
        client.post("/settings/accounts/acct-1/alias", data={"alias": "personal"})
        client.post("/settings/accounts/acct-1/alias", data={"alias": "  "})
        assert "me@example.net" in client.get("/").text
        assert client.app.state.db.connect().execute(
            "SELECT COUNT(*) FROM account_aliases").fetchone()[0] == 0

    def test_the_merged_report_reads_the_same_name(self, client):
        self._push(client)
        client.post("/settings/accounts/acct-1/alias", data={"alias": "personal"})
        assert client.get("/v1/report/account").json()["accounts"] == ["personal"]

    def test_a_disallowed_address_cannot_read_or_set_one(self, tmp_path):
        gated = TestClient(create_app(sf.config(tmp_path, networks=sf.ELSEWHERE)))
        assert gated.get("/settings/accounts").status_code == 403
        assert gated.post("/settings/accounts/acct-1/alias", data={"alias": "x"}).status_code == 403


class TestTiersPage:
    """Where the plan behind an account's spend gets typed in."""

    TOML = (
        "[[tier]]\n"
        "at = 2026-02-03T21:03:33Z\n"
        'account = "me@example.net"\n'
        'organization_rate_limit_tier = "default_claude_max_5x"\n'
    )

    def _push(self, client, **over):
        token = _token_from(_mint(client).text)
        over.setdefault("ts", time.time())
        return client.post(
            "/v1/ingest", json=sf.batch([sf.record(**over)]), headers=sf.auth(token),
        )

    def _stored(self, client):
        return client.app.state.db.connect().execute(
            "SELECT account_uuid, from_ts, organization_rate_limit_tier FROM account_tiers"
        ).fetchall()

    def test_an_account_that_never_pushed_is_a_404(self, client):
        """Rendering it would draw an editor for spend that is not here."""
        assert client.get("/settings/accounts/nobody/tiers").status_code == 404
        assert client.post(
            "/settings/accounts/nobody/tiers", data={"timeline": ""},
        ).status_code == 404

    def test_the_accounts_page_links_to_it(self, client):
        self._push(client)
        assert "/settings/accounts/acct-1/tiers" in client.get("/settings/accounts").text

    @pytest.mark.parametrize(("timeline", "label"), [
        ("", "Declare"),
        (
            (
                '[[tier]]\nat = 2026-01-01\naccount = "acct-1"\nseat_tier = "team_tier_1"\n'
                '[[tier]]\nat = 2026-02-01\naccount = "acct-1"\n'
            ),
            "Ended",
        ),
        # Declared, but nothing has taken effect yet.
        ('[[tier]]\nat = 2999-01-01\naccount = "acct-1"\n', "Declare"),
    ])
    def test_the_accounts_page_tells_an_ended_plan_from_an_undeclared_one(
        self, client, timeline, label,
    ):
        self._push(client)
        client.post("/settings/accounts/acct-1/tiers", data={"timeline": timeline})
        body = client.get("/settings/accounts").text
        assert f'/settings/accounts/acct-1/tiers">{label}</a>' in body

    def test_saving_stores_the_entries_under_this_account(self, client):
        self._push(client)
        resp = client.post(
            "/settings/accounts/acct-1/tiers", data={"timeline": self.TOML},
        )
        assert resp.status_code == 200
        assert "Saved 1 plan change." in resp.text
        assert self._stored(client) == [
            ("acct-1", 1770152613.0, "default_claude_max_5x"),
        ]

    def test_the_box_comes_back_holding_what_was_saved(self, client):
        self._push(client)
        client.post("/settings/accounts/acct-1/tiers", data={"timeline": self.TOML})
        body = client.get("/settings/accounts/acct-1/tiers").text
        assert "2026-02-03T21:03:33Z" in body
        assert "default_claude_max_5x" in body

    def test_the_uuid_names_the_account_too(self, client):
        self._push(client)
        resp = client.post("/settings/accounts/acct-1/tiers", data={"timeline": (
            '[[tier]]\nat = 2026-02-03T21:03:33Z\naccount = "acct-1"\n'
            'seat_tier = "team_tier_1"\n'
        )})
        assert "Saved 1 plan change." in resp.text

    def test_an_alias_names_the_account_too(self, client):
        """It is what the person sees on the dashboard, so it is what they type."""
        self._push(client)
        client.post("/settings/accounts/acct-1/alias", data={"alias": "personal"})
        resp = client.post("/settings/accounts/acct-1/tiers", data={"timeline": (
            '[[tier]]\nat = 2026-02-03T21:03:33Z\naccount = "personal"\n'
            'seat_tier = "team_tier_1"\n'
        )})
        assert "Saved 1 plan change." in resp.text

    def test_an_entry_for_another_account_is_passed_over_and_named(self, client):
        """One file covers a person's accounts and is pasted into each page."""
        self._push(client)
        resp = client.post("/settings/accounts/acct-1/tiers", data={"timeline": (
            self.TOML + '\n[[tier]]\nat = 2026-05-01T00:00:00Z\naccount = "me@work.example"\n'
        )})
        assert "Saved 1 plan change." in resp.text
        assert "me@work.example" in resp.text
        assert len(self._stored(client)) == 1

    def test_saving_replaces_the_whole_history(self, client):
        self._push(client)
        client.post("/settings/accounts/acct-1/tiers", data={"timeline": self.TOML})
        client.post("/settings/accounts/acct-1/tiers", data={"timeline": (
            '[[tier]]\nat = 2026-06-01T00:00:00Z\naccount = "me@example.net"\n'
            'organization_rate_limit_tier = "default_claude_max_20x"\n'
        )})
        assert [row[2] for row in self._stored(client)] == ["default_claude_max_20x"]

    def test_an_empty_box_clears_it(self, client):
        self._push(client)
        client.post("/settings/accounts/acct-1/tiers", data={"timeline": self.TOML})
        client.post("/settings/accounts/acct-1/tiers", data={"timeline": ""})
        assert self._stored(client) == []

    def test_a_document_that_will_not_parse_is_refused_whole(self, client):
        """Storing what it did read would be neither the old nor the new."""
        self._push(client)
        client.post("/settings/accounts/acct-1/tiers", data={"timeline": self.TOML})
        resp = client.post("/settings/accounts/acct-1/tiers", data={"timeline": (
            self.TOML + '\n[[tier]]\naccount = "me@example.net"\n'
        )})
        assert resp.status_code == 422
        assert "missing &#39;at&#39;" in resp.text
        assert "nothing was saved" in resp.text
        assert len(self._stored(client)) == 1

    def test_a_refused_document_comes_back_as_it_was_typed(self, client):
        """Re-reading the stored rows would return the text being replaced."""
        self._push(client)
        resp = client.post("/settings/accounts/acct-1/tiers", data={"timeline": (
            '[[tier]]\naccount = "typed-by-hand"\n'
        )})
        assert "typed-by-hand" in resp.text

    def test_the_plan_shows_on_the_accounts_page(self, client):
        self._push(client)
        client.post("/settings/accounts/acct-1/tiers", data={"timeline": self.TOML})
        assert "default_claude_max_5x" in client.get("/settings/accounts").text

    def test_a_disallowed_address_cannot_read_or_set_one(self, tmp_path):
        gated = TestClient(create_app(sf.config(tmp_path, networks=sf.ELSEWHERE)))
        assert gated.get("/settings/accounts/acct-1/tiers").status_code == 403
        assert gated.post(
            "/settings/accounts/acct-1/tiers", data={"timeline": ""},
        ).status_code == 403


class TestProjectsPage:
    """Where one repo checked out under two names becomes one project."""

    def _push(self, client, machine_id, project, **over):
        """One record from *machine_id* under *project*, stamped now.

        Distinct mid and dk per machine: the read-time dedup collapses two
        copies of one call, and these are two calls that happen to share a repo.
        """
        token = _token_from(_mint(client, machine_id=machine_id, label=machine_id).text)
        over.setdefault("ts", time.time())
        rec = sf.record(
            project=project, mid=f"msg-{machine_id}", dk=f"msg-{machine_id}:req", **over,
        )
        return client.post(
            "/v1/ingest", json=sf.batch([rec], path=f"/p/{machine_id}.jsonl"),
            headers=sf.auth(token),
        )

    def _both(self, client):
        self._push(client, "host2", "project1")
        self._push(client, "host1", "project2")

    def test_an_empty_server_says_so(self, client):
        assert "No machine has pushed a named project yet." in client.get("/settings/projects").text

    def test_it_lists_each_machines_project_with_a_field(self, client):
        self._both(client)
        body = client.get("/settings/projects").text
        assert "project1" in body
        assert "project2" in body
        assert 'name="alias"' in body

    def test_the_nav_reaches_it(self, client):
        assert 'href="/settings/projects"' in client.get("/settings/machines").text

    def test_each_row_links_to_that_projects_page(self, client):
        self._both(client)
        body = client.get("/settings/projects").text
        assert 'href="/project/project1"' in body
        assert 'href="/project/project2"' in body

    def test_an_aliased_row_links_by_the_name_the_page_draws(self, client):
        """The catch-all matches the displayed name; the pushed one 404s."""
        self._both(client)
        self._rename(client, "host2", "project1", "shared")
        body = client.get("/settings/projects").text
        assert 'href="/project/shared"' in body
        assert 'href="/project/project1"' not in body

    def test_the_link_reaches_a_page_with_that_projects_rows(self, client):
        self._both(client)
        self._rename(client, "host2", "project1", "shared")
        resp = client.get("/project/shared")
        assert resp.status_code == 200
        assert "shared" in resp.text

    def test_a_slashed_name_produces_a_link_that_resolves(self, client):
        """The filter leaves the slash alone and the route takes a path, so it works."""
        self._push(client, "host2", "org/repo")
        assert 'href="/project/org/repo"' in client.get("/settings/projects").text
        resp = client.get("/project/org/repo")
        assert resp.status_code == 200
        assert "org/repo" in resp.text

    def test_the_cell_still_shows_the_pushed_name(self, client):
        """The column is headed "Pushed as"; the link is where it goes, not what it is."""
        self._both(client)
        self._rename(client, "host2", "project1", "shared")
        assert ">project1</a>" in client.get("/settings/projects").text

    def test_one_name_on_both_rows_draws_one_project(self, client):
        self._both(client)
        self._rename(client, "host2", "project1", "shared")
        self._rename(client, "host1", "project2", "shared")
        body = client.get("/?by=project").text
        assert "shared" in body
        assert "project1" not in body
        assert "project2" not in body

    def _rename(self, client, machine_id, project, alias):
        return client.post("/settings/projects/alias", data={
            "machine_id": machine_id, "project": project, "alias": alias,
        })

    def _shown(self, client, q):
        body = client.get("/settings/projects", params={"q": q}).text
        rows = re.findall(r"<tr (hidden)?>.*?/project/[^>]*>([^<]+)</a>", body, re.DOTALL)
        return {name for hidden, name in rows if not hidden}

    def test_the_filter_matches_project_name_and_machine(self, client):
        self._both(client)
        self._rename(client, "host2", "project1", "Shared")
        assert self._shown(client, "") == {"project1", "project2"}
        assert self._shown(client, "PROJECT2") == {"project2"}
        assert self._shown(client, "shared") == {"project1"}
        assert self._shown(client, "host1") == {"project2"}
        assert self._shown(client, "nothing") == set()
        assert "1 of 2" in client.get("/settings/projects?q=host1").text

    def test_a_save_comes_back_to_the_filter(self, client):
        self._both(client)
        resp = client.post("/settings/projects/alias", follow_redirects=False, data={
            "machine_id": "host2", "project": "project1", "alias": "x", "q": "a&b/c"})
        assert resp.headers["location"] == "/settings/projects?q=a%26b/c"
        assert 'name="q" value="pro"' in client.get("/settings/projects?q=pro").text

    def test_the_field_comes_back_holding_what_was_set(self, client):
        self._both(client)
        self._rename(client, "host2", "project1", "shared")
        assert 'value="shared"' in client.get("/settings/projects").text

    def test_naming_one_side_leaves_the_other_alone(self, client):
        """The key is the pair, so two machines using one name stay separable."""
        self._both(client)
        self._rename(client, "host2", "project1", "shared")
        body = client.get("/?by=project").text
        assert "shared" in body
        assert "project2" in body

    def test_clearing_it_puts_the_pushed_name_back(self, client):
        self._both(client)
        self._rename(client, "host2", "project1", "shared")
        self._rename(client, "host2", "project1", "  ")
        assert "project1" in client.get("/?by=project").text
        assert client.app.state.db.connect().execute(
            "SELECT COUNT(*) FROM project_aliases").fetchone()[0] == 0

    def test_a_pair_nobody_pushed_is_a_404(self, client):
        self._both(client)
        assert self._rename(client, "host2", "project2", "shared").status_code == 404

    def test_the_merged_report_folds_both_machines_into_the_name(self, client):
        self._both(client)
        self._rename(client, "host2", "project1", "shared")
        self._rename(client, "host1", "project2", "shared")
        payload = client.get("/v1/report/project").json()
        assert [row["key"] for row in payload["rows"]] == ["shared"]
        assert payload["machines"] == ["host1", "host2"]

    def test_the_name_selects_both_machines_rows_as_a_filter(self, client):
        self._both(client)
        self._rename(client, "host2", "project1", "shared")
        self._rename(client, "host1", "project2", "shared")
        payload = client.get("/v1/report/project", params={"project": "shared"}).json()
        assert [row["key"] for row in payload["rows"]] == ["shared"]
        assert payload["machines"] == ["host1", "host2"]

    def test_the_detail_page_is_about_both_machines(self, client):
        self._both(client)
        self._rename(client, "host2", "project1", "shared")
        self._rename(client, "host1", "project2", "shared")
        body = client.get("/project/shared").text
        assert "host2" in body
        assert "host1" in body

    def test_a_disallowed_address_cannot_read_or_set_one(self, tmp_path):
        gated = TestClient(create_app(sf.config(tmp_path, networks=sf.ELSEWHERE)))
        assert gated.get("/settings/projects").status_code == 403
        assert gated.post("/settings/projects/alias", data={
            "machine_id": "host2", "project": "project1", "alias": "x"}).status_code == 403


class TestRenamingAMachine:
    """The name a machine was minted under is not the one it keeps."""

    def _push(self, client, **over):
        """One record stamped now, so the dashboard's default range covers it."""
        token = _token_from(_mint(client).text)
        over.setdefault("ts", time.time())
        return client.post(
            "/v1/ingest", json=sf.batch([sf.record(**over)]), headers=sf.auth(token),
        )

    def test_the_table_offers_a_field_per_machine(self, client):
        _mint(client)
        body = client.get("/settings/machines").text
        assert 'action="/settings/machines/laptop-1/label"' in body
        assert 'value="Laptop"' in body

    def test_a_rename_redraws_the_dashboard_without_a_push(self, client):
        self._push(client)
        resp = client.post("/settings/machines/laptop-1/label", data={"label": "workstation"})
        assert resp.status_code == 200
        body = client.get("/?by=machine").text
        assert "workstation" in body
        assert "Laptop" not in body

    def test_clearing_it_puts_the_id_back(self, client):
        _mint(client)
        client.post("/settings/machines/laptop-1/label", data={"label": "  "})
        assert "laptop-1" in client.get("/settings/machines").text

    def test_the_merged_report_reads_the_same_name(self, client):
        self._push(client)
        client.post("/settings/machines/laptop-1/label", data={"label": "workstation"})
        assert client.get("/v1/report/day").json()["machines"] == ["workstation"]

    def test_a_machine_that_was_never_minted_is_a_404(self, client):
        assert client.post(
            "/settings/machines/ghost/label", data={"label": "x"}).status_code == 404

    def test_a_disallowed_address_cannot_set_one(self, tmp_path):
        gated = TestClient(create_app(sf.config(tmp_path, networks=sf.ELSEWHERE)))
        assert gated.post(
            "/settings/machines/laptop-1/label", data={"label": "x"}).status_code == 403


class TestDeletingATokenAndAMachine:
    """Revoking is for a machine still out there; deleting is for a mistake."""

    def _push(self, client, token, **over):
        return client.post(
            "/v1/ingest", json=sf.batch(**over), headers=sf.auth(token),
        )

    def test_the_token_table_offers_a_delete(self, client):
        _mint(client)
        assert "Delete" in client.get("/settings/machines/laptop-1").text

    def test_deleting_a_token_removes_its_row(self, app, client):
        token = _token_from(_mint(client).text)
        client.post(f"/tokens/{tokens.token_hash(token)}/delete")
        assert app.state.db.connect().execute(
            "SELECT COUNT(*) FROM machine_tokens").fetchone()[0] == 0

    def test_a_deleted_token_stops_the_next_push(self, client):
        token = _token_from(_mint(client).text)
        assert self._push(client, token).status_code == 200
        client.post(f"/tokens/{tokens.token_hash(token)}/delete")
        assert self._push(client, token, mtime_ns=2).status_code == 401

    def test_deleting_one_token_leaves_the_other_working(self, client):
        first = _token_from(_mint(client).text)
        second = _token_from(_mint(client).text)
        client.post(f"/tokens/{tokens.token_hash(first)}/delete")
        assert client.get("/v1/health", headers=sf.auth(first)).status_code == 401
        assert client.get("/v1/health", headers=sf.auth(second)).status_code == 200

    def test_revoke_still_only_stamps_the_row(self, app, client):
        token = _token_from(_mint(client).text)
        client.post(f"/tokens/{tokens.token_hash(token)}/revoke")
        assert app.state.db.connect().execute(
            "SELECT revoked_at FROM machine_tokens").fetchone()[0] is not None

    def test_the_page_asks_for_the_id_before_it_deletes_the_machine(self, client):
        _mint(client)
        body = client.get("/settings/machines/laptop-1").text
        assert 'action="/settings/machines/laptop-1/delete"' in body
        assert 'name="confirm"' in body

    def test_the_typed_id_takes_the_machine_and_everything_under_it(self, app, client):
        token = _token_from(_mint(client).text)
        self._push(client, token)
        resp = client.post("/settings/machines/laptop-1/delete", data={"confirm": "laptop-1"})
        assert resp.status_code == 200
        assert "Deleted laptop-1 and its 1 records." in resp.text
        conn = app.state.db.connect()
        for table in ("machines", "machine_tokens", "ingest_files", "server_records"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table

    def test_the_deleted_machine_is_a_404(self, client):
        _mint(client)
        client.post("/settings/machines/laptop-1/delete", data={"confirm": "laptop-1"})
        assert client.get("/settings/machines/laptop-1").status_code == 404

    @pytest.mark.parametrize("confirm", ["", "laptop", " laptop-1x"])
    def test_a_confirmation_that_does_not_match_deletes_nothing(self, app, client, confirm):
        token = _token_from(_mint(client).text)
        self._push(client, token)
        resp = client.post("/settings/machines/laptop-1/delete", data={"confirm": confirm})
        assert resp.status_code == 400
        assert "Nothing was deleted." in resp.text
        assert app.state.db.connect().execute(
            "SELECT COUNT(*) FROM server_records").fetchone()[0] == 1

    def test_a_padded_id_still_matches(self, client):
        """The field is typed by hand and a browser is happy to trail a space."""
        _mint(client)
        resp = client.post("/settings/machines/laptop-1/delete", data={"confirm": " laptop-1 "})
        assert "Deleted laptop-1" in resp.text

    def test_deleting_a_machine_that_never_existed_is_a_404(self, client):
        assert client.post(
            "/settings/machines/never-minted/delete", data={"confirm": "never-minted"},
        ).status_code == 404

    def test_the_dashboard_drops_its_spend(self, app, client):
        """cached_build keys on content_stamp, which the cascade has to move."""
        from ccreport.server import dashboard

        token = _token_from(_mint(client).text)
        self._push(client, token, records=[sf.record(ts=time.time())])
        assert dashboard.cached_build(app.state.db, 30).total_cost > 0
        client.post("/settings/machines/laptop-1/delete", data={"confirm": "laptop-1"})
        assert dashboard.cached_build(app.state.db, 30).total_cost == 0

    def test_neither_delete_is_reachable_from_outside(self, tmp_path):
        gated = TestClient(create_app(sf.config(tmp_path, networks=sf.ELSEWHERE)))
        assert gated.post("/tokens/abc/delete").status_code == 403
        assert gated.post("/settings/machines/x/delete", data={"confirm": "x"}).status_code == 403


class TestSettingsOverviewCache:
    """Both tables dedup the whole record table to sum a cost. Once per push."""

    @pytest.fixture(autouse=True)
    def empty_caches(self):
        pages._ACCOUNTS_CACHE.clear()
        pages._PROJECTS_CACHE.clear()
        yield
        pages._ACCOUNTS_CACHE.clear()
        pages._PROJECTS_CACHE.clear()

    def _push(self, client, **over):
        token = _token_from(_mint(client).text)
        over.setdefault("ts", time.time())
        return client.post(
            "/v1/ingest", json=sf.batch([sf.record(**over)], path=over.pop("path", "/p/a.jsonl")),
            headers=sf.auth(token),
        )

    @pytest.mark.parametrize("route", ["/settings/accounts", "/settings/projects"])
    def test_a_second_load_builds_nothing(self, client, route, monkeypatch):
        self._push(client)
        client.get(route)
        monkeypatch.setattr(
            pages.reports, "account_overview", _refuse, raising=True,
        )
        monkeypatch.setattr(
            pages.reports, "project_overview", _refuse, raising=True,
        )
        assert client.get(route).status_code == 200

    @pytest.mark.parametrize("route", ["/settings/accounts", "/settings/projects"])
    def test_a_push_invalidates_it(self, client, route):
        self._push(client, project="projA")
        first = client.get(route).text
        self._push(client, mid="m2", dk="d2", project="projB", path="/p/b.jsonl")
        assert client.get(route).text != first

    def test_an_alias_invalidates_the_accounts_table(self, client):
        self._push(client)
        client.get("/settings/accounts")
        client.post("/settings/accounts/acct-1/alias", data={"alias": "personal"})
        assert 'value="personal"' in client.get("/settings/accounts").text

    def test_a_project_alias_invalidates_the_projects_table(self, client):
        self._push(client, project="projA")
        client.get("/settings/projects")
        client.post("/settings/projects/alias",
                    data={"machine_id": "laptop-1", "project": "projA", "alias": "renamed"})
        assert 'value="renamed"' in client.get("/settings/projects").text

    def test_two_databases_do_not_share_an_entry(self, client, tmp_path):
        """Two empty ones stamp identically, so the path has to be in the key."""
        self._push(client)
        assert "me@example.net" in client.get("/settings/accounts").text
        other = TestClient(create_app(sf.config(tmp_path / "other")))
        assert "me@example.net" not in other.get("/settings/accounts").text

    def test_the_tiers_page_reads_the_cached_table(self, client, monkeypatch):
        """Its 404 check is the same query the accounts table already paid for."""
        self._push(client)
        client.get("/settings/accounts")
        monkeypatch.setattr(pages.reports, "account_overview", _refuse, raising=True)
        assert client.get("/settings/accounts/acct-1/tiers").status_code == 200


def _refuse(*_args, **_kwargs):
    raise AssertionError("the cached table should have been used")


class TestPreferences:
    """The one thing a browser tells this server about itself."""

    def _redacted(self, client):
        """One named project and one stripped record, pushed by one machine."""
        token = sf.mint_for(client.app)
        records = [
            sf.record(mid="named", dk="named:r"),
            sf.record(mid="hidden", dk="hidden:r", project=None, cwd=None, repo=None, sid=None),
        ]
        client.post("/v1/ingest", json=sf.batch(records), headers=sf.auth(token))

    def test_the_page_opens_with_the_box_unticked(self, client):
        page = client.get("/settings").text
        assert 'name="hide_redacted"' in page
        assert "checked" not in page

    def test_saving_sets_the_cookie_and_redirects_back(self, client):
        response = client.post(
            "/settings", data={"hide_redacted": "1"}, follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/settings?saved=1"
        assert client.cookies[pages.HIDE_REDACTED_COOKIE] == "1"

    def test_the_saved_box_is_ticked_when_the_page_comes_back(self, client):
        client.post("/settings", data={"hide_redacted": "1"})
        assert "checked" in client.get("/settings").text

    def test_an_unticked_box_clears_what_was_stored(self, client):
        """An unticked checkbox is absent from the form, not false."""
        client.post("/settings", data={"hide_redacted": "1"})
        client.post("/settings", data={})
        assert pages.HIDE_REDACTED_COOKIE not in client.cookies
        assert "checked" not in client.get("/settings").text

    def test_the_dashboard_drops_the_bucket_for_a_browser_that_asked(self, client):
        self._redacted(client)
        assert "aggregated" in client.get("/?by=project").text
        client.post("/settings", data={"hide_redacted": "1"})
        assert "aggregated" not in client.get("/?by=project").text

    def test_a_detail_page_drops_it_too(self, client):
        self._redacted(client)
        client.post("/settings", data={"hide_redacted": "1"})
        assert "aggregated" not in client.get("/account/me@example.net").text

    def test_the_settings_lists_count_it_either_way(self, client):
        """The row that names an account is how the bucket is named at all."""
        self._redacted(client)
        client.post("/settings", data={"hide_redacted": "1"})
        page = client.get("/settings/accounts").text
        assert "me@example.net" in page
        assert 'data-int="2"' in page


class TestRetiringAMachine:
    def test_it_revokes_every_active_token_and_keeps_the_records(self, app, client):
        token = _token_from(_mint(client).text)
        _mint(client)
        client.post("/v1/ingest", json=sf.batch(), headers=sf.auth(token))
        resp = client.post("/settings/machines/laptop-1/retire", follow_redirects=False)
        assert (resp.status_code, resp.headers["location"]) == (303, "/settings/machines/laptop-1")
        conn = app.state.db.connect()
        revoked = [row[0] for row in conn.execute("SELECT revoked_at FROM machine_tokens")]
        assert len(revoked) == 2
        assert all(revoked)
        assert conn.execute("SELECT COUNT(*) FROM server_records").fetchone()[0] == 1
        assert client.post("/v1/ingest", json=sf.batch(), headers=sf.auth(token)).status_code == 401
        client.post("/settings/machines/laptop-1/retire")
        assert revoked == [row[0] for row in conn.execute("SELECT revoked_at FROM machine_tokens")]

    def test_the_section_says_when_there_is_nothing_to_revoke(self, client):
        _mint(client)
        assert "Stop it pushing" in client.get("/settings/machines/laptop-1").text
        client.post("/settings/machines/laptop-1/retire")
        body = client.get("/settings/machines/laptop-1").text
        assert "Stop it pushing" not in body
        assert "It has no active token" in body

    def test_an_unknown_machine_is_a_404_and_an_outsider_a_403(self, client, tmp_path):
        assert client.post("/settings/machines/ghost/retire").status_code == 404
        gated = TestClient(create_app(sf.config(tmp_path / "other", networks=sf.ELSEWHERE)))
        assert gated.post("/settings/machines/ghost/retire").status_code == 403


class TestSettingsTabs:
    @pytest.mark.parametrize(("path", "tab"), [
        ("/settings", "Preferences"), ("/settings/machines", "Machines"),
        ("/settings/machines/laptop-1", "Machines"), ("/settings/accounts", "Accounts"),
        ("/settings/projects", "Projects"),
    ])
    def test_each_page_marks_its_own(self, client, path, tab):
        _mint(client)
        body = client.get(path).text
        assert re.findall(r'aria-current="page">(\w+)</a>', body) == ["Settings", tab]

    def test_the_nav_has_four_links_and_other_pages_no_tabs(self, client):
        body = client.get("/").text
        assert re.findall(r">(\w+)</a>", body[body.index("<nav>"):body.index("</nav>")]) == [
            "Dashboard", "Limits", "Speed", "Settings"]
        assert 'class="tabs' not in body
