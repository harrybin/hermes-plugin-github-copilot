"""Route Hermes' native image_generate tool to the installed Copilot bridge."""

import base64
import json
from http.client import HTTPException
from io import BytesIO
from struct import error as StructError
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)

from PIL import Image

from agent.image_gen_provider import (
    DEFAULT_ASPECT_RATIO,
    ImageGenProvider,
    error_response,
    success_response,
)
from agent.provider_media import save_bytes
from hermes_constants import get_process_hermes_home, get_routing_process_hermes_home, hermes_home_key


NAME = "copilot-bridge-image"
MODEL = "copilot-native"
# The bridge allows up to 600s for generation; leave time for its reply (including HTTP 504).
IMAGE_SOCKET_TIMEOUT_SECONDS = 610
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
_PNG_END = b"\x00\x00\x00\x00IEND\xaeB`\x82"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _same_process_profile():
    # The model plugin's bootstrap and credential resolver read process env, not task context.
    return (hermes_home_key() == hermes_home_key(get_process_hermes_home())
            == hermes_home_key(get_routing_process_hermes_home()))


def _get_bridge_profile():
    from providers import get_provider_profile

    profile = get_provider_profile("copilot-bridge")
    return profile if getattr(profile, "name", None) == "copilot-bridge" else None


def _bridge_endpoint(base_url):
    endpoint = (base_url or "").rstrip("/")
    parsed = urlsplit(endpoint)
    netloc = {"127.0.0.1": "127.0.0.1", "::1": "[::1]"}.get(parsed.hostname)
    port = parsed.port
    if netloc and port is not None:
        netloc += f":{port}"
    if (parsed.scheme not in {"http", "https"} or not netloc or port == 0
            or endpoint != f"{parsed.scheme}://{netloc}/v1"):
        raise ValueError("invalid loopback bridge URL")
    return endpoint


def _decode_png(encoded):
    if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
        raise ValueError("invalid or oversized base64 image")
    image = base64.b64decode(encoded, validate=True)
    if len(image) > MAX_IMAGE_BYTES or not image.endswith(_PNG_END):
        raise ValueError("invalid or oversized PNG")

    try:
        with BytesIO(image) as stream:
            with Image.open(stream, formats=("PNG",)) as png:
                if not 0 < png.width * png.height <= MAX_IMAGE_PIXELS or png.is_animated:
                    raise ValueError("PNG must be a single image within the pixel limit")
                png.verify()  # Check chunk integrity, not just the file signature.
                if stream.tell() != len(image) - 4:
                    raise ValueError("unexpected data after the PNG end chunk")
            stream.seek(0)
            with Image.open(stream, formats=("PNG",)) as png:
                png.load()  # verify() does not decompress or validate pixel data.
    except (OSError, EOFError, SyntaxError, StructError, OverflowError,
            Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError("could not decode PNG") from exc
    return image


class CopilotBridgeImageProvider(ImageGenProvider):
    name = NAME
    display_name = "GitHub Copilot (native image generation)"

    def is_available(self):
        if not _same_process_profile():
            return False
        try:
            profile = _get_bridge_profile()
            return (callable(getattr(profile, "ensure_image_bridge", None))
                    and bool(_bridge_endpoint(profile.base_url)))
        except Exception:
            return False

    def default_model(self):
        return MODEL

    def generate(self, prompt, aspect_ratio=DEFAULT_ASPECT_RATIO, *,
                 image_url=None, reference_image_urls=None, **kwargs):
        prompt = prompt.strip() if isinstance(prompt, str) else ""
        fields = {"provider": self.name, "model": MODEL, "aspect_ratio": "auto"}
        if not prompt:
            return error_response(error="Prompt is required.", error_type="invalid_input", **fields)
        if image_url or reference_image_urls or kwargs.get("upscale"):
            return error_response(error="Copilot bridge supports text-to-image only, without upscaling.",
                                  error_type="modality_unsupported", **fields)
        if not _same_process_profile():
            return error_response(error="Run Copilot image generation in this profile's own Hermes process.",
                                  error_type="profile_mismatch", **fields)
        try:
            profile = _get_bridge_profile()
            if profile is None:
                return error_response(error="Install the copilot-bridge model-provider plugin in this profile.",
                                      error_type="not_configured", **fields)
            bootstrap = getattr(profile, "ensure_image_bridge", None)
            if not callable(bootstrap):
                return error_response(error="Update the copilot-bridge model-provider plugin to a version with safe image bootstrap.",
                                      error_type="not_configured", **fields)
            try:
                endpoint = _bridge_endpoint(profile.base_url)
            except ValueError:
                return error_response(error="Configure a direct loopback Copilot bridge URL ending in /v1.",
                                      error_type="invalid_bridge_url", **fields)
            key, _ = profile.resolve_api_key_secret()
            if not isinstance(key, str) or not key or "\r" in key or "\n" in key:
                return error_response(error="No usable bearer credential from the Copilot bridge model plugin.",
                                      error_type="not_configured", **fields)
            bootstrap(endpoint, api_key=key)
        except Exception:
            return error_response(error="Could not prepare the local Copilot bridge. Check its profile configuration and logs.",
                                  error_type="bridge_unavailable", **fields)

        try:
            payload = json.dumps({"prompt": prompt}, ensure_ascii=False).encode("utf-8")
            request = Request(endpoint + "/images/generations", method="POST", data=payload,
                              headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
            opener = build_opener(ProxyHandler({}), _NoRedirect())
            with opener.open(request, timeout=IMAGE_SOCKET_TIMEOUT_SECONDS) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("image response too large")
            data = json.loads(raw)["data"]
            if not isinstance(data, list) or len(data) != 1:
                raise ValueError("expected exactly one image")
            image = _decode_png(data[0]["b64_json"])
        except HTTPError as exc:
            exc.close()
            message = f"Copilot bridge image request failed (HTTP {exc.code})."
            if exc.code == 504:
                message = "The Copilot bridge reported an image-generation deadline (HTTP 504). Check before retrying."
            elif exc.code == 404:
                message += " Update the bridge/model-provider plugin to a version with the image endpoint."
            return error_response(error=message, error_type="bridge_http_error", **fields)
        except (URLError, OSError, HTTPException) as exc:
            cause = exc.reason if isinstance(exc, URLError) else exc
            if isinstance(cause, TimeoutError):
                return error_response(
                    error="The local Copilot bridge image request timed out. Generation may already have run; check before retrying.",
                    error_type="bridge_timeout", **fields)
            return error_response(error="Could not complete the Copilot bridge image request.",
                                  error_type="bridge_unavailable", **fields)
        except (ValueError, KeyError, IndexError, TypeError, RecursionError):
            return error_response(error="Copilot bridge returned an invalid image response.",
                                  error_type="invalid_response", **fields)

        try:
            path = save_bytes("generated/images", image, prefix=NAME, extension="png")
        except OSError:
            return error_response(error="Could not save the Copilot image in the Hermes profile cache.",
                                  error_type="cache_error", **fields)
        result = success_response(image=str(path), prompt="", **fields)
        # Gateway structured attachment handling ignores results containing literal MEDIA:.
        result.pop("prompt", None)
        return result


def register(ctx):
    ctx.register_image_gen_provider(CopilotBridgeImageProvider())