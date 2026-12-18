import pytest
from world import EVENTCO, World

from wingman_leads.knowledge.loader import load_knowledge


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    return w


def test_knowledge_page_lists_every_entry_with_its_id(world):
    k = load_knowledge(EVENTCO)

    response = world.client.get("/knowledge")

    assert response.status_code == 200
    text = response.text
    assert k.version in text
    assert k.entry_ids()  # the example has entries to check
    for entry_id in k.entry_ids():
        assert f'id="{entry_id}"' in text
        assert f'<code class="entry-id">{entry_id}</code>' in text
    for section in k.business + k.policies:
        assert section.title in text
    for faq in k.faqs:
        assert faq.question in text
    for category in k.categories:
        assert f'id="category-{category.id}"' in text


def test_knowledge_page_shows_offering_details_and_sensitive_categories(world):
    text = world.client.get("/knowledge").text

    ev1 = text[text.index('id="offering:ev1"') : text.index('id="offering:ev0"')]
    for fact in (
        "Saturday Mixer, Bandra",
        "current",
        "Sat 19 Dec 2026, 19:00",
        "The Lantern Room, Hill Road, Bandra West, Mumbai",
        "₹1500",
        "https://pay.example.com/ev1",
    ):
        assert fact in ev1
    safety = text[text.index('id="category-safety"') :].split("</li>")[0]
    assert "Sensitive" in safety
    price = text[text.index('id="category-price"') :].split("</li>")[0]
    assert "Sensitive" not in price


def test_settings_links_to_the_knowledge_page(world):
    assert 'href="/knowledge"' in world.client.get("/settings").text


def test_knowledge_page_needs_login(tmp_path):
    response = World(tmp_path).client.get("/knowledge")

    assert response.status_code == 303
    assert response.headers["location"] == "/login"
