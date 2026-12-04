"""Sanitize provider exceptions before agent instrumentation can record bodies."""

import re
from contextvars import ContextVar

from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.instrumented import InstrumentationSettings
from pydantic_ai.models.wrapper import WrapperModel


# The longest provider message kept, in characters.
DETAIL_LIMIT = 200
# What stands for every part of a provider's message that is not kept.
REMOVED = "_"
# The words a provider's message may keep: the terms a refusal is written in.
# No name, place, identifier or key is among them, so none can be kept.
_WORDS = frozenset(
    """
    a an the this that it its is are was were be been being has have had do does did
    not no of to in on at by for from with without and or but than as if when while
    must should can cannot could may might will would please try again later
    too exceed exceeds exceeded exceeding over under above below within beyond
    large larger largest small smaller smallest long longer short shorter big bigger
    high higher low lower less more least most greater fewer equal between up down only
    max maximum min minimum limit limits limited size sizes length width height side
    dimension dimensions resolution aspect ratio area megapixel megapixels mp
    pixel pixels px byte bytes kb mb gb kib mib gib token tokens context window
    input inputs output outputs request requests response body payload content contents
    media image images image_url picture photo url uri base64 data file files upload
    format formats type types mime png jpeg jpg webp gif bmp tiff heic json schema
    field fields parameter parameters param params argument arguments option options
    value values property properties key keys api api_key credential credentials
    invalid valid unsupported supported support supports unknown unrecognized
    unexpected missing required requires require allowed permitted enabled disabled
    model models provider providers route routes endpoint endpoints deployment
    found exist exists existing available unavailable ready loaded
    error errors failed failure fail bad malformed corrupt corrupted truncated empty
    decode decoded decoding encode encoded encoding parse parsed parsing read
    validation validate unprocessable entity rejected refused denied forbidden
    unauthorized authentication authorization permission rate quota billing payment
    reduce resize resized downscale smaller_image got received expected given provided
    you your we our user system assistant role message messages prompt chat
    completion completions inference vision multimodal text string integer number
    float boolean array object list null none true false total count per each every
    http https status code max_tokens temperature stream tool tools tool_choice
    response_format invalid_request_error bad_request not_found
    """.split()
)
# A whole number, alone or with a second one written onto it (4096x3072, 40:1),
# or a size: a number, whole or with up to three decimals, and its unit.
_NUMBER = re.compile(
    r"\d{1,12}(?:[x:]\d{1,12})?"
    r"|\d{1,12}(?:\.\d{1,3})?(?:kb|mb|gb|kib|mib|gib|px|mp|k|m|b|%)"
)
_EDGES = ".,;:!?()[]{}<>'\"`*=#"


def _kept(part: str) -> str:
    core = part.strip(_EDGES).lower()
    return core if core in _WORDS or _NUMBER.fullmatch(core) else REMOVED


def provider_message(value) -> str | None:
    """What a provider said about a request it refused, safe to keep.

    The message of its error body, word by word: a word of the fixed list above,
    a whole number and a size (``_NUMBER``) are kept, in lower case; every other
    part is replaced by ``REMOVED``, whatever it is. So nothing a provider echoes
    that is not such a word or number (a key, an address, a name, a place, a
    coordinate, encoded data) is kept. Cut to ``DETAIL_LIMIT`` characters; None
    when no word or number is kept.
    """
    if isinstance(value, dict):
        for key in ("error", "message", "detail", "msg"):
            if value.get(key) is not None:
                return provider_message(value[key])
        return None
    if isinstance(value, (list, tuple)):
        return provider_message(value[0]) if value else None
    if not isinstance(value, str):
        return None
    parts = []
    for part in "".join(c if " " < c <= "~" else " " for c in value).split():
        kept = _kept(part)
        if kept != REMOVED or parts[-1:] != [REMOVED]:
            parts.append(kept)
    if all(part == REMOVED for part in parts):
        return None
    return " ".join(parts)[:DETAIL_LIMIT]


class ProviderRequestNotSent(RuntimeError):
    """A provider request that failed before it was handed to the network.

    Raised only when the inference client reported that it began the request
    (``request_began``) and never reached its send (``request_sending``): for
    example huggingface_hub refusing a model its provider mapping does not
    list, on 2026-11-25. Nothing reached the provider, so nothing was generated
    or billed by this request. A failure the client does not report on stays
    ``provider_request_failed``, whose outcome is unknown.
    """


class _Send:
    __slots__ = ("began", "sending")

    def __init__(self):
        self.began = False
        self.sending = False


# The request PrivateProviderModel is making in this context. A holder, not a
# flag, so a task the client starts still marks the caller's request.
_CURRENT_SEND: ContextVar[_Send | None] = ContextVar("provider_send", default=None)


def request_began() -> None:
    """The inference client's request entry: from here it reports its send."""
    send = _CURRENT_SEND.get()
    if send is not None:
        send.began = True


def request_sending() -> None:
    """The inference client is about to hand the request to the network.
    Everything from here on may have reached the provider."""
    send = _CURRENT_SEND.get()
    if send is not None:
        send.sending = True


class PrivateProviderModel(WrapperModel):
    async def request(self, messages, model_settings, model_request_parameters):
        send = _Send()
        token = _CURRENT_SEND.set(send)
        try:
            return await self.wrapped.request(
                messages, model_settings, model_request_parameters
            )
        except ProviderRequestNotSent:
            raise  # Already sanitized by a PrivateProviderModel beneath this one.
        except ModelHTTPError as exc:
            sanitized = ModelHTTPError(
                exc.status_code, self.model_name, "provider_request_failed"
            )
            # What the provider said, cleaned and cut short (provider_message),
            # for the one caller that keeps it (reliability.run_agent_bounded,
            # a reader's refused request). An attribute, never the message or
            # the body, which instrumentation may record.
            sanitized.provider_detail = (
                exc.provider_detail
                if hasattr(exc, "provider_detail")
                else provider_message(exc.body)
            )
            raise sanitized from None
        except TimeoutError:
            raise TimeoutError("provider_request_timeout") from None
        except Exception:
            if send.began and not send.sending:
                raise ProviderRequestNotSent("provider_request_not_sent") from None
            raise RuntimeError("provider_request_failed") from None
        finally:
            _CURRENT_SEND.reset(token)


def private_instrumentation():
    return InstrumentationSettings(
        include_content=False,
        include_binary_content=False,
        include_model_request_parameters=False,
    )


def approved_content_configured() -> bool:
    """Whether this process's Logfire was configured for approved-content.

    It reads the settings configure_observability recorded, not the environment:
    an unconfigured process, or one configured for metadata (the bounded export
    path included), is metadata.
    """
    from . import observability

    settings = observability._configured_settings
    return settings is not None and settings.include_content


def agent_instrumentation(settings_class=InstrumentationSettings):
    """Agent instrumentation that follows the process's configured capture mode.

    Under approved-content the system prompt, messages, tool calls and request
    parameters are recorded (G3); otherwise it records what private_instrumentation
    records. Binary content (image bytes) is never recorded. Provider error bodies
    are kept out by the model wrappers (PrivateProviderModel, the classifier's
    _CaptureModel), not by these settings. ``settings_class`` lets a caller add
    behaviour to the recording (the research harness caps a repeated input) without
    duplicating these capture flags.
    """
    content = approved_content_configured()
    return settings_class(
        include_content=content,
        include_binary_content=False,
        include_model_request_parameters=content,
        version=5,
    )
