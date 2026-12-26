"""Llamadas a Qwen vía OpenRouter. Mismo cliente que financesbot, solo con la stdlib."""

import json
import time
import urllib.error
import urllib.request

API = "https://openrouter.ai/api/v1/chat/completions"
RETRY_CODES = (429, 500, 502, 503)


def chat(api_key, model, system, user, max_tokens=700):
    """Devuelve el texto del modelo. Lanza RuntimeError si no se pudo, sin datos del estudiante."""
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "max_tokens": max_tokens,
        "temperature": 0.3,
        "reasoning": {"enabled": False},
    }
    request = urllib.request.Request(
        API,
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                text = json.loads(response.read())["choices"][0]["message"].get("content")
            if text and text.strip():
                return text.strip()
            raise RuntimeError("respuesta vacía")
        except urllib.error.HTTPError as error:
            if error.code not in RETRY_CODES or attempt == 3:
                raise RuntimeError(f"HTTP {error.code}") from None
        except (OSError, ValueError, KeyError, IndexError) as error:
            if attempt == 3:
                raise RuntimeError(type(error).__name__) from None
        time.sleep(2 ** (attempt + 1))
