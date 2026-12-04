"""Sanitize provider exceptions before agent instrumentation can record bodies."""

import re
from contextvars import ContextVar

from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.instrumented import InstrumentationSettings
from pydantic_ai.models.wrapper import WrapperModel


# The longest provider message kept, in characters.
DETAIL_LIMIT = 200
_SECRETS = re.compile(
    r"(?i)bearer\s+\S+"  # an Authorization value
    r"|\b(?:hf|sk|pk|key|tok)[_-][A-Za-z0-9_-]{6,}"  # a provider key
    r"|\S+@\S+"  # an address
    r"|[A-Za-z0-9+/=_-]{24,}"  # a token, a digest or encoded data
)


def provider_message(value) -> str | None:
    """What a provider said about a request it refused, safe to keep: the
    message of its error body, in printable ASCII on one line, with anything
    shaped like a credential, an address or encoded data replaced, and cut to
    ``DETAIL_LIMIT`` characters. None when there is nothing to keep."""
    if isinstance(value, dict):
        for key in ("error", "message", "detail", "msg"):
            if value.get(key) is not None:
                return provider_message(value[key])
        return None
    if isinstance(value, (list, tuple)):
        return provider_message(value[0]) if value else None
    if not isinstance(value, str):
        return None
    text = "".join(c if " " <= c <= "~" else " " for c in value)
    text = " ".join(_SECRETS.sub("[removed]", text).split())
    return text[:DETAIL_LIMIT] or None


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
