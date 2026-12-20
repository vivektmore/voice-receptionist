"""A caller for the live run that listens: a second model plays the person on the phone.

A scenario's caller turns are fixed text, and a real receptionist model may ask one question
more than the script foresaw; the next line then answers the wrong question. Here the turns
are what the caller wants to say, and a chat model words each reply to what the receptionist
just said. It only plays the caller: it judges nothing, and the checks do not read it.

Any endpoint with the OpenAI chat completions API works (Azure OpenAI's `/openai/v1`, Ollama).
"""

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

import httpx2
from pydantic import BaseModel, SecretStr

REPLY_TIMEOUT_SECONDS = 20.0
INSTRUCTIONS = """\
You play a person phoning a dental clinic, to test its receptionist. Say only what the caller
would say, one short reply at a time.

What you would say on this call, in order:
{lines}

Rules:
- Go through your lines in order and do not skip one that still fits. If what you asked for is
  not possible and your next line accepts something else, accept the first thing offered.
- Answer what the receptionist just said, with the line that fits, in your own words if needed.
  If you are asked something again, answer it again.
- You know only what is in your lines. If asked for anything else, say you don't have it.
- If you are offered several times, take the first one, and say which. If you are offered one
  time that fits your lines, accept it.
- If your lines agree to something, say yes when asked. If your lines refuse it, say no. Never
  agree to a visit, change or cancellation that your lines do not want.
- If your lines are garbled, stay just as garbled: never give a clear name or date.
- Say goodbye only when the receptionist has told you the result you called for, or cannot
  help. If they have not, wait for it or ask for it.

Reply with JSON: {{"say": "<your reply>", "done": <true if this is your goodbye>}}"""


class CallerReply(BaseModel):
    say: str
    done: bool = False


@dataclass(frozen=True)
class Heard:
    """One utterance on the line."""

    speaker: Literal["caller", "agent"]
    text: str


class Caller(Protocol):
    async def reply(self, lines: Sequence[str], heard: Sequence[Heard]) -> CallerReply:
        """The caller's next turn, given what they mean to say and the call so far."""
        ...


@dataclass(frozen=True)
class ModelCaller:
    base_url: str
    model: str
    api_key: SecretStr = field(repr=False)

    async def reply(self, lines: Sequence[str], heard: Sequence[Heard]) -> CallerReply:
        async with httpx2.AsyncClient(timeout=REPLY_TIMEOUT_SECONDS) as client:
            response = await client.post(
                f"{self.base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key.get_secret_value()}"},
                json={
                    "model": self.model,
                    "messages": chat_messages(lines, heard),
                    "response_format": {"type": "json_object"},
                },
            )
        response.raise_for_status()
        return CallerReply.model_validate(
            json.loads(response.json()["choices"][0]["message"]["content"])
        )


def chat_messages(lines: Sequence[str], heard: Sequence[Heard]) -> list[dict[str, str]]:
    """The call from the caller's side: the receptionist is who the model talks to."""
    system = INSTRUCTIONS.format(lines="\n".join(f"- {line}" for line in lines))
    turns = [
        {"role": "assistant" if turn.speaker == "caller" else "user", "content": turn.text}
        for turn in heard
    ]
    return [{"role": "system", "content": system}, *turns]


def caller_from_env(env: Mapping[str, str] = os.environ) -> ModelCaller | None:
    """The caller model in `EVALS_CALLER_BASE_URL`, `EVALS_CALLER_MODEL` and
    `EVALS_CALLER_API_KEY`, or None: the scenario's turns are then sent as written."""
    base_url, model = env.get("EVALS_CALLER_BASE_URL"), env.get("EVALS_CALLER_MODEL")
    if not base_url or not model:
        return None
    return ModelCaller(base_url, model, SecretStr(env.get("EVALS_CALLER_API_KEY", "none")))
