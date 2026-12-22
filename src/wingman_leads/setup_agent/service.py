"""What a setup run needs besides the agent, shared by `wingman setup` and the Setup page."""

from wingman_leads.knowledge.loader import FolderFiles, offerings_url
from wingman_leads.knowledge.offerings_api import OfferingsApi, OfferingsFetchError, api_token
from wingman_leads.settings import KnowledgeSettings


def fetch_offerings(
    files: FolderFiles, knowledge_settings: KnowledgeSettings
) -> tuple[bytes | None, list[str]]:
    """The body fetched from offerings_url when settings.yaml sets one, and why it failed."""
    url = offerings_url(files)
    if url is None:
        return None, []
    try:
        token = api_token(knowledge_settings.offerings_api_token)
        return OfferingsApi(token=token).fetch(url), []
    except OfferingsFetchError as exc:
        return None, [str(exc)]
