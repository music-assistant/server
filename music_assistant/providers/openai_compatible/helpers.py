"""Helpers to talk to an OpenAI-compatible API."""

from __future__ import annotations

import base64
import binascii
import re
from typing import TYPE_CHECKING, Any

import aiohttp
from aiohttp import ClientTimeout
from music_assistant_models.errors import (
    InvalidDataError,
    LoginFailed,
    ProviderUnavailableError,
    RateLimited,
)
from yarl import URL

from music_assistant.helpers.json import JSON_DECODE_EXCEPTIONS, json_loads

if TYPE_CHECKING:
    from logging import Logger

    from music_assistant.mass import MusicAssistant

# a reasoning model may narrate its thinking inline ahead of the answer, while the
# consumers want the answer alone - some of them parse it as strict JSON
THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)

# the inline image in a chat completion reply, e.g. "data:image/png;base64,iVBORw0..."
DATA_URL = re.compile(r"^data:image/[\w.+-]+;base64,(?P<data>.+)$", re.DOTALL)

# OpenAI's own image endpoint takes an explicit size; square suits every current consumer
IMAGE_SIZE = "1024x1024"

# a generated image handed out by URL is downloaded whole, so cap what is read
MAX_IMAGE_BYTES = 10 * 1024 * 1024
IMAGE_READ_CHUNK_SIZE = 64 * 1024
# a reply can carry an inline image as base64, so its cap leaves room for one of the size above
MAX_RESPONSE_BYTES = 32 * 1024 * 1024


# an upstream failure message is echoed into the raised error, so keep it bounded
MAX_ERROR_DETAIL_CHARS = 200


class RequestRefusedError(InvalidDataError):
    """The endpoint refused the request itself, such as for a path or a tool it does not have."""

    def __init__(self, message: str, status: int) -> None:
        """
        Initialize the error.

        :param message: What the endpoint answered.
        :param status: The HTTP status of its answer.
        """
        super().__init__(message)
        self.status = status


async def list_models(mass: MusicAssistant, base_url: str, api_key: str, timeout: int) -> list[str]:
    """
    Return the model ids the endpoint advertises, sorted.

    Raises when the endpoint cannot be asked at all, so that a wrong address is caught
    rather than mistaken for a service that simply has nothing to offer. An endpoint
    that answers without a usable list yields an empty list.

    :param mass: The Music Assistant instance, for its shared HTTP session.
    :param base_url: Base URL of the API, without a trailing slash.
    :param api_key: API key to authenticate with, empty for an endpoint without auth.
    :param timeout: Maximum request duration in seconds.
    """
    payload = await _request(mass, "get", f"{base_url}/models", api_key, timeout=timeout)
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    models = {
        model["id"].strip()
        for model in data
        if isinstance(model, dict) and isinstance(model.get("id"), str) and model["id"].strip()
    }
    return sorted(models)


async def chat_completion(
    mass: MusicAssistant,
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    timeout: int,
) -> str:
    """
    Return the reply of a single-turn chat completion.

    :param mass: The Music Assistant instance, for its shared HTTP session.
    :param base_url: Base URL of the API, without a trailing slash.
    :param api_key: API key to authenticate with, empty for an endpoint without auth.
    :param model: Id of the model to answer the prompt.
    :param prompt: The prompt to send.
    :param timeout: Maximum request duration in seconds.
    """
    payload = await _request(
        mass,
        "post",
        f"{base_url}/chat/completions",
        api_key,
        timeout=timeout,
        # deliberately no token limit: reasoning models reject max_tokens outright and
        # a truncated answer is worthless to every consumer anyway
        json={"model": model, "messages": [{"role": "user", "content": prompt}]},
    )
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        msg = f"Model {model} returned no choices"
        raise InvalidDataError(msg)
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        msg = f"Model {model} returned no message content"
        raise InvalidDataError(msg)
    if not (answer := THINK_BLOCK.sub("", content).strip()):
        msg = f"Model {model} returned an empty answer"
        raise InvalidDataError(msg)
    return answer


async def web_search_completion(
    mass: MusicAssistant,
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    timeout: int,
    *,
    force: bool,
    no_search_models: set[str],
    logger: Logger,
) -> str:
    """
    Return the reply of a model that searches the web, without the citations of its sources.

    A model that can not search the web replies without a search.

    :param mass: The Music Assistant instance, for its shared HTTP session.
    :param base_url: Base URL of the API, without a trailing slash.
    :param api_key: API key to authenticate with, empty for an endpoint without auth.
    :param model: Id of the model to answer the prompt.
    :param prompt: The prompt to send.
    :param timeout: Maximum duration of each request in seconds.
    :param force: Whether the model must search, rather than decide for itself. A search that
        was started but did not complete raises.
    :param no_search_models: The models known to be unable to search the web. A model that
        turns out to be unable to is added, so it is asked without a search from then on.
    :param logger: Logger that is told of a model that turns out to be unable to search.
    """
    if model in no_search_models:
        return await chat_completion(mass, base_url, api_key, model, prompt, timeout)
    # the error text of an endpoint can quote the prompt, so the logged reason is a fixed one
    reason = "the endpoint has no Responses API"
    try:
        payload = await _request(
            mass,
            "post",
            f"{base_url}/responses",
            api_key,
            timeout=timeout,
            json={
                "model": model,
                "input": prompt,
                "store": False,
                "tools": [{"type": "web_search"}],
                "tool_choice": "required" if force else "auto",
            },
        )
    except RequestRefusedError as err:
        payload, reason = {}, f"the endpoint refused the search request ({err.status})"
    # an API key can be allowed to use chat completions only, which is refused as a login
    except LoginFailed:
        payload, reason = {}, "the endpoint refused the API key for the search request"
    # some servers answer a path they do not have with a success status and an error object
    if not isinstance(payload.get("output"), list):
        answer = await chat_completion(mass, base_url, api_key, model, prompt, timeout)
        # the plain request works, so it is the search that this model lacks
        _remember_no_search(model, no_search_models, logger, reason)
        return answer
    answer, searches = _parse_response(model, payload)
    if force and not searches:
        _remember_no_search(model, no_search_models, logger, "the endpoint ignored the search tool")
    elif force and "completed" not in searches:
        msg = f"Model {model} did not complete the required web search"
        raise InvalidDataError(msg)
    return answer


async def image_generation(
    mass: MusicAssistant,
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    timeout: int,
    *,
    use_images_endpoint: bool = False,
    no_format_models: set[str] | None = None,
) -> tuple[bytes, bool]:
    """
    Return a generated image, along with whether the images endpoint produced it.

    Services disagree on where image generation lives: OpenRouter (and the services modelled
    on it) return the image inline in a chat completion, OpenAI and most others expose it on
    a dedicated images endpoint. The chat completion is tried first, falling back to the
    images endpoint when the service rejects the request or replies without an image.

    :param mass: The Music Assistant instance, for its shared HTTP session.
    :param base_url: Base URL of the API, without a trailing slash.
    :param api_key: API key to authenticate with, empty for an endpoint without auth.
    :param model: Id of the model to generate the image with.
    :param prompt: The description of the image to generate.
    :param timeout: Maximum request duration in seconds.
    :param use_images_endpoint: Go straight to the images endpoint, for a model that is
        already known to need it.
    :param no_format_models: The models known to refuse asking the images endpoint for an
        inline image. A model that turns out to refuse it is added, so it is asked plainly
        from then on.
    """
    if not use_images_endpoint:
        try:
            return await _chat_completion_image(
                mass, base_url, api_key, model, prompt, timeout
            ), False
        except InvalidDataError as chat_err:
            try:
                return await _images_endpoint_image(
                    mass, base_url, api_key, model, prompt, timeout, no_format_models
                ), True
            except InvalidDataError as images_err:
                msg = (
                    f"Model {model} returned no image: "
                    f"chat completion: {chat_err}; images endpoint: {images_err}"
                )
                raise InvalidDataError(msg) from images_err
    return await _images_endpoint_image(
        mass, base_url, api_key, model, prompt, timeout, no_format_models
    ), True


def _parse_response(model: str, payload: dict[str, Any]) -> tuple[str, list[Any]]:
    """Return the answer in a Responses API reply, along with the status of each web search."""
    if (status := payload.get("status")) != "completed":
        msg = f"Model {model} did not complete its response (status: {status})"
        raise InvalidDataError(msg)
    items = [item for item in payload["output"] if isinstance(item, dict)]
    searches = [item.get("status") for item in items if item.get("type") == "web_search_call"]
    texts: list[str] = []
    for item in items:
        if item.get("type") == "web_search_call":
            # what was said ahead of a search announces it, the answer follows the last search
            texts.clear()
            continue
        # the other items are records of the reasoning and the tools
        if item.get("type") != "message" or item.get("role") != "assistant":
            continue
        # what the model says in between, such as that it is going to search
        if item.get("phase") == "commentary":
            continue
        content = item.get("content")
        for part in content if isinstance(content, list) else []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "refusal":
                msg = f"Model {model} refused to answer"
                raise InvalidDataError(msg)
            if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                texts.append(_cut_citations(part["text"], part.get("annotations")))
    if not (answer := THINK_BLOCK.sub("", "".join(texts)).strip()):
        msg = f"Model {model} returned an empty answer"
        raise InvalidDataError(msg)
    return answer, searches


def _cut_citations(text: str, annotations: Any) -> str:
    """Return the text of a reply part without the citations its annotations point at."""
    citations = [
        (start, end)
        for annotation in (annotations if isinstance(annotations, list) else [])
        if isinstance(annotation, dict)
        and annotation.get("type") == "url_citation"
        and isinstance(start := annotation.get("start_index"), int)
        and isinstance(end := annotation.get("end_index"), int)
        and 0 <= start < end <= len(text)
    ]
    # two sources can share a citation, so ranges can repeat or overlap
    merged: list[tuple[int, int]] = []
    for start, end in sorted(citations):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    kept = ""
    position = 0
    for start, end in merged:
        kept += text[position:start]
        position = end
        # the space in front of the citation is one too many unless a word follows
        if text.startswith(tuple(" \n.,;:!?"), position):
            kept = kept.rstrip(" ")
    return kept + text[position:]


async def _chat_completion_image(
    mass: MusicAssistant, base_url: str, api_key: str, model: str, prompt: str, timeout: int
) -> bytes:
    """Return the first image of a chat completion asking for image output."""
    payload = await _request(
        mass,
        "post",
        f"{base_url}/chat/completions",
        api_key,
        timeout=timeout,
        json={
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "modalities": ["image", "text"],
        },
    )
    choices = payload.get("choices")
    message = (
        choices[0].get("message")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict)
        else None
    )
    images = message.get("images") if isinstance(message, dict) else None
    for image in images if isinstance(images, list) else []:
        image_url = image.get("image_url") if isinstance(image, dict) else None
        url = image_url.get("url") if isinstance(image_url, dict) else None
        if isinstance(url, str) and (match := DATA_URL.match(url.strip())):
            return _decode_base64(match["data"])
    msg = "the reply carried no image"
    raise InvalidDataError(msg)


async def _images_endpoint_image(
    mass: MusicAssistant,
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    timeout: int,
    no_format_models: set[str] | None = None,
) -> bytes:
    """Return the first image of an OpenAI style image generation request."""
    request = {"model": model, "prompt": prompt, "n": 1, "size": IMAGE_SIZE}
    endpoint_url = f"{base_url}/images/generations"
    payload: dict[str, Any] | None = None
    if no_format_models is None or model not in no_format_models:
        try:
            # asked for inline, so the image comes in the reply rather than as a link to fetch
            payload = await _request(
                mass,
                "post",
                endpoint_url,
                api_key,
                timeout=timeout,
                json={**request, "response_format": "b64_json"},
            )
        except InvalidDataError as err:
            if "response_format" not in str(err):
                raise
            # a model that does not take the format (some are always inline) is remembered,
            # so later requests ask it plainly straight away
            if no_format_models is not None:
                no_format_models.add(model)
    if payload is None:
        payload = await _request(mass, "post", endpoint_url, api_key, timeout=timeout, json=request)
    data = payload.get("data")
    image = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}
    if isinstance(b64_json := image.get("b64_json"), str) and b64_json:
        return _decode_base64(b64_json)
    if isinstance(url := image.get("url"), str) and url.startswith(("http://", "https://")):
        return await _download(mass, base_url, url, timeout)
    msg = "the reply carried no image"
    raise InvalidDataError(msg)


async def _download(mass: MusicAssistant, base_url: str, url: str, timeout: int) -> bytes:
    """
    Download an image the endpoint handed out as a link to itself.

    Only a link to the configured endpoint itself (the same scheme, host and port) is
    followed, as a self-hosted server links to itself: the service picks the link, so a link
    anywhere else could make Music Assistant request any address on the network.

    :param mass: The Music Assistant instance, for its shared HTTP session.
    :param base_url: The base URL of the configured endpoint.
    :param url: The image link from the service's reply.
    :param timeout: The timeout of the request, in seconds.
    """
    if (origin := _origin(url)) is None or origin != _origin(base_url):
        msg = "the reply carried an image link outside the configured endpoint"
        raise InvalidDataError(msg)
    try:
        async with mass.http_session.get(
            url, timeout=ClientTimeout(total=timeout), allow_redirects=False
        ) as response:
            status = response.status
            retry_after = response.headers.get("Retry-After", "")
            body = await _read_limited(response, MAX_IMAGE_BYTES)
    except (TimeoutError, aiohttp.ClientError) as err:
        msg = f"Could not download the generated image: {err}"
        raise ProviderUnavailableError(msg) from err
    msg = f"Could not download the generated image ({status})"
    if status == 429:
        raise RateLimited(msg, backoff_time=int(retry_after) if retry_after.isdigit() else 0)
    if status == 408 or status >= 500:
        # the service is down or overloaded, rather than refusing this image
        raise ProviderUnavailableError(msg)
    # a redirect could lead anywhere, so it is not followed
    if status >= 300 or not body:
        raise InvalidDataError(msg)
    return body


def _origin(url: str) -> tuple[str, str, int] | None:
    """Return the scheme, host and port a URL connects to, None for one it does not name."""
    try:
        parsed = URL(url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.raw_host or parsed.port is None:
        return None
    return (parsed.scheme.lower(), parsed.raw_host.lower(), parsed.port)


async def _read_limited(response: aiohttp.ClientResponse, limit: int) -> bytes:
    """
    Return the body of a response, refusing one larger than the limit.

    :param response: The response to read.
    :param limit: The largest body accepted, in bytes.
    """
    too_large = "The reply is larger than the download limit"
    if (response.content_length or 0) > limit:
        raise InvalidDataError(too_large)
    # the declared length can be absent or wrong, so cap what is actually read
    body = bytearray()
    while chunk := await response.content.read(IMAGE_READ_CHUNK_SIZE):
        body.extend(chunk)
        if len(body) > limit:
            raise InvalidDataError(too_large)
    return bytes(body)


def _decode_base64(data: str) -> bytes:
    """Decode a base64 image payload, refusing a malformed or empty one."""
    try:
        # a payload may be wrapped over several lines
        image = base64.b64decode("".join(data.split()), validate=True)
    except (binascii.Error, ValueError) as err:
        msg = "the reply carried an image that could not be decoded"
        raise InvalidDataError(msg) from err
    if not image:
        msg = "the reply carried an empty image"
        raise InvalidDataError(msg)
    return image


async def _request(
    mass: MusicAssistant,
    method: str,
    url: str,
    api_key: str,
    *,
    timeout: int,
    json: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Perform one API request and return its parsed JSON object."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with mass.http_session.request(
            method, url, headers=headers, json=json, timeout=ClientTimeout(total=timeout)
        ) as response:
            status = response.status
            retry_after = response.headers.get("Retry-After", "")
            body = await _read_limited(response, MAX_RESPONSE_BYTES)
    except TimeoutError as err:
        msg = f"Request to {url} timed out after {timeout} seconds"
        raise ProviderUnavailableError(msg) from err
    except aiohttp.ClientError as err:
        msg = f"Could not reach {url}: {err}"
        raise ProviderUnavailableError(msg) from err
    if status in (401, 403):
        msg = f"The endpoint rejected the API key: {_error_detail(body)}"
        raise LoginFailed(msg)
    if status == 429:
        msg = f"The endpoint is rate limiting us: {_error_detail(body)}"
        raise RateLimited(msg, backoff_time=int(retry_after) if retry_after.isdigit() else 0)
    if status == 408 or status >= 500:
        # the service is down or overloaded, rather than refusing this request
        msg = f"The endpoint is unavailable ({status}): {_error_detail(body)}"
        raise ProviderUnavailableError(msg)
    if status >= 400:
        msg = f"The endpoint returned an error ({status}): {_error_detail(body)}"
        raise RequestRefusedError(msg, status)
    try:
        payload = json_loads(body)
    except JSON_DECODE_EXCEPTIONS as err:
        msg = f"The endpoint returned a malformed response: {_error_detail(body)}"
        raise InvalidDataError(msg) from err
    if not isinstance(payload, dict):
        msg = "The endpoint returned an unexpected response"
        raise InvalidDataError(msg)
    return payload


def _error_detail(body: bytes) -> str:
    """Return a short, readable description of a failed request's response body."""
    text = body.decode(errors="ignore").strip()
    try:
        payload = json_loads(body)
    except JSON_DECODE_EXCEPTIONS:
        payload = None
    if isinstance(payload, dict) and isinstance(error := payload.get("error"), dict):
        if isinstance(message := error.get("message"), str) and message.strip():
            text = message.strip()
    return text[:MAX_ERROR_DETAIL_CHARS] or "no details provided"


def _remember_no_search(
    model: str, no_search_models: set[str], logger: Logger, reason: str
) -> None:
    """Have a model asked without a web search from now on, and log why."""
    no_search_models.add(model)
    logger.warning("Model %s answers without a web search from now on: %s", model, reason)
