import json
import os
import time

import requests

_MAX_RETRIES = int(os.getenv("LLM_MAX_RETRIES", "3"))
_BASE_DELAY = float(os.getenv("LLM_RETRY_DELAY", "1.0"))
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


def _make_request(payload: dict) -> str:
    """
    Call the xAI Responses API and return the output text.
    Transient failures (429 / 5xx / connection / timeout) are retried with
    exponential backoff; client errors fail fast without retry.
    """
    responses_url = "https://api.x.ai/v1/responses"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {os.getenv('XAI_API_KEY')}",
    }
    for attempt in range(_MAX_RETRIES + 1):
        try:
            response = requests.post(responses_url, headers=headers, json=payload, timeout=300)
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == _MAX_RETRIES:
                raise Exception(f"Network error after {_MAX_RETRIES} retries: {e}") from e
            time.sleep(min(_BASE_DELAY * (2 ** attempt), 60))
            continue
        if response.status_code == 200:
            data = response.json()
            if data.get("output_text"):
                return data["output_text"]
            return "".join(
                block.get("text", "")
                for item in data.get("output", [])
                if item.get("type") == "message"
                for block in item.get("content", [])
                if block.get("type") == "output_text"
            )
        if response.status_code not in _RETRYABLE_STATUS or attempt == _MAX_RETRIES:
            raise Exception(f"Error making request: {response.status_code} {response.text}")
        retry_after = response.headers.get("Retry-After")
        delay = float(retry_after) if retry_after else _BASE_DELAY * (2 ** attempt)
        time.sleep(min(delay, 60))
    raise Exception("Request failed after retries")


def get_grok_search_json_response(
    prompt: str,
    schema: dict,
    model: str = "grok-4.3",
) -> dict:
    """
    One call that lets Grok search the web and X, and answer with JSON
    matching `schema`.
    """
    payload = {
        "model": model,
        "input": [{"role": "user", "content": prompt}],
        "tools": [
            {"type": "web_search", "enable_image_understanding": True},
            {
                "type": "x_search",
                "enable_image_understanding": True,
                "enable_video_understanding": True,
            },
        ],
        "text": {
            "format": {"type": "json_schema", "name": "note", "schema": schema, "strict": True}
        },
        "store": False,
    }
    return json.loads(_make_request(payload))
