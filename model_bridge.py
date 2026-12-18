"""Translate Claude Messages requests for a task's OpenAI-compatible model."""

import json
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


class UpstreamError(Exception):
    def __init__(self, status, message, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def chat_endpoint(base_url):
    base = base_url.rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
        raise ValueError("Invalid OpenAI API URL")
    if base.endswith("/chat/completions"):
        return base
    if parsed.hostname == "api.openai.com" and not parsed.path:
        base += "/v1"
    return base + "/chat/completions"


def content_part(block):
    if block["type"] == "text":
        return {"type": "text", "text": block["text"]}
    if block["type"] == "image":
        source = block["source"]
        if source["type"] == "base64":
            url = f"data:{source['media_type']};base64,{source['data']}"
        elif source["type"] == "url":
            url = source["url"]
        else:
            raise ValueError("Unsupported image source")
        return {"type": "image_url", "image_url": {"url": url}}
    raise ValueError(f"Unsupported message content type: {block['type']}")


def message_content(parts):
    if all(part["type"] == "text" for part in parts):
        return "\n".join(part["text"] for part in parts)
    return parts


def chat_payload(body, profile, endpoint):
    messages = []
    system = body.get("system")
    if system:
        text = system if isinstance(system, str) else message_content([content_part(item) for item in system])
        messages.append({"role": "system", "content": text})
    for message in body["messages"]:
        role = message["role"]
        blocks = message["content"]
        if isinstance(blocks, str):
            messages.append(message)
            continue
        parts, calls = [], []
        for block in blocks:
            kind = block["type"]
            if kind == "tool_use":
                calls.append({
                    "id": block["id"], "type": "function",
                    "function": {"name": block["name"], "arguments": json.dumps(block["input"], ensure_ascii=False)},
                })
            elif kind == "tool_result":
                result = block.get("content", "")
                result = [{"type": "text", "text": result}] if isinstance(result, str) else [content_part(item) for item in result]
                images = [item for item in result if item["type"] == "image_url"]
                text = "\n".join(item["text"] for item in result if item["type"] == "text")
                messages.append({"role": "tool", "tool_call_id": block["tool_use_id"], "content": text or ("See attached image." if images else "")})
                parts.extend(images)
            elif kind not in {"thinking", "redacted_thinking"}:
                parts.append(content_part(block))
        if parts or calls:
            translated = {"role": role, "content": message_content(parts) if parts else None}
            if calls:
                translated["tool_calls"] = calls
            messages.append(translated)

    model = profile["model_name"]
    native_openai = urlsplit(endpoint).hostname == "api.openai.com"
    reasoning = model.lower().startswith(("gpt-5", "o1", "o3", "o4"))
    token_field = "max_completion_tokens" if native_openai or reasoning else "max_tokens"
    payload = {"model": model, "messages": messages, token_field: body.get("max_tokens", 4096)}
    if not reasoning:
        payload.update({key: body[key] for key in ("temperature", "top_p") if key in body})
    if body.get("stop_sequences"):
        payload["stop"] = body["stop_sequences"]
    if body.get("tools"):
        tools = []
        for tool in body["tools"]:
            if "input_schema" not in tool:
                continue
            function = {"name": tool["name"], "parameters": tool["input_schema"]}
            if tool.get("description"):
                function["description"] = tool["description"]
            tools.append({"type": "function", "function": function})
        if tools:
            payload["tools"] = tools
            choice = body.get("tool_choice") or {}
            if choice.get("type") == "tool":
                payload["tool_choice"] = {"type": "function", "function": {"name": choice["name"]}}
            elif choice.get("type") in {"auto", "any", "none"}:
                payload["tool_choice"] = "required" if choice["type"] == "any" else choice["type"]
    return payload


def create_message(body, profile, spend_metadata=None):
    endpoint = chat_endpoint(profile["base_url"])
    payload = chat_payload(body, profile, endpoint)
    headers = {"Authorization": f"Bearer {profile['api_key']}", "Content-Type": "application/json"}
    if spend_metadata:
        headers["x-litellm-spend-logs-metadata"] = spend_metadata
    request = Request(endpoint, json.dumps(payload).encode(), headers)
    try:
        with build_opener(NoRedirect()).open(request, timeout=240) as response:
            result = json.load(response)
    except HTTPError as exc:
        with exc:
            raise UpstreamError(exc.code, f"OpenAI-compatible endpoint returned HTTP {exc.code}", exc.headers.get("Retry-After")) from exc
    if not result.get("choices"):
        raise UpstreamError(502, "OpenAI-compatible endpoint returned no completion choices")
    choice = result["choices"][0]
    message = choice["message"]
    content = []
    text = message.get("content") or message.get("refusal")
    if text:
        content.append({"type": "text", "text": text})
    for call in message.get("tool_calls") or []:
        function = call["function"]
        try:
            arguments = json.loads(function["arguments"] or "{}")
        except ValueError as exc:
            raise UpstreamError(502, "OpenAI-compatible endpoint returned invalid tool arguments") from exc
        if not isinstance(arguments, dict):
            raise UpstreamError(502, "OpenAI-compatible endpoint returned invalid tool arguments")
        content.append({"type": "tool_use", "id": call["id"], "name": function["name"], "input": arguments})
    usage = result.get("usage") or {}
    finish = {"length": "max_tokens", "content_filter": "refusal"}
    return {
        "id": f"msg_{uuid4().hex}", "type": "message", "role": "assistant",
        "model": profile["model_name"], "content": content,
        "stop_reason": "tool_use" if message.get("tool_calls") else finish.get(choice.get("finish_reason"), "end_turn"),
        "stop_sequence": None,
        "usage": {"input_tokens": usage.get("prompt_tokens") or 0, "output_tokens": usage.get("completion_tokens") or 0},
    }


def message_events(message):
    yield {"type": "message_start", "message": {
        **message, "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {**message["usage"], "output_tokens": 0},
    }}
    for index, block in enumerate(message["content"]):
        if block["type"] == "text":
            start = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        else:
            start = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"], ensure_ascii=False)}
        yield {"type": "content_block_start", "index": index, "content_block": start}
        yield {"type": "content_block_delta", "index": index, "delta": delta}
        yield {"type": "content_block_stop", "index": index}
    yield {
        "type": "message_delta",
        "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
        "usage": {"output_tokens": message["usage"]["output_tokens"]},
    }
    yield {"type": "message_stop"}
