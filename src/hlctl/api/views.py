"""The answer behind the first page of the web interface. No database imports."""

from pydantic import BaseModel

from hlctl.agent.views import HostView, ServerStatus, ServiceView
from hlctl.vpn.views import DayUsage, EventView


class Overview(BaseModel):
    server: ServerStatus
    services: list[ServiceView]
    host: HostView | None
    traffic: list[DayUsage]
    events: list[EventView]
