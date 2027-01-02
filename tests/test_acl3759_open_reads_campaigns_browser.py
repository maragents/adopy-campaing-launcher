"""ACL-3759: opening an own account in Company traffic asks for a read of its campaigns. Offline, invented data."""
from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import expect

from src.analysis_agent import account_refresh as ar, account_spend, account_spend_api
from src.fb_api import telemetry
from tests import test_acl3629_account_tabs_browser as tabs
from tests.test_acl2063_endpoints import world as queue_world  # noqa: F401
from tests.test_acl3628_account_contents import _no_kept_history, ad, campaign, ok, own_list  # noqa: F401
from tests.test_acl3555_home_actions import adset, world  # noqa: F401
from tests.test_acl3629_account_tabs_browser import account, feed, inside, opened, rows_of  # noqa: F401
from tests.test_builder_duplicate_buttons import browser  # noqa: F401
from tests.test_company_traffic import env, stats  # noqa: F401

OWN, OTHER, REQUEST = "Demo_AM01", "Demo_BO11", "/account-refresh/request"


class Reads(tabs.Stand):
    """The queue of reads: what was asked stays queued until the test empties `queue`."""

    def __init__(self, *args):
        super().__init__(*args)
        self.posted, self.queue, self.rows, self.named, self.halt = [], [], {}, False, None
        self.answers[OWN] = self.saved_or_not

    def saved_or_not(self, data):
        if self.named:
            return {**data, "listed": True}
        data = {**data, "listed": False}
        for level in ("campaigns", "ads"):
            data[level] = [{**x, "name": None} for x in data[level]]
        return data

    def route(self, r):
        path = urlparse(r.request.url).path
        if path == REQUEST:
            body = r.request.post_data
            self.posted.append("retry" if "retry" in body else "attention")
            assert OWN in body
            self.queue = [{"account": OWN, "trigger": self.posted[-1]}]
            return r.fulfill(json={"ok": True, "queued": True, "reason": "queued"})
        if path == "/api/company-traffic/own":                     # the lines of the map, asked again after a read
            return r.fulfill(json={"items": []})
        if path == "/account-map":
            return r.fulfill(status=404, body="")
        if path == "/account-refresh/state":
            return r.fulfill(json={"ok": True, "queued": self.queue, "rows": self.rows, "holds": {}, "halt": self.halt})
        return super().route(r)


@pytest.fixture
def reads(feed, monkeypatch):  # noqa: F811
    monkeypatch.setattr(tabs, "Stand", Reads)
    return feed


def said(box):
    return box.locator("td > p.ct-note")


def test_one_read_for_an_opened_own_account_and_its_names_come_in_place(reads):
    page = reads()
    box = opened(page, OWN, "Peru")
    expect(said(box)).to_have_text("Reading the campaigns of this account…")
    account(page, OWN).click()                                     # closed and opened again while it is read
    account(page, OWN).click()
    expect(said(box)).to_have_text("Reading the campaigns of this account…")
    assert page.served.posted == ["attention"]
    expect(rows_of(box).first).to_contain_text("Campaign name not known")
    first = rows_of(box).first.get_attribute("data-key")
    expect(rows_of(box)).to_have_count(4)                          # the nameless campaigns stand opened
    shown = 4
    page.evaluate("window.notReloaded = 1")
    page.served.named, page.served.queue = True, []
    expect(rows_of(box).first).to_contain_text("Demo Campaign", timeout=9000)
    expect(said(box)).to_have_count(0)
    expect(rows_of(box)).to_have_count(shown)
    expect(box.locator(f'tr.ct-it[data-key="{first}"] button.ct-branch')).to_have_attribute("aria-expanded", "true")
    assert page.evaluate("window.notReloaded") == 1 and page.served.posted == ["attention"] and not page.errors, page.errors


def test_nothing_but_opening_asks(reads):
    page = reads()
    page.locator('#ct-body [data-ct-fold="open"]').click()
    page.locator("#ct-search").fill("Demo")
    for view in ("board", "compact", "list"):
        page.locator(f'[data-ct-view="{view}"]').click()
    page.locator('#ct-body [data-ct-advice="stop"]').click()
    page.locator('#ct-body [data-ct-advice="stop"]').click()
    page.evaluate("document.dispatchEvent(new Event('acl:report-refreshed'))")
    page.wait_for_timeout(500)
    assert page.served.posted == []


def test_another_buyers_account_asks_for_no_read(reads):
    page = reads()
    box = opened(page, OTHER, "Peru")
    expect(said(box)).to_have_count(0)
    assert page.served.posted == [] and not page.errors, page.errors


def test_without_a_list_it_says_so_with_retry_and_a_failed_read_says_why(reads):
    page = reads()
    box = opened(page, OWN, "Peru")
    page.served.queue = []                                          # over, and still no list
    expect(said(box)).to_contain_text("The campaigns of this account are not read yet.", timeout=9000)
    retry = said(box).get_by_role("button")
    retry.click()
    expect(said(box)).to_have_text("Reading the campaigns of this account…")
    page.served.rows = {OWN: {"state": "failed", "error": "Multilogin did not answer.\nmore", "list_at": ""}}
    page.served.queue = []
    expect(said(box)).to_contain_text("The campaigns were not read: Multilogin did not answer.", timeout=9000)
    expect(said(box)).not_to_contain_text("more")
    expect(retry).to_be_enabled()
    assert page.served.posted == ["attention", "retry"] and not page.errors, page.errors


def test_spend_without_an_ad_set_name_says_so_on_its_row(reads):
    page = reads()

    def unnamed(data):
        data["adsets"] = [{**data["adsets"][0], "key": "s:unknown", "name": None}]
        return {**data, "listed": True}
    page.served.answers[OWN] = unnamed
    box = opened(page, OWN, "Peru")
    box.get_by_role("tab", name="Ad sets ").click()
    expect(rows_of(box).first).to_contain_text("The statistics do not name the ad set of this spend.")


@pytest.mark.parametrize("fresh, held, reason", [(True, False, "fresh"), (False, True, "profile_held")])
def test_a_recently_read_account_and_a_held_profile_are_not_read(queue_world, monkeypatch, fresh, held, reason):  # noqa: F811
    _web, client, q, reads_, _starts = queue_world
    monkeypatch.setattr(ar, "is_fresh", lambda *a, **k: fresh)
    monkeypatch.setattr(ar, "_held_blocks", lambda *a: held)
    answer = client.post(REQUEST, data={"account": "A", "trigger": "attention"}).json()
    assert (answer["queued"], answer["reason"]) == (False, reason)
    q._drain_once()
    assert reads_ == []


def test_the_contents_say_whether_an_own_list_is_saved_and_only_for_an_own_account(world):  # noqa: F811
    assert ok()["listed"] is False
    assert "listed" not in ok(buyer="Bob")
    own_list(world, adset(), campaigns=[campaign()], ads=[ad("101", "1_a")])
    assert ok()["listed"] is True


HALT = "Multilogin is not reachable on this computer. Start the Multilogin app, then press Retry."


def test_a_stopped_queue_says_why_with_retry_and_recovers(reads):
    page = reads()
    page.served.halt = {"reason": HALT, "until": None, "kind": "machine", "account": ""}
    box = opened(page, OWN, "Peru")
    expect(said(box)).to_contain_text("The campaigns were not read: " + HALT)
    retry = said(box).get_by_role("button")
    expect(retry).to_be_enabled()
    account(page, OWN).click()
    account(page, OWN).click()                                      # opening again asks again
    expect(said(box)).to_contain_text(HALT)
    assert page.served.posted == ["attention", "attention"]
    page.reload()
    box = opened(page, OWN, "Peru")
    retry = said(box).get_by_role("button")
    expect(said(box)).to_contain_text(HALT)
    retry.click()                                                   # a person's read goes past the stop and is watched
    expect(said(box)).to_have_text("Reading the campaigns of this account…")
    page.served.halt, page.served.queue, page.served.named = None, [], True
    expect(said(box)).to_have_count(0, timeout=9000)
    assert page.served.posted[-1] == "retry" and not page.errors, page.errors


@pytest.mark.parametrize("why, text", [
    (account_spend.profile_closed_message(OWN), "The profile is closed. Press Retry to open it and read the campaigns."),
    ("Meta refused. " + "x" * 80 + " Then do this.", "The campaigns were not read: Meta refused. " + "x" * 80 + " Then do this.")])
def test_the_reason_keeps_what_to_do_and_no_raw_text(reads, why, text):
    page = reads()
    box = opened(page, OWN, "Peru")
    page.served.rows, page.served.queue = {OWN: {"state": "failed", "error": why, "list_at": ""}}, []
    expect(said(box)).to_have_text(text + " Retry", timeout=9000)
    expect(said(box).get_by_role("button")).to_be_visible()
    assert said(box).get_attribute("title") is None


@pytest.mark.parametrize("path", [r"C:\Users\Some One\AppData\Local\ACL\x.json", "/Users/someone/Library/x.json",  # linux-ok: path text used as data
                                  r"\\host\share\x.json"])  # linux-ok: path text used as data
def test_no_path_of_the_machine_in_a_failure(path):
    for error in (PermissionError(13, "Access is denied", path), RuntimeError(f"cannot write {path} now")):
        text = account_spend_api._failure("A", error)[0]
        assert "x.json" not in text and "<path>" in text, text
    assert telemetry.hide_paths("see https://example.test/Users/a and 1/2") == "see https://example.test/Users/a and 1/2"


def test_a_failed_and_a_saved_read_show_no_path(queue_world, monkeypatch):  # noqa: F811
    _web, client, q, _reads, _starts = queue_world

    def broken(account, trigger):
        raise PermissionError(13, "Access is denied", r"C:\Users\someone\x.json")  # linux-ok: path text used as data

    monkeypatch.setattr(q, "_reader", broken)
    assert "someone" not in q._read("A", "retry").error
    with q._state_guard():                                          # saved by an earlier build
        q._rows["A"] = {"list_at": "", "state": "failed", "error": r"PermissionError: 'C:\\Users\\someone\\x.json'"}  # linux-ok: path text used as data
    assert "someone" not in q.state()["rows"]["A"]["error"]
