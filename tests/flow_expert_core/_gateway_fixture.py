"""Test-only pure fake ModelGateway helper.

No HTTP client, endpoint, model-id or credential configuration lives here or in
production code.  ``FixtureGateway`` only implements the in-memory
``ModelGateway.complete_json`` contract and pops scripted ``GatewayResponse``
objects (or raises scripted exceptions) for deterministic tests.
"""
from __future__ import annotations

from typing import Any, Mapping

from flow_expert_core.gateways import GatewayResponse, ModelGateway


class FixtureGateway(ModelGateway):
    """Pure in-memory ModelGateway fake; performs no I/O of any kind."""

    def __init__(self, responses: Any = (), *, model: str = "fake-host-model"):
        self.responses = list(responses)
        self.model = model
        self.calls: list[dict[str, Any]] = []

    def complete_json(
        self,
        prompt: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        schema: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> GatewayResponse:
        self.calls.append({
            "prompt": prompt, "messages": messages, "schema": schema, "kwargs": dict(kwargs),
        })
        if not self.responses:
            raise AssertionError("FixtureGateway responses exhausted")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(prompt=prompt, messages=messages, schema=schema)
        return item
