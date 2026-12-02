"""Bounded Gemini-only availability recovery; never bypass auth, quota or safety blocks."""
import os
import re
import time

import httpx
from google.genai import errors

DEFAULT_MODEL = 'gemini-3-flash-preview'
DEFAULT_FALLBACKS = 'gemini-3.1-flash-lite,gemini-3.1-pro-preview'


class GeminiRequestError(RuntimeError):
    pass


def model_chain():
    primary = os.getenv('GEMINI_MODEL', DEFAULT_MODEL).strip().removeprefix('models/')
    fallback = os.getenv('GEMINI_FALLBACK_MODELS', DEFAULT_FALLBACKS)
    extras = [name.strip().removeprefix('models/') for name in fallback.split(',') if name.strip()]
    models = list(dict.fromkeys([primary, *extras]))
    if len(extras) > 2 or any(not re.fullmatch(r'gemini-[a-z0-9][a-z0-9.-]{0,79}', name) for name in models):
        raise GeminiRequestError('Gemini model configuration is invalid. Use a Gemini model ID and at most two fallback IDs; no other providers or URLs.')
    return models


def generate_with_failover(client, *, contents, config):
    models = model_chain()
    calls = 0
    reason = 'unavailable'
    for model_index, model in enumerate(models):
        for attempt in range(3):
            calls += 1
            print(f'Gemini request model: {model} (attempt {attempt + 1}/3; call {calls}/{len(models) * 3}).', flush=True)
            try:
                return client.models.generate_content(model=model, contents=contents, config=config), model
            except httpx.TimeoutException:
                reason = 'timed out at the 180-second request deadline'
                if attempt >= 1:
                    break
                delay = 10
            except errors.APIError as error:
                if error.code == 404:
                    reason = 'unavailable for this key (HTTP 404)'
                    break
                if error.code not in (500, 502, 503, 504):
                    raise  # Auth, quota, invalid input and safety restrictions must not switch models.
                reason = f'unavailable (HTTP {error.code})'
                if attempt == 2:
                    break
                delay = (10, 30)[attempt]
            print(f'Gemini {model} {reason}. Will retry the same model in {delay}s; provider quota/cost may apply.', flush=True)
            time.sleep(delay)
        if model_index + 1 < len(models):
            print(f'Gemini {model} {reason}. Trying next Google Gemini model: {models[model_index + 1]}. '
                  'Reusing the same evidence; provider quota/cost may apply.', flush=True)
    raise GeminiRequestError(f'Gemini models remain unavailable after {calls} bounded attempts across {len(models)} model(s); '
                             f'last failure: {reason}. Retry later. No heuristic or whole-video substitute was generated.')
