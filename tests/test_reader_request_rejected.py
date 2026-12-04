"""A reader whose provider refuses one request no longer blocks the whole run (2026-12-04).

23 of 223 collection photos ended `processing_blocked`: one reader's provider
refused the request as invalid (HTTP 400, 404, 413 or 422: `model_request_rejected`),
which is not retried, so the reader was never given up on and the run stopped. The
other readers had read the label. A refused request now ends that one reading, as a
reader given up on does: the run goes on to its queue decision, a finding names the
label, the reader and the HTTP status, the cost row and the log line carry the
status, and a label no reader read holds the record.

These tests drive the real isolated model child with the fixture providers of
`test_reader_failures_recoverable.py` and `test_rate_limit_refusal.py`.
"""

import logging

import pytest

from specimen_digitization.application.domain import Disposition, LookupStatus
from specimen_digitization.application.storage import LocalBlobs

from test_rate_limit_refusal import MUSE, ChildLab, drains, lab, ledger_rows, requests
from test_reader_failures_recoverable import calls, start, step_of, stored

RULE = "reading_request_rejected"
HOLD = "label_unread_request_rejected"


def findings(run):
    return [f.reason_code for f in run.findings if f.rule_id == RULE]


@pytest.mark.parametrize("status", [400, 404, 413, 422])
def test_a_refused_request_ends_that_reading_and_the_run_goes_on(tmp_path, monkeypatch, caplog, status):
    monkeypatch.setenv("SPECIMEN_TEST_READER_BODY", "Media aspect ratio exceeds 40:1")
    with caplog.at_level(logging.WARNING, logger="specimen_digitization.application.workflow"):
        app, specimen_id, first = start(tmp_path, monkeypatch, f"http_{status}", fails=99)
    run = stored(app, specimen_id)
    step, region, route = step_of(run), run.regions[0].id, run.profile.routes[1]
    # The first drain finished the run: before this change it stopped here as
    # processing_blocked with the blocker model_request_rejected.
    assert first["stage"] == "finalized" and first["blocker"] is None, first["blocker"]
    assert run.disposition == Disposition.REVIEW and not run.dead_letter
    # Asked once: asking again repeats the refusal, so it is not retried.
    assert run.attempts[step] == 1 and calls(tmp_path, run) == 1
    assert step in run.completed_steps and run.next_retry_at is None
    # The other reader's reading stays; the label is one reading short.
    assert [o.route_id for o in run.observations] == [run.profile.routes[0]]
    assert f"independent_observations_missing:{region}" in [*run.reasons, *run.open_reasons]
    # The finding names the label, the reader and the HTTP status.
    assert findings(run) == [f"{RULE}:{region}:{route}:http_{status}"]
    # A label another reader read is not the hold for an unread label.
    assert not [r for r in [*run.reasons, *run.open_reasons] if r.startswith(HOLD)]
    # The worker's log line says which reader, the status and what the provider said.
    [line] = [r.getMessage() for r in caplog.records if "branch=reading_request_rejected" in r.getMessage()]
    assert f"step={step} " in line and f"http_status={status} " in line
    assert "code=model_request_rejected" in line
    assert 'provider_message="media aspect ratio exceeds _"' in line


def test_a_label_every_reader_was_refused_holds_the_record(tmp_path, monkeypatch):
    app, specimen_id, first = start(tmp_path, monkeypatch, "http_413", fails=99, failing="01")
    run = stored(app, specimen_id)
    region = run.regions[0].id
    assert first["stage"] == "finalized" and first["blocker"] is None, first["blocker"]
    assert run.observations == []
    assert [run.attempts[step_of(run, i)] for i in (0, 1)] == [1, 1]
    assert sorted(findings(run)) == sorted(
        f"{RULE}:{region}:{route}:http_413" for route in run.profile.routes
    )
    # Held, never cleared: the hold is a reason of the record, not an open doubt.
    assert run.disposition == Disposition.REVIEW
    assert f"{HOLD}:{region}" in run.reasons


def test_the_unread_label_hold_is_derived_from_the_findings_and_the_readings():
    """`standing_holds.derived_holds`: a label with no observation and a refused reader
    holds the record whatever its other labels give, until a person approves it."""
    from types import SimpleNamespace

    from specimen_digitization.application.domain import RunFinding
    from specimen_digitization.application.standing_holds import derived_holds

    def finding(region, route):
        return RunFinding(rule_id=RULE, rule_version="reading-request-rejected-v1", severity="warning",
            reason_code=f"{RULE}:{region}:{route}:http_413")

    def run(observed, **changes):
        base = dict(human_approved=False, pending_review=[],
            regions=[SimpleNamespace(id="a"), SimpleNamespace(id="b"), SimpleNamespace(id="c")],
            observations=[SimpleNamespace(region_id=region) for region in observed],
            findings=[finding("b", "handwriting-qwen"), finding("c", "handwriting-muse"),
                finding("gone", "handwriting-qwen")])
        return SimpleNamespace(**{**base, **changes})

    # b and c each had a reader refused; nothing read b, another reader read c. A finding
    # for a label the run no longer has (regions corrected since) holds nothing.
    assert derived_holds(run(["a", "c"])) == [f"{HOLD}:b"]
    assert derived_holds(run(["a"])) == [f"{HOLD}:b", f"{HOLD}:c"]
    assert derived_holds(run(["a", "b", "c"])) == []
    assert derived_holds(run(["a"], human_approved=True)) == []
    assert derived_holds(run(["a"], findings=[])) == []


def test_the_refused_readings_cost_row_names_the_reader_the_code_and_the_status(tmp_path, monkeypatch):
    adapters = ChildLab(LocalBlobs(tmp_path / "blobs"), readings=1)
    workflow, principal, ident, backend = lab(tmp_path, monkeypatch, adapters, "http_413")

    [only] = drains(workflow, principal, ident, backend)

    run = only.run
    region = run.regions[0].id
    step = f"transcribe:{region}:{MUSE}"
    assert requests(tmp_path, "transcribe") == 1
    assert (run.stage, run.blocker, run.attempts[step]) == ("finalized", None, 1)
    assert run.disposition == Disposition.REVIEW
    assert findings(run) == [f"{RULE}:{region}:{MUSE}:http_413"]
    [call] = [c for c in run.paid_calls if c["step"] == step]
    # Recorded failed with its reservation held in full, as any failed reading whose
    # spend is unknown: only an HTTP 429 before any answer is known to cost nothing.
    assert ledger_rows([call]) == [
        (1, "failed", "reserved", call["reserved_micros"], None, "model_request_rejected:http_413")
    ]
    assert call["route_id"] == MUSE and call["reserved_micros"] > 0


@pytest.mark.parametrize("failure", ["http_401", "http_403"])
def test_a_credential_failure_still_blocks_the_run(tmp_path, monkeypatch, failure):
    """A route that cannot authenticate is not an input the provider will not take."""
    app, specimen_id, first = start(tmp_path, monkeypatch, failure, fails=99)
    assert first["stage"] == "processing_blocked"
    assert findings(stored(app, specimen_id)) == []


def test_only_a_reading_is_ended_by_a_refused_request():
    from types import SimpleNamespace

    from specimen_digitization.application.reliability import AdapterFailure, reading_request_rejected

    run = SimpleNamespace(dependencies={})
    refused = AdapterFailure("model_request_rejected", LookupStatus.POLICY, http_status=413)
    assert reading_request_rejected(run, "transcribe:region:handwriting-qwen", refused)
    # A first pass, the organiser and field research still block on it and name it.
    for step in ("first_pass:region", "parse", "field_research", "segment"):
        assert not reading_request_rejected(run, step, refused)
    # The evidence pilot's readers keep their block, as for every other failure.
    pilot = SimpleNamespace(dependencies={"evidence_pilot": {}})
    assert not reading_request_rejected(pilot, "transcribe:region:handwriting-qwen", refused)
    # No other failure is a refused request.
    for other in (
        AdapterFailure("model_authentication_error", LookupStatus.AUTHENTICATION, http_status=401),
        AdapterFailure("model_rate_limited", LookupStatus.RATE_LIMITED, http_status=429),
        AdapterFailure("provider_data_policy", LookupStatus.POLICY),
    ):
        assert not reading_request_rejected(run, "transcribe:region:handwriting-qwen", other)


# ---- what the provider said --------------------------------------------------------------------


# Made-up parts of values shaped like credentials. They are joined where a test needs one,
# so this file itself holds no string of such a shape.
SHAPES = ("a1a1a1", "b2b2b2", "c3c3c3", "abcDEFabc", "abcabcabcd", "11223344", "f0f0f0", "e1e1e1",
    "AKIA", "ABCDEFGHIJKLMNOP", "7c7c", "6767")


@pytest.mark.parametrize(
    ("body", "kept"),
    [
        ({"error": {"message": "Media aspect ratio exceeds 40:1", "type": "invalid_request_error"}},
            "media aspect ratio exceeds _"),
        ({"error": "Request body too large"}, "request body too large"),
        ({"detail": [{"msg": "image exceeds 20971520 bytes", "loc": ["body"]}]}, "image exceeds _ bytes"),
        ("Image size (16.4MB) exceeds the 15MB limit; got 4096x3072 pixels.",
            "image size _ exceeds the _ limit got _ pixels"),
        ("The model `some-org/Some-Model-1.5` does not exist", "the model _ does not exist"),
        # Only the listed words are kept. A credential of any shape is not.
        ({"message": "Invalid api_key: " + ".".join(SHAPES[:3])}, "invalid api_key _"),
        ("bad key Bearer " + SHAPES[3] + " for hf_" + SHAPES[4] + " and sk-proj-" + SHAPES[5],
            "bad key _ for _ and _"),
        # Nor a number, which can be a credential too.
        ({"message": "Invalid api_key: " + "1234" * 3}, "invalid api_key _"),
        ("unauthorized: " + "1234" * 3 + " is not valid", "unauthorized _ is not valid"),
        # Nor an address, encoded data, or the words of a label.
        ("sent by curator@example.org", "_ by _"),
        ("invalid image data:image/png;base64," + "iVBORw0KGgoAAAANSUhEUgAA" * 40, "invalid image _"),
        ("Invalid text: Coll. J. Smith, Starved Rock, Illinois 41.3189 -88.9942 Carabus",
            "invalid text _"),
        ("plain\ntext\twith  breaks\x00and " + chr(233), "_ text with _ and"),
        # Nothing of a message that keeps no word and no number.
        ("Starved Rock, Illinois", None),
        ({"code": 400}, None),
        ("", None),
        (None, None),
        (413, None),
    ],
)
def test_what_a_provider_said_keeps_only_listed_words(body, kept):
    from specimen_digitization.provider_privacy import provider_message

    assert provider_message(body) == kept


@pytest.mark.parametrize("word", ["image", "a", "invalid_request_error", "unprocessable"])
def test_a_long_message_ends_on_a_whole_word_within_the_limit(word):
    """Cut at 200 characters, never inside a part: a part cut short would be no listed word."""
    from specimen_digitization import provider_privacy

    kept = provider_privacy.provider_message((word + " ") * 300)
    assert kept == " ".join([word] * ((200 + 1) // (len(word) + 1)))
    assert 200 - len(word) <= len(kept) <= 200
    assert provider_privacy.provider_message(kept) == kept
    # Marks count toward the limit too, and the cut still falls between parts.
    mixed = provider_privacy.provider_message(("zzz " + word + " ") * 300)
    assert len(mixed) <= 200 and set(mixed.split()) == {"_", word}
    assert provider_privacy.provider_message(mixed) == mixed


def test_every_part_a_message_keeps_is_a_listed_word():
    """Whatever the body, each kept part is a word of the list or the mark for a removed
    part: checked over text no list was written for."""
    from specimen_digitization import provider_privacy

    token, access, short = SHAPES[6] + SHAPES[7], SHAPES[8] + SHAPES[9], SHAPES[10] + SHAPES[11]
    text = (
        "Authorization: Token " + token + " key=" + access + " secret:hunter2 "
        "password=correct-horse x-api-key: " + short + " Jane Doe <jane@example.org> "
        "Field Museum Chicago 12 June 1903 leg. A. B. See 41.8781N 87.6298W "
        "image too large: 16443212 bytes exceeds 15728640 (4752x3168)"
    )
    kept = provider_privacy.provider_message(text).split()
    assert all(part == "_" or part in provider_privacy._WORDS for part in kept)
    assert not any(character.isdigit() for part in kept for character in part)
    assert " ".join(kept).endswith("image too large _ bytes exceeds _")
    # Cleaning what is already clean changes nothing (the parent cleans the child's again).
    assert provider_privacy.provider_message(" ".join(kept)) == " ".join(kept)
    for private in (token, access.lower(), "hunter2", "horse", short, "jane", "doe",
            "museum", "chicago", "june", "1903", "41.8781", "87.6298", "16443212"):
        assert private not in " ".join(kept)


@pytest.mark.parametrize(
    ("keep", "answers_first", "detail"),
    [
        # A reader's first request: its fixed prompt and the crop.
        (True, False, "image too large"),
        # Any other caller keeps nothing (a first pass's request holds label text).
        (False, False, None),
        # A reader's second request also holds the model's earlier answer: nothing kept.
        (True, True, None),
    ],
)
def test_the_message_is_kept_only_for_a_readers_first_request(keep, answers_first, detail):
    from pydantic_ai import Agent
    from pydantic_ai.exceptions import ModelHTTPError
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RequestUsage, UsageLimits
    from pydantic import BaseModel

    from specimen_digitization.application.reliability import AdapterFailure, run_agent_bounded
    from specimen_digitization.provider_privacy import PrivateProviderModel

    class Answer(BaseModel):
        text: str

    def respond(messages, info):
        if answers_first and not any(m.kind == "response" for m in messages):
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"text": 5})],
                usage=RequestUsage(input_tokens=10, output_tokens=2), finish_reason="stop")
        raise ModelHTTPError(413, "local", body={"error": {"message": "image too large"}})

    agent = Agent(PrivateProviderModel(FunctionModel(respond, model_name="local")), output_type=Answer)
    with pytest.raises(AdapterFailure) as failure:
        run_agent_bounded(agent, "x", timeout_seconds=10, usage_limits=UsageLimits(request_limit=2),
            keep_detail=keep)
    error = failure.value
    assert (error.code, error.status, error.http_status) == ("model_request_rejected", LookupStatus.POLICY, 413)
    assert error.detail == detail
    # The exception instrumentation may record still says nothing of the body.
    assert "image too large" not in str(error.__cause__)


def test_the_status_and_message_cross_the_model_childs_boundary_checked():
    """`AdapterFailure` checks both again where the parent rebuilds it from the child's JSON."""
    from specimen_digitization.application.reliability import AdapterFailure

    failure = AdapterFailure("model_request_rejected", LookupStatus.POLICY, http_status=413,
        detail="Bearer abcdef0123456789 " + "long " * 100)
    assert failure.http_status == 413
    assert failure.detail.startswith("_ long long") and 195 < len(failure.detail) <= 200
    assert set(failure.detail.split()) == {"_", "long"}
    for status in ("413", 200, 600, True, None, 4.13):
        assert AdapterFailure("x", http_status=status).http_status is None
    assert AdapterFailure("x", detail={"not": "text"}).detail is None
    # Every HTTP failure keeps its status: a rate limit's too.
    assert AdapterFailure("model_rate_limited", LookupStatus.RATE_LIMITED, http_status=429).http_status == 429
