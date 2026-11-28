from __future__ import annotations

from typing import Any, TypedDict

from langchain_core.messages import BaseMessage


class WarehouseState(TypedDict, total=False):
    messages: list[BaseMessage]
    uploaded_images: list[Any]
    annotated_images: list[bytes]
    mode: str
    auto_agent: bool
    tool_results: dict[str, Any]
