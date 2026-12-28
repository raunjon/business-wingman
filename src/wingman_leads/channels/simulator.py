"""The built-in channel used by the simulator: nothing leaves the process."""

from collections.abc import Sequence
from uuid import uuid4


class SimulatorChannel:
    name = "simulator"

    def send_text(self, to: str, text: str, *, buttons: Sequence[str] = ()) -> str:
        # The buttons are stored on the message, which the simulator page shows as tappable.
        return f"sim-{uuid4().hex}"

    def send_template(self, to: str, name: str, language: str, components: list[dict]) -> str:
        """Stands in for the Cloud API's template send, so the Desk can try it locally."""
        return f"sim-{uuid4().hex}"
