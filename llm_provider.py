"""LLM provider selection (Google Gemini / OpenAI / OpenScale / Groq / Ollama) driven by environment config."""

import os
import warnings
from typing import List, Optional

from dotenv import load_dotenv
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq

load_dotenv()

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "google").lower()

GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
# Gemini 2.5 models spend "thinking" tokens on internal reasoning by default, which
# multiplies per-call latency several-fold. Every Gemini call in this pipeline (reading
# text off page images, extracting facts to a schema, typo verdicts) is pattern matching
# rather than multi-step reasoning, so thinking is disabled by default for speed.
# Set GEMINI_THINKING_BUDGET=-1 to restore the model's default dynamic thinking, or a
# positive token cap. NOTE: gemini-2.5-pro rejects 0 (it cannot disable thinking) — use
# -1 or >=128 if GEMINI_MODEL is ever pointed at pro.
GEMINI_THINKING_BUDGET = int(os.getenv("GEMINI_THINKING_BUDGET", "0"))
# The Tinjauan AI stage (ai_review.py) is the one call that has to REASON: deciding whether a
# sentence's "impor minyak" is the table's "Migas > Impor" row is not pattern matching. It gets
# its own budget so turning it on does not slow down extraction, typo verdicts or the pointer.
AI_REVIEW_THINKING_BUDGET = int(os.getenv("AI_REVIEW_THINKING_BUDGET", "1024"))

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_VISION_MODEL = os.getenv("GROQ_VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct")
# Max output tokens per page call — Groq requires explicit limit; Gemini defaults to model max.
GROQ_VISION_MAX_TOKENS = int(os.getenv("GROQ_VISION_MAX_TOKENS", "8192"))
GEMINI_VISION_MAX_OUTPUT_TOKENS = int(os.getenv("GEMINI_VISION_MAX_OUTPUT_TOKENS", "0"))  # 0 = model default

OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "llama3")
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")

# OpenScale: open-weight DeepSeek V4.1 Flash served from Singapore over an OpenAI-compatible API
# (smoke test 2026-10-26: structured output works). Thinking is a reasoning_effort level, off for
# extraction like GEMINI_THINKING_BUDGET=0, a little for the Tinjauan AI.
OPENSCALE_API_KEY = os.getenv("OPENSCALE_API_KEY")
OPENSCALE_MODEL = os.getenv("OPENSCALE_MODEL", "deepseek/deepseek-v4.1-flash")
OPENSCALE_BASE_URL = os.getenv("OPENSCALE_BASE_URL", "https://api.openscale.so/v1")
OPENSCALE_REASONING_EFFORT = os.getenv("OPENSCALE_REASONING_EFFORT", "none")
OPENSCALE_REVIEW_REASONING_EFFORT = os.getenv("OPENSCALE_REVIEW_REASONING_EFFORT", "low")

# OpenAI (GPT-6 Luna / GPT-6.1 Terra, benchmarked 2026-11-11/12): the same OpenAI-compatible client as
# OpenScale, on OpenAI's own endpoint. Thinking off for extraction, a little for the Tinjauan AI.
OPENAI_API_KEY = (os.getenv("OPENAI_API_KEY") or "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-6-luna")
OPENAI_REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT", "none")
OPENAI_REVIEW_REASONING_EFFORT = os.getenv("OPENAI_REVIEW_REASONING_EFFORT", "low")

# A Copilot Studio agent over Direct Line (copilot_chat.py): the agent's Web channel security secret.
# The agent's own model setting decides the model (Claude Opus 5.5 in the 2026-11-12 benchmark). A call
# waits COPILOT_TIMEOUT_S for the agent and is tried COPILOT_MAX_ATTEMPTS times (an agent once stayed
# silent for minutes in the benchmark; a check must not hang on it).
COPILOT_DIRECTLINE_SECRET = (os.getenv("COPILOT_DIRECTLINE_SECRET") or "").strip()
COPILOT_DIRECTLINE_URL = os.getenv("COPILOT_DIRECTLINE_URL", "https://directline.botframework.com")
COPILOT_TIMEOUT_S = float(os.getenv("COPILOT_TIMEOUT_S", "120"))
COPILOT_MAX_ATTEMPTS = int(os.getenv("COPILOT_MAX_ATTEMPTS", "2"))

# Controls which provider handles vision/image tasks (PDF pages).
# "google" → Gemini (default), "groq" → llama-4-scout via Groq API.
VISION_PROVIDER = os.getenv("VISION_PROVIDER", "google").lower()

_PROVIDER_KEYS = {"google": GOOGLE_API_KEY, "groq": GROQ_API_KEY, "openscale": OPENSCALE_API_KEY,
                  "openai": OPENAI_API_KEY, "copilot": COPILOT_DIRECTLINE_SECRET, "ollama": None}
_KEY_NAMES = {"copilot": "COPILOT_DIRECTLINE_SECRET"}

if LLM_PROVIDER not in _PROVIDER_KEYS:
    raise RuntimeError(f"Unsupported LLM_PROVIDER '{LLM_PROVIDER}'. Use 'google', 'groq', 'openscale', 'openai', 'copilot', or 'ollama'.")

if VISION_PROVIDER not in ("google", "groq"):
    raise RuntimeError(f"Unsupported VISION_PROVIDER '{VISION_PROVIDER}'. Use 'google' or 'groq'.")

# Ollama runs locally and needs no API key - only cloud providers are checked here.
if LLM_PROVIDER != "ollama":
    _active_key = _PROVIDER_KEYS[LLM_PROVIDER]
    if not _active_key or _active_key.startswith("your_"):
        raise RuntimeError(
            f"{_KEY_NAMES.get(LLM_PROVIDER, LLM_PROVIDER.upper() + '_API_KEY')} is missing or still a placeholder. "
            "Set it in your .env file before starting the server."
        )


def _thinking_kwargs(budget: int) -> dict:
    """thinking_budget kwarg for ChatGoogleGenerativeAI, or {} when -1 (model default)."""
    if budget >= 0:
        return {"thinking_budget": budget}
    return {}


def _gemini_thinking_kwargs() -> dict:
    return _thinking_kwargs(GEMINI_THINKING_BUDGET)


Callbacks = Optional[List[BaseCallbackHandler]]


def _callback_kwargs(callbacks: Callbacks) -> dict:
    """Attach handlers to the model itself so every chain built from it is counted.

    Binding at construction rather than per-`invoke` means a caller only has to pass the
    handler once, here, and every downstream call — extraction chunks, cell pointers, typo
    verdicts, table-spec mapping — reports its token usage without threading a `config=`
    argument through each call site.
    """
    return {"callbacks": callbacks} if callbacks else {}


# Every OpenScale answer is streamed, so "slow" and "stuck" can be told apart. A Tinjauan AI batch
# thinks for ~110 s and sometimes past 180; unstreamed, the old 180 s timeout cut it and asked
# again from scratch, twice (Render 2026-10-30 and 2026-11-03: one call took 180+180+110 s, a
# check 10 minutes). Streamed, the model sends its thinking from the first seconds (probe
# 2026-11-04: first chunk at 4 s), so a call is only cut after this long with nothing arriving.
OPENSCALE_STALL_S = 90.0
# One more try after a stall or a server error; a second stall is the provider's, not ours.
OPENSCALE_MAX_RETRIES = 1
# LangChain's structured output over a stream trips a harmless pydantic serializer warning on
# every call ("Expected `none`" for the parsed field); it would fill the Render log.
warnings.filterwarnings("ignore", message="Pydantic serializer warnings", category=UserWarning)


def _openscale_timeout():
    import httpx
    # read is the gap between two chunks of the stream, not the whole answer.
    return httpx.Timeout(connect=15.0, read=OPENSCALE_STALL_S, write=60.0, pool=60.0)


def _copilot(callbacks: Callbacks) -> BaseChatModel:
    from copilot_chat import CopilotStudioChat
    return CopilotStudioChat(secret=COPILOT_DIRECTLINE_SECRET, base_url=COPILOT_DIRECTLINE_URL,
                             timeout_s=COPILOT_TIMEOUT_S, max_attempts=COPILOT_MAX_ATTEMPTS, **_callback_kwargs(callbacks))


def _openscale(temperature: float, reasoning_effort: str, callbacks: Callbacks) -> BaseChatModel:
    return _openai_compatible(OPENSCALE_MODEL, OPENSCALE_BASE_URL, OPENSCALE_API_KEY, temperature,
                              reasoning_effort, callbacks)


def _openai(reasoning_effort: str, callbacks: Callbacks) -> BaseChatModel:
    # GPT-6 rejects temperature unless reasoning effort is "none".
    temperature = 0.0 if reasoning_effort == "none" else None
    return _openai_compatible(OPENAI_MODEL, None, OPENAI_API_KEY, temperature, reasoning_effort, callbacks)


def _openai_compatible(model: str, base_url: Optional[str], api_key: str, temperature: Optional[float],
                       reasoning_effort: str, callbacks: Callbacks) -> BaseChatModel:
    # Imported here: only these providers need langchain-openai.
    import httpx
    from langchain_openai import ChatOpenAI
    return ChatOpenAI(
        model=model,
        base_url=base_url,
        api_key=api_key,
        temperature=temperature,
        reasoning_effort=reasoning_effort,
        streaming=True,
        stream_usage=True,  # the token counts (perf line, History) come in the stream's last chunk
        timeout=_openscale_timeout(),
        max_retries=OPENSCALE_MAX_RETRIES,
        # Its own async connection pool: langchain-openai otherwise shares one across every model,
        # and a pool opened on an event loop that has since closed fails with "Event loop is
        # closed" (the regression runner's test client runs each request on a new loop).
        http_async_client=httpx.AsyncClient(timeout=_openscale_timeout()),
        **_callback_kwargs(callbacks),
    )


def get_llm(temperature: float = 0.0, callbacks: Callbacks = None) -> BaseChatModel:
    if LLM_PROVIDER == "openscale":
        return _openscale(temperature, OPENSCALE_REASONING_EFFORT, callbacks)
    if LLM_PROVIDER == "openai":
        return _openai(OPENAI_REASONING_EFFORT, callbacks)
    if LLM_PROVIDER == "copilot":
        return _copilot(callbacks)
    if LLM_PROVIDER == "groq":
        return ChatGroq(
            model=GROQ_MODEL,
            temperature=temperature,
            groq_api_key=GROQ_API_KEY,
            **_callback_kwargs(callbacks),
        )
    if LLM_PROVIDER == "ollama":
        from langchain_ollama import ChatOllama  # local dev only; not installed everywhere (Dataiku)
        return ChatOllama(
            model=OLLAMA_MODEL,
            temperature=temperature,
            base_url=OLLAMA_BASE_URL,
            **_callback_kwargs(callbacks),
        )
    return ChatGoogleGenerativeAI(
        model=GEMINI_MODEL,
        temperature=temperature,
        google_api_key=GOOGLE_API_KEY,
        **_gemini_thinking_kwargs(),
        **_callback_kwargs(callbacks),
    )


def get_review_llm(thinking_budget: Optional[int] = None, callbacks: Callbacks = None) -> BaseChatModel:
    """Chat model for the Tinjauan AI stage — get_llm, plus a thinking budget on Gemini.

    thinking_budget overrides AI_REVIEW_THINKING_BUDGET (the eval runner compares budgets).
    Other providers have no such knob and get the ordinary model.
    """
    if LLM_PROVIDER == "openscale":
        return _openscale(0.0, OPENSCALE_REVIEW_REASONING_EFFORT, callbacks)
    if LLM_PROVIDER == "openai":
        return _openai(OPENAI_REVIEW_REASONING_EFFORT, callbacks)
    if LLM_PROVIDER == "copilot":
        return _copilot(callbacks)
    if LLM_PROVIDER != "google":
        return get_llm(temperature=0.0, callbacks=callbacks)
    budget = AI_REVIEW_THINKING_BUDGET if thinking_budget is None else thinking_budget
    return ChatGoogleGenerativeAI(
        model=GEMINI_MODEL,
        temperature=0.0,
        google_api_key=GOOGLE_API_KEY,
        **_thinking_kwargs(budget),
        **_callback_kwargs(callbacks),
    )


def get_vision_llm(callbacks: Callbacks = None) -> BaseChatModel:
    """Return a vision-capable LLM for PDF image extraction.

    Controlled by VISION_PROVIDER in .env:
      "google" (default) → Gemini via GOOGLE_API_KEY
      "groq"             → llama-4-scout via GROQ_API_KEY

    Raises RuntimeError if the required API key for the selected provider is missing.
    """
    if VISION_PROVIDER == "groq":
        if not GROQ_API_KEY or GROQ_API_KEY.startswith("your_"):
            raise RuntimeError(
                "VISION_PROVIDER=groq requires GROQ_API_KEY in .env."
            )
        return ChatGroq(
            model=GROQ_VISION_MODEL,
            temperature=0.0,
            groq_api_key=GROQ_API_KEY,
            max_tokens=GROQ_VISION_MAX_TOKENS,
            max_retries=0,  # our pdf_extraction.py handles retries with semaphore + backoff
            **_callback_kwargs(callbacks),
        )

    # Default: google / Gemini
    if not GOOGLE_API_KEY or GOOGLE_API_KEY.startswith("your_"):
        raise RuntimeError(
            "VISION_PROVIDER=google requires GOOGLE_API_KEY in .env. "
            "Set VISION_PROVIDER=groq to use Groq llama-4-scout instead."
        )
    gemini_kwargs = _gemini_thinking_kwargs()
    if GEMINI_VISION_MAX_OUTPUT_TOKENS > 0:
        gemini_kwargs["max_output_tokens"] = GEMINI_VISION_MAX_OUTPUT_TOKENS
    return ChatGoogleGenerativeAI(
        model=GEMINI_MODEL,
        temperature=0.0,
        google_api_key=GOOGLE_API_KEY,
        **gemini_kwargs,
        **_callback_kwargs(callbacks),
    )
