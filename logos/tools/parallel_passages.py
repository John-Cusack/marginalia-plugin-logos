"""logos.parallel_passages — Get synoptic/thematic parallels."""

from __future__ import annotations

import json

from research_engine_sdk import tool

from logos.lib.context import binds_context
from logos.lib.live import live_lookup
from logos.http.client import logos_client


@tool(
    id="logos.parallel_passages",
    description="Get parallel passages for a Bible reference. Returns synoptic and thematic parallels.",
    input_schema={
        "type": "object",
        "properties": {
            "reference": {
                "type": "string",
                "description": 'Bible reference (e.g., "bible+esv.66.13.3" or "bible.66.13.3").',
            },
        },
        "required": ["reference"],
    },
)
@live_lookup
@binds_context
async def handler(reference: str, **kwargs) -> str:
    data = await logos_client.post(
        "/api/app/insights/parallelPassages",
        {"contents": {"reference": reference, "language": "en-US"}},
    )
    return json.dumps(data, indent=2)
