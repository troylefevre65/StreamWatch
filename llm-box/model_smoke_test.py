#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Verify an OpenAI-compatible endpoint can run a StreamWatch tool cycle."""
import argparse
import ipaddress
import json
import os
import sys
import urllib.error
import urllib.request
from urllib.parse import urlparse


def endpoint_is_local(url):
    """True for a model on this machine or a private network. A hosted model is asked differently."""
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host == "localhost" or host.endswith(".local") or "." not in host
    return (address.is_loopback or address.is_private or address.is_link_local
            or address in ipaddress.ip_network("100.64.0.0/10"))


def request_json(url, *, body=None, api_key="", timeout=30):
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if api_key and body is None and (urlparse(url).hostname or "").lower() == "api.anthropic.com":
        # Anthropic's model list takes the key in its own header; its chat route takes a bearer token.
        headers.update({"x-api-key": api_key, "anthropic-version": "2023-06-01"})
    elif api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        detail = error.read(2000).decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {error.code} from {url}: {detail}") from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"Cannot reach {url}: {error.reason}") from error


def model_ids(payload):
    data = payload.get("data") or payload.get("models") or []
    return [entry.get("id") or entry.get("model") or entry.get("name") for entry in data]


def run(base_url, model, api_key, timeout, no_think):
    base_url = base_url.rstrip("/")
    listed = model_ids(request_json(f"{base_url}/models", api_key=api_key, timeout=timeout))
    if model not in listed:
        raise RuntimeError(f"Model {model!r} is not served. Available: {', '.join(listed) or 'none'}")

    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": "Call finish_cycle now. Do not explain. /no_think"},
            {"role": "user", "content": "Run the StreamWatch model compatibility test."},
        ],
        "tools": [{
            "type": "function",
            "function": {
                "name": "finish_cycle",
                "description": "Finish one StreamWatch research cycle.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "summary": {"type": "string"},
                        "exhausted": {"type": "boolean"},
                    },
                    "required": ["summary", "exhausted"],
                },
            },
        }],
        "tool_choice": "auto",
        "max_tokens": 512,
    }
    if endpoint_is_local(base_url):
        body["temperature"] = 0.2
        if no_think:
            body["chat_template_kwargs"] = {"enable_thinking": False}
    else:
        # A hosted model may accept only its default sampling settings, does not know the chat-template
        # option, and may think before it answers, which counts against the token limit.
        body["max_tokens"] = 2048

    response = request_json(
        f"{base_url}/chat/completions",
        body=body,
        api_key=api_key,
        timeout=timeout,
    )
    choice = (response.get("choices") or [{}])[0]
    calls = (choice.get("message") or {}).get("tool_calls") or []
    finish_reason = choice.get("finish_reason")
    if finish_reason != "tool_calls":
        raise RuntimeError(
            f"Expected finish_reason=tool_calls, got {finish_reason!r}; "
            f"content={((choice.get('message') or {}).get('content') or '')[:300]!r}"
        )
    if not calls or calls[0].get("function", {}).get("name") != "finish_cycle":
        raise RuntimeError(f"Expected finish_cycle as the first tool call, got {calls!r}")
    try:
        arguments = json.loads(calls[0]["function"].get("arguments") or "{}")
    except json.JSONDecodeError as error:
        raise RuntimeError(f"finish_cycle returned invalid JSON arguments: {error}") from error
    if not isinstance(arguments.get("summary"), str) or not isinstance(arguments.get("exhausted"), bool):
        raise RuntimeError(f"finish_cycle arguments do not match the declared schema: {arguments!r}")

    print(json.dumps({
        "ok": True,
        "base_url": base_url,
        "model": model,
        "finish_reason": finish_reason,
        "tool": calls[0]["function"]["name"],
        "usage": response.get("usage"),
        "timings": response.get("timings"),
    }, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=os.environ.get("LLM_BASE_URL", "http://127.0.0.1:11434/v1"))
    parser.add_argument("--model", default=os.environ.get("LLM_MODEL"))
    parser.add_argument("--api-key", default=os.environ.get("LLM_API_KEY", ""))
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--thinking", action="store_true", help="Do not send enable_thinking=false")
    args = parser.parse_args()
    if not args.model:
        parser.error("--model or LLM_MODEL is required")
    try:
        run(args.base_url, args.model, args.api_key, args.timeout, not args.thinking)
    except (RuntimeError, json.JSONDecodeError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
