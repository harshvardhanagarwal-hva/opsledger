"""LLM client. Tries each provider that has a key, in order. Both speak the OpenAI format."""
import os
import time

import httpx

# Paid price in USD per 1M tokens (input, output), December 2026. Free-tier calls cost nothing.
PRICES = {"gemini": (0.30, 2.50), "groq": (0.33, 0.71)}

PROVIDERS = [
    ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "GEMINI_API_KEY", "GEMINI_MODEL", "gemini-3.5-flash-lite"),
    ("groq", "https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY", "GROQ_MODEL", "openai/gpt-oss-120b"),
]


class LLMDown(Exception):
    """No provider is configured, or all of them failed."""


class LLM:
    """One per turn. Once a provider fails, the rest of the turn uses the next one."""

    def __init__(self):
        self.active = [p for p in PROVIDERS if os.getenv(p[2])]
        self.tokens_in = self.tokens_out = self.calls = 0
        self.cost_usd = 0.0
        self.errors: list[str] = []

    def chat(self, messages: list[dict], tools: list[dict]) -> tuple[dict, dict]:
        while self.active:
            name, url, key_env, model_env, default = self.active[0]
            model, start = os.getenv(model_env) or default, time.perf_counter()
            # Gemini returns a private "extra_content" field it wants back. Other providers reject it.
            sent = messages if name == "gemini" else [
                {**m, "tool_calls": [{k: v for k, v in c.items() if k != "extra_content"} for c in m["tool_calls"]]}
                if m.get("tool_calls") else m for m in messages]
            try:
                r = httpx.post(url, timeout=12,
                               headers={"Authorization": f"Bearer {os.environ[key_env]}"},
                               json={"model": model, "messages": sent, "tools": tools, "temperature": 0})
                r.raise_for_status()
                body = r.json()
                message = body["choices"][0]["message"]
            except (httpx.HTTPError, KeyError, IndexError, ValueError) as err:
                code = getattr(getattr(err, "response", None), "status_code", "")
                self.errors.append(f"{name}: {type(err).__name__} {code}".strip())  # never log the key or body
                self.active.pop(0)
                continue
            usage = body.get("usage") or {}
            self.calls += 1
            t_in, t_out = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
            self.tokens_in += t_in
            self.tokens_out += t_out
            self.cost_usd += (t_in * PRICES[name][0] + t_out * PRICES[name][1]) / 1e6
            return message, {"provider": name, "model": model, "ms": round((time.perf_counter() - start) * 1000)}
        raise LLMDown("; ".join(self.errors) or "no API key set")
