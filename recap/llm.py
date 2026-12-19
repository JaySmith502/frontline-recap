"""The only module that imports `anthropic` (tests/test_architecture.py).

`structured` asks for output constrained to a Pydantic schema with the SDK's
`messages.parse(output_format=Model)` helper, which sends the schema as
`output_config.format` and validates the reply. Invalid output is retried once, then raised.
Errors carry no model text: it can hold transcript content, which never goes to logs.
"""

from functools import lru_cache

import anthropic
from pydantic import BaseModel, ValidationError

from recap import log
from recap.settings import get_settings

MAX_TOKENS = 16000
ATTEMPTS = 2  # spec 8.2 step 3: retry once on invalid output


class ModelOutputError(RuntimeError):
    """The model refused, ran out of tokens, or returned output that fails the schema."""


@lru_cache
def _client() -> anthropic.Anthropic:
    key = get_settings().anthropic_api_key.get_secret_value()
    return anthropic.Anthropic(api_key=key or None)  # None: the SDK reads env or `ant` login


def structured[T: BaseModel](*, model: str, schema: type[T], system: str, user: str) -> T:
    if not model:
        raise ModelOutputError("EXTRACTION_MODEL is not set")
    for attempt in range(1, ATTEMPTS + 1):
        try:
            response = _client().messages.parse(
                model=model,
                max_tokens=MAX_TOKENS,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_format=schema,
            )
        except ValidationError:
            log.warning("llm.invalid_output", attempt=attempt, model=model)
            continue
        log.info(
            "llm.done",
            model=model,
            stop_reason=response.stop_reason,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )
        if response.stop_reason in ("refusal", "max_tokens"):
            raise ModelOutputError(f"stop_reason {response.stop_reason}")
        if response.parsed_output is not None:
            return response.parsed_output
        log.warning("llm.invalid_output", attempt=attempt, model=model)
    raise ModelOutputError(f"no valid output after {ATTEMPTS} attempts")
