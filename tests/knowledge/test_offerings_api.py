"""Offerings served from a business's own JSON endpoint (BW-26), against a stubbed endpoint."""

import json
import logging
import shutil
import threading
from pathlib import Path

import httpx
import pytest
import yaml

from wingman_leads.knowledge.holder import KnowledgeHolder, RefreshThread
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import KnowledgeError
from wingman_leads.knowledge.offerings_api import OfferingsApi

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
SAMPLE = (EXAMPLES / "api" / "eventco-offerings.json").read_bytes()
URL = "https://shop.example.com/api/offerings"
TOKEN = "s3cret-token"
# Planted in bad responses: it must never reach an error line or a log.
SECRET_BODY_MARKER = "PRIVATE-BODY-TEXT"


class Endpoint:
    """A stubbed offerings API whose answer a test can change between fetches."""

    def __init__(self):
        self.status = 200
        self.body = SAMPLE
        self.fail: Exception | None = None
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        return httpx.Response(self.status, content=self.body)

    def set_offerings(self, offerings: list[dict]) -> None:
        self.status = 200
        self.body = json.dumps(offerings).encode()


def sample() -> list[dict]:
    return json.loads(SAMPLE)


@pytest.fixture
def endpoint() -> Endpoint:
    return Endpoint()


@pytest.fixture
def saved_copy(tmp_path: Path) -> Path:
    return tmp_path / "data" / "offerings.json"


@pytest.fixture
def api(endpoint: Endpoint, saved_copy: Path) -> OfferingsApi:
    return make_api(endpoint, saved_copy)


def make_api(endpoint: Endpoint, saved_copy: Path) -> OfferingsApi:
    client = httpx.Client(transport=httpx.MockTransport(endpoint.handler))
    return OfferingsApi(token=TOKEN, saved_copy=saved_copy, client=client)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    """The eventco example with its offerings served from URL instead of offerings.yaml."""
    copy = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", copy)
    (copy / "offerings.yaml").unlink()
    with (copy / "settings.yaml").open("a") as f:
        f.write(f"offerings_url: {URL}\n")
    return copy


# ---------------------------------------------------------------- loading


def test_offerings_load_from_the_url(folder, api, endpoint):
    holder = KnowledgeHolder(folder, api)

    from_file = load_knowledge(EXAMPLES / "eventco").offerings
    assert holder.current.offerings == from_file
    assert holder.current.entry("offering:ev1").price == 1500
    request = endpoint.requests[0]
    assert str(request.url) == URL
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert holder.offerings_status.errors == []


def test_no_token_sends_no_authorization(folder, endpoint, saved_copy):
    client = httpx.Client(transport=httpx.MockTransport(endpoint.handler))
    KnowledgeHolder(folder, OfferingsApi(client=client, saved_copy=saved_copy))

    assert "Authorization" not in endpoint.requests[0].headers


def test_starts_at_without_zone_takes_the_business_timezone(folder, api):
    holder = KnowledgeHolder(folder, api)

    assert str(holder.current.entry("offering:ev1").starts_at.tzinfo) == "Asia/Kolkata"


def test_version_includes_the_offerings(folder, api, endpoint):
    first = KnowledgeHolder(folder, api).current.version
    changed = sample()
    changed[0]["price"] = 1800
    endpoint.set_offerings(changed)

    assert KnowledgeHolder(folder, api).current.version != first


def test_file_and_url_together_is_an_error(folder, api):
    shutil.copy(EXAMPLES / "eventco" / "offerings.yaml", folder / "offerings.yaml")

    with pytest.raises(KnowledgeError) as exc:
        KnowledgeHolder(folder, api)

    assert any("offerings.yaml" in e and "offerings_url" in e for e in exc.value.errors)


@pytest.mark.parametrize("blank", ["offerings_url:", 'offerings_url: ""', "offerings_url: '  '"])
def test_blank_url_means_offerings_come_from_the_file(tmp_path, blank):
    folder = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", folder)
    with (folder / "settings.yaml").open("a") as f:
        f.write(f"{blank}\n")

    def no_requests(request):
        raise AssertionError("a blank offerings_url fetches nothing")

    client = httpx.Client(transport=httpx.MockTransport(no_requests))
    holder = KnowledgeHolder(folder, OfferingsApi(client=client))

    assert holder.current.offerings == load_knowledge(EXAMPLES / "eventco").offerings
    assert holder.offerings_status is None


def test_without_url_offerings_yaml_is_still_required(tmp_path):
    folder = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", folder)
    (folder / "offerings.yaml").unlink()

    with pytest.raises(KnowledgeError) as exc:
        load_knowledge(folder)

    assert any("offerings.yaml: file is missing" in e for e in exc.value.errors)


@pytest.mark.parametrize(
    "url",
    [
        "http://shop.example.com/offerings",
        "ftp://shop.example.com/offerings",
        "shop.example.com/offerings",
        "https://",
    ],
)
def test_only_https_urls(folder, api, url):
    settings = folder / "settings.yaml"
    settings.write_text(settings.read_text().replace(URL, url))

    with pytest.raises(KnowledgeError) as exc:
        KnowledgeHolder(folder, api)

    assert any("offerings_url" in e and "https://" in e for e in exc.value.errors)


@pytest.mark.parametrize(
    "url", ["http://localhost:8080/offerings", "http://127.0.0.1/offerings.json"]
)
def test_plain_http_is_allowed_for_localhost(folder, api, url):
    settings = folder / "settings.yaml"
    settings.write_text(settings.read_text().replace(URL, url))

    holder = KnowledgeHolder(folder, api)

    assert len(holder.current.offerings) == 2


def test_errors_name_the_entry_and_field(folder, api, endpoint):
    bad = sample()
    bad[1]["price"] = "twelve hundred"
    del bad[0]["status"]
    endpoint.set_offerings(bad)

    with pytest.raises(KnowledgeError) as exc:
        KnowledgeHolder(folder, api)

    errors = "\n".join(exc.value.errors)
    assert "offerings API: entry 1 (id 'ev1'), field 'status' is missing" in errors
    assert "offerings API: entry 2 (id 'ev0'), field 'price'" in errors


def test_checks_run_on_api_offerings(folder, api, endpoint):
    bad = sample()
    bad[0]["payment_link"] = "http://pay.example.com/ev1"
    endpoint.set_offerings(bad)

    with pytest.raises(KnowledgeError) as exc:
        KnowledgeHolder(folder, api)

    assert any(
        e.startswith("offerings API: 'ev1' payment_link must start with https://")
        for e in exc.value.errors
    )


def test_decimal_prices_stay_exact(folder, api, endpoint):
    priced = sample()
    endpoint.body = json.dumps(priced).replace("1500", "1499.99").encode()

    holder = KnowledgeHolder(folder, api)

    assert str(holder.current.entry("offering:ev1").price) == "1499.99"


# ---------------------------------------------------------------- refreshing


def test_changed_response_makes_a_new_version_on_refresh(folder, api, endpoint, saved_copy):
    holder = KnowledgeHolder(folder, api)
    before = holder.current.version
    changed = sample()
    changed[0]["price"] = 1800
    endpoint.set_offerings(changed)

    result = holder.refresh()

    assert result.ok and result.version == holder.current.version != before
    assert holder.current.entry("offering:ev1").price == 1800
    assert json.loads(saved_copy.read_text())["body"] == endpoint.body.decode()


def test_same_content_keeps_the_version(folder, api, endpoint):
    holder = KnowledgeHolder(folder, api)
    live = holder.current
    # Same offerings, different spacing and key order: not a new version.
    endpoint.body = json.dumps([dict(reversed(o.items())) for o in sample()], indent=4).encode()

    result = holder.refresh()

    assert result.ok and result.version == live.version
    assert holder.current is live


def test_refresh_keeps_the_live_files(folder, api, endpoint):
    """A refresh refetches offerings only: an edit on disk waits for Reload."""
    holder = KnowledgeHolder(folder, api)
    faqs = folder / "faqs.yaml"
    faqs.write_text(faqs.read_text().replace("limited street parking", "Paid parking", 1))
    changed = sample()
    changed[0]["price"] = 1800
    endpoint.set_offerings(changed)

    holder.refresh()

    assert holder.current.entry("offering:ev1").price == 1800
    assert "Paid parking" not in holder.current.entry("faq:parking").answer
    assert holder.reload().ok
    assert "Paid parking" in holder.current.entry("faq:parking").answer


def test_reload_fetches_the_offerings(folder, api, endpoint):
    holder = KnowledgeHolder(folder, api)
    changed = sample()
    changed[0]["price"] = 1800
    endpoint.set_offerings(changed)

    assert holder.reload().ok
    assert holder.current.entry("offering:ev1").price == 1800


def test_refresh_without_url_does_nothing(tmp_path):
    folder = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", folder)

    def no_requests(request):
        raise AssertionError("no offerings_url, so nothing is fetched")

    client = httpx.Client(transport=httpx.MockTransport(no_requests))
    holder = KnowledgeHolder(folder, OfferingsApi(client=client))
    live = holder.current

    assert holder.refresh().ok and holder.current is live
    assert holder.offerings_status is None


def _break(endpoint: Endpoint, how: str) -> None:
    if how == "unreachable":
        endpoint.fail = httpx.ConnectError("connection refused")
    elif how == "timeout":
        endpoint.fail = httpx.ReadTimeout("timed out")
    elif how == "http_500":
        endpoint.status = 500
        endpoint.body = f"Internal error {SECRET_BODY_MARKER}".encode()
    elif how == "redirect":
        endpoint.status = 302
        endpoint.body = b""
    elif how == "bad_json":
        endpoint.body = f'[{{"id": "{SECRET_BODY_MARKER}"'.encode()
    elif how == "not_a_list":
        endpoint.body = json.dumps({"offerings": sample()}).encode()
    elif how == "failing_check":
        upcoming = sample()
        upcoming[0]["status"] = "upcoming"  # something on sale soon, nothing marked current
        upcoming[0]["details"] = SECRET_BODY_MARKER
        endpoint.set_offerings(upcoming)
    elif how == "invalid_entry":
        bad = sample()
        bad[0]["price"] = SECRET_BODY_MARKER
        endpoint.set_offerings(bad)


FAILURES = [
    "unreachable",
    "timeout",
    "http_500",
    "redirect",
    "bad_json",
    "not_a_list",
    "failing_check",
    "invalid_entry",
]
EXPECTED = {
    "unreachable": "could not be reached (ConnectError)",
    "timeout": "no answer within 5 seconds",
    "http_500": "answered HTTP 500",
    "redirect": "answered HTTP 302",
    "bad_json": "not valid JSON",
    "not_a_list": "should be a JSON list",
    "failing_check": "no offering has status 'current'",
    "invalid_entry": "entry 1 (id 'ev1'), field 'price'",
}


@pytest.mark.parametrize("how", FAILURES)
def test_failed_refresh_keeps_the_previous_version(folder, api, endpoint, saved_copy, how, caplog):
    holder = KnowledgeHolder(folder, api)
    live = holder.current
    saved_before = saved_copy.read_text()
    _break(endpoint, how)

    with caplog.at_level(logging.INFO):
        result = holder.refresh()

    assert result.ok is False
    assert holder.current is live and result.version == live.version
    assert any(EXPECTED[how] in e for e in result.errors)
    status = holder.offerings_status
    assert status.errors == result.errors
    assert all(e.startswith("offerings API") for e in status.errors)
    assert saved_copy.read_text() == saved_before
    # The response body never reaches the errors or the log.
    assert SECRET_BODY_MARKER not in " ".join(result.errors)
    assert SECRET_BODY_MARKER not in caplog.text
    assert TOKEN not in caplog.text
    assert "offerings API: offerings API" not in caplog.text


@pytest.mark.parametrize("how", ["unreachable", "http_500", "bad_json", "failing_check"])
def test_failed_reload_keeps_the_previous_version(folder, api, endpoint, how):
    holder = KnowledgeHolder(folder, api)
    live = holder.current
    _break(endpoint, how)

    result = holder.reload()

    assert result.ok is False and holder.current is live
    assert any(EXPECTED[how] in e for e in result.errors)


def test_a_good_fetch_clears_the_error(folder, api, endpoint):
    holder = KnowledgeHolder(folder, api)
    endpoint.status = 500
    holder.refresh()
    endpoint.status = 200

    assert holder.refresh().ok
    assert holder.offerings_status.errors == []


def test_broken_file_on_reload_is_not_an_offerings_error(folder, api):
    holder = KnowledgeHolder(folder, api)
    (folder / "faqs.yaml").write_text("- id: [unclosed\n")

    result = holder.reload()

    assert result.ok is False
    assert holder.offerings_status.errors == []


# ---------------------------------------------------------------- the saved copy


def test_restart_with_the_api_down_uses_the_saved_copy(folder, endpoint, saved_copy):
    first = KnowledgeHolder(folder, make_api(endpoint, saved_copy))
    endpoint.fail = httpx.ConnectError("down")

    restarted = KnowledgeHolder(folder, make_api(endpoint, saved_copy))

    assert restarted.current.version == first.current.version
    assert restarted.current.offerings == first.current.offerings
    assert restarted.offerings_status.from_saved_copy is True
    assert "could not be reached" in restarted.offerings_status.errors[0]


def test_restart_with_a_failing_response_uses_the_saved_copy(folder, endpoint, saved_copy):
    first = KnowledgeHolder(folder, make_api(endpoint, saved_copy))
    _break(endpoint, "failing_check")

    restarted = KnowledgeHolder(folder, make_api(endpoint, saved_copy))

    assert restarted.current.version == first.current.version


def test_no_api_and_no_saved_copy_refuses_to_start(folder, endpoint, saved_copy):
    endpoint.fail = httpx.ConnectError("down")

    with pytest.raises(KnowledgeError) as exc:
        KnowledgeHolder(folder, make_api(endpoint, saved_copy))

    assert any("could not be reached" in e for e in exc.value.errors)
    assert any("no saved copy" in e for e in exc.value.errors)


def test_saved_copy_of_another_url_is_not_used(folder, endpoint, saved_copy):
    KnowledgeHolder(folder, make_api(endpoint, saved_copy))
    settings = folder / "settings.yaml"
    settings.write_text(settings.read_text().replace(URL, "https://other.example.com/offerings"))
    endpoint.fail = httpx.ConnectError("down")

    with pytest.raises(KnowledgeError):
        KnowledgeHolder(folder, make_api(endpoint, saved_copy))


def test_corrupt_saved_copy_counts_as_none(folder, endpoint, saved_copy):
    saved_copy.parent.mkdir(parents=True)
    saved_copy.write_text("{not json")
    endpoint.fail = httpx.ConnectError("down")

    with pytest.raises(KnowledgeError):
        KnowledgeHolder(folder, make_api(endpoint, saved_copy))


def test_saved_copy_is_written_on_start(folder, api, saved_copy):
    KnowledgeHolder(folder, api)

    stored = json.loads(saved_copy.read_text())
    assert stored == {"url": URL, "body": SAMPLE.decode()}


# ---------------------------------------------------------------- the background refresh


def test_refresh_thread_refreshes_until_stopped(folder, api, endpoint):
    holder = KnowledgeHolder(folder, api)
    changed = sample()
    changed[0]["price"] = 1800
    endpoint.set_offerings(changed)
    refreshed = threading.Event()
    real_refresh = holder.refresh

    def refresh():
        result = real_refresh()
        refreshed.set()
        return result

    holder.refresh = refresh
    thread = RefreshThread(holder, interval=0.01)
    thread.start()
    try:
        assert refreshed.wait(5)
    finally:
        thread.stop()

    assert not thread.is_alive()
    assert holder.current.entry("offering:ev1").price == 1800


def test_refresh_thread_survives_an_exception(folder, api):
    holder = KnowledgeHolder(folder, api)
    calls = []

    def boom():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("unexpected")
        return None

    holder.refresh = boom
    thread = RefreshThread(holder, interval=0.01)
    thread.start()
    try:
        for _ in range(500):
            if len(calls) >= 3:
                break
            threading.Event().wait(0.01)
    finally:
        thread.stop()

    assert len(calls) >= 3


def test_sample_json_matches_the_eventco_offerings():
    """The documented sample is eventco's offerings.yaml as JSON."""
    # YAML reads "2026-12-19T19:00" (no seconds) as text, as JSON does.
    from_yaml = yaml.safe_load((EXAMPLES / "eventco" / "offerings.yaml").read_text())

    assert sample() == from_yaml
