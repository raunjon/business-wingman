"""The OpenAPI document an outside developer builds from (BW-92): valid OpenAPI, every route
grouped by area, an example for each request and response that fits its schema, and every
webhook listed."""

import re

import pytest
from jsonschema import Draft202012Validator
from openapi_spec_validator import validate

from wingman_leads.core import events
from wingman_leads.web import api, api_docs

METHODS = {"get", "post", "put", "patch", "delete"}


@pytest.fixture(scope="module")
def document() -> dict:
    return api._openapi()


def operations(document):
    for path, item in document["paths"].items():
        for method, operation in item.items():
            if method in METHODS:
                yield method.upper(), path, operation


def json_media(operation):
    body = operation.get("requestBody", {}).get("content", {}).get("application/json")
    if body is not None:
        yield "request", body
    for status, response in operation.get("responses", {}).items():
        media = response.get("content", {}).get("application/json")
        if media is not None:
            yield status, media


def test_the_document_is_valid_openapi(document):
    validate(document)


def test_every_route_is_grouped_by_area(document):
    tags = [t["name"] for t in document["tags"]]
    assert tags == [name for name, _, _ in api_docs.AREAS]
    assert tags[0] == "Keys and usage"
    for method, path, operation in operations(document):
        assert len(operation["tags"]) == 1, (method, path)
        assert operation["tags"][0] in tags, (method, path)


def test_every_request_and_response_has_an_example_that_fits(document):
    checked = 0
    for method, path, operation in operations(document):
        for where, media in json_media(operation):
            assert "example" in media, (method, path, where)
            schema = {**media["schema"], "components": document["components"]}
            errors = list(Draft202012Validator(schema).iter_errors(media["example"]))
            assert errors == [], (method, path, where, [e.message for e in errors][:3])
            checked += 1
    assert checked > 100


def test_error_examples_name_a_code_from_their_description(document):
    retry = document["paths"]["/api/events/{event_id}/retry"]["post"]["responses"]
    assert retry["409"]["content"]["application/json"]["example"]["error"]["code"] == "not_dead"
    assert (
        retry["404"]["content"]["application/json"]["example"]["error"]["code"] == "event_not_found"
    )


def test_every_webhook_is_listed(document):
    assert set(document["webhooks"]) == set(api._EVENT_TYPES)
    # Every type core/events.py names in its docstring is documented.
    named = set(re.findall(r"`([a-z_]+\.[a-z_]+)`", events.__doc__)) - {
        "core.event_sender",
        "knowledge.versions",
    }
    assert named <= set(document["webhooks"]), named - set(document["webhooks"])


def test_a_route_with_no_area_is_caught():
    with pytest.raises(ValueError, match="no area"):
        api_docs.area_of("/api/something-new")
