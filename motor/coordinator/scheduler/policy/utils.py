# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import copy
import json

from motor.common.logger import get_logger
from motor.coordinator.models.constants import OpenAIField

logger = get_logger(__name__)

# Maps OpenAI content-part ``type`` -> text field name, matching vLLM
# ``MM_PARSER_MAP`` in ``vllm/entrypoints/chat_utils.py``.
_TEXT_CONTENT_PART_FIELDS = {
    "text": "text",
    "input_text": "text",
    "output_text": "text",
    "refusal": "refusal",
    "thinking": "thinking",
}


def _extract_text_from_content_part(part: dict) -> str | None:
    """Extract plain text from a typed OpenAI content part dict.

    Returns ``None`` for non-text / unsupported part types so the caller can
    emit an ``[Unsupported ...]`` placeholder (same as vLLM string format).
    """
    part_type = part.get("type")
    if part_type is None:
        return None
    field = _TEXT_CONTENT_PART_FIELDS.get(part_type)
    if field is None:
        return None
    # Prefer the type-specific field; fall back to ``text`` / rare aliases so
    # slightly non-spec payloads still contribute tokens for KV affinity.
    value = part.get(field)
    if value is None and field != "text":
        value = part.get("text")
    if value is None and part_type == "thinking":
        value = part.get("reasoning_content")
    return value or ""


def content_parts_to_string(content) -> str:
    """Flatten OpenAI string or multipart content to a single string.

    Mirrors vLLM ``parse_chat_messages(..., content_format="string")`` for
    text-only parts so DeepSeek V4 ``encode_messages`` receives plain strings.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts: list[str] = []
        for part in content:
            if isinstance(part, str):
                texts.append(part)
            elif isinstance(part, dict):
                part_type = part.get("type")
                extracted = _extract_text_from_content_part(part)
                if extracted is not None:
                    texts.append(extracted)
                elif part_type is not None:
                    texts.append(f"[Unsupported {part_type}]")
        return "\n".join(texts)
    return str(content)


def _shared_message_processors() -> list:
    return [_flatten_message_content_to_string, exchange_arguments]


def preprocess_messages_for_standard(messages: list[dict]) -> list[dict]:
    """Normalize messages for standard jinja chat templates.

    Many model templates (e.g. Qwen) treat non-string ``content`` as empty, which
    would under-count tokens for OpenAI multipart requests. vLLM prefill flattens
    these parts first via ``parse_chat_messages(..., content_format="string")``.
    """

    processed_messages, _ = _preprocess_items(
        messages=messages,
        tools=None,
        message_processors=_shared_message_processors(),
        tool_processors=[],
    )
    return processed_messages


def preprocess_messages_for_dsv4(
    messages: list[dict],
    tools: list[dict] | None = None,
) -> tuple[list[dict], list[dict] | None]:
    """Normalize messages/tools for DeepSeek V4 tokenization.

    Applies the same argument coercion as ``preprocess_input`` and flattens
    multipart ``content`` lists to strings before vLLM's ``encode_messages``.
    """

    return _preprocess_items(
        messages=messages,
        tools=tools,
        message_processors=_shared_message_processors(),
        tool_processors=[exchange_tools],
    )


def preprocess_input(messages: list[dict], tools: list[dict] | None = None) -> tuple[list[dict], list[dict] | None]:
    """
    Preprocessing Input Messages and Tools Listed in the Table Below.

    Args:
        messages: message list
        tools: (Optional) Tool List

    Returns:
        tuple: (List of processed messages, List of processed tools)
    """
    return _preprocess_items(
        messages=messages,
        tools=tools,
        message_processors=_shared_message_processors(),
        tool_processors=[exchange_tools],
    )


def _flatten_message_content_to_string(message: dict) -> None:
    if not isinstance(message, dict) or OpenAIField.CONTENT not in message:
        return
    if message.get(OpenAIField.ROLE) == "tool":
        exchange_tool_content(message)
        return
    message[OpenAIField.CONTENT] = content_parts_to_string(message[OpenAIField.CONTENT])


def _preprocess_items(
    messages: list[dict],
    tools: list[dict] | None,
    message_processors: list,
    tool_processors: list,
) -> tuple[list[dict], list[dict] | None]:
    if not isinstance(messages, list):
        processed_messages: list[dict] = []
    else:
        processed_messages = copy.deepcopy(messages)
        for message in processed_messages:
            if not isinstance(message, dict):
                continue
            for processor in message_processors:
                processor(message)

    processed_tools = None
    if tools:
        processed_tools = copy.deepcopy(tools)
        for tool in processed_tools:
            if not isinstance(tool, dict):
                continue
            for processor in tool_processors:
                processor(tool)

    return processed_messages, processed_tools


def exchange_arguments(message: dict) -> None:
    """
    Converts the tool call arguments in the message from a string to a JSON object.

    Args:
        message: Message dictionary containing tool invoking information.

    Returns:
        None: The message dictionary is modified in place.
    """
    if not isinstance(message, dict) or OpenAIField.TOOLS_CALLS not in message:
        return
    tool_calls = message.get(OpenAIField.TOOLS_CALLS)
    if not isinstance(tool_calls, list):
        return
    if not tool_calls:
        message.pop(OpenAIField.TOOLS_CALLS, None)
        return
    for call_index, tool in enumerate(tool_calls):
        if not isinstance(tool, dict):
            continue
        function = tool.get(OpenAIField.FUNCTION)
        if tool.get("type", "function") != "function" or not isinstance(function, dict):
            continue
        arguments = function.get(OpenAIField.ARGUMENTS)
        if not arguments:
            function[OpenAIField.ARGUMENTS] = {}
        elif not isinstance(arguments, (dict, list)):
            try:
                function[OpenAIField.ARGUMENTS] = json.loads(arguments)
            except (json.JSONDecodeError, TypeError) as exc:
                # DeepSeek-compatible tolerance: normalize malformed nested-JSON
                # arguments to an empty object so the tokenize/KV-affinity path sees
                # the same value as the sanitized forwarding path ("{}").
                # Log only the position and error category, never the arguments.
                logger.warning(
                    "tool call arguments is not valid JSON; replacing with {} at tool_calls[%s] (%s)",
                    call_index,
                    type(exc).__name__,
                )
                function[OpenAIField.ARGUMENTS] = {}


def _reject_non_finite_constant(value: str) -> None:
    """Reject NaN/Infinity constants so strict downstream JSON parsers never see them."""
    raise ValueError(f"non-finite JSON constant is not allowed: {value}")


def sanitize_tool_call_arguments(messages: list | None) -> None:
    """Normalize malformed tool-call arguments in-place before engine/render forwarding.

    The vLLM Render service and inference engine parse ``tool_calls[].function.arguments``
    as a JSON object (e.g. ``tool_call_parser: deepseek_v41``) and reject anything else.
    Normalize to the JSON-object form the target engine accepts:

    * unpack a double-encoded JSON string when recoverable, preserving the arguments;
    * replace invalid JSON, non-object JSON, and NaN/Infinity values with ``{}``.

    Logging records only message/call positions and the parse-error category so raw
    arguments (which may carry business configuration or credentials) never reach logs.
    """
    if not isinstance(messages, list):
        return
    for message_index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        tool_calls = message.get(OpenAIField.TOOLS_CALLS)
        if not isinstance(tool_calls, list):
            continue
        for call_index, call in enumerate(tool_calls):
            if not isinstance(call, dict):
                continue
            function = call.get(OpenAIField.FUNCTION)
            if not isinstance(function, dict):
                continue
            arguments = function.get(OpenAIField.ARGUMENTS)
            if not isinstance(arguments, str):
                continue
            unpacked = False
            try:
                value = json.loads(arguments, parse_constant=_reject_non_finite_constant)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                logger.warning(
                    "tool call arguments is not valid JSON; replacing with {} at messages[%s].tool_calls[%s] (%s)",
                    message_index,
                    call_index,
                    type(exc).__name__,
                )
                function[OpenAIField.ARGUMENTS] = "{}"
                continue
            if isinstance(value, str):
                # Double-encoded payload: the string itself is JSON. Unpack it once.
                unpacked = True
                try:
                    value = json.loads(value, parse_constant=_reject_non_finite_constant)
                except (json.JSONDecodeError, TypeError, ValueError) as exc:
                    logger.warning(
                        "tool call arguments is double-encoded but not unpackable; "
                        "replacing with {} at messages[%s].tool_calls[%s] (%s)",
                        message_index,
                        call_index,
                        type(exc).__name__,
                    )
                    function[OpenAIField.ARGUMENTS] = "{}"
                    continue
            if not isinstance(value, dict):
                logger.warning(
                    "tool call arguments is not a JSON object; replacing with {} at messages[%s].tool_calls[%s]",
                    message_index,
                    call_index,
                )
                function[OpenAIField.ARGUMENTS] = "{}"
                continue
            if unpacked:
                function[OpenAIField.ARGUMENTS] = json.dumps(value)


def exchange_tool_content(message: dict) -> None:
    """
    Message content format of the conversion tool.

    Args:
        message: Dictionary containing the message content.

    Returns:
        None: The input message dictionary is directly modified.
    """
    if not isinstance(message, dict) or OpenAIField.ROLE not in message:
        return
    if message[OpenAIField.ROLE] != "tool":
        return
    if OpenAIField.CONTENT not in message:
        return
    content = message[OpenAIField.CONTENT]
    if not isinstance(content, list):
        return
    if any(isinstance(item, dict) and item.get("type") != "text" for item in content):
        return
    texts = [item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") == "text"]
    message[OpenAIField.CONTENT] = "\n".join(texts) if texts else ""


def exchange_tools(tool: dict) -> None:
    """
    Sort the fields of the tool function to ensure the fields are arranged according to the specified priority.

    Args:
        tool: a dictionary containing tool information

    Returns:
        None: The passed tool dictionary is modified directly
    """
    if not isinstance(tool, dict) or OpenAIField.FUNCTION not in tool:
        return

    max_seq = 100
    priority = {"name": 1, "description": 2, "parameters": 3}
    function = tool[OpenAIField.FUNCTION]
    for field in priority:
        if field not in function:
            function[field] = None
    tool[OpenAIField.FUNCTION] = dict(sorted(function.items(), key=lambda x: priority.get(x[0], max_seq)))
