import asyncio
import gc
import json
import socket
import subprocess
import sys
import webbrowser
from functools import partial
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

import pytest
from requests_oauthlib import OAuth2Session
from typer.testing import CliRunner

from gsab import (
    AccessPolicy,
    Field,
    FieldType,
    MemoryConnection,
    Schema,
    SheetConnection,
    SheetManager,
)
from gsab.auth import FULL_SCOPES, browser, open_sheets, resolver
from gsab.cli import app
from gsab.exceptions import (
    APIError,
    AuthError,
    NotFoundError,
    PermissionDeniedError,
    PolicyError,
    ValidationError,
)
from gsab.utils.errors import error_for_status
from gsab.utils.links import parse_sheet_link
from tests.conftest import Request, http_error

ID = "1AbC_def-GHIjklMNOpqrSTUvwxYZ0123456789abcd"
OTHER = "1ZZZ_def-GHIjklMNOpqrSTUvwxYZ0123456789abcd"
LINK = f"https://docs.google.com/spreadsheets/d/{ID}/edit?gid=7#gid=7"


def visit(address, paths, pages):
    for path in paths:
        try:
            with urlopen(address + path, timeout=10) as page:
                pages.append((page.status, page.read().decode()))
        except HTTPError as e:
            pages.append((e.code, e.read().decode()))
        except ConnectionResetError:
            pages.append((None, "no page"))


@pytest.fixture
def google(tmp_path, monkeypatch):
    class Google:
        answer = {"code": "one-time", "picked_file_ids": ID}
        strays: tuple = ()
        pages: list = []
        asked: list = []

        def open(self, url, **_):
            query = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
            self.asked.append(query)
            if self.answer is not None:
                back = {"state": query["state"], "scope": query["scope"], **self.answer}
                paths = (*self.strays, f"?{urlencode(back)}")
                self.browser = Thread(
                    target=visit, args=(query["redirect_uri"], paths, self.pages), daemon=True
                )
                self.browser.start()
            return True

        async def opened(self):
            for _ in range(400):
                if self.asked:
                    return
                await asyncio.sleep(0.05)
            pytest.fail("no window opened")

        def saved(self):
            path = resolver.TOKEN_PATH
            return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def fetch_token(self, url, *, authorization_response, **kwargs):
        self._client.parse_request_uri_response(authorization_response, state=self._state)
        self.token = {
            "access_token": "new",
            "refresh_token": "renew",
            "scope": self.scope,
            "expires_at": 9999999999,
        }
        return self.token

    fake = Google()
    fake.asked, fake.pages = [], []
    monkeypatch.setattr(resolver, "authorize", partial(resolver.authorize, timeout_seconds=20))
    monkeypatch.setattr(webbrowser, "get", lambda name=None: fake)
    monkeypatch.setattr(OAuth2Session, "fetch_token", fetch_token)
    monkeypatch.setattr(resolver, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(resolver, "TOKEN_PATH", tmp_path / "config" / "token.json")
    monkeypatch.setattr(resolver, "_keyring", lambda: None)
    monkeypatch.setattr(resolver, "_try_adc", lambda scopes: None)
    for name in (
        resolver.ENV_CLIENT_SECRETS,
        resolver.ENV_SERVICE_ACCOUNT,
        "GOOGLE_APPLICATION_CREDENTIALS",
    ):
        monkeypatch.delenv(name, raising=False)
    bundled = tmp_path / "bundled.json"
    bundled.write_text(json.dumps(resolver._installed_client("bundled", "s")), encoding="utf-8")
    monkeypatch.setattr(resolver, "_bundled_client_secret", lambda: str(bundled))
    return fake


def save_token(**fields):
    info = {"token": "old", "refresh_token": "r", "client_id": "mine", "client_secret": "s"}
    resolver._write_private(resolver.TOKEN_PATH, json.dumps(info | fields))


class Sheets:
    def __init__(self, *reachable):
        self.reachable = set(reachable)

    def spreadsheets(self):
        return self

    def values(self):
        return Values(self.reachable)

    def get(self, *, spreadsheetId, **_):
        if spreadsheetId not in self.reachable:
            return Refused()
        tabs = [{"properties": {"title": t, "sheetId": gid}} for t, gid in (("A", 0), ("B", 7))]
        return Request({"properties": {"title": "Guests"}, "sheets": tabs})


class Values:
    def __init__(self, reachable):
        self.reachable = reachable

    def get(self, *, spreadsheetId, range, **_):
        if spreadsheetId not in self.reachable:
            return Refused()
        return Request({"values": [["name", range[:3]], ["Lin", "yes"]]})


class Refused:
    def execute(self):
        raise http_error(404, "Requested entity was not found.")


@pytest.fixture
def sheets(monkeypatch):
    service = Sheets()

    async def connect(self):
        self.service = service

    monkeypatch.setattr(SheetConnection, "connect", connect)
    return service


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (ID, (ID, None)),
        (f"  {ID}\n", (ID, None)),
        (LINK, (ID, 7)),
        (f"https://docs.google.com/spreadsheets/d/{ID}", (ID, None)),
        (f"https://docs.google.com/spreadsheets/u/1/d/{ID}/edit?usp=sharing", (ID, None)),
        (f"https://drive.google.com/open?id={ID}&usp=drive_fs", (ID, None)),
        (f"docs.google.com/spreadsheets/d/{ID}/edit#gid=0", (ID, 0)),
        (f"https://docs.google.com/a/example.com/spreadsheets/d/{ID}/edit", (ID, None)),
        (f"https://docs.google.com/spreadsheets/d/{ID}/edit?gid=7#gid=0", (ID, 0)),
        (f"https://drive.google.com/file/d/{ID}/view", (ID, None)),
        (f"HTTPS://Docs.Google.com/spreadsheets/d/{ID}/edit", (ID, None)),
        ("https://docs.google.com/spreadsheets/d/memory-1/edit", ("memory-1", None)),
    ],
)
def test_links_people_copy_are_understood(value, expected):
    assert parse_sheet_link(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "https://docs.google.com/spreadsheets/d/e/2PACX-1vQabcdefghijk/pubhtml",
        "https://docs.google.com/spreadsheets/u/0/",
        "https://example.com/",
        f"https://example.com/spreadsheets/d/{ID}/edit",
        f"https://example.com/?to=docs.google.com/spreadsheets/d/{ID}",
        f"https://docs.google.com/document/d/{ID}/edit",
        "https://[broken/spreadsheets",
    ],
)
def test_a_link_without_a_sheet_id_says_which_link_to_copy(value):
    with pytest.raises(ValidationError, match="copy the address"):
        parse_sheet_link(value)


def test_choosing_from_all_sheets_asks_google_for_the_smallest_access(google):
    google.answer = {"code": "one-time", "picked_file_ids": f"{ID},{OTHER}"}
    assert open_sheets() == [ID, OTHER]
    asked = google.asked[0]
    assert asked["scope"] == "https://www.googleapis.com/auth/drive.file"
    assert (asked["prompt"], asked["trigger_onepick"]) == ("consent", "true")
    assert asked["mimetypes"] == "application/vnd.google-apps.spreadsheet"
    assert asked["allow_multiple"] == "true"
    assert "file_ids" not in asked
    assert google.saved()["token"] == "new"
    assert (resolver.CONFIG_DIR / "bundled_client.json").exists()


def test_a_link_offers_only_that_sheet_and_keeps_the_signed_in_client(google):
    save_token(scopes=["https://www.googleapis.com/auth/drive.file"])
    assert open_sheets(LINK) == [ID]
    assert google.asked[0]["file_ids"] == ID
    assert "allow_multiple" not in google.asked[0]
    assert google.asked[0]["client_id"] == "mine"
    assert google.saved()["client_id"] == "mine"
    assert not (resolver.CONFIG_DIR / "bundled_client.json").exists()


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"code": "one-time"}, "No sheet was chosen"),
        ({"code": "one-time", "picked_file_ids": ""}, "No sheet was chosen"),
        ({"error": "access_denied"}, "cancelled in the browser"),
        (None, "Nobody answered"),
    ],
)
def test_backing_out_keeps_the_old_sign_in(google, monkeypatch, answer, message):
    monkeypatch.setattr(resolver, "PICKER_SECONDS", 20 if answer else 0.2)
    save_token()
    google.answer = answer
    with pytest.raises(AuthError, match=message):
        open_sheets()
    assert google.saved()["token"] == "old"


def test_only_googles_answer_to_this_sign_in_ends_the_wait(google):
    google.strays = (
        "favicon.ico",
        "",
        "?code=other",
        "?code=other&state=older",
        "?error=x&state=older",
        "?error=x",
    )
    assert open_sheets(LINK) == [ID]
    google.browser.join(10)
    resolver.login()
    google.browser.join(10)
    assert [status for status, _ in google.pages] == [*[404] * 6, 200] * 2
    assert "still waiting" in google.pages[0][1]
    assert "close this tab" in google.pages[6][1]


def test_an_idle_connection_does_not_hold_up_the_answer(google, monkeypatch):
    opened = []

    def connect_first(url, **options):
        port = urlsplit(parse_qs(urlsplit(url).query)["redirect_uri"][0]).port
        opened.append(socket.create_connection(("127.0.0.1", port)))
        return type(google).open(google, url, **options)

    monkeypatch.setattr(google, "open", connect_first, raising=False)
    monkeypatch.setattr(resolver, "PICKER_SECONDS", 20)
    assert open_sheets(LINK) == [ID]
    opened[0].close()


def test_an_answer_counts_when_the_browser_leaves_before_the_page(google, monkeypatch):
    def gone(self, *args):
        raise BrokenPipeError

    monkeypatch.setattr(browser._Page, "_show", gone)
    assert open_sheets(LINK) == [ID]
    google.browser.join(10)
    assert google.pages == [(None, "no page")]


def test_only_this_program_can_use_the_code(google):
    open_sheets(LINK)
    resolver.login()
    assert all(asked["code_challenge_method"] == "S256" for asked in google.asked)


def test_a_browser_that_does_not_start_is_reported_at_once(google, monkeypatch):
    monkeypatch.setattr(google, "open", lambda url, **_: False, raising=False)
    with pytest.raises(AuthError, match="--no-browser"):
        open_sheets(LINK, quiet=True)


def test_a_machine_without_a_browser_says_what_to_run(google, monkeypatch):
    def no_browser(name=None):
        raise webbrowser.Error("could not locate runnable browser")

    monkeypatch.setattr(webbrowser, "get", no_browser)
    with pytest.raises(AuthError, match="--no-browser"):
        open_sheets()
    with pytest.raises(AuthError, match="--no-browser"):
        resolver.login()


@pytest.mark.parametrize("scopes", [list(FULL_SCOPES), " ".join(FULL_SCOPES), FULL_SCOPES[:1]])
def test_full_access_is_never_traded_for_less(google, scopes):
    save_token(scopes=scopes)
    assert open_sheets(LINK) == [ID]
    with pytest.raises(AuthError, match="already reaches every sheet"):
        open_sheets()
    assert google.asked == []
    assert google.saved()["token"] == "old"


def test_a_service_account_is_told_whom_to_share_with(google, tmp_path, monkeypatch):
    key = tmp_path / "key.json"
    key.write_text('{"client_email": "bot@project.iam.gserviceaccount.com"}', encoding="utf-8")
    monkeypatch.setenv(resolver.ENV_SERVICE_ACCOUNT, str(key))
    with pytest.raises(AuthError, match="Share the sheet with bot@project"):
        open_sheets(LINK)
    assert google.asked == []


def test_a_gcloud_sign_in_is_not_replaced_without_asking(google, monkeypatch):
    monkeypatch.setattr(resolver, "_try_adc", lambda scopes: object())
    with pytest.raises(AuthError, match="Run `gsab auth login` once"):
        open_sheets(LINK)
    assert google.asked == []
    save_token()
    assert open_sheets(LINK) == [ID]


def test_an_empty_link_offers_every_sheet(google):
    assert open_sheets(" ") == [ID]
    assert "file_ids" not in google.asked[0]


@pytest.mark.parametrize("newer", [None, "chosen"])
def test_a_sign_in_made_during_a_refresh_is_kept(google, monkeypatch, newer):
    def refresh(self, request):
        self.token, self.expiry = "refreshed", None
        if newer:
            save_token(token=newer, refresh_token="newer")

    monkeypatch.setattr(resolver.Credentials, "refresh", refresh)
    save_token(expiry="2020-01-01T00:00:00Z")
    assert resolver.resolve_credentials().token == "refreshed"
    assert google.saved()["token"] == (newer or "refreshed")


def test_a_full_sign_in_made_while_choosing_is_kept(google):
    visit = google.open
    google.open = lambda url, **_: save_token(scopes=list(FULL_SCOPES)) or visit(url)
    assert open_sheets(LINK) == [ID]
    assert google.saved()["token"] == "old"


def test_a_sign_in_with_another_client_made_while_choosing_is_kept(google):
    visit = google.open
    google.open = lambda url, **_: save_token() or visit(url)
    with pytest.raises(AuthError, match="another Google client"):
        open_sheets(LINK)
    assert google.saved()["client_id"] == "mine"


def test_only_the_offered_sheets_are_accepted(google):
    google.answer = {"code": "one-time", "picked_file_ids": OTHER}
    with pytest.raises(AuthError, match="different sheet"):
        open_sheets(LINK)
    assert google.saved() is None
    assert open_sheets([ID, OTHER]) == [OTHER]
    assert google.asked[1]["file_ids"] == f"{ID},{OTHER}"


def test_the_sign_in_code_stays_out_of_the_log(google, caplog):
    caplog.set_level("INFO")
    open_sheets()
    resolver.login()
    assert "one-time" not in caplog.text


def test_broken_client_secrets_are_explained(google, tmp_path):
    for text in ("{}", "[]"):
        (tmp_path / "bundled.json").write_text(text, encoding="utf-8")
        with pytest.raises(AuthError, match="client secrets"):
            open_sheets()


@pytest.mark.parametrize("token", ["{broken", "[]"])
def test_an_unreadable_token_is_replaced(google, token):
    resolver._write_private(resolver.TOKEN_PATH, token)
    assert open_sheets(LINK) == [ID]
    assert google.saved()["token"] == "new"


def test_the_command_shows_the_sheet_and_the_next_step(google, sheets):
    sheets.reachable = {ID}
    result = CliRunner().invoke(app, ["open", LINK])
    assert result.exit_code == 0, result.output
    assert "Ready: Guests" in result.output
    assert "Tabs: A, B" in result.output
    assert f"from_sheet(SheetConnection(), '{LINK}')" in result.output


def test_the_command_fails_in_one_line(google):
    google.answer = {"error": "access_denied"}
    result = CliRunner().invoke(app, ["open"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "cancelled in the browser" in result.output


def test_a_sheet_the_account_cannot_open_names_another_way(google, sheets):
    save_token(scopes=list(FULL_SCOPES))
    result = CliRunner().invoke(app, ["open", LINK])
    assert result.exit_code == 1
    assert "owner to share it" in result.output and "gsab open" not in result.output


async def test_the_sheet_that_cannot_be_opened_is_named(sheets):
    sheets.reachable = {ID}
    with pytest.raises(PermissionDeniedError, match=OTHER):
        await SheetConnection()._opened_info([ID, OTHER])


async def test_sheet_info_takes_a_link(sheets):
    sheets.reachable = {ID}
    assert (await SheetConnection().sheet_info(LINK))["sheet_id"] == ID


async def test_memory_sheets_have_a_title_and_a_working_link():
    db = SheetManager(MemoryConnection(), Schema("users", [Field("id", FieldType.INTEGER)]))
    await db.create_sheet("App")
    await db.rename_sheet("App 2")
    info = await db.connection.sheet_info(db.sheet_id)
    assert info["title"] == "App 2"
    assert (await SheetManager.from_sheet(db.connection, info["tabs"][0]["url"])).sheet_id


@pytest.mark.parametrize("status", [403, 404])
def test_refused_sheets_name_the_way_in(status):
    assert "gsab open" in str(error_for_status(status, "no"))


def test_an_api_that_is_switched_off_keeps_googles_instructions():
    error = error_for_status(
        403,
        "Google Sheets API has not been used in project 12 before or it is disabled. "
        "Enable it by visiting https://console.developers.google.com/apis/api/sheets",
    )
    assert type(error) is APIError
    assert "Enable it by visiting" in str(error) and "gsab open" not in str(error)


def test_an_allowlist_takes_links():
    policy = AccessPolicy(allowed_sheets=[LINK])
    policy.ensure_sheet_allowed(ID)
    policy.ensure_sheet_allowed(LINK)
    AccessPolicy(allowed_sheets=[ID]).ensure_sheet_allowed(LINK)
    with pytest.raises(ValidationError, match="^allowed_sheets: .*not a link"):
        AccessPolicy(allowed_sheets=["https://docs.google.com/document/d/x/edit"])
    with pytest.raises(PolicyError):
        policy.ensure_sheet_allowed(OTHER)


async def test_from_sheet_opens_the_tab_a_link_points_to(sheets):
    sheets.reachable = {ID}
    assert (await SheetManager.from_sheet(SheetConnection(), LINK)).schema.name == "B"
    assert (await SheetManager.from_sheet(SheetConnection(), LINK, tab="A")).schema.name == "A"
    assert (await SheetManager.from_sheet(SheetConnection(), ID)).sheet_id == ID
    with pytest.raises(NotFoundError, match="Tab 99 not found.*A, B"):
        await SheetManager.from_sheet(SheetConnection(), LINK.replace("gid=7", "gid=99"))


class TestMCP:
    @pytest.fixture
    def server(self, google, sheets, monkeypatch):
        pytest.importorskip("mcp")
        from gsab.mcp import server

        monkeypatch.setattr(server, "PICK_WAIT_SECONDS", 5)
        return server

    async def call(self, built, name, **arguments):
        content = await built.call_tool(name, arguments)
        return content[1] if isinstance(content, tuple) else content

    async def test_an_agent_gets_from_a_refusal_to_the_rows(self, server, google, sheets, capfd):
        pytest.importorskip("mcp")
        from mcp.server.fastmcp.exceptions import ToolError

        built = server.build_server()
        with pytest.raises(ToolError, match="open_sheet"):
            await self.call(built, "read", sheet_id=LINK)
        visit, google.open = google.open, lambda url, **_: sheets.reachable.add(ID) or visit(url)
        opened = (await self.call(built, "open_sheet", link=LINK))["sheets"][0]
        assert (opened["sheet_id"], opened["title"]) == (ID, "Guests")
        tab = opened["tabs"][1]
        assert tab["title"] == "B"
        rows = (await self.call(built, "read", sheet_id=tab["url"]))["result"]
        assert rows == [{"name": "Lin", "'B'": "yes"}]
        first = (await self.call(built, "read", sheet_id=ID))["result"]
        assert first == [{"name": "Lin", "'A'": "yes"}]
        assert capfd.readouterr().out == "", "stdout carries the MCP protocol"

    def test_programs_started_by_the_server_stay_out_of_the_protocol(self, server):
        code = (
            "import subprocess, sys\n"
            "from gsab.mcp.server import _private_stdio\n"
            "child = [sys.executable, '-c', 'import sys; print(sys.stdin.read())']\n"
            "with _private_stdio():\n"
            "    subprocess.run(child, check=True)\n"
            "    print('protocol', sys.stdin.read(), flush=True)\n"
            "print('after')\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", code],
            input="message",
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.stdout.split() == ["protocol", "message", "after"], done.stderr

    async def test_a_sheet_within_reach_opens_no_window(self, server, google, sheets):
        sheets.reachable = {ID}
        await self.call(server.build_server(), "open_sheet", link=LINK)
        assert google.asked == []

    async def test_asking_again_while_the_user_chooses_opens_no_second_window(
        self, server, google, sheets, monkeypatch
    ):
        monkeypatch.setattr(server, "PICK_WAIT_SECONDS", 0.1)
        built = server.build_server()
        google.answer = None
        for _ in range(2):
            waiting = (await self.call(built, "open_sheet"))["waiting"]
            assert "call open_sheet again" in waiting
            assert "`gsab open`" in waiting
        await google.opened()
        assert len(google.asked) == 1
        sheets.reachable = {ID}
        back = {"state": google.asked[0]["state"], "code": "c", "picked_file_ids": ID}
        await asyncio.to_thread(
            lambda: urlopen(f"{google.asked[0]['redirect_uri']}?{urlencode(back)}").close()
        )
        monkeypatch.setattr(server, "PICK_WAIT_SECONDS", 5)
        assert (await self.call(built, "open_sheet"))["sheets"][0]["sheet_id"] == ID

    async def test_a_cancelled_choice_can_be_made_again(self, server, google, sheets):
        built = server.build_server()
        google.answer = {"error": "access_denied"}
        with pytest.raises(Exception, match="cancelled"):
            await self.call(built, "open_sheet")
        google.answer = {"code": "c", "picked_file_ids": ID}
        sheets.reachable = {ID}
        assert (await self.call(built, "open_sheet"))["sheets"]
        assert len(google.asked) == 2

    async def test_the_allowlist_holds_before_and_after_choosing(self, server, google, sheets):
        sheets.reachable = {ID, OTHER}
        built = server.build_server(policy=AccessPolicy(allowed_sheets=[OTHER], read_only=True))
        state = built._gsab_state
        with pytest.raises(PolicyError):
            await state.open_sheet(LINK)
        assert google.asked == []
        with pytest.raises(AuthError, match="different sheet"):
            await state.open_sheet()
        assert google.asked[0]["file_ids"] == OTHER
        assert google.saved() is None
        with pytest.raises(PolicyError):
            await state.attach(LINK)
        nothing = server.build_server(policy=AccessPolicy(allowed_sheets=[]))
        with pytest.raises(PolicyError):
            await nothing._gsab_state.open_sheet()
        assert len(google.asked) == 1

    async def test_everyone_waiting_hears_that_the_choice_was_cancelled(
        self, server, google, sheets
    ):
        unhandled = []
        asyncio.get_running_loop().set_exception_handler(lambda _, what: unhandled.append(what))
        google.answer = {"error": "access_denied"}
        state = server.build_server()._gsab_state
        answers = await asyncio.gather(
            state.open_sheet(), state.open_sheet(), return_exceptions=True
        )
        assert [type(answer) for answer in answers] == [AuthError, AuthError]
        assert len(google.asked) == 1 and not state.picks
        del answers
        gc.collect()
        await asyncio.sleep(0)
        assert unhandled == []

    async def test_an_open_window_is_not_forgotten(self, server, google, sheets, monkeypatch):
        monkeypatch.setattr(server, "PICK_WAIT_SECONDS", 0.1)
        google.answer = None
        state = server.build_server()._gsab_state
        assert "waiting" in await state.open_sheet(LINK)
        sheets.reachable = {ID}
        assert "sheets" in await state.open_sheet(LINK)
        sheets.reachable = set()
        assert "waiting" in await state.open_sheet(LINK)
        await google.opened()
        assert len(google.asked) == 1

    async def test_an_answer_nobody_collects_expires(self, server, google, sheets, monkeypatch):
        monkeypatch.setattr(server, "PICK_WAIT_SECONDS", 0)
        monkeypatch.setattr(server, "PICK_KEEP_SECONDS", 0)
        state = server.build_server()._gsab_state
        assert "waiting" in await state.open_sheet()
        for _ in range(400):
            if not state.picks:
                return
            await asyncio.sleep(0.05)
        pytest.fail("the answer was kept")

    async def test_sheets_in_use_get_the_new_sign_in(self, server, google, sheets):
        sheets.reachable = {ID}
        state = server.build_server()._gsab_state
        manager = await state.attach(ID)
        manager.connection.service = Sheets()
        with pytest.raises(NotFoundError):
            await state.attach(ID)
        await state.open_sheet(LINK)
        assert (await state.attach(ID)).schema.name == "A"

    async def test_a_link_to_a_tab_in_use_keeps_its_primary_key(self, server, sheets):
        sheets.reachable = {ID}
        state = server.build_server()._gsab_state
        known = await state.attach(ID)
        known.schema = Schema("A", [Field("name", FieldType.STRING, primary_key=True)])
        same = await state.attach(LINK.replace("gid=7", "gid=0"))
        assert same.schema.get_field("name").primary_key
        other = await state.attach(LINK)
        assert not other.schema.get_field("name").primary_key

    async def test_a_tab_link_of_a_sheet_gsab_created_passes_the_allowlist(self, server, sheets):
        sheets.reachable = {ID}
        built = server.build_server(policy=AccessPolicy(allowed_sheets=[]))
        created = SheetManager(SheetConnection(), server._sheet_schema(["name"], None))
        created.sheet_id = ID
        created._created_ids.add(ID)
        built._gsab_state.managers[ID] = created
        assert (await built._gsab_state.attach(LINK)).schema.name == "B"
