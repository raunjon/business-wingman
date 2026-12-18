"""The built-in channel used by the simulator: nothing leaves the process."""

from uuid import uuid4


class SimulatorChannel:
    name = "simulator"

    def send_text(self, to: str, text: str) -> str:
        return f"sim-{uuid4().hex}"
